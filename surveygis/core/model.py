"""Values as the server keeps them, and how to tell whether two are the same."""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Tuple

DIGITS = 9  # the server writes nine decimals

FAMILY = {"Point": "Point", "MultiPoint": "Point", "LineString": "Line", "MultiLineString": "Line", "Polygon": "Polygon", "MultiPolygon": "Polygon"}


def map_rights(project: Dict[str, Any]) -> Tuple[bool, bool]:
    """Whether this account may add and change the features of a project, and delete them.

    The server says so in the Map line of the project's access table: 2 is change,
    3 is change and delete. A project can set it per role, so the role's name does
    not answer the question.
    """
    level = ((project.get("my_access") or {}).get("levels") or {}).get("map") or 0
    return level >= 2, level >= 3


def family(geometry: Optional[Dict[str, Any]]) -> Optional[str]:
    return FAMILY.get((geometry or {}).get("type") or "")


def _round(c: Any) -> Any:
    if isinstance(c, (list, tuple)):
        if c and not isinstance(c[0], (list, tuple)):
            return [round(float(v), DIGITS) + 0.0 for v in c[:2]]  # the server keeps x and y
        return [_round(x) for x in c]
    return c


def canonical(geometry: Optional[Dict[str, Any]]) -> Optional[Tuple[str, Any]]:
    """The same shape always gives the same value: one part equals its single form."""
    if not geometry or not geometry.get("coordinates"):
        return None
    kind, coords = geometry["type"], _round(geometry["coordinates"])
    if kind.startswith("Multi") and len(coords) == 1:
        kind, coords = kind[5:], coords[0]
    return kind, coords


def same_geometry(a: Optional[Dict[str, Any]], b: Optional[Dict[str, Any]]) -> bool:
    return canonical(a) == canonical(b)


def for_layer(geometry: Optional[Dict[str, Any]], layer_type: str) -> Dict[str, Any]:
    """The shape as the layer accepts it. ValueError says why it cannot."""
    c = canonical(geometry)
    if c is None:
        raise ValueError("it has no shape")
    kind, coords = c
    if layer_type in ("", "Geometry"):
        return {"type": kind, "coordinates": coords}
    if family({"type": kind}) != family({"type": layer_type}):
        raise ValueError(f"the layer holds {layer_type}, not {kind}")
    if layer_type.startswith("Multi") and not kind.startswith("Multi"):
        return {"type": "Multi" + kind, "coordinates": [coords]}
    if kind.startswith("Multi") and not layer_type.startswith("Multi"):
        raise ValueError("it has several parts and the layer takes one; split it first")
    return {"type": kind, "coordinates": coords}


def same_value(a: Any, b: Any) -> bool:
    """Equal as the server sees it: 1 is 1.0, but true is not 1 and "1" is not 1."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b or math.isclose(a, b, rel_tol=1e-12, abs_tol=0.0)
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return type(a) is type(b) and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    return a == b


def changed_props(base: Dict[str, Any], local: Dict[str, Any]) -> Dict[str, Any]:
    """Only what differs. An emptied field is sent as null, since the server merges."""
    out: Dict[str, Any] = {}
    for k in {**base, **local}:
        a, b = base.get(k), local.get(k)
        if not same_value(a, b):
            out[k] = b
    return out


def infer_type(values: List[Any]) -> str:
    """The type that holds every value without changing any of them."""
    seen = [v for v in values if v is not None]
    if not seen:
        return "string"
    if all(isinstance(v, bool) for v in seen):
        return "boolean"
    if any(isinstance(v, bool) for v in seen):
        return "json"
    if all(isinstance(v, int) for v in seen):
        return "integer"
    if all(isinstance(v, (int, float)) for v in seen):
        return "number"
    if all(isinstance(v, str) for v in seen):
        return "string"
    return "json"


def fits(declared: str, v: Any) -> bool:
    if v is None:
        return True
    if declared == "boolean":
        return isinstance(v, bool)
    if declared == "integer":
        return (isinstance(v, int) and not isinstance(v, bool) and -(2**63) <= v < 2**63) or (isinstance(v, float) and v.is_integer() and abs(v) < 2**53)
    if declared == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return isinstance(v, str)


def field_plan(schema: List[Dict[str, Any]], features: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """The columns of a layer: what its schema declares, then whatever its features carry.

    A declared type is used only when every value really has it. Values of mixed
    kinds are shown as JSON text, so nothing is turned into something else.
    """
    values: Dict[str, List[Any]] = {}
    for f in features:
        for k, v in (f.get("properties") or {}).items():
            values.setdefault(k, []).append(v)
    out: List[Dict[str, str]] = []
    for a in schema:
        name = a.get("name")
        if not name:
            continue
        declared = a.get("type") or "string"
        kind = "string" if declared in ("date", "datetime") else declared if declared in ("string", "integer", "number", "boolean") else "string"
        seen = values.pop(name, [])
        out.append({"key": name, "type": kind if all(fits(kind, v) for v in seen) else infer_type(seen)})
    out += [{"key": k, "type": infer_type(v)} for k, v in values.items()]
    return out


RESERVED = {"fid", "geom", "ogc_fid", "rowid", "sg_id", "sg_version", "sg_review"}


def column_names(fields: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """A GeoPackage compares column names without case and keeps some for itself."""
    used = set(RESERVED) | {f["column"].lower() for f in fields if f.get("column")}
    out = []
    for f in fields:
        if f.get("column"):
            out.append(f)
            continue
        base = f["key"].strip() or "field"
        name, n = base, 2
        while name.lower() in used:
            name, n = f"{base}_{n}", n + 1
        used.add(name.lower())
        out.append({**f, "column": name})
    return out


def name_of(properties: Optional[Dict[str, Any]], fid: Optional[str] = None) -> str:
    """What a person calls a feature: its name, else the first readable value, else a short id."""
    p = properties or {}
    for k in ("name", "Name", "title", "label"):
        if isinstance(p.get(k), (str, int)) and not isinstance(p.get(k), bool) and str(p[k]).strip():
            return str(p[k]).strip()
    for v in p.values():
        if isinstance(v, str) and v.strip():
            return v.strip()[:60]
    return (fid or "")[:8] or "New feature"
