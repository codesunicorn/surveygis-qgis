"""In a real QGIS: the copy on disk, the panel, and the ways a sync could go wrong."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from fake_server import FakeServer  # noqa: E402

from qgis.core import NULL, Qgis, QgsApplication, QgsFeature, QgsField, QgsGeometry, QgsProject, QgsSettings, QgsVectorLayer  # noqa: E402
from qgis.PyQt.QtCore import QMetaType, QTimer  # noqa: E402
from qgis.gui import QgsMapCanvas  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow, QMessageBox  # noqa: E402

PROFILE = tempfile.mkdtemp()
for k in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):  # never the real profile
    os.environ[k] = PROFILE
app = QgsApplication([], True, PROFILE)
app.initQgis()

from surveygis import plugin as plugin_mod  # noqa: E402
from surveygis.core.client import Client, ConnectionProblem  # noqa: E402
from surveygis.core.model import same_geometry  # noqa: E402
from surveygis.core.sync import apply_plan, make_plan  # noqa: E402
from surveygis.local import Copy, folder_of  # noqa: E402
from surveygis.net import qgis_transport  # noqa: E402

ORG, PROJECT = {"id": "o1", "name": "Acme"}, {"id": "p1", "name": "Ward 7"}
TWO = {"type": "MultiPolygon", "coordinates": [[[[0, 0], [1, 0], [1, 1], [0, 0]]], [[[5, 5], [6, 5], [6, 6], [5, 5]]]]}


def sq(x, y=0.0, d=0.0123456789):
    return {"type": "Polygon", "coordinates": [[[x, y], [round(x + d, 9), y], [round(x + d, 9), round(y + d, 9)], [x, y]]]}


def pt(x, y=18.123456789):
    return {"type": "Point", "coordinates": [x, y]}


def line(x):
    return {"type": "LineString", "coordinates": [[x, 0.1], [x + 0.1, 0.2], [x + 0.2, 0.333333333]]}


class Base(unittest.TestCase):
    kind = "Geometry"

    def setUp(self):
        self.s = FakeServer(self.kind)
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.addCleanup(QgsProject.instance().clear)

    def connect(self):
        self.c = Client("https://example.test", self.s, sleep=lambda s: None)
        self.c.login("a@example.test", "pw")

    def make(self):
        self.connect()
        layer = self.c.layers("o1", "p1")[0]
        copy = Copy.make(os.path.join(self.dir, "l1"), self.c.base, ORG, PROJECT, layer, self.c.features("o1", "l1"), self.c.forms("o1", "p1", "l1"))
        self.addCleanup(copy.close)
        return copy

    def plan(self, copy):
        return make_plan(copy.base.all(), copy.records(), [f for f in self.c.features("o1", "l1")], copy.meta["geometry_type"])

    def sync(self, copy):
        return apply_plan(self.c, "o1", "l1", self.plan(copy), copy)

    def vl(self, copy, name=None):
        ls = copy.map_layers(True)
        return next(x for x in ls if name is None or f"layername={name}" in x.source())

    def edit(self, vl, fn):
        self.assertTrue(vl.startEditing())
        fn()
        self.assertTrue(vl.commitChanges(), vl.commitErrors())

    def writes(self):
        return [c for c in self.s.calls if c[0] in ("POST", "PATCH", "DELETE") and "/auth/" not in c[1]]


class CopyTest(Base):
    def test_every_kind_of_shape_and_value_comes_through_and_nothing_is_sent(self):
        """The first plugin dropped shapes unlike the first one, then deleted them on the server."""
        s = self.s
        s.schema = [{"name": "depth", "type": "number"}, {"name": "floors", "type": "integer"}, {"name": "ok", "type": "boolean"}, {"name": "code", "type": "integer"}]
        s.add(sq(73.85), name="plot", depth=10, floors=3, ok=True, code=7)
        s.add(pt(73.9), name="well", depth=1.5, floors=0, ok=False, code="7a")
        s.add(line(74.0), name="रस्ता", depth=None, tags=["a", 1], more={"x": None}, big=2**53 + 1, long="x" * 5000)
        s.add(TWO, Name="other case", geom="field called geom", fid="field called fid", empty="", zero=0, quote='"', num="12")
        s.add({"type": "MultiPoint", "coordinates": [[1, 2], [3, 4]]})
        s.add({"type": "MultiLineString", "coordinates": [[[0, 0], [1, 1]], [[2, 2], [3, 3]]]})
        s.add({"type": "Polygon", "coordinates": [[[0, 0], [9, 0], [9, 9], [0, 9], [0, 0]], [[2, 2], [2, 3], [3, 3], [3, 2], [2, 2]]]}, name="with a hole")
        copy = self.make()
        got = {r["id"]: r for r in copy.records()}
        self.assertEqual(len(got), 7)
        for fid, f in s.rows.items():
            self.assertTrue(same_geometry(got[fid]["geometry"], f["geometry"]), fid)
        p = self.plan(copy)
        self.assertEqual((p.create, p.update, p.delete, p.pull, p.drop, p.conflicts, p.invalid), ([], [], [], [], [], [], []))

    def test_editing_one_field_sends_that_field_with_its_type(self):
        """The first plugin sent every feature with a number back as text."""
        self.s.schema = [{"name": "depth", "type": "number"}, {"name": "floors", "type": "integer"}, {"name": "ok", "type": "boolean"}]
        fid = self.s.add(pt(1), name="a", depth=10, floors=2, ok=True)
        self.s.add(pt(2), name="b", depth=3.25, floors=1, ok=False)
        copy = self.make()
        vl = self.vl(copy, "points")
        f = next(x for x in vl.getFeatures() if x["sg_id"] == fid)
        self.edit(vl, lambda: [vl.changeAttributeValue(f.id(), vl.fields().indexFromName(k), v) for k, v in (("depth", 12.5), ("floors", 4), ("ok", False))])
        self.sync(copy)
        self.assertEqual([w[2] for w in self.writes()], [{"version": 1, "properties": {"depth": 12.5, "floors": 4, "ok": False}}])
        self.assertIs(self.s.rows[fid]["properties"]["ok"], False)
        self.assertIsInstance(self.s.rows[fid]["properties"]["floors"], int)
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_clearing_a_field(self):
        fid = self.s.add(pt(1), name="a", note="x")
        copy = self.make()
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("note"), NULL))
        self.sync(copy)
        self.assertIsNone(self.s.rows[fid]["properties"]["note"])
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_draw_move_delete(self):
        a, b = self.s.add(sq(1), name="a"), self.s.add(sq(2), name="b")
        copy = self.make()
        vl = self.vl(copy, "areas")
        ids = {f["sg_id"]: f.id() for f in vl.getFeatures()}

        def work():
            vl.changeGeometry(ids[a], QgsGeometry.fromWkt("Polygon ((1 1, 2 1, 2 2, 1 1))"))
            vl.deleteFeature(ids[b])
            f = QgsFeature(vl.fields())
            f.setGeometry(QgsGeometry.fromWkt("Polygon ((7 7, 8 7, 8 8, 7 7))"))
            f["name"] = "new"
            vl.addFeature(f)

        self.edit(vl, work)
        res = self.sync(copy)
        self.assertEqual((res.created, res.updated, res.deleted, res.failed), (1, 1, 1, []))
        self.assertEqual(sorted(r["properties"]["name"] for r in self.s.rows.values()), ["a", "new"])
        self.assertTrue(all(r["geometry"]["type"] == "Polygon" for r in self.s.rows.values()))
        self.assertEqual((self.plan(copy).uploads, self.plan(copy).downloads), (0, 0))

    def test_a_filter_on_the_map_layer_deletes_nothing(self):
        """Hidden by a filter is not deleted."""
        for i in range(5):
            self.s.add(sq(i), name=f"n{i}")
        copy = self.make()
        vl = self.vl(copy, "areas")
        self.assertTrue(vl.setSubsetString("\"name\" = 'n1'"))
        self.assertEqual(vl.featureCount(), 1)
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_a_shape_qgis_cannot_edit_is_left_alone(self):
        gc = self.s.add({"type": "GeometryCollection", "geometries": [pt(1)]}, name="mixed")
        self.s.add(sq(1), name="a")
        copy = self.make()
        from surveygis.core.model import family

        server = [f for f in self.c.features("o1", "l1") if family(f["geometry"])]
        p = make_plan(copy.base.all(), copy.records(), server, "Geometry")
        self.assertEqual((p.uploads, p.downloads, p.conflicts), (0, 0, []))
        self.assertIn(gc, self.s.rows)

    def test_split_tool_and_copy_paste(self):
        a = self.s.add({"type": "Polygon", "coordinates": [[[0, 0], [4, 0], [4, 4], [0, 4], [0, 0]]]}, name="a")
        copy = self.make()
        vl = self.vl(copy, "areas")
        from qgis.core import QgsPointXY

        def work():
            vl.splitFeatures([QgsPointXY(2, -1), QgsPointXY(2, 5)])
            dup = QgsFeature(next(vl.getFeatures()))
            g = QgsGeometry(dup.geometry())
            g.translate(20, 0)
            new = QgsFeature(vl.fields())
            new.setAttributes(dup.attributes())
            new["fid"] = NULL
            new.setGeometry(g)
            vl.addFeature(new)

        self.edit(vl, work)
        res = self.sync(copy)
        self.assertEqual((res.created, res.updated, res.deleted), (2, 1, 0))
        self.assertEqual(len(self.s.rows), 3)
        self.assertIn(a, self.s.rows)
        self.assertEqual((self.plan(copy).uploads, self.plan(copy).downloads), (0, 0))

    def test_server_changes_arrive(self):
        a, b, c = self.s.add(pt(1), name="a"), self.s.add(pt(2), name="b"), self.s.add(pt(3), name="c")
        copy = self.make()
        self.s.edit(a, name="A", geometry=pt(1.5))
        del self.s.rows[b]
        self.s.add(line(5), name="new line")
        self.s.rows[c]["review_status"] = "approved"
        res = self.sync(copy)
        self.assertEqual((res.pulled, res.dropped, res.created, res.updated, res.deleted), (3, 1, 0, 0, 0))
        rows = {f["sg_id"]: f for f in self.vl(copy, "points").getFeatures()}
        self.assertEqual(sorted(rows), sorted([a, c]))
        self.assertEqual(rows[a]["name"], "A")
        self.assertEqual(rows[c]["sg_review"], "approved")
        self.assertEqual(self.vl(copy, "lines").featureCount(), 1)

    def test_a_field_the_copy_does_not_have_yet_is_not_lost(self):
        """Someone adds a field on the web after the download."""
        a = self.s.add(pt(1), name="a")
        copy = self.make()
        self.s.edit(a, later="from the web")
        self.sync(copy)
        self.assertEqual(self.plan(copy).uploads, 0)
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "b"))
        self.sync(copy)
        self.assertEqual(self.s.rows[a]["properties"], {"name": "b", "later": "from the web"})

    def test_new_fields_get_a_column_and_the_map_layer_shows_them(self):
        a = self.s.add(pt(1), name="a")
        copy = self.make()
        self.s.edit(a, later=7, FID="tricky")
        self.assertEqual(sorted(copy.extend(self.c.features("o1", "l1"))), ["FID", "later"])
        self.sync(copy)
        row = next(self.vl(copy, "points").getFeatures())
        self.assertEqual((row["later"], row["FID_2"]), (7, "tricky"))
        self.assertEqual((copy.extend(self.c.features("o1", "l1")), self.plan(copy).uploads), ([], 0))

    def test_a_column_differing_only_in_case_does_not_stop_new_fields(self):
        a = self.s.add(pt(1), name="a")
        copy = self.make()
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.addAttribute(QgsField("Remark", QMetaType.Type.QString)))
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("Remark"), "mine"))
        copy.close()
        copy = Copy(copy.folder)
        self.addCleanup(copy.close)
        self.sync(copy)
        self.s.edit(a, remark="theirs", later=7)
        self.sync_like_the_panel_with_fields(copy)
        row = next(self.vl(copy, "points").getFeatures())
        self.assertEqual((row["later"], row["remark_2"]), (7, "theirs"))
        self.assertEqual(self.s.rows[a]["properties"].get("remark"), "theirs")

    def test_a_field_named_like_a_renamed_column_is_not_blanked(self):
        a = self.s.add(pt(1), name="a", FID="x")  # kept in column FID_2
        copy = self.make()
        self.s.edit(a, FID_2="y")
        self.sync_like_the_panel_with_fields(copy)
        self.assertEqual(self.plan(copy).uploads, 0)
        self.assertEqual(self.s.rows[a]["properties"]["FID_2"], "y")

    def sync_like_the_panel_with_fields(self, copy):
        copy.extend(self.c.features("o1", "l1"))
        return self.sync_like_the_panel(copy)

    def test_a_lost_new_feature_keeps_its_client_id_on_disk(self):
        for mode in ("new", "old"):
            with self.subTest(mode):
                self.s = FakeServer("Geometry")
                self.s.ids_mode = mode
                self.s.add(sq(1), name="a")
                copy = self.make()
                vl = self.vl(copy, "areas")

                def draw():
                    f = QgsFeature(vl.fields())
                    f.setGeometry(QgsGeometry.fromWkt("Polygon ((7 7, 8 7, 8 8, 7 7))"))
                    f["name"] = "drawn"
                    vl.addFeature(f)

                self.edit(vl, draw)
                self.s.lose = lambda m, p: "after" if m == "POST" else None
                self.sync_like_the_panel(copy)
                self.s.lose = None
                copy.close()
                copy = Copy(copy.folder)
                self.addCleanup(copy.close)
                self.assertEqual(len(copy.base.pending()), 1)
                self.assertTrue(copy.base.pending()[0]["client_id"])
                self.sync_like_the_panel(copy)
                self.assertEqual(sorted(r["properties"]["name"] for r in self.s.rows.values()), ["a", "drawn"])
                self.assertEqual(copy.base.pending(), [])
                copy.close()
                shutil.rmtree(copy.folder)

    def test_a_value_its_column_cannot_hold_is_not_changed(self):
        self.s.schema = [{"name": "code", "type": "integer"}, {"name": "note", "type": "string"}]
        a = self.s.add(pt(1), name="a", code=7, note="x")
        copy = self.make()
        self.s.edit(a, code="7a", note=12)
        self.sync(copy)
        self.assertEqual(self.plan(copy).uploads, 0)
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "b"))
        self.sync(copy)
        self.assertEqual(self.s.rows[a]["properties"], {"name": "b", "code": "7a", "note": 12})

    def test_a_column_removed_in_qgis_blanks_nothing(self):
        for i in range(3):
            self.s.add(pt(i), name=f"n{i}", depth=i + 1)
        copy = self.make()
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.deleteAttribute(vl.fields().indexFromName("depth")))
        copy.close()
        copy = Copy(copy.folder)
        self.addCleanup(copy.close)
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_a_column_added_in_qgis_is_sent(self):
        a = self.s.add(pt(1), name="a")
        copy = self.make()
        vl = self.vl(copy, "points")
        self.edit(vl, lambda: vl.addAttribute(QgsField("remark", QMetaType.Type.QString)))
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("remark"), "hello"))
        copy.close()
        copy = Copy(copy.folder)
        self.sync(copy)
        self.assertEqual(self.s.rows[a]["properties"], {"name": "a", "remark": "hello"})
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_it_survives_closing_qgis(self):
        """The first plugin kept layers in memory: closing QGIS lost the edits."""
        a = self.s.add(sq(1), name="a")
        copy = self.make()
        vl = self.vl(copy, "areas")
        self.edit(vl, lambda: vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "offline"))
        folder = folder_of(vl)
        copy.close()
        del vl
        again = Copy(folder)
        self.addCleanup(again.close)
        self.assertEqual(self.sync(again).updated, 1)
        self.assertEqual(self.s.rows[a]["properties"]["name"], "offline")

    def test_lost_connection_at_every_step_ends_the_same(self):
        for step in range(1, 12):
            for fate in ("before", "after"):
                self.s = FakeServer("Geometry")
                keep, drop = self.s.add(sq(1), name="keep"), self.s.add(sq(2), name="drop")
                copy = self.make()
                vl = self.vl(copy, "areas")
                ids = {f["sg_id"]: f.id() for f in vl.getFeatures()}

                def work():
                    for i in range(3):
                        f = QgsFeature(vl.fields())
                        f.setGeometry(QgsGeometry.fromWkt(f"Polygon (({i} 7, {i + 1} 7, {i + 1} 8, {i} 7))"))
                        f["name"] = f"new{i}"
                        vl.addFeature(f)
                    vl.changeAttributeValue(ids[keep], vl.fields().indexFromName("name"), "kept")
                    vl.deleteFeature(ids[drop])

                self.edit(vl, work)
                n = {"i": 0}

                def lose(m, p):
                    n["i"] += "/features" in p
                    return fate if n["i"] == step else None

                self.s.lose = lose
                try:
                    self.sync_like_the_panel(copy)
                except ConnectionProblem:
                    pass
                self.s.lose = None
                self.sync_like_the_panel(copy)
                self.assertEqual(sorted(r["properties"]["name"] for r in self.s.rows.values()), ["kept", "new0", "new1", "new2"], (step, fate))
                p = self.plan(copy)
                self.assertEqual((p.uploads, p.downloads, p.conflicts), (0, 0, []), (step, fate))
                copy.close()
                shutil.rmtree(copy.folder)

    def sync_like_the_panel(self, copy):
        from surveygis.core.sync import adopt_unsure

        server = self.c.features("o1", "l1")
        adopt_unsure(copy, copy.base.all(), server, lambda: self.c.knows_client_id("o1", "l1"))
        return apply_plan(self.c, "o1", "l1", make_plan(copy.base.all(), copy.records(), server, "Geometry"), copy)

    def test_a_big_layer(self):
        for i in range(3000):
            self.s.add(sq(70 + i / 100), name=f"n{i}", n=i)
        copy = self.make()
        self.assertEqual(len(copy.records()), 3000)
        self.assertEqual(self.plan(copy).uploads, 0)

    def test_colours_and_labels_from_the_web(self):
        self.s.style = {"by": "kind", "default": {"color": "#64748b"}, "values": {"Well": {"color": "#0072b2"}}, "label_field": "name"}
        self.s.add(pt(1), name="a", kind="Well")
        vl = self.vl(self.make(), "points")
        self.assertEqual(vl.renderer().type(), "categorizedSymbol")
        cats = vl.renderer().categories()
        symbol = cats[0].symbol()
        self.assertEqual(symbol.color().name(), "#0072b2")
        self.assertTrue(vl.labelsEnabled())


class FormTest(Base):
    def test_the_attribute_form_follows_the_layer_and_its_published_form(self):
        self.s.schema = [{"name": "use", "type": "string", "required": True}, {"name": "built", "type": "date"}, {"name": "ok", "type": "boolean"}]
        q = {"id": "use", "label": "Land use", "type": "dropdown", "options": [{"value": "res", "label": "Homes"}]}
        self.s.forms = [{"layer_id": "l1", "current_version": 1, "draft": {"pages": [{"questions": [q]}]}}]
        self.s.add(sq(1), use="old value not in the list", built="2026-01-02", ok=True)
        copy = self.make()
        vl = self.vl(copy, "areas")
        i = vl.fields().indexFromName
        self.assertEqual(vl.attributeAlias(i("use")), "Land use")
        self.assertEqual(vl.editorWidgetSetup(i("use")).type(), "ValueMap")
        self.assertEqual(vl.editorWidgetSetup(i("built")).type(), "DateTime")
        self.assertEqual(vl.editorWidgetSetup(i("ok")).type(), "CheckBox")
        self.assertTrue(vl.fieldConstraints(i("use")))
        # setting up the form changes nothing to send
        self.sync(copy)
        self.assertEqual(self.writes(), [])


class SingleTest(Base):
    kind = "Polygon"

    def test_a_two_part_shape_is_refused_here_not_lost(self):
        self.s.add(sq(1), name="a")
        copy = self.make()
        self.assertEqual(copy.meta["tables"], ["areas"])
        vl = self.vl(copy)

        def work():
            for wkt in ("MultiPolygon (((0 0, 1 0, 1 1, 0 0)),((5 5, 6 5, 6 6, 5 5)))", "Polygon ((7 7, 8 7, 8 8, 7 7))"):
                f = QgsFeature(vl.fields())
                f.setGeometry(QgsGeometry.fromWkt(wkt))
                vl.addFeature(f)

        self.edit(vl, work)
        res = self.sync(copy)
        self.assertEqual((res.created, len(res.failed)), (1, 1))
        self.assertIn("several parts", res.failed[0])
        self.assertEqual(vl.featureCount(), 3)


class Iface:
    def __init__(self):
        self.win, self.active, self.bar, self.canvas = QMainWindow(), None, mock.Mock(), QgsMapCanvas()

    def mainWindow(self):
        return self.win

    def activeLayer(self):
        return self.active

    def mapCanvas(self):
        return self.canvas

    def messageBar(self):
        return self.bar

    def addDockWidget(self, area, dock):
        self.win.addDockWidget(area, dock)

    def removeDockWidget(self, dock):
        self.win.removeDockWidget(dock)

    def __getattr__(self, name):
        if name.startswith(("add", "remove")):
            return lambda *a: None
        raise AttributeError(name)


class PanelTest(unittest.TestCase):
    """The whole panel, over real HTTP through QGIS's own network stack."""

    def setUp(self):
        self.s = FakeServer("Geometry")
        self.a, self.b = self.s.add(sq(73.85), name="a", depth=10), self.s.add(pt(73.86), name="b")
        fake = self.s

        class H(BaseHTTPRequestHandler):
            def go(self):
                n = int(self.headers.get("content-length") or 0)
                status, headers, raw = fake(self.command, self.path, {"Authorization": self.headers.get("Authorization")}, self.rfile.read(n) or None)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_PATCH = do_DELETE = go

            def log_message(self, *a):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        shutil.rmtree(os.path.join(QgsApplication.qgisSettingsDirPath(), "surveygis"), True)
        QgsProject.instance().clear()
        self.iface = Iface()
        self.p = plugin_mod.SurveyGISPlugin(self.iface)
        self.p.initGui()
        self.addCleanup(self.p.unload)
        self.asked = []

    def sign_in(self, password="pw"):
        self.p.server.setText(f"http://127.0.0.1:{self.http.server_port}")
        self.p.ident.setText("a@example.test")
        self.p.password.setText(password)
        self.p.sign_in()

    def answer(self, yes=True):
        def review(d):
            # what the sheet shows: counts line, rows, the button, whether it warns
            self.asked.append((plugin_mod.summary_of(d), d.send.text(), d.large))
            return 1 if yes else 0

        self._review = mock.patch.object(plugin_mod.ReviewDialog, "exec", review)
        self._review.start()
        self.addCleanup(self._review.stop)

    def log(self):
        return self.p.log.toPlainText()

    def layer(self, name):
        return next(v for v in QgsProject.instance().mapLayers().values() if f"layername={name}" in v.source())

    def test_wrong_password_no_server_and_not_a_server(self):
        self.sign_in("nope")
        self.assertIn("invalid credentials", self.log())
        self.assertEqual((self.p.pages.currentIndex(), self.p.password.text()), (0, ""))
        self.p.server.setText("http://127.0.0.1:9")
        self.p.password.setText("pw")
        self.p.sign_in()
        self.assertIn("No connection", self.log())
        self.p.server.setText("http://example.test")
        self.p.password.setText("pw")
        self.p.sign_in()
        self.assertIn("https://", self.log())

    def test_two_step(self):
        self.s.mfa = True
        with mock.patch.object(plugin_mod.QInputDialog, "getText", return_value=("123456", True)):
            self.sign_in()
        self.assertIn("Asha", self.p.who.text())

    def test_password_and_tokens_are_not_kept(self):
        self.sign_in()
        self.assertEqual(self.p.password.text(), "")
        st = QgsSettings()
        st.sync()
        kept = " ".join(str(st.value(k)) for k in st.allKeys() if k.startswith("surveygis"))
        self.assertNotIn("pw", kept.split())
        self.assertNotIn("a1", kept.split())

    def test_add_edit_sync(self):
        self.sign_in()
        self.assertEqual((self.p.org_box.currentText(), self.p.project_box.currentText(), self.p.layer_box.currentText()), ("Acme", "Ward 7", "Plots (2)"))
        self.p.guard(self.p.add_to_map)
        self.assertEqual(len(QgsProject.instance().mapLayers()), 3)
        vl = self.layer("areas")
        self.iface.active = vl
        self.answer()
        self.p.sync()
        self.assertIn("Already up to date", self.log())
        vl.startEditing()
        vl.changeAttributeValue(1, vl.fields().indexFromName("depth"), 11)
        self.p.sync()
        self.assertIn("Save your edits", self.log())
        self.assertEqual(self.s.rows[self.a]["properties"]["depth"], 10)
        self.assertTrue(vl.commitChanges())
        self.s.edit(self.b, name="B")
        self.p.sync()
        self.assertEqual(self.asked[-1][1], "Send 1 change and get 1 update")
        self.assertEqual(self.asked[-1][0], ["a", "B"])  # mine, then the server's
        self.assertEqual(self.s.rows[self.a]["properties"]["depth"], 11)
        self.assertEqual(next(self.layer("points").getFeatures())["name"], "B")
        self.assertIn("Sent: 1 changed. From the server: 1 received.", self.log())
        # the same layer twice, and from its copy after a restart
        self.p.guard(self.p.add_to_map)
        self.assertIn("already on the map", self.log())
        QgsProject.instance().clear()
        self.p.guard(self.p.add_to_map)
        self.assertIn("already on this computer", self.log())

    def test_saying_no_sends_nothing_and_a_large_deletion_is_called_out(self):
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        vl = self.layer("areas")
        self.iface.active = vl
        vl.startEditing()
        vl.deleteFeature(1)
        vl.commitChanges()
        pts = self.layer("points")
        pts.startEditing()
        pts.deleteFeature(1)
        pts.commitChanges()
        self.answer(False)
        self.p.sync()
        rows, button, large = self.asked[-1]
        self.assertEqual(sorted(rows), ["a", "b"])
        self.assertEqual(button, "Delete 2 and sync")
        self.assertTrue(large)
        self.assertEqual(len(self.s.rows), 2)

    def test_conflict_is_asked_about(self):
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        vl = self.layer("areas")
        self.iface.active = vl
        vl.startEditing()
        vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "mine")
        vl.commitChanges()
        self.s.edit(self.a, name="theirs")
        self.answer()
        seen = {}

        def choose(d):
            seen["rows"], seen["fields"] = d.list.count(), d.conflicts[0]["fields"]
            d.picks[self.a]["fields"]["name"] = "mine"
            return 1

        with mock.patch.object(plugin_mod.ConflictDialog, "exec", choose):
            self.p.sync()
        self.assertEqual(seen, {"rows": 1, "fields": ["name"]})
        self.assertEqual(self.s.rows[self.a]["properties"], {"name": "mine", "depth": 10})

    def test_viewer_looks_only(self):
        self.s.role = "viewer"
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        vl = self.layer("areas")
        self.assertTrue(vl.readOnly())
        self.assertFalse(vl.startEditing())
        self.assertIn("read-only", self.log())

    def test_surveyor_looks_only(self):
        self.s.role = "surveyor"
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        self.assertTrue(self.layer("areas").readOnly())

    def editing(self, name="areas"):
        self.p.guard(self.p.add_to_map)
        vl = self.layer(name)
        self.iface.active = vl
        self.assertFalse(vl.readOnly())
        vl.startEditing()
        return vl

    def test_an_editor_changes_the_map(self):
        self.s.role = "editor"
        self.sign_in()
        vl = self.editing()
        vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "office")
        vl.commitChanges()
        self.answer()
        self.p.sync()
        self.assertEqual(self.s.rows[self.a]["properties"]["name"], "office")

    def test_an_editor_who_deletes_gets_the_feature_back(self):
        self.s.role = "editor"
        self.sign_in()
        vl = self.editing()
        vl.deleteFeature(1)
        vl.commitChanges()
        self.answer()
        self.p.sync()
        self.assertIn(self.a, self.s.rows)
        self.assertEqual([f["name"] for f in vl.getFeatures()], ["a"])
        self.assertIn("1 feature you removed was put back", self.log())
        self.assertFalse(any(c[0] == "DELETE" for c in self.s.calls))

    def test_a_project_that_lets_supervisors_only_look(self):
        self.s.role, self.s.map_level = "supervisor", 1
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        self.assertTrue(self.layer("areas").readOnly())

    def test_role_taken_away_later_keeps_the_edits_here(self):
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        vl = self.layer("areas")
        self.iface.active = vl
        vl.startEditing()
        vl.changeAttributeValue(1, vl.fields().indexFromName("name"), "mine")
        vl.commitChanges()
        self.s.role = "viewer"
        self.answer()
        self.p.sync()
        self.assertEqual(self.s.rows[self.a]["properties"]["name"], "a")
        self.assertEqual(next(vl.getFeatures())["name"], "mine")
        self.assertIn("stay on this computer", self.log())

    def test_signed_out_and_other_layers(self):
        self.p.sync()
        self.assertIn("Select a SurveyGIS layer", self.log())
        self.sign_in()
        self.p.guard(self.p.add_to_map)
        self.iface.active = QgsVectorLayer("Point?crs=EPSG:4326", "x", "memory")
        self.p.sync()
        self.assertEqual(self.log().count("Select a SurveyGIS layer"), 2)
        self.iface.active = self.layer("areas")
        self.p.sign_out()
        self.p.sync()
        self.assertIn("Sign in first", self.log())

    def test_the_real_question_box(self):
        def press(label):
            def go():
                box = app.activeModalWidget()
                next(b for b in box.buttons() if b.text().replace("&", "") == label).click()

            QTimer.singleShot(200, go)

        press("Sync")
        self.assertTrue(self.p.ask("t", "x", "Sync"))
        press("Cancel")
        self.assertFalse(self.p.ask("t", "x", "Sync", danger=True))

    def test_transport_drops_the_sign_in_on_a_redirect_elsewhere(self):
        seen = []

        class R(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/a":
                    self.send_response(302)
                    self.send_header("location", f"http://localhost:{self.server.server_port}/b")
                    self.end_headers()
                else:
                    seen.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.end_headers()

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), R)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            qgis_transport("GET", f"http://127.0.0.1:{srv.server_port}/a", {"Authorization": "Bearer secret"}, None)
        except ConnectionProblem:
            pass
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(seen, [])


if __name__ == "__main__":
    print("QGIS", Qgis.version(), file=sys.stderr)
    r = unittest.main(exit=False, verbosity=1).result
    sys.stderr.flush()
    os._exit(0 if r.wasSuccessful() else 1)
