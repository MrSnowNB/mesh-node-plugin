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
        for key in ("action", "room_id", "include_disbanded", "since_seq", "offset", "scope"):
            self.assertIn(key, props)
        self.assertEqual(mesh_rooms.ROOM_SCHEMA["parameters"]["required"], ["action"])


if __name__ == "__main__":
    unittest.main()