"""Channel switching: one change, same address, and never stranded on a dead channel."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "mesh_channel", Path(__file__).resolve().parent.parent / "mesh_channel.py")
mc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mc)


class FakeSSH:
    """Stands in for ssh: a dial makes the control socket, an exit removes it."""

    def __init__(self, dead=()):
        self.dead, self.dials = set(dead), []

    def __call__(self, argv):
        sock = argv[argv.index("-S") + 1]
        if "-O" in argv:
            if argv[argv.index("-O") + 1] == "exit" and os.path.exists(sock):
                os.unlink(sock)
            return (0 if os.path.exists(sock) else 255), ""
        host = argv[-1].split("@")[1]
        self.dials.append(argv)
        if host in self.dead:
            return 255, "Connection timed out"
        Path(sock).touch()
        return 0, ""


class ChannelTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": tmp.name + "/profiles/bot"})
        env.start()
        self.addCleanup(env.stop)
        self.dir = Path(tmp.name) / "mesh"
        self.dir.mkdir()
        self.write()

    def write(self, **changes):
        link = {"user": "me", "channel": "lan", "remote": ["18661:8642"],
                "channels": {"lan": "192.0.2.10", "tailnet": "100.64.0.10"}, **changes}
        (self.dir / "channels.json").write_text(json.dumps({"links": {"gpu": link}}))

    def ssh(self, **kw):
        fake = FakeSSH(**kw)
        patch = mock.patch.object(mc, "_run", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return fake

    def saved(self):
        return json.loads((self.dir / "channels.json").read_text())["links"]["gpu"]["channel"]

    def test_switch_changes_only_the_host(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertIn("on tailnet", mc.mesh_command("channel tailnet"))
        self.assertEqual(ssh.dials[0][:-1], ssh.dials[1][:-1])
        self.assertEqual([d[-1] for d in ssh.dials], ["me@192.0.2.10", "me@100.64.0.10"])
        self.assertEqual(self.saved(), "tailnet")

    def test_failed_switch_goes_back(self):
        self.ssh(dead={"100.64.0.10"})
        mc.mesh_command("up")
        out = mc.mesh_command("channel tailnet")
        self.assertIn("back on lan", out)
        self.assertEqual(self.saved(), "lan")
        self.assertTrue(mc.is_up("gpu"))

    def test_both_channels_dead_says_down(self):
        self.ssh(dead={"100.64.0.10", "192.0.2.10"})
        self.assertIn("DOWN", mc.mesh_command("channel tailnet"))
        self.assertEqual(self.saved(), "lan")

    def test_unknown_channel_touches_nothing(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertIn("no channel 'radio'", mc.mesh_command("channel radio"))
        self.assertEqual(len(ssh.dials), 1)
        self.assertTrue(mc.is_up("gpu"))

    def test_same_channel_twice_is_a_no_op(self):
        ssh = self.ssh()
        mc.mesh_command("channel lan")
        self.assertIn("already on lan", mc.mesh_command("channel lan"))
        self.assertEqual(len(ssh.dials), 1)

    def test_every_channel_must_present_the_same_host_key(self):
        argv = mc.dial_argv("gpu", mc.load()["links"]["gpu"], "tailnet")
        self.assertIn("HostKeyAlias=gpu", argv)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("127.0.0.1:18661:127.0.0.1:8642", argv)

    def test_option_like_values_are_refused(self):
        for bad in ({"channels": {"lan": "-oProxyCommand=x"}}, {"user": "-l"}, {"remote": ["0.0.0.0:1:2"]}):
            self.write(**bad)
            self.assertTrue(mc.mesh_command("up").startswith("mesh:"), bad)

    def test_missing_config_is_explained(self):
        (self.dir / "channels.json").unlink()
        self.assertIn("no links yet", mc.mesh_command(""))


if __name__ == "__main__":
    unittest.main()
