"""Tests for mesh.py discovery/connect/chat — stdlib only, no real network.

Probe tests ride a local stub HTTP server on 127.0.0.1; subprocess calls
(``hermes peer add``/``dm``/``list``, ``ip addr``) are monkeypatched.

Run from the plugin root:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mesh  # noqa: E402


class _StubGatewayHandler(BaseHTTPRequestHandler):
    """Answers /v1/capabilities in one of three modes (class attribute)."""

    mode = "keyed"  # keyed | open | other
    last_headers: dict = {}

    def do_GET(self):
        type(self).last_headers = {k.lower(): v for k, v in self.headers.items()}
        if self.path != "/v1/capabilities":
            body = json.dumps({"error": {"type": "not_found"}}).encode()
            status = 404
        elif type(self).mode == "keyed":
            body = json.dumps({"error": {"type": "gateway_auth_error"}}).encode()
            status = 401
        elif type(self).mode == "open":
            body = json.dumps({"features": {"session_chat": True, "run_events_sse": True,
                                            "bogus_feature": True}}).encode()
            status = 200
        else:
            body = json.dumps({"error": {"type": "not_found"}}).encode()
            status = 404
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class StubServer:
    def __init__(self, mode="keyed"):
        _StubGatewayHandler.mode = mode
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _StubGatewayHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class NormalizeUrlTests(unittest.TestCase):
    def test_bare_host_gets_http(self):
        self.assertEqual(mesh._normalize_url("10.0.0.5:8642"), "http://10.0.0.5:8642")

    def test_trailing_slash_stripped(self):
        self.assertEqual(mesh._normalize_url("http://10.0.0.5:8642/"), "http://10.0.0.5:8642")

    def test_https_kept(self):
        self.assertEqual(mesh._normalize_url("https://gw.example"), "https://gw.example")

    def test_empty(self):
        self.assertEqual(mesh._normalize_url("  "), "http:")


class NameRegexTests(unittest.TestCase):
    def test_accepts(self):
        for name in ("a", "peer-1", "peer_1", "0abc"):
            self.assertRegex(name, mesh.NAME_RE.pattern)

    def test_rejects(self):
        for name in ("", "Bad Name", "-peer", "_peer", "peer!", "a" * 65):
            self.assertIsNone(mesh.NAME_RE.fullmatch(name), name)


class ExpandTests(unittest.TestCase):
    def test_slash32_single(self):
        self.assertEqual(mesh._expand("10.0.0.5/32"), ["10.0.0.5"])

    def test_slash30_hosts_only(self):
        self.assertEqual(mesh._expand("10.0.0.0/30"), ["10.0.0.1", "10.0.0.2"])

    def test_slash24(self):
        self.assertEqual(len(mesh._expand("10.0.0.0/24")), 254)

    def test_too_wide_raises(self):
        with self.assertRaises(ValueError):
            mesh._expand("100.64.0.0/10")

    def test_garbage_empty(self):
        self.assertEqual(mesh._expand("not-an-ip"), [])


class ProbeTests(unittest.TestCase):
    def test_keyed_401_fingerprint(self):
        stub = StubServer("keyed")
        try:
            hit = mesh.probe("127.0.0.1", stub.port, timeout=2.0)
            self.assertTrue(hit["hermes"])
            self.assertEqual(hit["auth"], "keyed")
            self.assertEqual(hit["status"], 401)
        finally:
            stub.stop()

    def test_open_200_features_filtered(self):
        stub = StubServer("open")
        try:
            hit = mesh.probe("127.0.0.1", stub.port, timeout=2.0)
            self.assertTrue(hit["hermes"])
            self.assertEqual(hit["auth"], "open")
            self.assertEqual(set(hit["features"]), {"session_chat", "run_events_sse"})
        finally:
            stub.stop()

    def test_non_hermes_http(self):
        stub = StubServer("other")
        try:
            hit = mesh.probe("127.0.0.1", stub.port, timeout=2.0)
            self.assertIsNone(hit["hermes"])
            self.assertEqual(hit["auth"], "other")
        finally:
            stub.stop()

    def test_closed_port_is_none(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertIsNone(mesh.probe("127.0.0.1", port, timeout=1.0))

    def test_tcp_only_blackhole(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def accept_and_close():
            conn, _ = listener.accept()
            conn.close()

        threading.Thread(target=accept_and_close, daemon=True).start()
        try:
            hit = mesh.probe("127.0.0.1", port, timeout=1.0)
            self.assertIsNone(hit["hermes"])
            self.assertEqual(hit["auth"], "tcp-only")
        finally:
            listener.close()

    def test_key_becomes_bearer_header(self):
        stub = StubServer("keyed")
        try:
            mesh.probe("127.0.0.1", stub.port, timeout=2.0, key="secret123")
            self.assertEqual(_StubGatewayHandler.last_headers.get("authorization"),
                             "Bearer secret123")
        finally:
            stub.stop()


class ScanTests(unittest.TestCase):
    def test_scan_hits_stub_and_reports_peers(self):
        stub = StubServer("keyed")
        try:
            with mock.patch.object(mesh, "_mesh_config", return_value={}), \
                 mock.patch.object(mesh, "_peer_list",
                                   return_value=[{"name": "gw", "url": "http://x", "credential": ""}]):
                out = mesh.scan(subnets=["127.0.0.1/32"], ports=[stub.port], timeout=1.0)
            self.assertEqual(out["hosts_probed"], 1)
            self.assertEqual(len(out["hits"]), 1)
            self.assertTrue(out["hits"][0]["hermes"])
            self.assertEqual(out["known_peers"][0]["name"], "gw")
        finally:
            stub.stop()

    def test_too_wide_subnet_refused_and_recorded(self):
        with mock.patch.object(mesh, "_mesh_config", return_value={}), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            out = mesh.scan(subnets=["100.64.0.0/10"], ports=[8642], timeout=0.1)
        self.assertEqual(out["hosts_probed"], 0)
        self.assertEqual(out["hits"], [])
        self.assertEqual(len(out["refused"]), 1)
        self.assertEqual(out["refused"][0]["subnet"], "100.64.0.0/10")
        self.assertIn("spans 4194304", out["refused"][0]["reason"])
        self.assertIn("cap 4096", out["refused"][0]["reason"])

    def test_refused_does_not_stop_the_sweep(self):
        stub = StubServer("keyed")
        try:
            with mock.patch.object(mesh, "_mesh_config", return_value={}), \
                 mock.patch.object(mesh, "_peer_list", return_value=[]):
                out = mesh.scan(subnets=["100.64.0.0/10", "127.0.0.1/32"],
                                ports=[stub.port], timeout=1.0)
        finally:
            stub.stop()
        self.assertEqual(out["hosts_probed"], 1)
        self.assertEqual(len(out["hits"]), 1)
        self.assertEqual(len(out["refused"]), 1)
        self.assertEqual(out["refused"][0]["subnet"], "100.64.0.0/10")


class ScanConfigTests(unittest.TestCase):
    """scan()'s defaults come from the mesh_node.* config; tool arguments win."""

    def _spy(self):
        calls = []

        def fake_probe(host, port, timeout, **kwargs):
            calls.append((host, port, timeout))
            return None

        return calls, fake_probe

    def test_timeout_from_config(self):
        calls, fake = self._spy()
        with mock.patch.object(mesh, "_mesh_config", return_value={"timeout": "0.05"}), \
             mock.patch.object(mesh, "probe", side_effect=fake), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            mesh.scan(subnets=["127.0.0.1/32"], ports=[1])
        self.assertEqual(calls, [("127.0.0.1", 1, 0.05)])

    def test_timeout_arg_wins_over_config(self):
        calls, fake = self._spy()
        with mock.patch.object(mesh, "_mesh_config", return_value={"timeout": "0.05"}), \
             mock.patch.object(mesh, "probe", side_effect=fake), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            mesh.scan(subnets=["127.0.0.1/32"], ports=[1], timeout=2.0)
        self.assertEqual(calls[0][2], 2.0)

    def test_timeout_garbage_config_falls_back(self):
        calls, fake = self._spy()
        with mock.patch.object(mesh, "_mesh_config", return_value={"timeout": "abc"}), \
             mock.patch.object(mesh, "probe", side_effect=fake), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            mesh.scan(subnets=["127.0.0.1/32"], ports=[1])
        self.assertEqual(calls[0][2], mesh.DEFAULT_TIMEOUT_S)

    def test_handler_timeout_from_config(self):
        calls, fake = self._spy()
        with mock.patch.object(mesh, "_mesh_config", return_value={"timeout": "0.05"}), \
             mock.patch.object(mesh, "probe", side_effect=fake), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            raw = mesh._scan_handler({"subnets": ["127.0.0.1/32"], "ports": [1]})
        out = json.loads(raw)
        self.assertEqual(out["hosts_probed"], 1)
        self.assertEqual(calls[0][2], 0.05)


class MeshConfigTests(unittest.TestCase):
    def _write(self, tmp, text):
        path = os.path.join(tmp, "config.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _cfg(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            self._write(tmp, text)
            with mock.patch.object(mesh, "_hermes_home", return_value=tmp):
                return mesh._mesh_config()

    def test_inline_list_and_timeout(self):
        cfg = self._cfg("other: 1\nmesh_node:\n  subnets: [10.0.0.0/24, 10.1.0.0/24]\n"
                        "  timeout: 2.5\n")
        self.assertEqual(cfg["subnets"], ["10.0.0.0/24", "10.1.0.0/24"])
        self.assertEqual(cfg["timeout"], "2.5")

    def test_block_list_subnets(self):
        cfg = self._cfg("other: 1\nmesh_node:\n  subnets:\n    - 10.0.0.0/24\n    - 10.1.0.0/24\n"
                        "  timeout: 2.5\n")
        self.assertEqual(cfg["subnets"], ["10.0.0.0/24", "10.1.0.0/24"])
        self.assertEqual(cfg["timeout"], "2.5")

    def test_block_list_ports(self):
        cfg = self._cfg("mesh_node:\n  ports:\n    - 8642\n    - 9000\n")
        self.assertEqual(cfg["ports"], ["8642", "9000"])

    def test_flow_list_ports_parsed(self):
        cfg = self._cfg("mesh_node:\n  ports: [8642]\n  timeout: 1.0\n")
        self.assertEqual(cfg["ports"], ["8642"])

    def test_quoted_block_items(self):
        cfg = self._cfg("mesh_node:\n  subnets:\n    - '10.0.0.0/24'\n    - \"10.1.0.0/24\"\n")
        self.assertEqual(cfg["subnets"], ["10.0.0.0/24", "10.1.0.0/24"])

    def test_empty_keys_dropped(self):
        self.assertEqual(self._cfg("mesh_node:\n  subnets:\n  ports: []\n"), {})

    def test_missing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(mesh, "_hermes_home", return_value=tmp):
                self.assertEqual(mesh._mesh_config(), {})


class PeerListTests(unittest.TestCase):
    def test_parses_rows(self):
        raw = ("NAME       URL                        [CREDENTIAL]\n"
               "gateway-a  http://10.0.0.5:8642       [key set]\n"
               "gateway-b  http://10.0.0.6:8642       [none]\n")
        with mock.patch.object(mesh.subprocess, "run",
                               return_value=mock.Mock(stdout=raw, returncode=0)):
            peers = mesh._peer_list()
        self.assertEqual([p["name"] for p in peers], ["gateway-a", "gateway-b"])
        self.assertEqual(peers[0]["credential"], "key set")


class LocalSubnetsTests(unittest.TestCase):
    def test_parses_ip_output(self):
        raw = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
               "2: eth0    inet 10.1.2.3/24 metric 100 eth0\n")
        with mock.patch.object(mesh.subprocess, "run",
                               return_value=mock.Mock(stdout=raw, returncode=0)):
            self.assertEqual(mesh.local_subnets(), ["10.1.2.0/24"])

    def test_fallback_gethostbyname(self):
        def boom(*args, **kwargs):
            raise OSError("no ip command")
        with mock.patch.object(mesh.subprocess, "run", side_effect=boom), \
             mock.patch.object(mesh.socket, "gethostbyname", return_value="10.9.8.7"):
            self.assertEqual(mesh.local_subnets(), ["10.9.8.0/24"])


class ConnectTests(unittest.TestCase):
    def test_bad_name(self):
        out = mesh.connect("Bad Name", "http://10.0.0.5:8642")
        self.assertFalse(out["ok"])
        self.assertIn("name", out["error"])

    def test_precheck_failure(self):
        with mock.patch.object(mesh, "probe", return_value={"hermes": None, "auth": "other"}):
            out = mesh.connect("peer-a", "http://10.0.0.5:8642")
        self.assertFalse(out["ok"])
        self.assertEqual(out["stage"], "pre-check")

    def test_no_answer(self):
        with mock.patch.object(mesh, "probe", return_value=None):
            out = mesh.connect("peer-a", "10.0.0.5:8642")
        self.assertEqual(out["stage"], "pre-check")
        self.assertEqual(out["url"], "http://10.0.0.5:8642")

    def test_no_answer_names_the_probed_host_port(self):
        with mock.patch.object(mesh, "probe", return_value=None):
            out = mesh.connect("peer-a", "10.0.0.5:9999")
        self.assertIn("10.0.0.5:9999", out["error"])

    def test_register_key_set(self):
        proc = mock.Mock(returncode=0)
        with mock.patch.object(mesh, "probe", return_value={"hermes": True, "auth": "keyed"}), \
             mock.patch.object(mesh.subprocess, "run", return_value=proc) as run, \
             mock.patch.object(mesh, "_peer_list",
                               return_value=[{"name": "peer-a", "url": "http://10.0.0.5:8642",
                                              "credential": "key set"}]):
            out = mesh.connect("peer-a", "10.0.0.5:8642")
        self.assertTrue(out["ok"])
        self.assertTrue(out["key_set"])
        self.assertNotIn("operator_step", out)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[:4], ["hermes", "peer", "add", "peer-a"])
        self.assertIn("--url", cmd)
        self.assertNotIn("--key", cmd)  # keys never ride the command line

    def test_register_key_missing_offers_operator_step(self):
        with mock.patch.object(mesh, "probe", return_value={"hermes": True, "auth": "open"}), \
             mock.patch.object(mesh.subprocess, "run", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            out = mesh.connect("peer-a", "10.0.0.5:8642")
        self.assertTrue(out["ok"])
        self.assertFalse(out["key_set"])
        self.assertIn("hermes peer add peer-a --url http://10.0.0.5:8642 --key <key>",
                      out["operator_step"])


class ChatTests(unittest.TestCase):
    def test_peers_action_lists(self):
        with mock.patch.object(mesh, "_peer_list", return_value=[{"name": "gw"}]):
            out = mesh.chat(action="peers")
        self.assertTrue(out["ok"])
        self.assertEqual(out["peers"], [{"name": "gw"}])

    def test_join_no_peers(self):
        with mock.patch.object(mesh, "_peer_list", return_value=[]):
            out = mesh.chat(action="join")
        self.assertFalse(out["ok"])
        self.assertIn("no peers", out["error"])

    def test_join_dms_each_peer(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout="sent", stderr="")

        with mock.patch.object(mesh, "_peer_list",
                               return_value=[{"name": "peer-a"}, {"name": "peer-b"}]), \
             mock.patch.object(mesh.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(mesh.socket, "gethostname", return_value="host-1"):
            out = mesh.chat(action="join")
        self.assertTrue(out["ok"])
        self.assertEqual([c[3] for c in calls], ["peer-a", "peer-b"])
        self.assertTrue(calls[0][4].startswith("Mesh join from"))
        self.assertNotIn("--key", calls[0])

    def test_join_custom_message(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout="sent", stderr="")

        with mock.patch.object(mesh, "_peer_list", return_value=[{"name": "peer-a"}]), \
             mock.patch.object(mesh.subprocess, "run", side_effect=fake_run):
            mesh.chat(action="join", peer="peer-a", message="custom hello")
        self.assertEqual(calls[0][4], "custom hello")


class VersionTests(unittest.TestCase):
    def test_matches_manifest(self):
        manifest = (Path(__file__).resolve().parent.parent / "plugin.yaml").read_text(encoding="utf-8")
        m = re.search(r"^version:\s*(\S+)", manifest, re.MULTILINE)
        self.assertIsNotNone(m)
        self.assertEqual(mesh.MESH_VERSION, m.group(1))

    def test_join_template_carries_version(self):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return mock.Mock(returncode=0, stdout="sent", stderr="")

        with mock.patch.object(mesh, "_peer_list", return_value=[{"name": "peer-a"}]), \
             mock.patch.object(mesh.subprocess, "run", side_effect=fake_run):
            mesh.chat(action="join", peer="peer-a")
        self.assertIn(mesh.MESH_VERSION, calls[0][4])


class HandlerEnvelopeTests(unittest.TestCase):
    def test_scan_handler_bad_subnet_survives(self):
        # _expand raises inside scan's target loop; the refusal is recorded, not swallowed
        with mock.patch.object(mesh, "_mesh_config", return_value={}), \
             mock.patch.object(mesh, "_peer_list", return_value=[]):
            raw = mesh._scan_handler({"subnets": ["100.64.0.0/10"]})
        out = json.loads(raw)
        self.assertIn("hits", out)  # either it scanned or reported; not a crash
        self.assertEqual(out["refused"][0]["subnet"], "100.64.0.0/10")


if __name__ == "__main__":
    unittest.main()