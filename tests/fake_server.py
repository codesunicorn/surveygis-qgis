"""The server's rules for layers, in memory: versions, merged fields, refused stale edits."""

import copy
import itertools
import json
import os
import re
import sys
import urllib.parse

# The server's default for the Map line of a project's access table: 1 look, 2 change, 3 change and delete.
MAP_LEVEL = {"owner": 3, "admin": 3, "editor": 2, "supervisor": 3, "surveyor": 1, "viewer": 1}

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from surveygis.core.client import ConnectionProblem  # noqa: E402


class FakeServer:
    def __init__(self, layer_type="Geometry", role="admin", mfa=False):
        self.rows, self.ids, self.calls = {}, itertools.count(1), []
        self.layer_type, self.role, self.mfa = layer_type, role, mfa
        self.map_level = None  # set when the project's table differs from the default
        self.schema, self.style, self.forms = [], {}, []
        self.lose = None  # called with (method, path): "before", "after" or None
        self.throttle = 0
        self.token = 1
        self.on_call = None
        # "new" knows client_id and lists it where set, as the real server does,
        # "quiet" knows it but never lists it, "old" ignores it, "strict" refuses it.
        self.ids_mode, self.keys = "old", {}

    def may_map(self):
        return MAP_LEVEL[self.role] if self.map_level is None else self.map_level

    def add(self, geometry, **props):
        fid = f"f{next(self.ids):04d}"
        self.rows[fid] = {"id": fid, "version": 1, "geometry": geometry, "properties": props, "review_status": "none"}
        return fid

    def edit(self, fid, geometry=None, **props):
        r = self.rows[fid]
        r["version"] += 1
        r["geometry"] = geometry or r["geometry"]
        r["properties"] = {**r["properties"], **props}

    def __call__(self, method, url, headers, body):
        u = urllib.parse.urlsplit(url)
        fate = self.lose(method, u.path) if self.lose else None
        if fate == "before":
            raise ConnectionProblem("cut")
        if self.on_call:
            self.on_call(method, u.path)
        status, data = self.handle(method, u.path, dict(urllib.parse.parse_qsl(u.query)), headers, json.loads(body) if body else None)
        self.calls.append((method, u.path, json.loads(body) if body else None, status))
        if fate == "after":
            raise ConnectionProblem("cut")
        return status, {"retry-after": "1"} if status == 429 else {}, json.dumps(data).encode() if data is not None else b""

    def handle(self, method, path, q, headers, b):
        if self.throttle:
            self.throttle -= 1
            return 429, {"detail": "slow down"}
        if path.endswith("/auth/login"):
            if b["password"] != "pw":
                return 401, {"detail": "invalid credentials"}
            return 200, ({"mfa_required": True, "mfa_token": "t"} if self.mfa else self.signed())
        if path.endswith("/auth/mfa/verify"):
            return (200, self.signed()) if b.get("code") == "123456" else (401, {"detail": "invalid or expired two-factor code"})
        if path.endswith("/auth/refresh"):
            return (200, self.signed()) if b["refresh_token"] == "r" else (401, {"detail": "invalid refresh token"})
        if headers.get("Authorization") != f"Bearer a{self.token}":
            return 401, {"detail": "unauthorised"}
        if path.endswith("/auth/logout"):
            return 204, None
        if path.endswith("/orgs"):
            return 200, {"items": [{"id": "o1", "name": "Acme"}]}
        if path.endswith("/projects"):
            return 200, {"items": [{"id": "p1", "name": "Ward 7"}]}
        if path.endswith("/projects/p1"):
            return 200, {"id": "p1", "my_role": self.role, "my_access": {"levels": {"map": self.may_map()}}}
        if path.endswith("/forms"):
            return 200, {"items": self.forms}
        if path.endswith("/layers"):
            return 200, {"items": [{"id": "l1", "name": "Plots", "geometry_type": self.layer_type, "attribute_schema": self.schema, "style": self.style, "feature_count": len(self.rows)}]}
        if path.endswith("/features") and method == "GET":
            rows = [copy.deepcopy(self.rows[k]) for k in sorted(self.rows)]
            start, n = int(q.get("cursor") or 0), int(q["limit"])
            more = start + n < len(rows)
            return 200, {"items": rows[start : start + n], "next_cursor": str(start + n) if more else None}
        if path.endswith("/features"):
            if self.role == "viewer":
                return 403, {"detail": "not allowed"}
            cid = b.get("client_id")
            if cid and len(cid) > 100 and self.ids_mode in ("new", "quiet"):
                return 422, {"detail": "invalid: client_id must be at most 100 characters"}
            if "geometry" not in b:
                return 422, {"detail": "invalid: geometry is required"}
            if cid and self.ids_mode == "strict":
                return 400, {"detail": 'malformed JSON: unknown field "client_id"'}
            known = self.ids_mode in ("new", "quiet") and cid
            if known and self.keys.get(cid) in self.rows:
                return 200, copy.deepcopy(self.rows[self.keys[cid]])
            fid = self.add(b["geometry"])
            self.rows[fid]["properties"] = b["properties"]
            if known:
                self.keys[cid] = fid
            if self.ids_mode == "new" and cid:
                self.rows[fid]["client_id"] = cid
            return 201, copy.deepcopy(self.rows[fid])
        fid = re.search(r"/features/(\w+)$", path).group(1)
        r = self.rows.get(fid)
        if r is None:
            return 404, {"detail": "not found"}
        if method == "GET":
            return 200, copy.deepcopy(r)
        if self.role == "viewer":
            return 403, {"detail": "not allowed"}
        if method == "DELETE":
            del self.rows[fid]
            return 204, None
        if b["version"] != r["version"]:
            return 409, {"detail": "changed"}
        self.edit(fid, b.get("geometry"), **(b.get("properties") or {}))
        return 200, copy.deepcopy(r)

    def signed(self):
        return {"access_token": f"a{self.token}", "refresh_token": "r", "user": {"id": "u1", "name": "Asha"}}
