"""Discovery: identity is the install id and host key; an address is never remembered as identity."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import mesh_discover as md  # noqa: E402

ME, GPU, HUB = "a" * 32, "b" * 32, "c" * 32
KEY = {i: "ssh-ed25519 " + i[0].upper() * 68 for i in (ME, GPU, HUB)}
LAN, LAN2, TAIL = ("192.0.2.10", 22), ("192.0.2.99", 22), ("100.64.0.10", 22)


class Store:
    """Hermes's connection store, with its label rule."""

    def __init__(self, rows=()):
        self.rows, self.saves = [{"id": "local", "kind": "local", "label": "This device"}, *rows], 0

    def read_registry(self):
        return {"connections": self.rows}

    def save_connection(self, row):
        self.saves += 1
        if any(c["label"] == row["label"] and c["id"] != row.get("id") for c in self.rows):
            raise RuntimeError("A connection with that name already exists")
        row = {**row, "id": row.get("id") or row["label"].lower()}
        self.rows = [c for c in self.rows if c["id"] != row["id"]] + [row]


class DiscoverTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / ".ssh").mkdir()
        (home / ".hermes" / "mesh").mkdir(parents=True)
        (home / ".hermes" / "install_id").write_text(ME + "\n")
        self.home, self.store = home, Store()
        self.net = {LAN: GPU, TAIL: GPU}     # (address, port) -> the machine that answers there
        self.seen = [LAN, TAIL]              # what discovery hears about, in order
        self.logins = []
        self.trust(GPU)
        for patch in (mock.patch.dict(os.environ, {"HERMES_HOME": str(home / ".hermes"), "HOME": str(home)}),
                      mock.patch.object(md, "candidates", lambda machines: list(self.seen)),
                      mock.patch.object(md, "host_key", lambda a, p: KEY.get(self.net.get((a, p)), "")),
                      mock.patch.object(md, "_any_key", lambda a, p: KEY.get(self.net.get((a, p)), "")),
                      mock.patch.object(md, "login_id", self.login),
                      mock.patch.object(md, "_store", lambda: self.store)):
            patch.start()
            self.addCleanup(patch.stop)

    def login(self, m, address, port):
        self.logins.append((address, port))
        return self.net.get((address, port), "")

    def trust(self, *ids, **changes):
        (self.home / ".hermes" / "mesh" / "machines.json").write_text(json.dumps({"machines": [
            {"id": i, "name": {ME: "me", GPU: "gpu", HUB: "hub"}[i], "user": "u", "port": 22,
             "host_key": KEY[i], **changes} for i in (ME, *ids)]}))

    def route(self, machine=GPU):
        return md.routes().get(md.alias(machine))

    def ssh_rows(self):
        return [c for c in self.store.rows if c["kind"] == "ssh"]

    def test_finds_and_lists_a_trusted_machine_by_name(self):
        md.once()
        self.assertEqual(self.route(), LAN)
        self.assertEqual([c["host"] for c in self.ssh_rows()], [md.alias(GPU)])

    def test_second_pass_changes_nothing(self):
        md.once()
        before = (self.home / ".ssh" / "hermes_mesh_config").stat().st_mtime_ns
        self.logins.clear()
        self.assertEqual(md.once(), [])
        self.assertEqual((self.store.saves, self.logins), (1, []))
        self.assertEqual((self.home / ".ssh" / "hermes_mesh_config").stat().st_mtime_ns, before)

    def test_new_address_changes_the_route_and_not_the_list(self):
        md.once()
        rows = json.dumps(self.ssh_rows())
        self.net, self.seen = {LAN2: GPU}, [LAN2]
        self.assertEqual(md.once(), ["gpu: now at 192.0.2.99:22"])
        self.assertEqual((self.route(), json.dumps(self.ssh_rows())), (LAN2, rows))

    def test_working_route_is_kept(self):
        self.seen = [TAIL]
        md.once()
        self.seen = [LAN, TAIL]
        md.once()
        self.assertEqual(self.route(), TAIL)

    def test_address_reused_by_another_machine_is_never_followed(self):
        md.once()
        self.net = {LAN: HUB, TAIL: GPU}
        self.logins.clear()
        md.once()
        self.assertEqual((self.route(), self.logins), (TAIL, [TAIL]))

    def test_right_host_key_with_the_wrong_install_id_is_refused(self):
        with mock.patch.object(md, "login_id", lambda *a: HUB):
            md.once()
        self.assertEqual((self.route(), self.ssh_rows()), (None, []))

    def test_unknown_machine_is_shown_and_never_added(self):
        self.net[LAN2], self.seen = HUB, [LAN, LAN2]
        md.once()
        self.assertEqual(len(self.ssh_rows()), 1)
        self.assertIn("192.0.2.99:22: an SSH machine, not trusted", md.nearby())

    def test_offline_machine_stays_listed(self):
        md.once()
        self.net = {}
        self.assertEqual(md.once(), [])
        self.assertEqual((self.route(), len(self.ssh_rows())), (LAN, 1))
        self.assertIn("gpu: offline", md.nearby())

    def test_two_machines_are_two_rows(self):
        self.trust(GPU, HUB)
        self.net[LAN2], self.seen = HUB, [LAN, LAN2]
        md.once()
        self.assertEqual({c["host"] for c in self.ssh_rows()}, {md.alias(GPU), md.alias(HUB)})

    def test_existing_row_for_the_same_machine_keeps_its_id_and_label(self):
        self.store = Store([{"id": "old", "kind": "ssh", "label": "My GPU", "host": TAIL[0], "user": "u"}])
        md.once()
        self.assertEqual([(c["id"], c["label"], c["host"]) for c in self.ssh_rows()], [("old", "My GPU", md.alias(GPU))])

    def test_this_machine_is_never_added(self):
        self.net[LAN2], self.seen = ME, [LAN2, LAN]
        md.once()
        self.assertEqual(len(self.ssh_rows()), 1)

    def test_users_own_ssh_config_is_kept_below_the_include(self):
        (self.home / ".ssh" / "config").write_text("Host mine\n  User x\n")
        md.once()
        md.once()
        self.assertEqual((self.home / ".ssh" / "config").read_text(), "Include hermes_mesh_config\n\nHost mine\n  User x\n")

    def test_option_like_trust_data_is_refused(self):
        for bad in ({"user": "-oProxyCommand=x"}, {"name": "a\nHost *"}, {"host_key": "x"}, {"port": "22"}):
            self.trust(GPU, **bad)
            with self.assertRaises(ValueError):
                md.once()

    def test_tailscale_ssh_is_not_an_answer(self):
        mock.patch.stopall()
        text = "# 100.64.0.10:22 SSH-2.0-Tailscale\n100.64.0.10 " + KEY[GPU] + "\n"
        with mock.patch.object(md, "_run", lambda *a: text):
            self.assertEqual(REAL_HOST_KEY("100.64.0.10", 22), "")
        with mock.patch.object(md, "_run", lambda *a: text.replace("Tailscale", "OpenSSH_10")):
            self.assertEqual(REAL_HOST_KEY("100.64.0.10", 22), KEY[GPU])


class CandidatesTest(unittest.TestCase):
    def test_lan_then_direct_then_tailnet_and_no_public_address(self):
        peers = [{"Online": True, "OS": "linux", "TailscaleIPs": ["100.64.0.1", "fd7a::1"], "CurAddr": "192.168.50.7:41641"},
                 {"Online": True, "OS": "macOS", "TailscaleIPs": ["100.64.0.2"], "CurAddr": "8.8.8.8:41641"},
                 {"Online": True, "OS": "windows", "TailscaleIPs": ["100.64.0.3"], "CurAddr": "192.168.50.9:41641"},
                 {"Online": False, "OS": "linux", "TailscaleIPs": ["100.64.0.4"], "CurAddr": ""}]
        with mock.patch.object(md, "_run", lambda *a: json.dumps({"Peer": dict(enumerate(peers))})), \
                mock.patch.object(md, "_lan", lambda: [("192.168.50.7", 22), ("192.168.50.8", 2222)]):
            self.assertEqual(md.candidates([{"port": 22}]), [
                ("192.168.50.7", 22), ("192.168.50.8", 2222), ("100.64.0.1", 22), ("100.64.0.2", 22)])

    def test_no_tailscale_still_uses_the_lan(self):
        with mock.patch.object(md, "_run", lambda *a: ""), mock.patch.object(md, "_lan", lambda: [LAN]):
            self.assertEqual(md.candidates([{"port": 22}]), [LAN])


REAL_HOST_KEY = md.host_key

if __name__ == "__main__":
    unittest.main()
