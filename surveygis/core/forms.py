"""What each attribute box should look like. No QGIS imports."""

from __future__ import annotations

from typing import Any, Dict, List

PICK = ("dropdown",)


def widget_plan(schema: List[Dict[str, Any]], forms: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Per attribute name: its type, whether it is required, and, from the
    layer's published forms, the question's label and choices. A question
    belongs to an attribute when its id is the attribute's name."""
    out: Dict[str, Dict[str, Any]] = {}
    for a in schema or []:
        if a.get("name"):
            out[a["name"]] = {"type": a.get("type") or "string", "required": bool(a.get("required"))}
    for f in forms or []:
        if not f.get("current_version"):
            continue
        for page in (f.get("draft") or {}).get("pages") or []:
            for q in page.get("questions") or []:
                w = out.get(q.get("id"))
                if w is None:
                    continue
                if q.get("label"):
                    w.setdefault("label", q["label"])
                if q.get("type") in PICK and q.get("options"):
                    w.setdefault("choices", [[o.get("value"), o.get("label") or o.get("value")] for o in q["options"] if o.get("value") is not None])
    return out
