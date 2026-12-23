"""A link type is three functions; the dial does not care which technology is behind them."""

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mesh_channel as mc  # noqa: E402


def fake_type(dead=()):
    live = {}

    def up(state, name, link, spec):
        if spec["address"] in dead:
            return "no carrier"
        live[name] = spec["address"]
        return ""
    return types.SimpleNamespace(up=up, down=lambda state, name, link: live.pop(name, None),
                                 check=lambda state, name, link: name in live, live=live)


class LinkTypeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "mesh"
        self.dir.mkdir()
        self.one, self.two = fake_type(), fake_type()
        for patch in (mock.patch.dict(os.environ, {"HERMES_HOME": tmp.name}),
                      mock.patch.dict(sys.modules, {"link_one": self.one, "link_two": self.two})):
            patch.start()
            self.addCleanup(patch.stop)
        self.write({"a": {"type": "one", "address": "x"}, "b": {"type": "two", "address": "y"}})

    def write(self, channels):
        (self.dir / "channels.json").write_text(json.dumps({"links": {"gpu": {
            "channel": next(iter(channels)), "channels": channels, "remote": ["18661:8642"]}}}))

    def test_switch_between_technologies_leaves_only_one_up(self):
        mc.mesh_command("up")
        self.assertIn("on b", mc.mesh_command("channel b"))
        self.assertEqual((self.one.live, self.two.live), ({}, {"gpu": "y"}))
        self.assertIn("on a", mc.mesh_command("channel a"))
        self.assertEqual((self.one.live, self.two.live), ({"gpu": "x"}, {}))

    def test_repair_fails_over_to_another_technology(self):
        mc.mesh_command("up")
        self.one.live.clear()
        self.one.up = lambda *args: "no carrier"
        self.assertIn("reconnected on b", mc.repair()[0])
        self.assertEqual(self.two.live, {"gpu": "y"})

    def test_missing_type_is_named(self):
        self.write({"a": {"type": "nosuch", "address": "x"}})
        self.assertIn("link_nosuch.py is missing", mc.mesh_command("up"))

    def test_incomplete_type_is_refused(self):
        del self.one.down
        self.assertIn("must provide up, down and check", mc.mesh_command("up"))

    def test_type_cannot_be_a_path(self):
        self.write({"a": {"type": "../evil", "address": "x"}})
        self.assertIn("bad link type", mc.mesh_command("up"))

    def test_plain_address_means_openssh(self):
        self.assertEqual(mc._spec({"channels": {"lan": "192.0.2.10"}}, "lan"),
                         {"type": "openssh", "address": "192.0.2.10"})

    def test_machine_that_dials_nothing(self):
        (self.dir / "channels.json").write_text(json.dumps({"links": {}, "room": {"id": "r"}}))
        self.assertEqual(mc.repair(), [])
        self.assertIn("no links are dialed from here", mc.mesh_command(""))
        self.assertIn("no links are dialed from here", mc.mesh_command("channel lan"))


if __name__ == "__main__":
    unittest.main()
