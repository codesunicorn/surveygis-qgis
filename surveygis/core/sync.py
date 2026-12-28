"""What a sync would do, and doing it one step at a time.

Three copies are compared: the one downloaded (the baseline), the one in QGIS
and the one on the server. Only a real difference from the baseline is an edit.
A feature both sides changed is never settled silently, and a deletion is only
sent when the feature was in the baseline and the server's copy has not moved.
"""

from __future__ import annotations

import uuid
from typing import Any, Callable, Dict, List, Optional

from .client import ApiError, Client, ConnectionProblem
from .model import canonical, changed_props, for_layer, name_of, same_geometry, same_value

MINE, THEIRS, SKIP = "mine", "theirs", "skip"


class Plan:
    def __init__(self) -> None:
        self.create: List[Dict[str, Any]] = []  # local records
        self.update: List[Dict[str, Any]] = []  # {id, row, version, geometry?, properties}
        self.delete: List[Dict[str, Any]] = []  # {id, version}
        self.pull: List[Dict[str, Any]] = []  # server features to write locally (new or newer)
        self.drop: List[Dict[str, Any]] = []  # {id, row}: gone on the server, unchanged here
        self.conflicts: List[Dict[str, Any]] = []  # {id, kind, row, local, server, ...}
        self.invalid: List[Dict[str, Any]] = []  # {row, id, reason}

    @property
    def uploads(self) -> int:
        return len(self.create) + len(self.update) + len(self.delete)

    @property
    def merged(self) -> int:
        return sum(1 for u in self.update if u.get("merged"))

    @property
    def downloads(self) -> int:
        return len(self.pull) + len(self.drop)


def owners_of(baseline: Dict[str, Dict[str, Any]], local: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Copying or splitting a feature in QGIS copies its id too. The row that still has
    the downloaded shape keeps the id, else the first; the others are new features."""
    owners: Dict[str, Dict[str, Any]] = {}
    for rec in local:
        fid = rec.get("id")
        if not fid or fid not in baseline:
            continue
        cur = owners.get(fid)
        if cur is None or (not same_geometry(cur["geometry"], baseline[fid]["geometry"]) and same_geometry(rec["geometry"], baseline[fid]["geometry"])):
            owners[fid] = rec
    return owners


def make_plan(baseline: Dict[str, Dict[str, Any]], local: List[Dict[str, Any]], server: List[Dict[str, Any]], layer_type: str) -> Plan:
    """baseline: id -> {version, geometry, properties}. local: {row, id, geometry, properties}."""
    plan = Plan()
    on_server = {str(f["id"]): f for f in server}

    owners = owners_of(baseline, local)

    for rec in local:
        fid = rec.get("id")
        if not fid or owners.get(fid) is not rec:
            try:
                plan.create.append({**rec, "geometry": for_layer(rec["geometry"], layer_type), "name": name_of(rec["properties"])})
            except ValueError as e:
                plan.invalid.append({"row": rec["row"], "id": None, "reason": str(e)})
            continue
        base, srv = baseline[fid], on_server.get(fid)
        moved = not same_geometry(rec["geometry"], base["geometry"])
        props = changed_props(base["properties"], rec["properties"])
        edited = moved or bool(props)
        geometry = None
        if moved:
            try:
                geometry = for_layer(rec["geometry"], layer_type)
            except ValueError as e:
                plan.invalid.append({"row": rec["row"], "id": fid, "reason": str(e)})
                continue
        if srv is None:
            if edited:
                try:
                    whole = for_layer(rec["geometry"], layer_type)  # "keep mine" adds it again
                except ValueError as e:
                    plan.invalid.append({"row": rec["row"], "id": fid, "reason": str(e)})
                    continue
                plan.conflicts.append({"id": fid, "kind": "deleted_there", "row": rec["row"], "name": name_of(rec["properties"], fid), "local": rec, "server": None, "geometry": whole})
            else:
                plan.drop.append({"id": fid, "row": rec["row"]})
        elif srv["version"] == base["version"]:
            if edited:
                plan.update.append({"id": fid, "row": rec["row"], "name": name_of(rec["properties"], fid), "version": base["version"], "geometry": geometry, "at": rec["geometry"], "properties": props})
            elif srv.get("review_status") != base.get("review_status"):
                plan.pull.append(srv)
        elif not edited:
            plan.pull.append(srv)
        else:
            # Both changed it. What matters is whether they changed the same thing.
            theirs = srv.get("properties") or {}
            their_changes = changed_props(base["properties"], theirs)
            overlap = [k for k, v in props.items() if k in their_changes and not same_value(v, their_changes[k])]
            clash = moved and not same_geometry(rec["geometry"], srv.get("geometry")) and not same_geometry(srv.get("geometry"), base["geometry"])
            news = {k: v for k, v in props.items() if not same_value(v, theirs.get(k))}  # still news to the server
            mine_geometry = geometry if moved and not same_geometry(rec["geometry"], srv.get("geometry")) else None
            name = name_of(rec["properties"], fid)
            if not overlap and not clash:
                if not news and mine_geometry is None:
                    plan.pull.append(srv)  # the same edit on both sides
                else:
                    plan.update.append({"id": fid, "row": rec["row"], "name": name, "version": srv["version"], "geometry": mine_geometry, "at": rec["geometry"], "properties": news, "merged": True})
            else:
                plan.conflicts.append({"id": fid, "kind": "both", "row": rec["row"], "name": name, "local": rec, "server": srv, "geometry": geometry, "properties": props,
                                       "fields": overlap, "geometry_clash": clash, "news": news, "mine_geometry": mine_geometry,
                                       "auto": {k: v for k, v in news.items() if k not in overlap}})

    for fid, base in baseline.items():
        if fid in owners:
            continue
        srv = on_server.get(fid)
        if srv is None:
            continue
        if srv["version"] == base["version"]:
            plan.delete.append({"id": fid, "server": srv, "version": base["version"], "name": name_of(base["properties"], fid), "geometry": base.get("geometry"), "at": base.get("geometry")})
        else:
            plan.conflicts.append({"id": fid, "kind": "deleted_here", "row": None, "name": name_of(srv.get("properties"), fid), "local": None, "server": srv})

    plan.pull += [f for fid, f in on_server.items() if fid not in baseline]
    return plan


def keep_deleted(plan: Plan) -> int:
    """For an account that may not delete: what was removed here is received again
    instead of being sent as a deletion. Returns how many that is."""
    back = plan.delete + [c for c in plan.conflicts if c["kind"] == "deleted_here"]
    plan.conflicts = [c for c in plan.conflicts if c["kind"] != "deleted_here"]
    plan.delete = []
    plan.pull += [x["server"] for x in back]
    return len(back)


def settle(plan: Plan, choices: Dict[str, Any]) -> None:
    """Turn decided conflicts into work. What is not decided stays a conflict.

    A choice is MINE, THEIRS or SKIP for the whole feature, or for a feature changed
    in both places, {"geometry": MINE|THEIRS, "fields": {name: MINE|THEIRS}} to pick
    one thing at a time. Every field that clashes needs a pick, or it stays open.
    """
    left = []
    for c in plan.conflicts:
        choice = choices.get(c["id"], SKIP)
        if choice == SKIP:
            left.append(c)
        elif choice == THEIRS:
            if c["server"] is None:
                plan.drop.append({"id": c["id"], "row": c["row"]})
            else:
                plan.pull.append(c["server"])
        elif c["kind"] == "deleted_there":
            plan.create.append({**c["local"], "geometry": c["geometry"], "replaces": c["id"], "name": c["name"]})
        elif c["kind"] == "deleted_here":
            plan.delete.append({"id": c["id"], "version": c["server"]["version"], "name": c["name"], "geometry": None})
        else:
            props, geometry = c["news"], c["mine_geometry"]
            if isinstance(choice, dict):
                picks = choice.get("fields") or {}
                if any(k not in picks for k in c["fields"]) or (c["geometry_clash"] and not choice.get("geometry")):
                    left.append(c)
                    continue
                props = {**c["auto"], **{k: c["news"][k] for k in c["fields"] if picks[k] == MINE}}
                if c["geometry_clash"] and choice.get("geometry") != MINE:
                    geometry = None
            if not props and geometry is None:
                plan.pull.append(c["server"])  # everything was given to the server
            else:
                # Only what was changed here is sent, against the version just seen.
                plan.update.append({"id": c["id"], "row": c["row"], "name": c["name"], "version": c["server"]["version"], "geometry": geometry, "at": (c["local"] or {}).get("geometry"), "properties": props})
    plan.conflicts = left


class Result:
    def __init__(self) -> None:
        self.created = self.updated = self.deleted = self.pulled = self.dropped = self.merged = 0
        self.failed: List[str] = []
        self.conflicts = 0
        self.stopped = ""

    def text(self) -> str:
        done = [f"{n} {w}" for n, w in ((self.created, "added"), (self.updated, "changed"), (self.deleted, "deleted")) if n]
        got = [f"{n} {w}" for n, w in ((self.pulled, "received"), (self.dropped, "removed here")) if n]
        out = "Sent: " + (", ".join(done) if done else "nothing") + ". From the server: " + (", ".join(got) if got else "nothing new") + "."
        if self.merged:
            out += f" {self.merged} had changes on both sides and were merged."
        if self.conflicts:
            out += f" {self.conflicts} left to decide."
        if self.failed:
            out += " Not sent: " + "; ".join(self.failed[:5]) + (f"; and {len(self.failed) - 5} more" if len(self.failed) > 5 else "") + "."
        if self.stopped:
            out += " " + self.stopped
        return out


class Store:
    """Where the local copy lives. Each call is saved before it returns."""

    def saved(self, row: Optional[str], feature: Dict[str, Any]) -> None:
        """The server now holds this feature; write it to the row (or a new row) and the baseline."""
        raise NotImplementedError

    def removed(self, row: Optional[str], fid: str) -> None:
        raise NotImplementedError

    def adopt(self, row: str, feature: Dict[str, Any]) -> None:
        """This row is that server feature. Edits made to the row since are kept as edits."""
        raise NotImplementedError

    def sending(self, row: str, geometry: Any, properties: Dict[str, Any]) -> str:
        """A new feature is about to be sent: remember it until the answer is
        stored. Returns its client_id, the same one for every try of this row."""
        return new_id()

    def unmatched(self, row: str) -> None:
        """The server was searched for this row and did not have it."""

    def unsure(self) -> List[Dict[str, Any]]:
        """New features sent earlier whose answer never arrived."""
        return []

    def sure(self, row: str) -> None:
        pass


def new_id() -> str:
    return "qgis-" + uuid.uuid4().hex


def _holds(f: Dict[str, Any], geometry: Any, properties: Dict[str, Any]) -> bool:
    return same_geometry(f.get("geometry"), geometry) and not changed_props(f.get("properties") or {}, properties)


def _as_sent(f: Dict[str, Any], geometry: Any, properties: Dict[str, Any]) -> Dict[str, Any]:
    """Edited by someone since it was sent: then the version is one nobody has,
    so it is received, or shown as a conflict, like any other change."""
    return {**f, "version": 0, "geometry": geometry, "properties": {k: v for k, v in properties.items() if v is not None}}


def adopt_unsure(store: Store, baseline: Dict[str, Any], server: List[Dict[str, Any]], knows: Callable[[], bool] = lambda: False) -> int:
    """A new feature whose answer was lost may be on the server already: find it there, so it is not sent twice.

    A server that knows client_id lists it, so ours is found by it, and if it is
    not there it is simply sent again. Only an older server is searched by shape,
    since that can find someone else's feature. knows() asks which kind it is,
    when the list alone does not say. A row not found keeps its client_id.
    """
    fresh = {str(f["id"]): f for f in server if str(f["id"]) not in baseline}
    names_them = any("client_id" in f for f in server)
    asked: List[bool] = []

    def by_shape() -> bool:
        if not names_them and not asked:
            asked.append(knows())
        return not (names_them or asked[0])

    n = 0
    for u in store.unsure():
        cid = u.get("client_id")

        def rank(f: Dict[str, Any]) -> int:
            if u.get("id"):  # written to the row, but the baseline was not reached
                return 4 if str(f["id"]) == u["id"] else 0
            if cid and f.get("client_id"):
                return 3 if f["client_id"] == cid else 0
            if u.get("looked") or canonical(f.get("geometry")) != canonical(u["geometry"]):
                return 0
            if cid and not by_shape():
                return 0
            return 2 if _holds(f, u["geometry"], u["properties"]) else 1

        best = max(fresh.values(), key=rank, default=None)
        found = rank(best) if best is not None else 0
        if found:
            untouched = found == 3 and best["version"] == 1
            known = best if found in (2, 4) or untouched or _holds(best, u["geometry"], u["properties"]) else _as_sent(best, u["geometry"], u["properties"])
            store.adopt(u["row"], known)
            del fresh[str(best["id"])]
            store.sure(u["row"])
            n += 1
        else:
            store.unmatched(u["row"])
    return n


def apply_plan(client: Client, org: str, layer: str, plan: Plan, store: Store, progress: Callable[[int, int], bool] = lambda i, n: True) -> Result:
    """Run the plan. Every step is recorded as it happens, so stopping part-way loses nothing."""
    res = Result()
    total = plan.uploads + plan.downloads
    done = 0

    def step() -> bool:
        nonlocal done
        done += 1
        return progress(done, total)

    def refused(what: str, e: ApiError) -> None:
        if e.status in (401, 403, 402, 423, 429) or e.status >= 500:
            raise e  # it would be the same for every other one
        res.failed.append(f"{what}: {e.detail}")

    try:
        for rec in plan.create:
            cid = store.sending(rec["row"], rec["geometry"], rec["properties"])
            try:
                f = client.create(org, layer, rec["geometry"], {k: v for k, v in rec["properties"].items() if v is not None}, cid)
            except ApiError as e:
                if e.status < 500:
                    store.sure(rec["row"])  # refused, so it is not there; after a 5xx nobody knows
                refused(f"new feature {rec['row']}", e)
            else:
                if client.status != 200 or _holds(f, rec["geometry"], rec["properties"]):
                    store.saved(rec["row"], f)
                else:
                    # An earlier try had arrived: what was changed here since stays, as an edit.
                    store.adopt(rec["row"], f if f["version"] == 1 else _as_sent(f, rec["geometry"], rec["properties"]))
                if client.status == 200:  # it is this row: not to be received as another
                    plan.pull = [x for x in plan.pull if str(x["id"]) != str(f["id"])]
                if rec.get("replaces"):
                    store.removed(None, rec["replaces"])
                store.sure(rec["row"])
                res.created += 1
            if not step():
                raise InterruptedError
        for u in plan.update:
            try:
                f = client.update(org, u["id"], u["version"], u["geometry"], u["properties"])
            except ApiError as e:
                if e.status in (404, 409):
                    res.conflicts += 1  # changed on the server since the plan: the next sync shows it
                else:
                    refused(f"feature {u['id'][:8]}", e)
            else:
                store.saved(u["row"], f)
                res.updated += 1
                res.merged += bool(u.get("merged"))
            if not step():
                raise InterruptedError
        for d in plan.delete:
            # The server deletes whatever is there, so look once more just before.
            try:
                now = client.feature(org, d["id"])
                if now is not None and now["version"] != d["version"]:
                    res.conflicts += 1
                else:
                    if now is not None:
                        client.delete(org, d["id"])
                    store.removed(None, d["id"])
                    res.deleted += 1
            except ApiError as e:
                refused(f"deleting {d['id'][:8]}", e)
            if not step():
                raise InterruptedError
        for f in plan.pull:
            store.saved(None, f)
            res.pulled += 1
            if not step():
                raise InterruptedError
        for d in plan.drop:
            store.removed(d["row"], d["id"])
            res.dropped += 1
            if not step():
                raise InterruptedError
    except InterruptedError:
        res.stopped = "Stopped. What was done is kept; sync again for the rest."
    except ConnectionProblem as e:
        res.stopped = f"The connection was lost ({e}). What was done is kept; sync again for the rest."
    except ApiError as e:
        res.stopped = f"{e.detail} What was done is kept."
    res.conflicts += len(plan.conflicts)
    res.failed += [f"{('feature ' + i['id'][:8]) if i['id'] else 'new feature ' + str(i['row'])}: {i['reason']}" for i in plan.invalid]
    return res
