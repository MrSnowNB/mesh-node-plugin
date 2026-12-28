"""mesh discover: find the trusted machines on this network and keep them in Hermes's machine list.

A machine is its Hermes install id. An address is only ever something observed just now, and it is
stored in exactly one place: ``~/.ssh/hermes_mesh_config``, which this file generates. The machine
list (``gateway-connections.json``) dials ``hermes-<id>``, so a new address changes nothing there.

``<root>/mesh/machines.json`` says who is trusted, and holds no address::

    {"machines": [{"id": "<install_id>", "name": "gpu-box", "user": "me", "port": 22,
                   "host_key": "ssh-ed25519 AAAA..."}]}

``port`` is where that machine's own OpenSSH listens. Tailscale SSH is never used: it ignores keys.

    mesh_discover.py          show trusted machines, and Hermes machines that are not trusted
    mesh_discover.py once     one pass
    mesh_discover.py watch    a pass every 30 seconds, and announce this machine on the LAN

Finding a machine never grants trust, an unknown machine is never added, and none is ever removed.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ID_RE = re.compile(r"^[0-9a-f]{32}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
ADDRESS_RE = re.compile(r"^[0-9]{1,3}(\.[0-9]{1,3}){3}$")
KEY_RE = re.compile(r"^ssh-ed25519 [A-Za-z0-9+/=]{40,100}$")
SERVICE = "_hermes._tcp"
IDENTITY = "~/.ssh/id_hermes_mesh"
TICK_S = 30


def root() -> Path:
    home = (os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")).rstrip("/")
    return Path(home.rsplit("/profiles/", 1)[0] if "/profiles/" in home else home)


def ssh_dir() -> Path:
    return Path.home() / ".ssh"


def alias(machine_id: str) -> str:
    return f"hermes-{machine_id[:12]}"


def my_id() -> str:
    return (root() / "install_id").read_text(encoding="utf-8").strip()


def trusted() -> list[dict]:
    """The machines this one may add, without itself. A bad entry stops the pass: it is trust data."""
    machines = json.loads((root() / "mesh" / "machines.json").read_text(encoding="utf-8"))["machines"]
    for m in machines:
        if not (ID_RE.fullmatch(str(m.get("id"))) and NAME_RE.fullmatch(str(m.get("name")))
                and USER_RE.fullmatch(str(m.get("user"))) and KEY_RE.fullmatch(str(m.get("host_key")))
                and isinstance(m.get("port"), int) and 0 < m["port"] < 65536):
            raise ValueError(f"machines.json: bad entry {m.get('name')!r}")
    return [m for m in machines if m["id"] != my_id()]


def _run(argv: list[str], timeout: float) -> str:
    """Output of a command, including what a command that never exits said before the timeout."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=timeout)
        return done.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        return (exc.stdout or b"").decode("utf-8", "replace")
    except OSError:
        return ""


# Finding: addresses worth asking. Everything here is a hint; only a host key and a login count.

def _peers(cli: str) -> list[dict]:
    try:
        peers = (json.loads(_run([cli, "status", "--json"], 10)).get("Peer") or {}).values()
    except ValueError:
        return []
    return [p for p in peers if p.get("Online") and p.get("OS") in ("linux", "macOS") and p.get("TailscaleIPs")]


def _tailnet() -> tuple[list[str], list[str]]:
    """Online peers as (their direct private addresses, their tailnet addresses).

    The direct address is the one Tailscale itself found. It reaches a machine on a neighbouring
    subnet, where LAN announcements do not go, and one whose tailnet ports an access rule closes."""
    cli = shutil.which("tailscale") or "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    peers = _peers(cli)
    idle = [p["TailscaleIPs"][0] for p in peers if not p.get("CurAddr")]
    if idle:  # an idle peer has no direct address until something talks to it
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda ip: _run([cli, "ping", "-c", "1", "--timeout", "2s", ip], 4), idle))
        peers = _peers(cli)
    direct = [str(p.get("CurAddr") or "").rsplit(":", 1)[0] for p in peers]
    return ([ip for ip in direct if ADDRESS_RE.fullmatch(ip) and ipaddress.ip_address(ip).is_private],
            [ip for p in peers for ip in p["TailscaleIPs"] if ADDRESS_RE.fullmatch(ip)])


def _lan() -> list[tuple[str, int]]:
    found = []
    if shutil.which("avahi-browse"):
        for line in _run(["avahi-browse", "-rtpk", SERVICE], 6).splitlines():
            part = line.split(";")
            if part[0] == "=" and len(part) > 8 and ADDRESS_RE.fullmatch(part[7]) and part[8].isdigit():
                found.append((part[7], int(part[8])))
    elif shutil.which("dns-sd"):
        for port, host in re.findall(r"SRV\s+\d+ \d+ (\d+) (\S+?)\.? ;", _run(["dns-sd", "-Z", SERVICE, "local"], 3)):
            try:
                found += [(info[4][0], int(port)) for info in socket.getaddrinfo(host, int(port), socket.AF_INET, socket.SOCK_STREAM)]
            except OSError:
                pass
    return found


def candidates(machines: list[dict]) -> list[tuple[str, int]]:
    """LAN first, then tailnet, without repeats."""
    ports = sorted({m["port"] for m in machines})
    direct, tailnet = _tailnet()
    return list(dict.fromkeys([*_lan(), *((ip, port) for ip in [*direct, *tailnet] for port in ports)]))


def host_key(address: str, port: int) -> str:
    """The OpenSSH host key answering there, or ''. Tailscale SSH counts as no answer."""
    out = _run(["ssh-keyscan", "-T", "4", "-t", "ed25519", "-p", str(port), address], 6)
    found = re.search(r"ssh-ed25519 [A-Za-z0-9+/=]+", out)
    return found[0] if found and "SSH-2.0-Tailscale" not in out else ""


# Routes: the generated ssh config, the only place an address is kept.

def routes() -> dict[str, tuple[str, int]]:
    try:
        text = (ssh_dir() / "hermes_mesh_config").read_text(encoding="utf-8")
    except OSError:
        return {}
    return {name: (address, int(port)) for name, address, port in
            re.findall(r"^Host (\S+)\n  HostName (\S+)\n  Port (\d+)$", text, re.M)}


def _block(m: dict, address: str, port: int) -> str:
    return (f"Host {alias(m['id'])}\n  HostName {address}\n  Port {port}\n  User {m['user']}\n"
            f"  IdentityFile {IDENTITY}\n  IdentitiesOnly yes\n  HostKeyAlias {alias(m['id'])}\n"
            f"  HostKeyAlgorithms ssh-ed25519\n  UserKnownHostsFile {root() / 'mesh' / 'known_hosts'}\n")


def _write(path: Path, text: str) -> bool:
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True


def _save_routes(machines: list[dict], current: dict[str, tuple[str, int]]) -> None:
    _write(root() / "mesh" / "known_hosts", "".join(f"{alias(m['id'])} {m['host_key']}\n" for m in machines))
    _write(ssh_dir() / "hermes_mesh_config",
           "# Generated by mesh discover. The only place a machine's address is stored.\n\n"
           + "\n".join(_block(m, *current[alias(m["id"])]) for m in machines if alias(m["id"]) in current))
    config = ssh_dir() / "config"
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    if "Include hermes_mesh_config" not in text:
        _write(config, "Include hermes_mesh_config\n\n" + text)


def login_id(m: dict, address: str, port: int) -> str:
    """Log in with the mesh key and return the install id the machine reports."""
    out = _run(["ssh", "-F", "/dev/null", "-T", "-p", str(port), "-i", os.path.expanduser(IDENTITY),
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
                "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
                "-o", f"HostKeyAlias={alias(m['id'])}", "-o", f"UserKnownHostsFile={root() / 'mesh' / 'known_hosts'}",
                f"{m['user']}@{address}", "echo mesh-id=$(cat ~/.hermes/install_id)"], 12)
    found = re.search(r"mesh-id=([0-9a-f]{32})", out)
    return found[1] if found else ""


# Listing: Hermes's own store. Desktop follows it and lists the machine's agents.

def _store():
    try:
        from hermes_cli import gateway_connections
    except ImportError:
        sys.path.insert(0, str(root() / "hermes-agent"))
        from hermes_cli import gateway_connections
    return gateway_connections


def list_machine(m: dict) -> bool:
    """Put the machine in the list under its name. A row that already reaches it is kept and re-pointed."""
    store, name = _store(), alias(m["id"])
    rows = [c for c in store.read_registry()["connections"] if c.get("kind") == "ssh"]
    if any(c.get("host") == name for c in rows):
        return False
    same = next((c for c in rows if ADDRESS_RE.fullmatch(str(c.get("host")))
                 and _any_key(c["host"], int(c.get("port") or 22)) == m["host_key"]), None)
    row = {"kind": "ssh", "label": same["label"] if same else m["name"], "host": name, "user": m["user"],
           "port": 22, "keyPath": ""}
    store.save_connection({**row, "id": same["id"]} if same else row)
    return True


def _any_key(address: str, port: int) -> str:
    found = re.search(r"ssh-ed25519 [A-Za-z0-9+/=]+", _run(
        ["ssh-keyscan", "-T", "4", "-t", "ed25519", "-p", str(port), address], 6))
    return found[0] if found else ""


def once() -> list[str]:
    """One pass. Returns what changed; a pass with nothing new returns [] and writes nothing."""
    with open(root() / "mesh" / "discover.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        machines, lines = trusted(), []
        known = routes()
        current = {alias(m["id"]): known[alias(m["id"])] for m in machines if alias(m["id"]) in known}
        _save_routes(machines, current)
        with ThreadPoolExecutor(16) as pool:
            keys = dict(zip(current, pool.map(lambda route: host_key(*route), current.values())))
            lost = [m for m in machines if keys.get(alias(m["id"])) != m["host_key"]]
            spots = candidates(machines) if lost else []
            answers = list(zip(spots, pool.map(lambda spot: host_key(*spot), spots)))
        for m in lost:
            for spot, key in answers:
                if key == m["host_key"] and login_id(m, *spot) == m["id"]:
                    if current.get(alias(m["id"])) != spot:
                        current[alias(m["id"])] = spot
                        lines.append(f"{m['name']}: now at {spot[0]}:{spot[1]}")
                    break
        _save_routes(machines, current)
        for m in machines:
            if alias(m["id"]) in current:
                try:
                    if list_machine(m):
                        lines.append(f"{m['name']}: added to the machine list")
                except Exception as exc:
                    lines.append(f"{m['name']}: not listed: {str(exc)[:200]}")
        return lines


def nearby() -> str:
    machines, known = trusted(), routes()
    spots = candidates(machines)
    with ThreadPoolExecutor(16) as pool:
        answers = list(zip(spots, pool.map(lambda spot: host_key(*spot), spots)))
    lines = []
    for m in machines:
        route = known.get(alias(m["id"]))
        up = bool(route) and host_key(*route) == m["host_key"]
        lines.append(f"{m['name']}: " + (f"online at {route[0]}:{route[1]}" if up else "offline" if route else "not found yet"))
    ours = {m["host_key"] for m in machines}
    strangers = sorted({f"{spot[0]}:{spot[1]}" for spot, key in answers if key and key not in ours}
                       - {f"{a}:{p}" for a, p in _own_addresses(spots)})
    lines += [f"{where}: an SSH machine, not trusted" for where in strangers]
    return "\n".join(lines) or "no trusted machines yet"


def _own_addresses(spots: list[tuple[str, int]]) -> list[tuple[str, int]]:
    """This machine hears its own announcement."""
    own = []
    for address, port in spots:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.bind((address, 0))
                own.append((address, port))
            except OSError:
                pass
    return own


def _announce() -> subprocess.Popen | None:
    machines = json.loads((root() / "mesh" / "machines.json").read_text(encoding="utf-8"))["machines"]
    port = next((str(m["port"]) for m in machines if m["id"] == my_id()), None)
    name = alias(my_id())
    if port and shutil.which("avahi-publish"):
        argv = ["avahi-publish", "-s", name, SERVICE, port]
    elif port and shutil.which("dns-sd"):
        argv = ["dns-sd", "-R", name, SERVICE, "local", port]
    else:
        return None
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def watch() -> None:
    speaker, said = None, []
    try:
        while True:
            try:
                if speaker is None or speaker.poll() is not None:
                    speaker = _announce()
                lines = once()
            except Exception as exc:  # keep watching: the network or the store may be changing
                lines = [f"mesh discover: {str(exc)[:300]}"]
            if lines and lines != said:
                print("\n".join(lines), flush=True)
            said = lines
            time.sleep(TICK_S)
    finally:
        if speaker:
            speaker.terminate()


if __name__ == "__main__":
    command = sys.argv[1:]
    if command == ["watch"]:
        import signal
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        watch()
    elif command == ["once"]:
        print("\n".join(once()) or "nothing changed")
    elif command in ([], ["nearby"]):
        print(nearby())
    else:
        sys.exit("usage: mesh_discover.py [nearby | once | watch]")
