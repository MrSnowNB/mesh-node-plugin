"""Channel switching: one change, same address, and never stranded on a dead channel."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import link_openssh as lo  # noqa: E402
import mesh_channel as mc  # noqa: E402


class FakeSSH:
    """Stands in for ssh: a dial makes the control socket, an exit removes it."""

    def __init__(self, dead=(), held=False, claim_fails=False):
        self.dead, self.dials, self.sent, self.held = set(dead), [], [], held
        self.claim_fails, self.logs = claim_fails, set()

    def __call__(self, state, name, argv):
        self.logs.add(name)
        sock = argv[argv.index("-S") + 1]
        if "-O" in argv:
            if argv[argv.index("-O") + 1] == "exit" and os.path.exists(sock):
                os.unlink(sock)
            return (0 if os.path.exists(sock) else 255), ""
        if argv[-1] in ("claim", "release"):
            self.sent.append(argv[-1])
            self.held = self.held and argv[-1] != "release"
            if argv[-1] == "claim" and self.claim_fails:
                return 1, "mesh-hold.sh: not found"
            return 0, ""
        host = argv[-1].split("@")[1]
        self.dials.append(argv)
        if host in self.dead:
            return 255, "Connection timed out"
        if self.held:
            return 255, "Error: remote port forwarding failed for listen port 18661"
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
        link = {"user": "me", "identity": "~/.ssh/id_mesh_test", "channel": "lan", "remote": ["18661:8642"],
                "channels": {"lan": "192.0.2.10", "tailnet": "100.64.0.10"}, **changes}
        (self.dir / "channels.json").write_text(json.dumps({"links": {"gpu": link}}))

    def ssh(self, **kw):
        fake = FakeSSH(**kw)
        patch = mock.patch.object(lo, "_run", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return fake

    def argv(self, channel):
        link = mc.load()["links"]["gpu"]
        return lo.dial_argv(self.dir, "gpu", link, mc._spec(link, channel))

    def saved(self):
        return json.loads((self.dir / "channels.json").read_text())["links"]["gpu"]["channel"]

    def test_switch_changes_only_the_host(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertIn("on tailnet", mc.mesh_command("channel tailnet"))
        self.assertEqual(ssh.dials[0][:-1], ssh.dials[1][:-1])  # everything but the host
        self.assertEqual([d[-1] for d in ssh.dials], ["me@192.0.2.10", "me@100.64.0.10"])
        self.assertEqual(self.saved(), "tailnet")

    def test_failed_switch_goes_back(self):
        self.ssh(dead={"100.64.0.10"})
        mc.mesh_command("up")
        out = mc.mesh_command("channel tailnet")
        self.assertIn("back on lan", out)
        self.assertEqual(self.saved(), "lan")
        self.assertTrue(mc.is_up("gpu", mc.load()["links"]["gpu"]))

    def test_both_channels_dead_says_down(self):
        self.ssh(dead={"100.64.0.10", "192.0.2.10"})
        self.assertIn("DOWN", mc.mesh_command("channel tailnet"))
        self.assertEqual(self.saved(), "lan")

    def test_unknown_channel_touches_nothing(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertIn("no channel 'radio'", mc.mesh_command("channel radio"))
        self.assertEqual(len(ssh.dials), 1)
        self.assertTrue(mc.is_up("gpu", mc.load()["links"]["gpu"]))

    def test_same_channel_twice_is_a_no_op(self):
        ssh = self.ssh()
        mc.mesh_command("channel lan")
        self.assertIn("already on lan", mc.mesh_command("channel lan"))
        self.assertEqual(len(ssh.dials), 1)

    def test_every_channel_must_present_the_same_host_key(self):
        argv = self.argv("tailnet")
        self.assertIn("HostKeyAlias=gpu", argv)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("127.0.0.1:18661:127.0.0.1:8642", argv)

    def drop(self):
        os.unlink(self.dir / "gpu.sock")

    def test_repair_leaves_a_live_link_alone(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertEqual(mc.repair(), [])
        self.assertEqual(len(ssh.dials), 1)

    def test_repair_prefers_the_same_channel(self):
        self.ssh()
        mc.mesh_command("up")
        self.drop()
        self.assertEqual(mc.repair(), ["gpu: reconnected on lan"])

    def test_repair_moves_on_when_the_channel_is_dead_and_stays(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.drop()
        ssh.dead = {"192.0.2.10"}
        self.assertIn("reconnected on tailnet", mc.repair()[0])
        ssh.dead = set()
        self.assertEqual(mc.repair(), [])
        self.assertEqual(self.saved(), "tailnet")

    def test_repair_respects_down_until_up(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        mc.mesh_command("down")
        self.assertEqual(mc.repair(), [])
        self.assertEqual(len(ssh.dials), 1)
        mc.mesh_command("up")
        self.drop()
        self.assertEqual(len(mc.repair()), 1)

    def test_dead_link_holding_the_port_is_released(self):
        ssh = self.ssh(held=True)
        with mock.patch.object(lo.time, "sleep"):
            self.assertIn("on lan", mc.mesh_command("up"))
        self.assertEqual(ssh.sent, ["release", "claim"])

    def test_channel_may_carry_a_port(self):
        self.write(channels={"lan": "192.0.2.10:2222"})
        argv = self.argv("lan")
        self.assertEqual((argv[argv.index("-p") + 1], argv[-1]), ("2222", "me@192.0.2.10"))

    def test_link_without_identity_is_refused(self):
        ssh = self.ssh()
        self.write(identity="")
        self.assertIn("identity is required", mc.mesh_command("up"))
        self.assertEqual(ssh.dials, [])

    def test_failed_claim_means_the_link_is_not_up(self):
        self.ssh(claim_fails=True)
        out = mc.mesh_command("up")
        self.assertIn("claim failed", out)
        self.assertFalse((self.dir / "gpu.sock").exists())

    def test_failed_claim_on_a_switch_goes_back(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        ssh.claim_fails = True
        self.assertIn("claim failed", mc.mesh_command("channel tailnet"))
        self.assertEqual(self.saved(), "lan")

    def test_each_link_logs_under_its_own_name(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.assertEqual(ssh.logs, {"gpu"})

    def test_option_like_values_are_refused(self):
        for bad in ({"channels": {"lan": "-oProxyCommand=x"}}, {"user": "-l"}, {"remote": ["0.0.0.0:1:2"]}):
            self.write(**bad)
            self.assertTrue(mc.mesh_command("up").startswith("mesh:"), bad)

    def test_missing_config_is_explained(self):
        (self.dir / "channels.json").unlink()
        self.assertIn("no links yet", mc.mesh_command(""))


if __name__ == "__main__":
    unittest.main()
