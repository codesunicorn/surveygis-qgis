"""The copy of a layer on this computer: a GeoPackage for QGIS and a baseline beside it."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional, Tuple

from qgis.core import (
    NULL,
    Qgis,
    QgsAction,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransformContext,
    QgsEditorWidgetSetup,
    QgsFeature,
    QgsFeatureRequest,
    QgsField,
    QgsFieldConstraints,
    QgsFields,
    QgsGeometry,
    QgsPalLayerSettings,
    QgsRendererCategory,
    QgsSingleSymbolRenderer,
    QgsSymbol,
    QgsTextBufferSettings,
    QgsTextFormat,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsVectorLayerSimpleLabeling,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QDate, QDateTime, QMetaType, QTime
from qgis.PyQt.QtGui import QColor

from .core.baseline import Baseline
from .core.forms import widget_plan
from .core.model import column_names, family, field_plan, fits
from .core.sync import Store, new_id, owners_of

T = QMetaType.Type
TYPES = {"string": T.QString, "json": T.QString, "integer": T.LongLong, "number": T.Double, "boolean": T.Bool}
OWN = ("sg_id", "sg_version", "sg_review")
TABLES = {"Point": "points", "Line": "lines", "Polygon": "areas"}
DATA, BASE = "layer.gpkg", "baseline.sqlite"


class LocalError(Exception):
    pass


def folder_of(layer: Any) -> Optional[str]:
    """The folder of a downloaded copy, or None for any other layer."""
    if not isinstance(layer, QgsVectorLayer) or layer.providerType() != "ogr":
        return None
    path = layer.source().split("|")[0]
    folder = os.path.dirname(path)
    return folder if os.path.basename(path) == DATA and os.path.exists(os.path.join(folder, BASE)) else None


def _null(v: Any) -> bool:
    if v is None or v == NULL:
        return True
    return bool(getattr(v, "isNull", None)) and not isinstance(v, (QDate, QDateTime, QTime, QgsGeometry)) and v.isNull()


class Copy(Store):
    def __init__(self, folder: str):
        self.folder = folder
        self.path = os.path.join(folder, DATA)
        if not os.path.exists(self.path) or not os.path.exists(os.path.join(folder, BASE)):
            raise LocalError("This layer's files are not complete. Add the layer to the map again.")
        self.base = Baseline(os.path.join(folder, BASE))
        self.meta = self.base.meta()
        if self.meta.get("version") != Baseline.VERSION:
            raise LocalError("This copy was made by another version of the plugin. Add the layer to the map again.")
        self.columns: List[Dict[str, str]] = self.meta["columns"]
        self._tables: Dict[str, QgsVectorLayer] = {}
        self._index: Optional[Dict[str, str]] = None

    def close(self) -> None:
        self._tables.clear()
        self.base.close()

    # ------------------------------------------------------------ making one
    @staticmethod
    def make(folder: str, server: str, org: Dict[str, Any], project: Dict[str, Any], layer: Dict[str, Any], features: List[Dict[str, Any]], forms: Optional[List[Dict[str, Any]]] = None) -> "Copy":
        """Written to a new folder and given its name only when complete."""
        part = folder + ".part"
        if os.path.exists(part):
            for name in os.listdir(part):
                os.remove(os.path.join(part, name))
        os.makedirs(part, exist_ok=True)
        known = [f for f in features if family(f.get("geometry"))]
        columns = column_names(field_plan(layer.get("attribute_schema") or [], known))
        kind = layer.get("geometry_type") or "Geometry"
        wanted = [family({"type": kind})] if family({"type": kind}) else list(TABLES)
        path = os.path.join(part, DATA)
        for i, fam in enumerate(wanted):
            multi = {"Point": "MultiPoint" if kind == "MultiPoint" or any((f["geometry"] or {}).get("type") == "MultiPoint" for f in known) else "Point", "Line": "MultiLineString", "Polygon": "MultiPolygon"}[fam]
            fields = QgsFields()
            for name, t in (("sg_id", T.QString), ("sg_version", T.LongLong), ("sg_review", T.QString)):
                fields.append(QgsField(name, t))
            for c in columns:
                fields.append(QgsField(c["column"], TYPES[c["type"]]))
            opt = QgsVectorFileWriter.SaveVectorOptions()
            opt.driverName, opt.layerName, opt.fileEncoding = "GPKG", TABLES[fam], "UTF-8"
            opt.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile if i == 0 else QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
            w = QgsVectorFileWriter.create(path, fields, getattr(QgsWkbTypes.Type, multi), QgsCoordinateReferenceSystem("EPSG:4326"), QgsCoordinateTransformContext(), opt)
            if w.hasError() != QgsVectorFileWriter.WriterError.NoError:
                raise LocalError(f"The layer could not be saved: {w.errorMessage()}")
            del w
        b = Baseline(os.path.join(part, BASE))
        b.set_meta(version=Baseline.VERSION, server=server, org=org["id"], org_name=org.get("name"), project=project["id"], project_name=project.get("name"), layer=layer["id"], layer_name=layer.get("name"), geometry_type=kind, columns=columns, style=layer.get("style") or {}, widgets=widget_plan(layer.get("attribute_schema") or [], forms or []), tables=[TABLES[f] for f in wanted])
        b.close()
        copy = Copy(part)
        for fam in wanted:
            t = copy.table(TABLES[fam])
            rows = []
            for f in known:
                if family(f["geometry"]) == fam:
                    rows.append(copy._row(QgsFeature(t.fields()), t, f))
            if rows:
                ok, _ = t.dataProvider().addFeatures(rows)
                if not ok or t.dataProvider().featureCount() != len(rows):
                    raise LocalError(f"The features could not all be saved: {t.dataProvider().lastError() or 'some were refused'}")
        copy.base.put(known)
        copy.close()
        os.rename(part, folder)
        return Copy(folder)

    # ------------------------------------------------------------ tables
    def table(self, name: str) -> QgsVectorLayer:
        """A private handle on the data: no filter or edit session of the map layer reaches it."""
        if name not in self._tables:
            t = QgsVectorLayer(f"{self.path}|layername={name}", name, "ogr")
            if not t.isValid():
                raise LocalError("The copy on this computer cannot be read. Add the layer to the map again.")
            self._tables[name] = t
        return self._tables[name]

    def _find(self, row: Optional[str]) -> Tuple[Optional[QgsVectorLayer], Optional[QgsFeature]]:
        if not row:
            return None, None
        name, fid = row.split(":")
        t = self.table(name)
        f = t.getFeature(int(fid))
        return (t, f) if f.isValid() else (None, None)

    def _row_of(self, fid: str) -> Optional[str]:
        if self._index is None:
            self._index = {}
            for name in self.meta["tables"]:
                t = self.table(name)
                for f in t.getFeatures(QgsFeatureRequest().setFlags(QgsFeatureRequest.Flag.NoGeometry)):
                    v = f.attribute("sg_id")
                    if not _null(v):
                        self._index.setdefault(str(v), f"{name}:{f.id()}")
        return self._index.get(fid)

    def extend(self, features: List[Dict[str, Any]]) -> List[str]:
        """Give fields that have appeared on the server a column here."""
        mine = {c["key"] for c in self.columns}
        # Columns added in QGIS. One with exactly the field's name holds it; one
        # differing only in case still blocks the name, as GeoPackage sees them as one.
        known = {c["column"] for c in self.columns} | set(OWN) | {"fid", "ogc_fid"}
        added = sorted({f.name() for n in self.meta["tables"] for f in self.table(n).fields()} - known)
        new = [f for f in field_plan([], features) if f["key"] not in mine and f["key"] not in added]
        if not new:
            return []
        wanted = {f["key"] for f in new}
        add = [c for c in column_names(self.columns + [{"key": a, "column": a} for a in added] + new) if c["key"] in wanted]
        for n in self.meta["tables"]:
            t = self.table(n)
            if not t.dataProvider().addAttributes([QgsField(c["column"], TYPES[c["type"]]) for c in add]):
                return []  # shown next time; nothing depends on it
            t.updateFields()
        self.columns = self.columns + add
        self.base.set_meta(columns=self.columns)
        return [c["key"] for c in add]

    # ------------------------------------------------------------ reading
    def _value(self, kind: str, v: Any, base: Any) -> Any:
        if _null(v):
            return None
        if isinstance(v, (QDate, QDateTime, QTime)):
            from qgis.PyQt.QtCore import Qt

            return v.toString(Qt.DateFormat.ISODate) or None
        if isinstance(v, str) and v == "" and base is None:
            return None  # an untouched box is not an answer
        if kind == "json":
            if base is not None and v == json.dumps(base, ensure_ascii=False):
                return base
            try:
                return json.loads(v)
            except ValueError:
                return v
        if kind == "integer" and isinstance(v, float) and v.is_integer():
            return int(v)
        return v

    def records(self) -> List[Dict[str, Any]]:
        """Every row on this computer, whatever the map layer hides."""
        baseline = self.base.all()
        by_column = {c["column"]: c for c in self.columns}
        column_of = {c["key"]: c["column"] for c in self.columns}
        out = []
        for name in self.meta["tables"]:
            t = self.table(name)
            t.reload()
            names = [f.name() for f in t.fields()]
            n = 0
            for f in t.getFeatures():
                n += 1
                sid = f.attribute("sg_id")
                fid = None if _null(sid) else str(sid)
                base = (baseline.get(fid) or {}).get("properties") or {}
                # What has no column here (added on the web since, or a column removed
                # in QGIS) was not edited here: it stays what the server has.
                props: Dict[str, Any] = {k: v for k, v in base.items() if column_of.get(k, k) not in names}
                for col in names:
                    if col in OWN or col in ("fid", "ogc_fid"):
                        continue
                    c = by_column.get(col) or {"key": col, "type": "string"}
                    was = base.get(c["key"])
                    v = self._value(c["type"], f.attribute(col), was)
                    if v is None and was is not None and not _holds(c["type"], was):
                        v = was  # the column cannot hold it, so it was never shown
                    if v is not None or c["key"] in base:
                        props[c["key"]] = v
                geom = f.geometry()
                out.append({"row": f"{name}:{f.id()}", "id": fid, "geometry": None if geom.isNull() or geom.isEmpty() else json.loads(geom.asJson(15)), "properties": props})
            if n != t.dataProvider().featureCount():
                raise LocalError("The copy on this computer could not be read in full, so nothing was sent.")
        return out

    # ------------------------------------------------------------ writing
    def _row(self, out: QgsFeature, t: QgsVectorLayer, f: Dict[str, Any]) -> QgsFeature:
        g = QgsGeometry.fromWkt(_wkt(f["geometry"]))
        if QgsWkbTypes.isMultiType(t.wkbType()):
            g.convertToMultiType()
        out.setGeometry(g)
        names = [x.name() for x in t.fields()]
        props = f.get("properties") or {}
        out.setAttribute("sg_id", str(f["id"]))
        out.setAttribute("sg_version", int(f["version"]))
        out.setAttribute("sg_review", f.get("review_status") or None)
        for c in self.columns:
            if c["column"] in names:
                out.setAttribute(c["column"], _shown(c["type"], props.get(c["key"])))
        for k, v in props.items():  # a column added in QGIS
            if k in names and not any(c["key"] == k or c["column"] == k for c in self.columns) and k not in OWN:
                out.setAttribute(k, v if isinstance(v, (str, int, float, bool)) else None)
        return out

    def saved(self, row: Optional[str], feature: Dict[str, Any]) -> None:
        fid = str(feature["id"])
        row = row or self._row_of(fid)
        t, cur = self._find(row)
        name = TABLES[family(feature["geometry"])]
        if t is not None and t.name() != name:  # the shape changed kind on the server
            t.dataProvider().deleteFeatures([cur.id()])
            t = None
        if t is None:
            if name not in self.meta["tables"]:
                raise LocalError("The layer changed its kind of shape. Add it to the map again.")
            t = self.table(name)
            ok, added = t.dataProvider().addFeatures([self._row(QgsFeature(t.fields()), t, feature)])
            if not ok:
                raise LocalError(f"A feature could not be saved here: {t.dataProvider().lastError()}")
            row = f"{name}:{added[0].id()}"
        else:
            new = self._row(QgsFeature(cur), t, feature)
            attrs = {i: new.attribute(i) for i in range(t.fields().count()) if t.fields()[i].name() not in ("fid", "ogc_fid")}
            if not t.dataProvider().changeFeatures({cur.id(): attrs}, {cur.id(): new.geometry()}):
                raise LocalError(f"A feature could not be saved here: {t.dataProvider().lastError()}")
        if self._index is not None:
            self._index[fid] = row
        self.base.put([feature])

    def adopt(self, row: str, feature: Dict[str, Any]) -> None:
        t, cur = self._find(row)
        if t is not None:
            f = t.fields()
            t.dataProvider().changeAttributeValues({cur.id(): {f.indexFromName("sg_id"): str(feature["id"]), f.indexFromName("sg_version"): int(feature["version"])}})
        self._index = None
        self.base.put([feature])

    def removed(self, row: Optional[str], fid: str) -> None:
        row = row or self._row_of(fid)
        t, cur = self._find(row)
        if t is not None and not _null(cur.attribute("sg_id")) and str(cur.attribute("sg_id")) == fid:
            t.dataProvider().deleteFeatures([cur.id()])
            self.base.clear_pending(row)
        if self._index is not None:
            self._index.pop(fid, None)
        self.base.remove(fid)

    def sending(self, row: str, geometry: Any, properties: Dict[str, Any]) -> str:
        cid = (self.base.get_pending(row) or {}).get("client_id") or new_id()
        self.base.set_pending(row, {"geometry": geometry, "properties": properties, "client_id": cid})
        return cid

    def unmatched(self, row: str) -> None:
        was = self.base.get_pending(row)
        if was and self._find(row)[1] is None:
            self.base.clear_pending(row)  # deleted here and never arrived: nothing to send
        elif was:
            self.base.set_pending(row, {**was, "looked": True})

    def unsure(self) -> List[Dict[str, Any]]:
        out = []
        for u in self.base.pending():
            _, cur = self._find(u["row"])
            v = cur.attribute("sg_id") if cur is not None else None
            out.append({**u, "id": None if _null(v) or self.base.has(str(v)) else str(v)})
        return out

    def sure(self, row: str) -> None:
        self.base.clear_pending(row)

    # ------------------------------------------------------------ revert
    def revert(self, rows: Optional[List[str]] = None) -> int:
        """Put features back as they were when last in step with the server. Which rows, or None for all."""
        baseline = self.base.all()
        every = self.records()
        owners = owners_of(baseline, every)
        want = set(rows) if rows is not None else None
        n = 0
        for rec in every:
            if want is not None and rec["row"] not in want:
                continue
            fid = rec["id"]
            if fid and owners.get(fid) is rec:
                if _differs(baseline[fid], rec):
                    self.saved(rec["row"], {"id": fid, **baseline[fid]})
                    n += 1
            else:  # drawn or copied here and never sent: reverting it removes it
                t, cur = self._find(rec["row"])
                if t is not None:
                    t.dataProvider().deleteFeatures([cur.id()])
                    n += 1
        if want is None:
            have = {r["id"] for r in self.records() if r["id"]}
            for fid, entry in baseline.items():  # deleted here: bring it back
                if fid not in have:
                    self.saved(None, {"id": fid, **entry})
                    n += 1
        self._index = None
        return n

    # ------------------------------------------------------------ the map
    def map_layers(self, editable: bool, web: Optional[str] = None) -> List[QgsVectorLayer]:
        out = []
        style = self.meta.get("style") or {}
        column = {c["key"]: c["column"] for c in self.columns}
        several = len(self.meta["tables"]) > 1
        for name in self.meta["tables"]:
            title = self.meta.get("layer_name") or "Layer"
            vl = QgsVectorLayer(f"{self.path}|layername={name}", f"{title} ({name})" if several else title, "ogr")
            if not vl.isValid():
                raise LocalError("The copy on this computer cannot be opened.")
            form = vl.editFormConfig()
            for i, f in enumerate(vl.fields()):
                if f.name() in OWN or f.name() == "fid":
                    vl.setEditorWidgetSetup(i, QgsEditorWidgetSetup("Hidden", {}))
                    form.setReadOnly(i, True)
            for own, label in zip(OWN, ("SurveyGIS id", "SurveyGIS version", "Review status")):
                i = vl.fields().indexFromName(own)
                vl.setFieldAlias(i, label)
            vl.setEditFormConfig(form)
            _widgets(vl, self.meta.get("widgets") or {}, column)
            _paint(vl, style, column)
            if web:
                link = f"{web}/app/{self.meta['org']}/{self.meta['project']}?feature=[% \"sg_id\" %]"
                vl.actions().addAction(QgsAction(QgsAction.ActionType.OpenUrl, "Open in SurveyGIS", link, "", False, "Open this feature in SurveyGIS", {"Feature"}))
            vl.setReadOnly(not editable)
            out.append(vl)
        return out


def _widgets(vl: QgsVectorLayer, plan: Dict[str, Any], column: Dict[str, str]) -> None:
    """The attribute form: labels, pick lists, date pickers and required fields.
    Constraints only warn (soft): a record from the web must stay editable."""
    for key, w in plan.items():
        i = vl.fields().indexFromName(column.get(key, key))
        if i < 0:
            continue
        if w.get("label"):
            vl.setFieldAlias(i, w["label"])
        if w.get("choices"):
            vl.setEditorWidgetSetup(i, QgsEditorWidgetSetup("ValueMap", {"map": [{str(label): value} for value, label in w["choices"]]}))
        elif w.get("type") == "boolean":
            vl.setEditorWidgetSetup(i, QgsEditorWidgetSetup("CheckBox", {}))
        elif w.get("type") in ("date", "datetime"):
            fmt = "yyyy-MM-dd" if w["type"] == "date" else "yyyy-MM-ddTHH:mm:ss"
            vl.setEditorWidgetSetup(i, QgsEditorWidgetSetup("DateTime", {"field_format": fmt, "display_format": fmt.replace("T", " "), "calendar_popup": True, "allow_null": True, "field_iso_format": w["type"] == "datetime"}))
        if w.get("required"):
            vl.setFieldConstraint(i, QgsFieldConstraints.Constraint.ConstraintNotNull, QgsFieldConstraints.ConstraintStrength.ConstraintStrengthSoft)


def _differs(entry: Dict[str, Any], rec: Dict[str, Any]) -> bool:
    from .core.model import changed_props, same_geometry

    return not same_geometry(entry.get("geometry"), rec["geometry"]) or bool(changed_props(entry.get("properties") or {}, rec["properties"]))


REVIEW_COLOURS = {"approved": "#1f6feb", "pending": "#e8a33d", "rejected": "#d4554b", "none": "#98a2b3"}


def paint_by_review(vl: QgsVectorLayer) -> None:
    """The colours the web uses for a decision."""

    def symbol(color: str) -> QgsSymbol:
        s = QgsSymbol.defaultSymbol(vl.geometryType())
        s.setColor(QColor(color))
        if QgsWkbTypes.geometryType(vl.wkbType()) == QgsWkbTypes.GeometryType.PolygonGeometry:
            s.setOpacity(0.7)
        return s

    cats = [QgsRendererCategory(v, symbol(c), n) for v, c, n in (("approved", REVIEW_COLOURS["approved"], "Approved"), ("pending", REVIEW_COLOURS["pending"], "In review"), ("rejected", REVIEW_COLOURS["rejected"], "Sent back"))]
    cats.append(QgsRendererCategory(None, symbol(REVIEW_COLOURS["none"]), "Not reviewed"))
    vl.setRenderer(QgsCategorizedSymbolRenderer("sg_review", cats))
    vl.triggerRepaint()


def _holds(kind: str, v: Any) -> bool:
    return kind == "json" or fits(kind, v)


def _shown(kind: str, v: Any) -> Any:
    if v is None or not _holds(kind, v):
        return None
    if kind == "json":
        return json.dumps(v, ensure_ascii=False)
    return int(v) if kind == "integer" else float(v) if kind == "number" else v


def _wkt(g: Dict[str, Any]) -> str:
    """Full-precision text, so a shape read back is the shape that was sent."""

    def pt(c: Any) -> str:
        return f"{float(c[0])!r} {float(c[1])!r}"

    def seq(cs: Any) -> str:
        return "(" + ", ".join(pt(c) for c in cs) + ")"

    def rings(rs: Any) -> str:
        return "(" + ", ".join(seq(r) for r in rs) + ")"

    k, c = g["type"], g["coordinates"]
    body = {
        "Point": lambda: "(" + pt(c) + ")",
        "MultiPoint": lambda: "(" + ", ".join("(" + pt(p) + ")" for p in c) + ")",
        "LineString": lambda: seq(c),
        "MultiLineString": lambda: rings(c),
        "Polygon": lambda: rings(c),
        "MultiPolygon": lambda: "(" + ", ".join(rings(p) for p in c) + ")",
    }[k]()
    return f"{k} {body}"


def _number(v: Any, fallback: float, low: float, high: float) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return fallback
    return float(min(high, max(low, v)))


def _colour(v: Any, fallback: str) -> QColor:
    q = QColor(v) if isinstance(v, str) else QColor()
    return q if q.isValid() else QColor(fallback)


def _paint(vl: QgsVectorLayer, style: Dict[str, Any], column: Dict[str, str]) -> None:
    """The colours and labels the layer has on the web."""

    outline = style.get("outline") if isinstance(style.get("outline"), dict) else {}
    fill = _number(style.get("fill_opacity"), 0.45, 0.0, 1.0)
    width = _number(outline.get("width"), 3.0, 0.0, 20.0)

    def symbol(color: Optional[str]) -> QgsSymbol:
        s = QgsSymbol.defaultSymbol(vl.geometryType())
        q = QColor(color or "#3b82f6")
        if not q.isValid():
            q = QColor("#3b82f6")
        s.setColor(q)
        kind = QgsWkbTypes.geometryType(vl.wkbType())
        edge = QColor(outline.get("color") or q.name())
        edge = edge if edge.isValid() else q
        if kind == QgsWkbTypes.GeometryType.PolygonGeometry:
            inside = QColor(q)
            inside.setAlphaF(fill)
            part = s.symbolLayer(0)
            part.setFillColor(inside)
            part.setStrokeColor(edge)
            part.setStrokeWidth(width)
            part.setStrokeWidthUnit(Qgis.RenderUnit.Pixels)
        elif kind == QgsWkbTypes.GeometryType.LineGeometry:
            s.setColor(edge)
            s.setWidth(width)
            s.setWidthUnit(Qgis.RenderUnit.Pixels)
        return s

    default = (style.get("default") or {}).get("color") if isinstance(style.get("default"), dict) else None
    by = column.get(style.get("by") or "") or ("sg_review" if style.get("by") == "review_status" else None)
    values = style.get("values") if isinstance(style.get("values"), dict) else {}
    if by and values:
        cats = [QgsRendererCategory(v, symbol((c or {}).get("color")), str(v)) for v, c in values.items()]
        cats.append(QgsRendererCategory(None, symbol(default or "#64748b"), "Other"))
        vl.setRenderer(QgsCategorizedSymbolRenderer(by, cats))
    else:
        vl.setRenderer(QgsSingleSymbolRenderer(symbol(default)))
    label = column.get(style.get("label_field") or "")
    if label:
        pal = QgsPalLayerSettings()
        pal.fieldName, pal.isExpression = label, False
        text = QgsTextFormat()
        text.setColor(_colour(style.get("label_colour"), "#101828"))
        text.setSize(_number(style.get("label_size"), 12.0, 8.0, 24.0))
        text.setSizeUnit(Qgis.RenderUnit.Pixels)
        halo = QgsTextBufferSettings()
        halo.setEnabled(True)
        halo.setColor(_colour(style.get("label_halo"), "#ffffff"))
        halo.setSize(1.6)
        halo.setSizeUnit(Qgis.RenderUnit.Pixels)
        text.setBuffer(halo)
        pal.setFormat(text)
        # As on the web, names show only once zoomed in (web zoom 15).
        pal.scaleVisibility, pal.minimumScale = True, 18000
        vl.setLabeling(QgsVectorLayerSimpleLabeling(pal))
        vl.setLabelsEnabled(True)
