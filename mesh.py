"""mesh-node: LAN/tailnet gateway discovery, autonomous peer connect, mesh chat join.

The update to the Mesh-Node idea: nodes are compute + communicate, and the stock Hermes
``api_server`` platform IS the mesh transport. This plugin gives an agent the workflow:

1. ``mesh_scan``   — sweep subnets for Hermes gateways (fingerprinted by their own
                     ``/v1/capabilities`` answer: a keyed gateway's 401 ``gateway_auth_error``
                     proves it is Hermes without any credential).
2. ``mesh_connect`` — register a discovered gateway as a peer by URL (``hermes peer add``);
                     the operator stores its key with Hermes's own command, outside the chat.
3. ``mesh_chat``    — the join handshake: a ``hermes peer dm`` to each connected peer, and
                     the hosted-room bootstrap path for real group chats.

Config: ``mesh_node.*`` in ``config.yaml`` sets the scan defaults — ``subnets``, ``ports``,
``timeout``, as scalars or block/flow YAML lists. Tool arguments win; the config only fills
what the caller leaves out.

Stdlib only; no Hermes imports (public-plugin-API rule). Shells out to the ``hermes`` CLI
for peer registration, exactly like a human would.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional

MESH_VERSION = "0.1.1"  # single source; VersionTests guards it against plugin.yaml
DEFAULT_PORTS = (8642,)
MAX_SUBNET_HOSTS = 4096
DEFAULT_TIMEOUT_S = 1.2
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


# ── discovery ────────────────────────────────────────────────────────────────


def _hermes_home() -> str:
    return os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")


def local_subnets() -> list[str]:
    """/24s of this machine's global IPv4 addresses (best effort)."""
    out: list[str] = []
    try:
        raw = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"],
                             capture_output=True, text=True, timeout=5).stdout
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) >= 4 and "/" in parts[3]:
                addr, prefix = parts[3].split("/", 1)
                net = ipaddress.ip_network(f"{addr}/{prefix}", strict=False)
                if net.prefixlen >= 24:
                    cand = f"{ipaddress.ip_network(f'{addr}/24', strict=False).network_address}/24"
                    if cand not in out:
                        out.append(cand)
    except Exception:
        pass
    if not out:
        try:
            ip = socket.gethostbyname(socket.gethostname())
            if ip and not ip.startswith("127."):
                out.append(f"{ipaddress.ip_network(f'{ip}/24', strict=False).network_address}/24")
        except Exception:
            pass
    return out


def _expand(spec: str) -> list[str]:
    spec = spec.strip()
    try:
        net = ipaddress.ip_network(spec, strict=False)
    except ValueError:
        return []
    if net.num_addresses > MAX_SUBNET_HOSTS:
        raise ValueError(f"subnet {spec} spans {net.num_addresses} addresses "
                         f"(cap {MAX_SUBNET_HOSTS}); name it narrower")
    return [str(h) for h in net.hosts()] if net.num_addresses > 2 else [str(h) for h in net]


def probe(host: str, port: int, timeout: float = DEFAULT_TIMEOUT_S,
          key: str = "") -> Optional[dict]:
    """Fingerprint one host:port. None when nothing answers TCP at all."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    req = urllib.request.Request(f"http://{host}:{port}/v1/capabilities", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout + 1) as resp:
            body = json.loads(resp.read())
            return {"host": host, "port": port, "hermes": True, "auth": "open",
                    "status": resp.status,
                    "features": {k: v for k, v in (body.get("features") or {}).items()
                                 if k in ("session_chat", "run_status", "run_events_sse")}}
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read(512)).get("error", {})
        except Exception:
            err = {}
        if err.get("type") == "gateway_auth_error" or exc.code in (401, 403):
            return {"host": host, "port": port, "hermes": True, "auth": "keyed",
                    "status": exc.code, "error_type": err.get("type", "unknown")}
        return {"host": host, "port": port, "hermes": None, "auth": "other", "status": exc.code}
    except Exception as exc:
        return {"host": host, "port": port, "hermes": None, "auth": "tcp-only", "note": str(exc)[:80]}


def scan(subnets: Optional[list[str]] = None, ports: Optional[list[int]] = None,
         timeout: Optional[float] = None) -> dict:
    cfg = _mesh_config()
    subnets = subnets or cfg.get("subnets") or local_subnets()
    ports = [int(p) for p in (ports or cfg.get("ports") or DEFAULT_PORTS)]
    if timeout is None:
        timeout = _config_timeout(cfg)
    targets = []
    refused: list[dict] = []
    for spec in subnets:
        try:
            targets.extend((host, port) for host in _expand(spec) for port in ports)
        except ValueError as exc:
            refused.append({"subnet": spec, "reason": str(exc)})
    hits: list[dict] = []
    with ThreadPoolExecutor(max_workers=64) as pool:
        for hit in pool.map(lambda t: probe(t[0], t[1], timeout), targets):
            if hit:
                hits.append(hit)
    return {"subnets": subnets, "ports": ports, "hosts_probed": len({t[0] for t in targets}),
            "refused": refused,
            "hits": sorted(hits, key=lambda h: (h["host"], h["port"])),
            "known_peers": _peer_list()}


def _config_timeout(cfg: dict) -> float:
    """``mesh_node.timeout`` as a float; missing or garbage falls back to the default."""
    raw = cfg.get("timeout")
    try:
        return float(raw) if raw not in (None, "") else DEFAULT_TIMEOUT_S
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_S


def _mesh_config() -> dict:
    """mesh_node.* settings from config.yaml — best effort, plain reads (the host owns
    writes). Values parse from scalars (``timeout: 2.5``), flow lists
    (``subnets: [a, b]``) and block lists (``subnets:`` followed by ``- item`` lines).
    A key left empty with no items under it is dropped, not stored as an empty value."""
    path = os.path.join(_hermes_home(), "config.yaml")
    try:
        text = open(path, encoding="utf-8").read()
    except OSError:
        return {}
    section = re.search(r"^mesh_node:\n((?:[ \t]+.*\n?)*)", text, re.MULTILINE)
    if not section:
        return {}
    out: dict[str, Any] = {}
    last: Optional[str] = None
    for line in section.group(1).splitlines():
        item = re.match(r"\s+-\s*(.+?)\s*$", line)
        if item and last is not None:
            bucket = out.get(last)
            if not isinstance(bucket, list):
                bucket = []
                out[last] = bucket
            bucket.append(item.group(1).strip().strip("'\""))
            continue
        m = re.match(r"\s+([a-z_]+):\s*(.*)", line)
        if not m:
            continue
        key, value = m.group(1), m.group(2).strip()
        last = key
        if value == "":
            out.setdefault(key, [])  # a block list may follow; dropped if it never does
        elif value.startswith("[") and value.endswith("]"):
            out[key] = [v.strip().strip("'\"") for v in value[1:-1].split(",") if v.strip()]
        else:
            out[key] = value.strip("'\"")
    return {k: v for k, v in out.items() if v != []}


def _peer_list() -> list[dict]:
    """``hermes peer list`` rows, parsed."""
    try:
        raw = subprocess.run(["hermes", "peer", "list"], capture_output=True, text=True, timeout=15).stdout
    except Exception:
        return []
    peers = []
    for line in raw.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)(?:\s+\[(.+)\])?", line.strip())
        if m and not line.lower().startswith(("name", "peer")):
            peers.append({"name": m.group(1), "url": m.group(2),
                          "credential": (m.group(3) or "").split("—")[0].strip()})
    return peers


# ── connect ──────────────────────────────────────────────────────────────────


def _normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"http://{url}"
    return url.rstrip("/")


def connect(name: str, url: str, timeout: float = 6.0) -> dict:
    """Confirm the URL is a Hermes gateway, then register it as a peer by URL only.

    The peer's key never passes through this tool: it would land in the tool call, the chat
    transcript and the process list. The operator stores it with Hermes's own command, in a
    terminal, and the first ``hermes peer dm`` is the keyed check.
    """
    if not NAME_RE.match(name or ""):
        return {"ok": False, "error": f"name '{name}' must match {NAME_RE.pattern}"}
    url = _normalize_url(url)
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    hit = probe(host, port, timeout)
    if not hit or not hit.get("hermes"):
        return {"ok": False, "stage": "pre-check", "url": url,
                "error": f"no Hermes gateway answered at {host}:{port}"}
    proc = subprocess.run(["hermes", "peer", "add", name, "--url", url],
                          capture_output=True, text=True, timeout=30)
    row = next((p for p in _peer_list() if p["name"] == name), {})
    key_set = row.get("credential", "").lower() == "key set"
    out = {"ok": proc.returncode == 0, "stage": "registered", "name": name, "url": url,
           "gateway_auth": hit.get("auth"), "key_set": key_set}
    if not key_set:
        out["operator_step"] = (f"The operator stores this peer's API_SERVER_KEY in a terminal: "
                                f"hermes peer add {name} --url {url} --key <key>")
    return out


# ── mesh chat ────────────────────────────────────────────────────────────────


JOIN_TEMPLATE = ("Mesh join from 🤖 {sender} on {machine}: this gateway runs mesh-node "
                 "{version} and found yours on a scan. Answer with your gateway's name and "
                 "the URL it answers on. Keys travel between the operators directly, outside "
                 "this chat.")


def chat(action: str = "join", peer: str = "", message: str = "", sender: str = "") -> dict:
    """"join" DMs a join request to one peer (or every connected peer); "peers" just lists."""
    if action == "peers":
        return {"ok": True, "peers": _peer_list()}
    peers = [p["name"] for p in _peer_list()]
    if peer:
        peers = [peer]
    if not peers:
        return {"ok": False, "error": "no peers registered; run mesh_scan + mesh_connect first"}
    sender = sender or socket.gethostname()
    results = []
    for name in peers:
        body = message or JOIN_TEMPLATE.format(sender=sender, machine=socket.gethostname(),
                                               version=MESH_VERSION)
        proc = subprocess.run(["hermes", "peer", "dm", name, body],
                              capture_output=True, text=True, timeout=180)
        results.append({"peer": name, "ok": proc.returncode == 0,
                        "reply": (proc.stdout or proc.stderr).strip()[:400]})
    return {"ok": all(r["ok"] for r in results), "joined": results}


# ── tool schemas + handlers ──────────────────────────────────────────────────

SCAN_SCHEMA = {
    "name": "mesh_scan",
    "description": "Sweep local subnets/tailnet for Hermes gateways and list known peers. "
                   "Fingerprints via /v1/capabilities: a keyed gateway's 401 gateway_auth_error "
                   "proves it is Hermes without a credential. Subnets over the 4096-address cap "
                   "are refused and listed in the result's refused field instead of vanishing. "
                   "Omitted arguments fall back to the mesh_node.* config (subnets, ports, "
                   "timeout).",
    "parameters": {
        "type": "object",
        "properties": {
            "subnets": {"type": "array", "items": {"type": "string"},
                        "description": "CIDRs or bare /24 prefixes (e.g. ['192.168.1.0/24', '100.64.0.0/24']); "
                                       "default: mesh_node.subnets config, else this machine's /24s"},
            "ports": {"type": "array", "items": {"type": "integer"},
                      "description": "gateway ports to probe (default 8642)"},
            "timeout": {"type": "number", "description": "per-probe TCP timeout seconds (default 1.2)"},
        },
    },
}

CONNECT_SCHEMA = {
    "name": "mesh_connect",
    "description": "Register a discovered Hermes gateway as a peer: unkeyed fingerprint "
                   "check, then hermes peer add with the URL only. The result says whether the "
                   "operator has stored the peer's key; the operator stores it in a terminal.",
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "peer label, ^[a-z0-9][a-z0-9_-]{0,63}$"},
            "url": {"type": "string", "description": "gateway base URL, e.g. http://<tailnet-ip>:8642"},
        },
        "required": ["name", "url"],
    },
}

CHAT_SCHEMA = {
    "name": "mesh_chat",
    "description": "Mesh chat join handshake: DM a join request to one or every connected peer "
                   "via hermes peer dm. action 'peers' just lists.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["join", "peers"], "description": "default join"},
            "peer": {"type": "string", "description": "one peer name (default: every peer)"},
            "message": {"type": "string", "description": "custom join message (default: template)"},
        },
    },
}


def _scan_handler(args, **kwargs):
    try:
        timeout = args.get("timeout")
        return json.dumps(scan(args.get("subnets"), args.get("ports"),
                               float(timeout) if timeout not in (None, "") else None))
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)[:200]})


def _connect_handler(args, **kwargs):
    try:
        return json.dumps(connect(str(args.get("name") or ""), str(args.get("url") or "")))
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)[:200]})


def _chat_handler(args, **kwargs):
    try:
        return json.dumps(chat(str(args.get("action") or "join"), str(args.get("peer") or ""),
                               str(args.get("message") or "")))
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)[:200]})