"""A plan, told in the words a person uses: what is new, changed, deleted, arriving or in doubt."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .model import name_of
from .sync import Plan, make_plan

ORDER = ("conflict", "new", "changed", "merged", "deleted", "incoming")


def changes_of(plan: Plan, baseline: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One entry per feature: kind, name, the fields that differ, and where it is."""
    out: List[Dict[str, Any]] = []
    for c in plan.conflicts:
        what = {"both": "changed here and on the server", "deleted_there": "deleted on the server", "deleted_here": "deleted here"}[c["kind"]]
        out.append({"kind": "conflict", "id": c["id"], "row": c["row"], "name": c["name"], "fields": list(c.get("fields") or []), "shape": bool(c.get("geometry_clash")), "at": ((c["local"] or {}).get("geometry") or (c["server"] or {}).get("geometry")), "detail": what})
    for r in plan.create:
        out.append({"kind": "new", "id": None, "row": r["row"], "name": r["name"], "fields": sorted(k for k, v in r["properties"].items() if v is not None), "shape": True, "at": r["geometry"], "detail": "new feature"})
    for u in plan.update:
        out.append({"kind": "merged" if u.get("merged") else "changed", "id": u["id"], "row": u["row"], "name": u["name"], "fields": sorted(u["properties"]), "shape": u["geometry"] is not None, "at": u.get("at"), "detail": "merged with the server's changes" if u.get("merged") else "changed"})
    for d in plan.delete:
        out.append({"kind": "deleted", "id": d["id"], "row": None, "name": d["name"], "fields": [], "shape": True, "at": d.get("at"), "detail": "deleted"})
    for f in plan.pull:
        fresh = str(f["id"]) not in baseline
        out.append({"kind": "incoming", "id": str(f["id"]), "row": None, "name": name_of(f.get("properties"), str(f["id"])), "fields": [], "shape": False, "at": f.get("geometry"), "detail": "new on the server" if fresh else "updated on the server"})
    for d in plan.drop:
        out.append({"kind": "incoming", "id": d["id"], "row": d["row"], "name": d["id"][:8], "fields": [], "shape": False, "at": None, "detail": "deleted on the server"})
    out.sort(key=lambda c: (ORDER.index(c["kind"]), c["name"].lower()))
    return out


class Status:
    """How a layer stands, for a glance."""

    def __init__(self, plan: Plan, checked: bool):
        self.send = plan.uploads
        self.receive = plan.downloads
        self.conflicts = len(plan.conflicts)
        self.invalid = len(plan.invalid)
        self.merged = plan.merged
        self.checked = checked  # whether the server has been looked at

    @property
    def kind(self) -> str:
        if self.conflicts:
            return "decide"
        if self.send and self.receive:
            return "both"
        if self.send:
            return "send"
        if self.receive:
            return "receive"
        return "ok"

    @property
    def count(self) -> int:
        return self.send + self.receive + self.conflicts

    def text(self) -> str:
        def n(k: int, one: str, many: str) -> str:
            return f"{k} {one if k == 1 else many}"

        k = self.kind
        if k == "ok":
            return "Up to date" if self.checked else "No changes to send"
        parts = []
        if self.send:
            parts.append(n(self.send, "change to send", "changes to send"))
        if self.receive:
            parts.append(n(self.receive, "update from the server", "updates from the server"))
        if self.conflicts:
            parts.append(n(self.conflicts, "needs your decision", "need your decision"))
        return " · ".join(parts)


def status_of(baseline: Dict[str, Dict[str, Any]], local: List[Dict[str, Any]], layer_type: str, server: Optional[List[Dict[str, Any]]] = None) -> Status:
    """With no server list, only what was done here is counted."""
    known = server if server is not None else [{"id": i, **e} for i, e in baseline.items()]
    return Status(make_plan(baseline, local, known, layer_type), server is not None)
