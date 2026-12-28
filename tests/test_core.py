import copy
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from fake_server import FakeServer  # noqa: E402

from surveygis.core.baseline import Baseline  # noqa: E402
from surveygis.core.client import ApiError, Client, ConnectionProblem, MfaRequired, clean_server  # noqa: E402
from surveygis.core.model import canonical, changed_props, column_names, field_plan, for_layer, map_rights, same_geometry, same_value  # noqa: E402
from surveygis.core.status import changes_of, status_of  # noqa: E402
from surveygis.core.sync import MINE, THEIRS, Store, adopt_unsure, apply_plan, keep_deleted, make_plan, new_id, settle  # noqa: E402


def sq(x, y=0.0):
    return {"type": "Polygon", "coordinates": [[[x, y], [x + 1, y], [x + 1, y + 1], [x, y + 1], [x, y]]]}


def pt(x, y=0.0):
    return {"type": "Point", "coordinates": [x, y]}


def signed_in(server):
    c = Client("https://example.test", server, sleep=lambda s: None)
    c.login("a@example.test", "pw")
    return c


class ClientTest(unittest.TestCase):
    def test_address(self):
        self.assertEqual(clean_server(" api.example.test/ "), "https://api.example.test")
        self.assertEqual(clean_server("http://localhost:8080"), "http://localhost:8080")
        for bad in ("", "http://example.test", "ftp://x", "https://", "https://me:secret@example.test"):
            with self.assertRaises(ValueError, msg=bad):
                clean_server(bad)

    def test_sign_in_by_email_phone_and_two_steps(self):
        s = FakeServer()
        signed_in(s)
        self.assertEqual(s.calls[-1][2], {"password": "pw", "email": "a@example.test"})
        Client("https://example.test", s).login("9876543210", "pw")
        self.assertEqual(s.calls[-1][2], {"password": "pw", "phone": "9876543210"})
        s = FakeServer(mfa=True)
        c = Client("https://example.test", s)
        with self.assertRaises(MfaRequired) as m:
            c.login("a@example.test", "pw")
        self.assertIsNone(c.access)
        c.verify(m.exception.token, "123 456")
        self.assertEqual(c.access, "a1")

    def test_session_is_renewed_and_its_end_is_said(self):
        s = FakeServer()
        c = signed_in(s)
        s.token = 2
        self.assertEqual([o["name"] for o in c.orgs()], ["Acme"])
        s.token, c.refresh = 3, "stale"
        with self.assertRaises(ApiError) as e:
            c.orgs()
        self.assertEqual(e.exception.code, "signed_out")

    def test_a_server_that_cannot_answer_does_not_end_the_session(self):
        s = FakeServer()
        down = [True]

        def flaky(method, url, headers, body):
            if down[0] and url.endswith("/auth/refresh"):
                return 502, {}, b"bad gateway"
            return s(method, url, headers, body)

        c = Client("https://example.test", flaky, sleep=lambda x: None)
        c.login("a@example.test", "pw")
        s.token = 2
        with self.assertRaises(ApiError) as e:
            c.orgs()
        self.assertEqual(e.exception.status, 502)
        down[0] = False
        self.assertEqual([o["name"] for o in c.orgs()], ["Acme"])

    def test_a_shape_the_layer_refuses_does_not_stop_the_plan(self):
        two = {"type": "MultiPolygon", "coordinates": [sq(0)["coordinates"], sq(5)["coordinates"]]}
        base = {"a": {"version": 1, "geometry": two, "properties": {"n": 1}}}
        local = [{"row": "areas:1", "id": "a", "geometry": two, "properties": {"n": 2}}]
        plan = make_plan(base, local, [], "Polygon")  # edited here, deleted on the server
        self.assertEqual([i["id"] for i in plan.invalid], ["a"])
        self.assertEqual(plan.conflicts + plan.drop, [])

    def test_pages_and_waits_when_asked(self):
        s = FakeServer()
        for i in range(1201):
            s.add(pt(i / 100))
        c = signed_in(s)
        s.throttle = 2
        self.assertEqual(len(c.features("o1", "l1")), 1201)

    def test_something_else_at_the_address(self):
        c = Client("https://example.test", lambda *a: (200, {}, b"<html>"))
        with self.assertRaises(ApiError):
            c.login("a@example.test", "pw")


class ModelTest(unittest.TestCase):
    def test_same_shape(self):
        self.assertTrue(same_geometry(sq(1), {"type": "MultiPolygon", "coordinates": [sq(1)["coordinates"]]}))
        self.assertTrue(same_geometry(pt(1.0000000001), pt(1)))
        self.assertFalse(same_geometry(pt(1.00000001), pt(1)))
        self.assertEqual(canonical(pt(-0.0)), canonical(pt(0.0)))

    def test_shape_for_layer(self):
        self.assertEqual(for_layer({"type": "MultiPolygon", "coordinates": [sq(1)["coordinates"]]}, "Polygon")["type"], "Polygon")
        self.assertEqual(for_layer(sq(1), "MultiPolygon")["type"], "MultiPolygon")
        two = {"type": "MultiPolygon", "coordinates": [sq(1)["coordinates"], sq(5)["coordinates"]]}
        self.assertEqual(for_layer(two, "Geometry")["type"], "MultiPolygon")
        for g, t in ((two, "Polygon"), (pt(1), "Polygon"), (None, "Point")):
            with self.assertRaises(ValueError):
                for_layer(g, t)

    def test_values_keep_their_kind(self):
        self.assertTrue(same_value(1, 1.0))
        for a, b in ((1, "1"), (True, 1), (0, False), (None, ""), ([1], (1,))):
            self.assertFalse(same_value(a, b), (a, b))
        self.assertEqual(changed_props({"a": 1, "b": "x", "c": True}, {"a": 1.0, "b": None, "c": True, "d": 5}), {"b": None, "d": 5})

    def test_columns(self):
        rows = [{"properties": {"depth": 10, "Name": "A", "name": "a", "mix": 1, "ok": True, "fid": 3, "sg_id": "mine", "code": 7}}, {"properties": {"depth": 1.5, "mix": "two", "code": "7a"}}]
        plan = column_names(field_plan([{"name": "depth", "type": "number"}, {"name": "code", "type": "integer"}, {"name": "empty", "type": "date"}], rows))
        self.assertEqual({p["key"]: p["type"] for p in plan}, {"depth": "number", "code": "json", "empty": "string", "Name": "string", "name": "string", "mix": "json", "ok": "boolean", "fid": "integer", "sg_id": "string"})
        cols = [p["column"].lower() for p in plan]
        self.assertEqual(len(cols), len(set(cols)))
        self.assertFalse({"fid", "sg_id"} & set(cols))


class Memory(Store):
    """A local copy without QGIS, over the real baseline file."""

    def __init__(self, server):
        self.base = Baseline(":memory:")
        self.rows, self.n = {}, 0
        for f in server:
            self.saved(None, f)

    def _by(self, fid):
        return next((r for r, v in self.rows.items() if v["id"] == fid), None)

    def saved(self, row, f):
        row = row if row in self.rows else self._by(f["id"])
        if row is None:
            self.n += 1
            row = f"t:{self.n}"
        self.rows[row] = {"id": f["id"], "geometry": copy.deepcopy(f["geometry"]), "properties": copy.deepcopy(f["properties"])}
        self.base.put([f])

    def adopt(self, row, f):
        if row in self.rows:
            self.rows[row]["id"] = f["id"]
        self.base.put([f])

    def removed(self, row, fid):
        row = row or self._by(fid)
        if row in self.rows and self.rows[row]["id"] == fid:
            del self.rows[row]
            self.base.clear_pending(row)
        self.base.remove(fid)

    def sending(self, row, g, p):
        cid = (self.base.get_pending(row) or {}).get("client_id") or new_id()
        self.base.set_pending(row, {"geometry": g, "properties": p, "client_id": cid})
        return cid

    def unmatched(self, row):
        was = self.base.get_pending(row)
        if was and row not in self.rows:
            self.base.clear_pending(row)
        elif was:
            self.base.set_pending(row, {**was, "looked": True})

    def unsure(self):
        return [{**u, "id": i if (i := (self.rows.get(u["row"]) or {}).get("id")) and not self.base.has(i) else None} for u in self.base.pending()]

    def sure(self, row):
        self.base.clear_pending(row)

    def draw(self, g, like=None, **p):
        self.n += 1
        self.rows[f"t:{self.n}"] = {"id": like, "geometry": g, "properties": p}
        return f"t:{self.n}"

    def records(self):
        return [{"row": r, **copy.deepcopy(v)} for r, v in self.rows.items()]


def plan_of(client, mem, kind="Geometry"):
    server = client.features("o1", "l1")
    adopt_unsure(mem, mem.base.all(), server, lambda: client.knows_client_id("o1", "l1"))
    return make_plan(mem.base.all(), mem.records(), server, kind)


def sync(client, mem, choices=None, kind="Geometry"):
    plan = plan_of(client, mem, kind)
    settle(plan, choices or {})
    return apply_plan(client, "o1", "l1", plan, mem)


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.s = FakeServer()
        self.a, self.b, self.c = self.s.add(sq(0), name="a", depth=10, ok=True), self.s.add(sq(2), name="b"), self.s.add(pt(5), name="c")
        self.client = signed_in(self.s)
        self.m = Memory(self.client.features("o1", "l1"))

    def row(self, fid):
        return self.m.rows[self.m._by(fid)]

    def writes(self):
        return [c for c in self.s.calls if c[0] in ("POST", "PATCH", "DELETE") and "/auth/" not in c[1]]

    def test_untouched_copy_sends_nothing(self):
        res = sync(self.client, self.m)
        self.assertEqual((self.writes(), res.text()), ([], "Sent: nothing. From the server: nothing new."))

    def test_an_edit_sends_only_what_changed(self):
        self.row(self.a)["properties"]["name"] = "A"
        sync(self.client, self.m)
        self.assertEqual([(w[0], w[2]) for w in self.writes()], [("PATCH", {"version": 1, "properties": {"name": "A"}})])
        self.assertEqual(self.s.rows[self.a]["properties"], {"name": "A", "depth": 10, "ok": True})

    def test_emptied_field_is_cleared(self):
        self.row(self.a)["properties"]["depth"] = None
        sync(self.client, self.m)
        self.assertIsNone(self.s.rows[self.a]["properties"]["depth"])

    def test_both_sides_different_features(self):
        self.row(self.a)["geometry"] = sq(0.5)
        self.s.edit(self.b, name="B")
        new = self.s.add(sq(9))
        del self.s.rows[self.c]
        res = sync(self.client, self.m)
        self.assertEqual((res.updated, res.pulled, res.dropped, res.conflicts), (1, 2, 1, 0))
        self.assertEqual(sorted(v["id"] for v in self.m.rows.values()), sorted([self.a, self.b, new]))
        self.assertEqual(len(self.s.rows), 3)

    def test_deleted_on_the_server_is_not_brought_back(self):
        del self.s.rows[self.b]
        sync(self.client, self.m)
        self.assertNotIn(self.b, [v["id"] for v in self.m.rows.values()])
        self.assertEqual(len(self.s.rows), 2)

    def test_conflicts_wait_for_a_choice(self):
        self.row(self.a)["properties"]["name"] = "mine"
        self.s.edit(self.a, name="theirs", depth=99)
        self.row(self.b)["properties"]["name"] = "mine"
        del self.s.rows[self.b]
        self.m.rows.pop(self.m._by(self.c))
        self.s.edit(self.c, name="theirs")
        before = copy.deepcopy(self.s.rows)
        self.assertEqual(sync(self.client, self.m).conflicts, 3)
        self.assertEqual(self.s.rows, before)
        self.assertEqual(sorted(c["kind"] for c in plan_of(self.client, self.m).conflicts), ["both", "deleted_here", "deleted_there"])
        sync(self.client, self.m, {self.a: MINE, self.b: MINE, self.c: MINE})
        self.assertEqual(self.s.rows[self.a]["properties"], {"name": "mine", "depth": 99, "ok": True})  # the server's other change is kept
        self.assertNotIn(self.c, self.s.rows)
        self.assertEqual(sorted(r["properties"]["name"] for r in self.s.rows.values()), ["mine", "mine"])
        self.assertEqual(plan_of(self.client, self.m).uploads + plan_of(self.client, self.m).downloads, 0)

    def test_different_fields_of_the_same_feature_merge_without_asking(self):
        self.row(self.a)["properties"]["name"] = "mine"
        self.s.edit(self.a, depth=99)
        plan = plan_of(self.client, self.m)
        self.assertEqual((plan.conflicts, plan.merged), ([], 1))
        res = sync(self.client, self.m)
        self.assertEqual((res.updated, res.merged, res.conflicts), (1, 1, 0))
        self.assertEqual([(w[0], w[2]) for w in self.writes()], [("PATCH", {"version": 2, "properties": {"name": "mine"}})])
        self.assertEqual(self.s.rows[self.a]["properties"], {"name": "mine", "depth": 99, "ok": True})
        self.assertEqual(self.row(self.a)["properties"], {"name": "mine", "depth": 99, "ok": True})  # and here
        self.assertIn("merged", res.text())
        self.assertEqual(plan_of(self.client, self.m).uploads + plan_of(self.client, self.m).downloads, 0)

    def test_a_moved_shape_and_an_edited_field_merge(self):
        self.row(self.a)["geometry"] = sq(0.5)
        self.s.edit(self.a, name="renamed")
        sync(self.client, self.m)
        self.assertEqual(self.s.rows[self.a]["geometry"], sq(0.5))
        self.assertEqual(self.s.rows[self.a]["properties"]["name"], "renamed")
        self.s.edit(self.b, geometry=sq(8))
        self.row(self.b)["properties"]["name"] = "local name"
        sync(self.client, self.m)
        self.assertEqual((self.s.rows[self.b]["geometry"], self.s.rows[self.b]["properties"]["name"]), (sq(8), "local name"))

    def test_two_shapes_moved_to_different_places_is_a_conflict_and_the_same_place_is_not(self):
        self.row(self.a)["geometry"] = sq(3)
        self.s.edit(self.a, geometry=sq(4))
        self.assertEqual([(c["kind"], c["geometry_clash"], c["fields"]) for c in plan_of(self.client, self.m).conflicts], [("both", True, [])])
        self.row(self.b)["geometry"] = sq(6)
        self.s.edit(self.b, geometry=sq(6))
        self.assertEqual([c["id"] for c in plan_of(self.client, self.m).conflicts], [self.a])

    def test_picking_field_by_field(self):
        self.row(self.a)["properties"].update(name="L", depth=1, ok=False)
        self.s.edit(self.a, name="S", depth=2, extra="web")
        c = plan_of(self.client, self.m).conflicts[0]
        self.assertEqual((sorted(c["fields"]), c["auto"]), (["depth", "name"], {"ok": False}))
        # not every clashing field decided: still open, nothing sent
        sync(self.client, self.m, {self.a: {"fields": {"name": MINE}}})
        self.assertEqual(self.writes(), [])
        sync(self.client, self.m, {self.a: {"fields": {"name": MINE, "depth": THEIRS}}})
        self.assertEqual(self.s.rows[self.a]["properties"], {"name": "L", "depth": 2, "ok": False, "extra": "web"})
        self.assertEqual(self.row(self.a)["properties"], self.s.rows[self.a]["properties"])

    def test_picking_the_servers_everything_sends_nothing(self):
        self.row(self.a)["properties"]["name"] = "L"
        self.s.edit(self.a, name="S")
        sync(self.client, self.m, {self.a: {"fields": {"name": THEIRS}}})
        self.assertEqual((self.writes(), self.row(self.a)["properties"]["name"]), ([], "S"))

    def test_picking_the_shape_and_the_fields_separately(self):
        self.row(self.a)["geometry"] = sq(3)
        self.row(self.a)["properties"]["name"] = "L"
        self.s.edit(self.a, geometry=sq(4), name="S")
        sync(self.client, self.m, {self.a: {"geometry": THEIRS, "fields": {"name": MINE}}})
        self.assertEqual((self.s.rows[self.a]["geometry"], self.s.rows[self.a]["properties"]["name"]), (sq(4), "L"))
        self.assertEqual(self.row(self.a)["geometry"], sq(4))

    def test_theirs(self):
        self.row(self.a)["properties"]["name"] = "mine"
        self.s.edit(self.a, name="theirs")
        self.row(self.b)["geometry"] = sq(7)
        del self.s.rows[self.b]
        sync(self.client, self.m, {self.a: THEIRS, self.b: THEIRS})
        self.assertEqual(self.row(self.a)["properties"]["name"], "theirs")
        self.assertIsNone(self.m._by(self.b))

    def test_same_edit_on_both_sides_is_no_conflict(self):
        self.row(self.a)["properties"]["name"] = "same"
        self.s.edit(self.a, name="same")
        self.assertEqual(sync(self.client, self.m).conflicts, 0)

    def test_copied_and_split_features_become_new_ones(self):
        self.row(self.a)["geometry"] = sq(0.2)
        self.m.draw(sq(0.7), like=self.a, name="half")
        self.m.draw(sq(2), like=self.b, name="copy")
        res = sync(self.client, self.m)
        self.assertEqual((res.created, res.updated, res.deleted), (2, 1, 0))
        self.assertEqual(len(self.s.rows), 5)

    def test_feature_pasted_from_another_layer_is_new(self):
        self.m.draw(sq(40), like="someone-elses-id", name="x")
        self.assertEqual(sync(self.client, self.m).created, 1)

    def test_deletion_stops_when_the_server_copy_moves_in_between(self):
        self.m.rows.pop(self.m._by(self.b))
        plan = plan_of(self.client, self.m)
        self.s.edit(self.b, name="just now")
        res = apply_plan(self.client, "o1", "l1", plan, self.m)
        self.assertEqual((res.deleted, res.conflicts), (0, 1))
        self.assertIn(self.b, self.s.rows)

    def test_a_new_feature_whose_answer_is_lost_is_not_sent_twice(self):
        row = self.m.draw(sq(20), name="new", depth=3)
        self.s.lose = lambda m, p: "after" if m == "POST" and p.endswith("/features") else None
        self.assertIn("connection was lost", sync(self.client, self.m).stopped)
        self.s.lose = None
        self.m.rows[row]["properties"]["name"] = "renamed since"
        res = sync(self.client, self.m)
        self.assertEqual((res.created, res.updated), (0, 1))
        self.assertEqual([r["properties"]["name"] for r in self.s.rows.values() if r["geometry"] == sq(20)], ["renamed since"])

    def test_a_gateway_error_is_treated_as_unknown_and_a_refusal_is_not(self):
        self.m.draw(sq(20), name="new")
        real = self.s.handle
        self.s.handle = lambda *a: (502, {"detail": "bad gateway"}) if a[0] == "POST" and real(*a) else real(*a)
        sync(self.client, self.m)
        self.s.handle = real
        self.assertEqual(sync(self.client, self.m).created, 0)
        self.assertEqual(len(self.s.rows), 4)

    def lose_a_new_feature(self, mode, fate="after"):
        self.s = FakeServer()
        self.s.ids_mode = mode
        self.client = signed_in(self.s)
        self.m = Memory([])
        row = self.m.draw(sq(20), name="mine")
        self.s.lose = lambda m, p: fate if m == "POST" and p.endswith("/features") else None
        sync(self.client, self.m)
        self.s.lose = None
        return row

    def names(self):
        return sorted(r["properties"]["name"] for r in self.s.rows.values())

    def test_someone_elses_same_shape_is_not_taken_for_a_lost_one(self):
        for mode in ("new", "quiet"):
            with self.subTest(mode):
                self.lose_a_new_feature(mode, "before")  # ours never arrived
                self.s.add(sq(20), name="theirs")
                sync(self.client, self.m)
                self.assertEqual(self.names(), ["mine", "theirs"])
                self.assertEqual(sorted(r["properties"]["name"] for r in self.m.rows.values()), ["mine", "theirs"])

    def test_a_lost_answer_is_not_sent_twice_by_any_server(self):
        for mode in ("new", "quiet", "old", "strict"):
            for renamed in (False, True):
                with self.subTest(mode=mode, renamed=renamed):
                    row = self.lose_a_new_feature(mode)
                    if renamed:
                        self.m.rows[row]["properties"]["name"] = "renamed"
                    sync(self.client, self.m)
                    sync(self.client, self.m)
                    self.assertEqual(self.names(), ["renamed" if renamed else "mine"])
                    self.assertEqual(self.m.base.pending(), [])

    def test_every_try_of_a_row_carries_the_same_client_id(self):
        self.lose_a_new_feature("new", "before")
        sent = []
        self.s.lose = lambda m, p: "after" if m == "POST" and p.endswith("/features") else None
        sync(self.client, self.m)
        self.s.lose = None
        sync(self.client, self.m)
        sent = [c[2]["client_id"] for c in self.s.calls if c[0] == "POST" and c[1].endswith("/features")]
        self.assertEqual(len(set(sent)), 1)
        self.assertLessEqual(len(sent[0]), 100)
        self.assertEqual(self.names(), ["mine"])

    def test_a_repeat_answered_with_the_existing_one_keeps_later_edits(self):
        row = self.lose_a_new_feature("quiet")
        self.m.rows[row]["properties"]["name"] = "renamed"
        plan = make_plan(self.m.base.all(), self.m.records(), [], "Geometry")  # not listed yet
        apply_plan(self.client, "o1", "l1", plan, self.m)
        self.assertEqual(self.m.rows[row]["properties"]["name"], "renamed")
        sync(self.client, self.m)
        self.assertEqual(self.names(), ["renamed"])

    def test_one_refused_feature_does_not_stop_the_rest(self):
        self.m.draw(pt(1), name="wrong kind")
        self.m.draw(sq(30), name="right")
        res = sync(self.client, self.m, kind="Polygon")
        self.assertEqual((res.created, len(res.failed)), (1, 1))
        self.assertIn("holds Polygon", res.failed[0])

    def test_stopping_keeps_what_was_done(self):
        for i in range(5):
            self.m.draw(sq(50 + i * 2), name=str(i))
        apply_plan(self.client, "o1", "l1", plan_of(self.client, self.m), self.m, lambda i, n: i < 2)
        self.assertEqual(sync(self.client, self.m).created, 3)
        self.assertEqual(len(self.s.rows), 8)


class StatusTest(SyncTest):
    """What the panel says, and what the review sheet lists, come from the plan."""

    def test_quiet_layer(self):
        st = status_of(self.m.base.all(), self.m.records(), "Geometry")
        self.assertEqual((st.kind, st.text(), st.count), ("ok", "No changes to send", 0))
        self.assertEqual(status_of(self.m.base.all(), self.m.records(), "Geometry", self.client.features("o1", "l1")).text(), "Up to date")

    def test_words_and_counts(self):
        self.row(self.a)["properties"]["name"] = "mine"
        self.m.draw(sq(9), name="fresh")
        self.m.rows.pop(self.m._by(self.c))
        self.s.edit(self.b, name="web")
        server = self.client.features("o1", "l1")
        st = status_of(self.m.base.all(), self.m.records(), "Geometry", server)
        self.assertEqual((st.kind, st.send, st.receive), ("both", 3, 1))
        self.assertEqual(st.text(), "3 changes to send · 1 update from the server")
        self.row(self.b)["properties"]["name"] = "clash"
        st = status_of(self.m.base.all(), self.m.records(), "Geometry", server)
        self.assertEqual((st.kind, st.text()), ("decide", "3 changes to send · 1 needs your decision"))
        self.assertEqual(status_of(self.m.base.all(), self.m.records(), "Geometry").text(), "4 changes to send")

    def test_the_review_list(self):
        self.row(self.a)["properties"]["depth"] = 11
        self.row(self.b)["geometry"] = sq(7)
        self.m.draw(sq(9), name="fresh", depth=1)
        self.m.rows.pop(self.m._by(self.c))
        self.s.edit(self.a, name="web")  # a: merged
        plan = plan_of(self.client, self.m)
        got = [(c["kind"], c["name"], c["fields"], c["shape"]) for c in changes_of(plan, self.m.base.all())]
        self.assertEqual(got, [("new", "fresh", ["depth", "name"], True), ("changed", "b", [], True), ("merged", "a", ["depth"], False), ("deleted", "c", [], True)])
        self.assertTrue(all(c["at"] for c in changes_of(plan, self.m.base.all())))
        self.s.edit(self.b, name="x", geometry=sq(70))
        kinds = [(c["kind"], c["detail"]) for c in changes_of(plan_of(self.client, self.m), self.m.base.all()) if c["name"] in ("b", "x")]
        self.assertEqual(kinds, [("conflict", "changed here and on the server")])


class RandomTest(unittest.TestCase):
    """Two people editing, a connection that fails anywhere: nothing is lost, doubled or changed unasked."""

    def test_converges(self):
        for seed in range(int(os.environ.get("SEEDS", "400"))):
            r = random.Random(seed)
            s = FakeServer()
            s.ids_mode = ("old", "new", "quiet", "strict")[seed % 4]
            for i in range(r.randint(0, 6)):
                s.add(r.choice([sq, pt])(i * 3), n=f"base{i}", depth=r.choice([1, 2.5, None, "x", True]))
            c = signed_in(s)
            m = Memory(c.features("o1", "l1"))
            made, gone, x = [], set(), 1000
            for _ in range(r.randint(1, 5)):
                for _ in range(r.randint(0, 4)):
                    live = [k for k, v in m.rows.items() if v["id"]]
                    kind = r.randint(0, 5)
                    x += 3
                    if kind == 0:
                        made.append(m.draw(sq(x), n=f"local{x}"))
                    elif kind == 1 and live:
                        m.rows[r.choice(live)]["properties"]["n"] = f"edit{x}"
                    elif kind == 2 and live:
                        m.rows[r.choice(live)]["geometry"] = sq(x)
                    elif kind == 3 and live:
                        k = r.choice(live)
                        gone.add(m.rows[k]["id"])
                        del m.rows[k]
                    elif kind == 4 and s.rows:
                        s.edit(r.choice(sorted(s.rows)), their=x)
                    elif kind == 5:
                        s.add(pt(x), n=f"server{x}") if r.random() < 0.6 or not s.rows else s.rows.pop(r.choice(sorted(s.rows)))
                s.lose = lambda meth, p: r.choice([None, None, None, None, "before", "after"]) if "/features" in p else None
                try:
                    sync(c, m, {f: r.choice([MINE, THEIRS, "skip"]) for f in list(m.base.all())})
                except ConnectionProblem:
                    pass
            s.lose = None
            sync(c, m, {f: MINE for f in m.base.all()})
            sync(c, m, {f: MINE for f in m.base.all()})
            here = {v["id"]: (canonical(v["geometry"]), v["properties"]) for v in m.rows.values()}
            there = {k: (canonical(v["geometry"]), v["properties"]) for k, v in s.rows.items()}
            self.assertEqual({k: (g, {a: b for a, b in p.items() if b is not None}) for k, (g, p) in here.items()}, {k: (g, {a: b for a, b in p.items() if b is not None}) for k, (g, p) in there.items()}, seed)
            self.assertEqual(len(here), len(m.rows), f"a feature twice, seed {seed}")
            names = [v["properties"].get("n") for v in s.rows.values() if str(v["properties"].get("n")).startswith("local")]
            self.assertEqual(len(names), len(set(names)), f"sent twice, seed {seed}")
            self.assertEqual(m.base.pending(), [], seed)
            for v in s.rows.values():
                self.assertNotIsInstance(v["properties"].get("depth"), (list, dict), seed)


class RightsTest(unittest.TestCase):
    def test_the_map_line_of_the_project_decides_not_the_role_name(self):
        def of(level, role="surveyor"):
            return map_rights({"my_role": role, "my_access": {"levels": {"map": level}}})

        self.assertEqual([of(0), of(1), of(2), of(3)], [(False, False), (False, False), (True, False), (True, True)])
        self.assertEqual(of(1, "supervisor"), (False, False))  # this project took it away
        self.assertEqual(map_rights({"my_role": "owner"}), (False, False))  # no table, no change


class NoDeleteTest(SyncTest):
    """Somebody who may add and change features but not delete them."""

    def kept(self):
        plan = plan_of(self.client, self.m)
        n = keep_deleted(plan)
        return n, plan, apply_plan(self.client, "o1", "l1", plan, self.m)

    def test_a_removed_feature_is_put_back_and_the_rest_is_sent(self):
        self.row(self.a)["properties"]["name"] = "A"
        self.m.rows.pop(self.m._by(self.b))
        n, plan, res = self.kept()
        self.assertEqual((n, res.updated, res.deleted, res.failed, res.stopped), (1, 1, 0, [], ""))
        self.assertEqual([w[0] for w in self.writes()], ["PATCH"])
        self.assertIn(self.b, self.s.rows)
        self.assertEqual(self.row(self.b)["properties"], {"name": "b"})

    def test_a_removed_feature_that_changed_on_the_server_is_put_back_without_asking(self):
        self.m.rows.pop(self.m._by(self.b))
        self.s.edit(self.b, name="theirs")
        n, plan, res = self.kept()
        self.assertEqual((n, plan.conflicts, res.conflicts), (1, [], 0))
        self.assertEqual(self.row(self.b)["properties"], {"name": "theirs"})


if __name__ == "__main__":
    unittest.main()


def test_widget_plan_takes_types_from_the_layer_and_choices_from_the_published_form():
    from surveygis.core.forms import widget_plan

    schema = [{"name": "use", "type": "string", "required": True}, {"name": "built", "type": "date"}]
    q = {"id": "use", "label": "Land use", "type": "dropdown", "options": [{"value": "res", "label": "Homes"}]}
    other = {"id": "nope", "label": "Not a field", "type": "text"}
    draft = {"pages": [{"questions": [q, other]}]}
    plan = widget_plan(schema, [{"current_version": 1, "draft": draft}])
    assert plan["use"] == {"type": "string", "required": True, "label": "Land use", "choices": [["res", "Homes"]]}
    assert plan["built"] == {"type": "date", "required": False}
    assert "nope" not in plan
    assert "label" not in widget_plan(schema, [{"current_version": 0, "draft": draft}])["use"]
