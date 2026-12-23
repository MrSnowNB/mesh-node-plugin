"""Sync rules: seat what is missing, keep who is there, change nothing the second time."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mesh_channel  # noqa: E402
import mesh_sync as ms  # noqa: E402

URL = "http://127.0.0.1:18664/p/mesh"


class FakeGateway:
    def __init__(self):
        self.room, self.routes, self.calls = None, {}, []

    def __call__(self, method, params, timeout=0, host=False):
        self.calls.append(method)
        return {"result": getattr(self, method.replace(".", "_"))(params)}

    def groups_capabilities(self, p):
        return {"authority_gateway_id": "install:home"}

    def groups_list(self, p):
        return {"rooms": [self.room] if self.room else []}

    def groups_state(self, p):
        return {"room": json.loads(json.dumps(self.room)), "driver_status": {
            "peer_routes": [{"member_id": k, "status": v} for k, v in self.routes.items()]}}

    def groups_create(self, p):
        self.room = {"room_id": p["room_id"], "members": p["members"], "authority_epoch": 1, "revision": 1}
        return self.room

    def groups_members_update(self, p):
        assert p["expected_revision"] == self.room["revision"]
        self.room.update(members=p["members"], revision=self.room["revision"] + 1)
        return {"room": self.room}

    def groups_peer_register(self, p):
        self.routes[p["member_id"]] = "ready"
        return {"registered": True}

    def writes(self):
        return [c for c in self.calls if c in ("groups.create", "groups.members.update", "groups.peer.register")]


def invite(url, key, body, digest="a" * 64):
    return {"grant": "g", "target_profile": "mesh", "expires_at": time.time() + body["ttl_seconds"],
            "catalog": {"installation_id": "install:far", "catalog_digest": digest, "endpoint": {"url": url}}}


class SyncTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "mesh").mkdir()
        self.config({"gpu-bot": URL})
        (self.root / ".env").write_text("HERMES_PEER_GPU_BOT_KEY=secret-key-value\n")
        self.gw = FakeGateway()
        for patch in (mock.patch.dict(os.environ, {"HERMES_HOME": tmp.name}),
                      mock.patch.object(ms.mesh_rooms, "rooms_call", self.gw),
                      mock.patch.object(ms, "_invite", side_effect=invite)):
            patch.start()
            self.addCleanup(patch.stop)

    def config(self, bots):
        (self.root / "mesh" / "channels.json").write_text(json.dumps({
            "links": {"gpu": {"user": "me", "identity": "~/.ssh/id_mesh_test", "channel": "lan", "channels": {"lan": "192.0.2.10"},
                              "local": ["18664:8642"]}},
            "room": {"id": "my-room", "bots": bots}}))

    def ids(self):
        return [m["member_id"] for m in self.gw.room["members"]]

    def test_first_run_creates_and_seats(self):
        self.assertIn("gpu-bot: joined", ms.mesh_command("sync"))
        self.assertEqual(self.ids(), ["default", "gpu-bot"])

    def test_second_run_changes_nothing(self):
        ms.mesh_command("sync")
        before = len(self.gw.writes())
        self.assertIn("already in the room", ms.mesh_command("sync"))
        self.assertEqual(len(self.gw.writes()), before)

    def test_members_not_in_the_config_are_kept(self):
        ms.mesh_command("sync")
        self.gw.room["members"].append({"member_id": "guest"})
        (self.root / ".env").write_text("HERMES_PEER_GPU_BOT_KEY=secret-key-value\nHERMES_PEER_NEW_KEY=another-secret\n")
        self.config({"new": URL})
        ms.mesh_command("sync")
        self.assertEqual(self.ids(), ["default", "gpu-bot", "guest", "new"])

    def test_expiring_invite_is_renewed_in_the_same_seat(self):
        ms.mesh_command("sync")
        (self.root / "mesh" / "seats.json").write_text("{}")
        self.assertIn("gpu-bot: renewed", ms.mesh_command("sync"))
        self.assertEqual(self.ids(), ["default", "gpu-bot"])
        self.assertNotIn("groups.members.update", self.gw.calls)

    def test_changed_settings_repin_the_same_seat(self):
        ms.mesh_command("sync")
        self.gw.routes["gpu-bot"] = "needs_reauthorization"
        ms._invite.side_effect = lambda *a: invite(*a, digest="b" * 64)
        self.assertIn("renewed", ms.mesh_command("sync"))
        self.assertEqual(self.gw.room["members"][1]["target"]["capability_digest"], "b" * 64)

    def test_full_room_stops(self):
        ms.mesh_command("sync")
        self.gw.room["members"] += [{"member_id": f"m{i}"} for i in range(4)]
        self.config({"new": URL})
        self.assertIn("room is full", ms.mesh_command("sync"))
        self.assertEqual(len(self.ids()), 6)

    def test_missing_key_names_the_setting_and_creates_no_room(self):
        (self.root / ".env").write_text("")
        self.assertIn("HERMES_PEER_GPU_BOT_KEY", ms.mesh_command("sync"))
        self.assertIsNone(self.gw.room)

    def test_plain_http_to_another_machine_is_refused(self):
        self.config({"gpu-bot": "http://192.0.2.10:8642"})
        self.assertIn("must be https", ms.mesh_command("sync"))

    def test_channel_commands_still_work(self):
        self.assertIn("/mesh sync", ms.mesh_command("help"))
        self.assertIn("/mesh key", ms.mesh_command("help"))

    def notes(self, active, enabled, linger="yes", systemd=True):
        answers = {"is-active": active, "is-enabled": enabled, "show-user": linger}
        ask = lambda argv: next(v for k, v in answers.items() if k in argv)  # noqa: E731
        with mock.patch.object(ms.shutil, "which", return_value="/bin/systemctl" if systemd else None), \
                mock.patch.object(ms, "_ask", side_effect=ask):
            return ms.service_notes()

    def test_service_running_and_enabled_says_nothing(self):
        self.assertEqual(self.notes("active", "enabled"), [])

    def test_service_running_but_not_enabled_is_named(self):
        notes = self.notes("active", "disabled")
        self.assertEqual(len(notes), 1)
        self.assertIn("a reboot stops it: systemctl --user enable mesh-link", notes[0])

    def test_service_not_running_is_named(self):
        self.assertIn("enable --now mesh-link", self.notes("inactive", "")[0])

    def test_linger_off_is_named(self):
        self.assertIn("enable-linger", self.notes("active", "enabled", linger="no")[0])

    def test_no_systemd_says_nothing(self):
        self.assertEqual(self.notes("inactive", "disabled", "no", systemd=False), [])

    def test_status_carries_the_notes_and_other_commands_do_not(self):
        with mock.patch.object(ms, "service_notes", return_value=["NOTE"]), \
                mock.patch.object(ms.mesh_channel, "status", return_value="TABLE"):
            self.assertEqual(ms.mesh_command(""), "TABLE\nNOTE")
            self.assertNotIn("NOTE", ms.mesh_command("help"))


if __name__ == "__main__":
    unittest.main()
