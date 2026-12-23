"""Contract tests for mesh_rooms — no gateway needed (rooms_call is monkeypatched).

Run from the plugin root:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mesh_rooms  # noqa: E402


class CaptureRoomsCall:
    """Stand-in for rooms_call: records (method, params, host), returns {"result": payload}."""

    def __init__(self, payload=None):
        self.calls: list[tuple] = []
        self.payload = payload if payload is not None else {}

    def __call__(self, method, params, timeout=20.0, *, host=False):
        self.calls.append((method, params, host))
        return {"result": self.payload}

    @property
    def last(self):
        method, params, host = self.calls[-1]
        return method, params, host


class RootHomeTests(unittest.TestCase):
    def test_profile_path_climbs_to_root(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": "/x/.hermes/profiles/drake"}):
            self.assertEqual(mesh_rooms._root_home(), "/x/.hermes")

    def test_root_unchanged(self):
        with mock.patch.dict(os.environ, {"HERMES_HOME": "/x/.hermes"}):
            self.assertEqual(mesh_rooms._root_home(), "/x/.hermes")

    def test_default_home(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(mesh_rooms._root_home(), os.path.expanduser("~/.hermes"))


class MembersTests(unittest.TestCase):
    def test_string_expansion(self):
        members = mesh_rooms._members(["drake"])
        self.assertEqual(members, [{"member_id": "drake", "profile": "drake", "handle": "drake"}])

    def test_member_id_slug(self):
        members = mesh_rooms._members([{"profile": "My Profile!"}])
        self.assertEqual(members[0]["member_id"], "my-profile")

    def test_explicit_fields_pass_through(self):
        members = mesh_rooms._members([{
            "member_id": "liz", "profile": "drake", "handle": "lizard",
            "display_name": "Lizard",
        }])
        self.assertEqual(members[0], {"member_id": "liz", "profile": "drake",
                                      "handle": "lizard", "display_name": "Lizard"})

    def test_no_display_name_key_when_absent(self):
        members = mesh_rooms._members(["drake"])
        self.assertNotIn("display_name", members[0])


class RoomIdTests(unittest.TestCase):
    def test_accepts(self):
        for rid in ("mesh-test", "a", "A.b_c:d-e", "9room"):
            self.assertRegex(rid, mesh_rooms.ROOM_ID_RE.pattern)

    def test_rejects(self):
        for rid in ("", " mesh-test", "mesh test", "mesh-test!", "-x", ".x"):
            self.assertIsNone(mesh_rooms.ROOM_ID_RE.fullmatch(rid), rid)


class CreateValidationTests(unittest.TestCase):
    def test_bad_room_id_raises(self):
        with self.assertRaises(ValueError):
            mesh_rooms.create("bad id!", "Name", ["drake", "ink"])

    def test_roster_too_small(self):
        with self.assertRaises(ValueError):
            mesh_rooms.create("room-1", "Name", ["drake"])

    def test_roster_too_big(self):
        with self.assertRaises(ValueError):
            mesh_rooms.create("room-1", "Name", [f"p{i}" for i in range(7)])

    def test_params_shape(self):
        cap = CaptureRoomsCall(payload={"room": {"room_id": "room-1"}})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.create("room-1", "Name", ["drake", "ink"], host=True)
        method, params, host = cap.last
        self.assertEqual(method, "groups.create")
        self.assertEqual(params["room_id"], "room-1")
        self.assertEqual(params["name"], "Name")
        self.assertEqual([m["profile"] for m in params["members"]], ["drake", "ink"])
        self.assertTrue(host)


class ReadParamsTests(unittest.TestCase):
    def test_log_defaults(self):
        cap = CaptureRoomsCall()
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.log("room-1")
        method, params, host = cap.last
        self.assertEqual(method, "groups.log")
        self.assertEqual(params, {"room_id": "room-1", "limit": 20, "since_seq": 0,
                                  "include_disbanded": False})
        self.assertFalse(host)

    def test_log_tombstone_read(self):
        cap = CaptureRoomsCall(payload={"events": []})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.log("room-1", limit=40, since_seq=3, include_disbanded=True, host=True)
        method, params, host = cap.last
        self.assertEqual(params["include_disbanded"], True)
        self.assertEqual(params["since_seq"], 3)
        self.assertEqual(params["limit"], 40)
        self.assertTrue(host)

    def test_state_flag(self):
        cap = CaptureRoomsCall(payload={"room": {}})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.state("room-1", include_disbanded=True)
        method, params, _ = cap.last
        self.assertEqual(method, "groups.state")
        self.assertEqual(params, {"room_id": "room-1", "include_disbanded": True})

    def test_list_omits_limit_when_none(self):
        cap = CaptureRoomsCall(payload={"rooms": []})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.list_rooms(include_disbanded=True)
        method, params, _ = cap.last
        self.assertEqual(method, "groups.list")
        self.assertEqual(params, {"include_disbanded": True, "offset": 0})

    def test_list_with_limit_and_offset(self):
        cap = CaptureRoomsCall(payload={"rooms": []})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.list_rooms(limit=10, offset=20)
        _, params, _ = cap.last
        self.assertEqual(params, {"include_disbanded": False, "offset": 20, "limit": 10})


class SendTests(unittest.TestCase):
    def test_send_payload_shape(self):
        cap = CaptureRoomsCall(payload={"event_id": "user:x"})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.send("room-1", "hello", thread_id="main")
        method, params, _ = cap.last
        self.assertEqual(method, "groups.send")
        self.assertTrue(params["event_id"].startswith("evt-"))
        self.assertEqual(params["payload"], {"thread_id": "main", "text": "hello"})


class UnwrapTests(unittest.TestCase):
    def test_result_unwrapped(self):
        self.assertEqual(mesh_rooms._unwrap({"result": {"a": 1}}), {"a": 1})

    def test_error_raises(self):
        with self.assertRaises(RuntimeError) as ctx:
            mesh_rooms._unwrap({"error": {"message": "invalid_params",
                                          "data": {"reason": "invalid_params"}}})
        self.assertIn("invalid_params", str(ctx.exception))


class RoomHandlerTests(unittest.TestCase):
    def _run(self, args, cap):
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            return json.loads(mesh_rooms.room_handler(args))

    def test_unknown_action(self):
        out = self._run({"action": "nope"}, CaptureRoomsCall())
        self.assertFalse(out["ok"])
        self.assertIn("nope", out["error"])

    def test_unknown_scope(self):
        out = self._run({"action": "list", "scope": "elsewhere"}, CaptureRoomsCall())
        self.assertFalse(out["ok"])
        self.assertIn("elsewhere", out["error"])

    def test_list_passes_disbanded_flag(self):
        cap = CaptureRoomsCall(payload={"rooms": []})
        out = self._run({"action": "list", "include_disbanded": True, "limit": 5}, cap)
        self.assertTrue(out["ok"])
        _, params, _ = cap.last
        self.assertEqual(params, {"include_disbanded": True, "offset": 0, "limit": 5})

    def test_log_passes_tombstone_flag(self):
        cap = CaptureRoomsCall(payload={"events": []})
        out = self._run({"action": "log", "room_id": "room-1", "include_disbanded": True,
                         "since_seq": 2}, cap)
        self.assertTrue(out["ok"])
        _, params, _ = cap.last
        self.assertEqual(params["include_disbanded"], True)
        self.assertEqual(params["since_seq"], 2)

    def test_state_passes_flag(self):
        cap = CaptureRoomsCall(payload={"room": {}})
        out = self._run({"action": "state", "room_id": "room-1", "include_disbanded": True}, cap)
        self.assertTrue(out["ok"])
        _, params, _ = cap.last
        self.assertEqual(params["include_disbanded"], True)

    def test_create_defaults_members(self):
        cap = CaptureRoomsCall(payload={"room": {}})
        out = self._run({"action": "create", "room_id": "room-1", "name": "R"}, cap)
        self.assertTrue(out["ok"])
        _, params, _ = cap.last
        self.assertEqual([m["profile"] for m in params["members"]], ["default", "drake"])

    def test_host_scope_forces_root(self):
        cap = CaptureRoomsCall(payload={"rooms": []})
        with mock.patch.object(mesh_rooms, "_attach") as attach:
            attach.return_value = {"state": "ready", "url": "ws://x", "ticket": "t"}
            with mock.patch.object(mesh_rooms, "rooms_call", cap):
                mesh_rooms.room_handler({"action": "list", "scope": "host"})
        method, params, host = cap.last
        self.assertTrue(host)

    def test_error_envelope(self):
        def boom(method, params, timeout=20.0, *, host=False):
            raise RuntimeError("gateway not ready: connecting")
        with mock.patch.object(mesh_rooms, "rooms_call", boom):
            out = json.loads(mesh_rooms.room_handler({"action": "list"}))
        self.assertFalse(out["ok"])
        self.assertIn("not ready", out["error"])


class SchemaTests(unittest.TestCase):
    def test_schema_declares_new_params(self):
        props = mesh_rooms.ROOM_SCHEMA["parameters"]["properties"]
        for key in ("action", "room_id", "include_disbanded", "since_seq", "offset",
                    "include_system", "scope"):
            self.assertIn(key, props)
        self.assertEqual(mesh_rooms.ROOM_SCHEMA["parameters"]["required"], ["action"])

    def test_schema_action_enum_has_read(self):
        enum = mesh_rooms.ROOM_SCHEMA["parameters"]["properties"]["action"]["enum"]
        self.assertIn("read", enum)
        self.assertEqual(enum, ["create", "send", "list", "log", "read", "state", "disband"])


# ── discussion view ───────────────────────────────────────────────────────────

def _msg(seq, author_id, text, *, kind="message.member", profile=None,
         display_name=None, thread_id="main", member_id=None):
    """One live-shaped log event (shapes verified 2026-12-23 against mesh-test)."""
    actor = {"id": author_id, "kind": "user" if kind == "message.user" else "member"}
    if profile:
        actor["profile"] = profile
    if display_name:
        actor["display_name"] = display_name
    payload = {"text": text, "thread_id": thread_id}
    if member_id:
        payload["member_id"] = member_id
    return {"room_id": "mesh-test", "seq": seq, "kind": kind, "actor": actor,
            "payload": payload, "created_at": 1797995000.0 + seq, "idempotent": False}


def _noise(seq, kind):
    return {"room_id": "mesh-test", "seq": seq, "kind": kind,
            "actor": {"id": "install:x", "kind": "gateway"},
            "payload": {"member_id": "radio"}, "created_at": 1797995000.0 + seq}


LIVE_FIXTURE = [
    _msg(1, "desktop", "contract test main", kind="message.user"),
    _msg(2, "radio", "@lizard, your line.", profile="default", display_name="Radio Star",
         member_id="radio"),
    _noise(3, "turn.settled"),
    _noise(4, "turn.tools"),
    _msg(5, "lizard", "Full cycle green.", profile="drake", display_name="Lizard",
         member_id="lizard"),
    _noise(6, "turn.cancelled"),
    _noise(7, "room.activity"),
]


class DiscussionTests(unittest.TestCase):
    def test_filters_noise_keeps_messages_in_seq_order(self):
        out = mesh_rooms.discussion(LIVE_FIXTURE)
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 5])
        self.assertEqual([l["text"] for l in out["lines"]],
                         ["contract test main", "@lizard, your line.", "Full cycle green."])

    def test_counts(self):
        out = mesh_rooms.discussion(LIVE_FIXTURE)
        self.assertEqual(out["events_seen"], 7)
        self.assertEqual(len(out["lines"]), 3)
        self.assertEqual(out["noise_dropped"], 4)
        self.assertEqual(out["system"], [])  # not asked for

    def test_author_resolution(self):
        out = mesh_rooms.discussion(LIVE_FIXTURE)
        self.assertEqual(out["lines"][0]["author"], "desktop")   # user message: actor id
        self.assertNotIn("profile", out["lines"][0])              # user actor carries none
        self.assertEqual(out["lines"][1]["author"], "radio")
        self.assertEqual(out["lines"][1]["profile"], "default")
        self.assertEqual(out["lines"][1]["display_name"], "Radio Star")

    def test_author_falls_back_to_payload_member_id(self):
        ev = _msg(1, "", "orphan", member_id="ink")
        ev["actor"] = {}
        out = mesh_rooms.discussion([ev])
        self.assertEqual(out["lines"][0]["author"], "ink")

    def test_author_unknown_is_question_mark(self):
        ev = _msg(1, "", "nameless")
        ev["actor"] = {}
        ev["payload"].pop("member_id", None)
        out = mesh_rooms.discussion([ev])
        self.assertEqual(out["lines"][0]["author"], "?")

    def test_include_system_keeps_stub_stubs(self):
        out = mesh_rooms.discussion(LIVE_FIXTURE, include_system=True)
        self.assertEqual(out["noise_dropped"], 4)
        self.assertEqual([s["kind"] for s in out["system"]],
                         ["turn.settled", "turn.tools", "turn.cancelled", "room.activity"])
        self.assertEqual([s["seq"] for s in out["system"]], [3, 4, 6, 7])

    def test_empty_and_none(self):
        for events in ([], None):
            out = mesh_rooms.discussion(events)
            self.assertEqual(out, {"lines": [], "events_seen": 0,
                                   "noise_dropped": 0, "system": []})

    def test_text_defaults_empty_not_none(self):
        out = mesh_rooms.discussion([_msg(1, "desktop", "")])
        self.assertEqual(out["lines"][0]["text"], "")

    def test_thread_id_carried(self):
        out = mesh_rooms.discussion([_msg(1, "desktop", "hi", thread_id="side")])
        self.assertEqual(out["lines"][0]["thread_id"], "side")


class ReadTests(unittest.TestCase):
    def _capture(self, payload):
        return CaptureRoomsCall(payload=payload)

    def test_read_reduces_and_merges_cursors(self):
        cap = self._capture({"authority": {"gateway_id": "install:x", "epoch": 1},
                             "cursor": 7, "events": LIVE_FIXTURE, "has_more": False,
                             "latest_seq": 7})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", host=True)
        method, params, host = cap.last
        self.assertEqual(method, "groups.log")
        self.assertEqual(params, {"room_id": "mesh-test", "limit": 50, "since_seq": 0,
                                  "include_disbanded": False})
        self.assertTrue(host)
        self.assertEqual(out["room_id"], "mesh-test")
        self.assertEqual(out["cursor"], 7)
        self.assertEqual(out["latest_seq"], 7)
        self.assertFalse(out["has_more"])
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 5])
        self.assertEqual(out["events_seen"], 7)
        self.assertEqual(out["noise_dropped"], 4)

    def test_read_default_limit_is_50(self):
        cap = self._capture({"events": []})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.read("mesh-test")
        _, params, _ = cap.last
        self.assertEqual(params["limit"], 50)

    def test_read_tombstone_passthrough(self):
        cap = self._capture({"events": [_msg(1, "desktop", "last words")]})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=10, since_seq=2,
                                  include_disbanded=True, include_system=True, host=True)
        _, params, host = cap.last
        self.assertEqual(params, {"room_id": "mesh-test", "limit": 10, "since_seq": 2,
                                  "include_disbanded": True})
        self.assertTrue(host)
        self.assertEqual(len(out["lines"]), 1)

    def test_read_missing_events_key(self):
        cap = self._capture({"cursor": 0})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test")
        self.assertEqual(out["lines"], [])
        self.assertEqual(out["events_seen"], 0)


class ReadHandlerTests(unittest.TestCase):
    def test_read_action_routes_with_defaults(self):
        cap = CaptureRoomsCall(payload={"events": LIVE_FIXTURE, "cursor": 7,
                                        "has_more": False, "latest_seq": 7})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = json.loads(mesh_rooms.room_handler({"action": "read", "room_id": "mesh-test"}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["action"], "read")
        _, params, _ = cap.last
        self.assertEqual(params["limit"], 50)
        self.assertEqual([l["seq"] for l in out["result"]["lines"]], [1, 2, 5])

    def test_read_passes_include_system_and_scope(self):
        cap = CaptureRoomsCall(payload={"events": LIVE_FIXTURE})
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            mesh_rooms.room_handler({"action": "read", "room_id": "mesh-test",
                                     "include_system": True, "scope": "host"})
        _, params, host = cap.last
        self.assertTrue(host)
        self.assertEqual(len(cap.calls[0][1]), 4)  # whitelist keys only, no include_system
        out_system = None
        # include_system is client-side: verify via a second read through the handler
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = json.loads(mesh_rooms.room_handler({"action": "read", "room_id": "mesh-test",
                                                      "include_system": True}))
        out_system = out["result"]["system"]
        self.assertEqual(len(out_system), 4)


class PagedRoomsCall:
    """rooms_call stub serving one payload per call, in order (pagination walk).

    Each call records (method, params, host) and returns the next payload; the last
    payload repeats if the walk asks for more pages than were scripted.
    """

    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.calls: list[tuple] = []

    def __call__(self, method, params, timeout=20.0, *, host=False):
        self.calls.append((method, params, host))
        payload = self.payloads[min(len(self.calls) - 1, len(self.payloads) - 1)]
        return {"result": payload}


def _page(seqs, *, has_more, cursor, latest_seq, kind="message.member",
          author="radio", text=None, profile="default", display_name="Radio Star"):
    """One groups.log page payload shaped like the live contract."""
    events = []
    for i, seq in enumerate(seqs):
        ev = _msg(seq, author, text if text is not None else f"page {i} seq {seq}",
                  kind=kind, profile=profile, display_name=display_name)
        events.append(ev)
    return {"authority": {"gateway_id": "install:x", "epoch": 1}, "cursor": cursor,
            "events": events, "has_more": has_more, "latest_seq": latest_seq}


class ReadPaginationTests(unittest.TestCase):
    def test_single_page_walks_once(self):
        cap = PagedRoomsCall([_page([1, 2, 3], has_more=False, cursor=3, latest_seq=3)])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test")
        self.assertEqual(len(cap.calls), 1)
        self.assertEqual(out["pages_fetched"], 1)
        self.assertFalse(out["has_more"])
        self.assertEqual(out["cursor"], 3)
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 3])

    def test_walks_pages_until_exhausted(self):
        cap = PagedRoomsCall([
            _page([1, 2], has_more=True, cursor=2, latest_seq=5),
            _page([3, 4], has_more=True, cursor=4, latest_seq=5),
            _page([5], has_more=False, cursor=5, latest_seq=5),
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=2)
        self.assertEqual(len(cap.calls), 3)
        self.assertEqual(out["pages_fetched"], 3)
        self.assertFalse(out["has_more"])
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 3, 4, 5])
        self.assertEqual(out["events_seen"], 5)
        # each page asks for events after the previous page's cursor
        self.assertEqual([c[1]["since_seq"] for c in cap.calls], [0, 2, 4])
        self.assertEqual([c[1]["limit"] for c in cap.calls], [2, 2, 2])

    def test_page_cap_stops_walk_and_reports_has_more(self):
        cap = PagedRoomsCall([
            _page([1, 2], has_more=True, cursor=2, latest_seq=9),
            _page([3, 4], has_more=True, cursor=4, latest_seq=9),
            _page([5, 6], has_more=True, cursor=6, latest_seq=9),
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=2, max_pages=2)
        self.assertEqual(len(cap.calls), 2)
        self.assertEqual(out["pages_fetched"], 2)
        self.assertTrue(out["has_more"])
        self.assertEqual(out["cursor"], 4)
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 3, 4])

    def test_default_page_cap_is_20(self):
        self.assertEqual(mesh_rooms.MAX_READ_PAGES, 20)

    def test_dedupes_overlapping_seqs(self):
        cap = PagedRoomsCall([
            _page([1, 2, 3], has_more=True, cursor=3, latest_seq=4),
            _page([3, 4], has_more=False, cursor=4, latest_seq=4),  # seq 3 repeats
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=3)
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 3, 4])
        self.assertEqual(out["events_seen"], 4)  # duplicate dropped, not counted twice

    def test_stuck_cursor_breaks_walk(self):
        cap = PagedRoomsCall([
            _page([1, 2], has_more=True, cursor=2, latest_seq=5),
            _page([3, 4], has_more=True, cursor=2, latest_seq=5),  # cursor did not advance
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=2)
        self.assertEqual(len(cap.calls), 2)
        self.assertTrue(out["has_more"])
        self.assertEqual([l["seq"] for l in out["lines"]], [1, 2, 3, 4])

    def test_missing_cursor_breaks_walk(self):
        cap = PagedRoomsCall([
            {"events": [_msg(1, "radio", "hi", profile="default")], "has_more": True,
             "latest_seq": 1},  # no cursor key at all
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test")
        self.assertEqual(len(cap.calls), 1)
        self.assertTrue(out["has_more"])
        self.assertIsNone(out["cursor"])

    def test_since_seq_honored_as_first_request_point(self):
        cap = PagedRoomsCall([
            _page([6, 7], has_more=True, cursor=7, latest_seq=8),
            _page([8], has_more=False, cursor=8, latest_seq=8),
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", since_seq=5, limit=2)
        self.assertEqual([c[1]["since_seq"] for c in cap.calls], [5, 7])
        self.assertEqual([l["seq"] for l in out["lines"]], [6, 7, 8])

    def test_tombstone_flag_carried_across_pages(self):
        cap = PagedRoomsCall([
            _page([1], has_more=True, cursor=1, latest_seq=2),
            _page([2], has_more=False, cursor=2, latest_seq=2),
        ])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-live-test", include_disbanded=True, host=True)
        self.assertTrue(all(c[1]["include_disbanded"] for c in cap.calls))
        self.assertTrue(all(c[2] for c in cap.calls))
        self.assertEqual(out["room_id"], "mesh-live-test")

    def test_noise_counted_across_pages(self):
        page1 = _page([1], has_more=True, cursor=1, latest_seq=3)
        page1["events"].append(_noise(2, "turn.settled"))
        page2 = _page([3], has_more=False, cursor=3, latest_seq=3)
        cap = PagedRoomsCall([page1, page2])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = mesh_rooms.read("mesh-test", limit=2)
        self.assertEqual(out["events_seen"], 3)
        self.assertEqual(len(out["lines"]), 2)
        self.assertEqual(out["noise_dropped"], 1)


class ReadHandlerPaginationTests(unittest.TestCase):
    def test_read_action_passes_max_pages(self):
        cap = PagedRoomsCall([_page([1], has_more=True, cursor=1, latest_seq=3),
                              _page([2], has_more=False, cursor=2, latest_seq=3)])
        with mock.patch.object(mesh_rooms, "rooms_call", cap):
            out = json.loads(mesh_rooms.room_handler(
                {"action": "read", "room_id": "mesh-test", "max_pages": 2}))
        self.assertTrue(out["ok"])
        self.assertEqual(out["result"]["pages_fetched"], 2)
        self.assertEqual([c[1].get("max_pages") for c in cap.calls], [None, None])  # client-side

    def test_schema_declares_max_pages(self):
        props = mesh_rooms.ROOM_SCHEMA["parameters"]["properties"]
        self.assertIn("max_pages", props)
        self.assertEqual(props["max_pages"]["type"], "integer")


if __name__ == "__main__":
    unittest.main()
