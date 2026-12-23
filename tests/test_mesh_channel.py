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

    def __init__(self, dead=(), held=False, claim_fails=False, denied=()):
        self.dead, self.dials, self.sent, self.held = set(dead), [], [], held
        self.claim_fails, self.logs, self.denied = claim_fails, set(), set(denied)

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
            return 255, f"ssh: connect to host {host} port 22: Connection timed out"
        if host in self.denied:
            return 255, f"me@{host}: Permission denied (publickey)."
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
        self.banners = {}
        self.write()

    def write(self, **changes):
        link = {"user": "me", "identity": "~/.ssh/id_mesh_test", "channel": "lan", "remote": ["18661:8642"],
                "channels": {"lan": "192.0.2.10", "tailnet": "100.64.0.10"}, **changes}
        (self.dir / "channels.json").write_text(json.dumps({"links": {"gpu": link}}))

    def ssh(self, **kw):
        fake = FakeSSH(**kw)
        for patch in (mock.patch.object(lo, "_run", fake),
                      mock.patch.object(lo, "_banner", lambda spec: self.banners.get(spec["address"], ""))):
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

    # What a failure means, and what the far machine needs

    def test_unreachable_channel_says_nothing_answers(self):
        self.ssh(dead={"100.64.0.10"})
        mc.mesh_command("up")
        out = mc.mesh_command("channel tailnet")
        self.assertIn("nothing answers at 100.64.0.10:22", out)
        self.assertIn("tailnet access rule", out)
        self.assertIn("back on lan", out)

    def test_refused_key_points_at_mesh_key(self):
        self.ssh(denied={"192.0.2.10"})
        out = mc.mesh_command("up")
        self.assertIn("does not accept this link's key: run /mesh key gpu", out)
        self.assertIn("Permission denied (publickey)", out)

    def test_other_causes_are_named(self):
        spec = {"address": "192.0.2.10"}
        self.assertIn("no SSH server at 192.0.2.10:22", lo.explain("Connection refused", "gpu", spec))
        self.assertIn("host key for gpu", lo.explain("Host key verification failed.", "gpu", spec))
        self.assertEqual(lo.explain("something new", "gpu", spec), "something new")

    def test_failed_claim_names_the_hold_script(self):
        self.ssh(claim_fails=True)
        self.assertIn("mesh-hold.sh must be there", mc.mesh_command("up"))

    PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOrjOljtgkLu0xHEZTHpD7rH5HtiirHdiEze4xtkPp6b test"

    def test_far_line_allows_only_this_links_ports(self):
        link = mc.load()["links"]["gpu"]  # remote 18661:8642, nothing local
        line = lo.far_line(link, self.PUB)
        self.assertTrue(line.startswith('restrict,port-forwarding,permitlisten="127.0.0.1:18661",'
                                        'permitopen="127.0.0.1:9",command="$HOME/.hermes/mesh/mesh-hold.sh k'))
        self.assertTrue(line.endswith(self.PUB))
        local = lo.far_line({"local": ["18674:8642"]}, self.PUB)
        self.assertIn('permitlisten="127.0.0.1:9",permitopen="127.0.0.1:8642"', local)

    def test_hold_name_comes_from_the_key(self):
        other = self.PUB.replace("Pp6b", "Pp6c")
        self.assertEqual(lo.hold_name(self.PUB), lo.hold_name(self.PUB + " different comment"))
        self.assertNotEqual(lo.hold_name(self.PUB), lo.hold_name(other))
        self.assertRegex(lo.hold_name(self.PUB), r"^k[0-9a-f]{12}$")

    def test_key_makes_the_key_once_and_shows_the_pin(self):
        ident = self.dir / "id_test"
        self.write(identity=str(ident))
        first = mc.mesh_command("key")
        self.assertIn("(made now)", first)
        self.assertTrue(ident.exists() and (self.dir / "id_test.pub").exists())
        self.assertEqual(ident.stat().st_mode & 0o777, 0o600)
        self.assertIn("Host key for gpu: not pinned", first)
        self.assertIn((self.dir / "id_test.pub").read_text().split()[1], first)
        host_pub = (self.dir / "id_test.pub").read_text().split()[:2]
        (self.dir / "known_hosts").write_text(f"gpu {' '.join(host_pub)}\n")
        second = mc.mesh_command("key gpu")
        self.assertNotIn("made now", second)
        self.assertRegex(second, r"Host key for gpu: ED25519 SHA256:\S+ \(pinned\)")

    def test_key_for_an_unknown_link_is_refused(self):
        self.assertIn("unknown link", mc.mesh_command("key nope"))

    def test_tailscale_ssh_port_is_refused_and_never_dialed(self):
        ssh = self.ssh()
        mc.mesh_command("up")
        self.banners["100.64.0.10"] = "SSH-2.0-Tailscale"
        out = mc.mesh_command("channel tailnet")
        self.assertIn("100.64.0.10:22 is Tailscale SSH, which ignores this key's limits", out)
        self.assertIn("back on lan", out)
        self.assertEqual([d[-1] for d in ssh.dials], ["me@192.0.2.10", "me@192.0.2.10"])

    def test_openssh_on_another_port_is_dialed(self):
        ssh = self.ssh()
        self.write(channels={"lan": "192.0.2.10", "tailnet": "100.64.0.10:2222"})
        self.banners.update({"100.64.0.10": "SSH-2.0-Tailscale", "100.64.0.10:2222": "SSH-2.0-OpenSSH_10.6"})
        self.assertIn("on tailnet", mc.mesh_command("channel tailnet"))
        self.assertEqual(ssh.dials[-1][ssh.dials[-1].index("-p") + 1], "2222")


if __name__ == "__main__":
    unittest.main()
