"""Link type ``openssh``: carries the chat ports over one OpenSSH connection.

A link type is a file named ``link_<type>.py`` beside this one. It must provide:

    up(state, name, link, spec) -> str     connect; '' or the reason it failed
    down(state, name, link) -> None        disconnect; harmless when already down
    check(state, name, link) -> bool       is it connected now

and may provide ``validate(link, spec)`` (raise ValueError), ``answers(spec) -> bool`` and
``key(state, name, link) -> list[str]`` (what to set up on the far machine).

``state`` is a private directory, ``spec`` is the channel (``{"type": ..., "address": ...}``).
Its whole job is to carry ``link["local"]`` and ``link["remote"]`` between the two machines'
127.0.0.1 ports, encrypted, and only to the machine it is meant for.
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
import time
from pathlib import Path

USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}$")
SSH_TIMEOUT_S = 25


def _host_port(address: str) -> tuple[str, int]:
    if address.count(":") == 1:
        host, port = address.split(":")
        return host, int(port) if port.isdigit() else 0
    return address, 22


def validate(link: dict, spec: dict) -> None:
    if not USER_RE.fullmatch(str(link.get("user", ""))):
        raise ValueError("user is missing or invalid")
    if not str(link.get("identity", "")).strip():
        raise ValueError("identity is required, or ssh may use a key that opens a shell")
    address = str(spec.get("address", ""))
    if not HOST_RE.fullmatch(address) or not 0 < _host_port(address)[1] < 65536:
        raise ValueError(f"bad address {address!r}")


def answers(spec: dict) -> bool:
    try:
        with socket.create_connection(_host_port(spec["address"]), timeout=1.5):
            return True
    except OSError:
        return False


def _banner(spec: dict) -> str:
    """The SSH server's first line, or '' when it cannot be read."""
    try:
        with socket.create_connection(_host_port(spec["address"]), timeout=3) as conn:
            conn.settimeout(3)
            return conn.recv(64).decode("ascii", "replace").strip()
    except OSError:
        return ""


def _socket(state: Path, name: str) -> str:
    return str(state / f"{name}.sock")


def _run(state: Path, name: str, argv: list[str]) -> tuple[int, str]:
    # stderr goes to a file: a backgrounded ssh keeps it open, and a pipe would never reach EOF.
    # One file per link, so one link's ssh output is never read as another's failure.
    with open(state / f"ssh-{name}.log", "w+") as err:
        try:
            code = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=err, timeout=SSH_TIMEOUT_S).returncode
        except subprocess.TimeoutExpired:
            return 124, "timed out"
        except FileNotFoundError:
            return 127, "ssh is not installed"
        err.seek(0)
        lines = [line.strip() for line in err.read().splitlines() if line.strip()]
    return code, lines[-1] if lines else ""


def _login_argv(state: Path, name: str, link: dict, spec: dict) -> list[str]:
    host, port = _host_port(spec["address"])
    argv = ["-p", str(port)]
    for option in ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                   f"UserKnownHostsFile={state / 'known_hosts'}", f"HostKeyAlias={name}",
                   "ExitOnForwardFailure=yes", "ConnectTimeout=8",
                   "ServerAliveInterval=5", "ServerAliveCountMax=3"):
        argv += ["-o", option]
    if link.get("identity"):
        argv += ["-i", os.path.expanduser(link["identity"])]
    return argv + [f"{link['user']}@{host}"]


def dial_argv(state: Path, name: str, link: dict, spec: dict) -> list[str]:
    *login, target_host = _login_argv(state, name, link, spec)
    argv = ["ssh", "-F", "/dev/null", "-f", "-N", "-T", "-M", "-S", _socket(state, name), *login]
    for flag, key in (("-R", "remote"), ("-L", "local")):
        for item in link.get(key, []):
            listen, target = item.split(":")
            argv += [flag, f"127.0.0.1:{listen}:127.0.0.1:{target}"]
    return argv + [target_host]


def up(state: Path, name: str, link: dict, spec: dict) -> str:
    """Connect. A chat port still held by our own dead link is released first."""
    if _banner(spec).startswith("SSH-2.0-Tailscale"):
        # Tailscale SSH authorizes by tailnet identity and ignores authorized_keys, so this key's
        # port limits and forced command would not apply.
        host, port = _host_port(spec["address"])
        return (f"{host}:{port} is Tailscale SSH, which ignores this key's limits; run OpenSSH on "
                f"another port there and give the channel as {host}:<port>")
    why = ""
    for attempt in range(3):
        code, why = _run(state, name, dial_argv(state, name, link, spec))
        if code == 0:
            # Without a claim the far side cannot release this link if it dies, and every channel
            # would then fail on the held port. A link that cannot claim is not up.
            code, why = _run(state, name, ["ssh", "-S", _socket(state, name), name, "claim"])
            if code == 0:
                return ""
            down(state, name, link)
            return (f"claim failed: the far machine did not record this link; ~/.hermes/mesh/mesh-hold.sh "
                    f"must be there (mode 700) and named in the key's command ({why or f'exit {code}'})")
        if "forward" not in why.lower():
            break
        _run(state, name, ["ssh", "-F", "/dev/null", "-T", "-S", "none",
                           *_login_argv(state, name, link, spec), "release"])
        time.sleep(1 + attempt)
    return explain(why, name, spec)


def explain(why: str, name: str, spec: dict) -> str:
    """Say what a failed dial means and what to do next, keeping ssh's own words."""
    host, port = _host_port(spec["address"])
    low = why.lower()
    if "permission denied" in low:
        hint = f"{host} does not accept this link's key: run /mesh key {name} and add that line there"
    elif "host key" in low:
        hint = f"the host key for {name} is not pinned or does not match: run /mesh key {name}"
    elif "connection refused" in low:
        hint = f"no SSH server at {host}:{port}"
    elif any(cause in low for cause in ("timed out", "no route to host", "network is unreachable")):
        hint = f"nothing answers at {host}:{port}; the network, a firewall or a tailnet access rule drops it"
    else:
        return why or "ssh failed"
    return f"{hint} ({why})"


def hold_name(public_key: str) -> str:
    """The far side's name for this key's link. Taken from the key, so two machines that share a
    hostname never share a hold file, and one cannot end the other's link."""
    return "k" + hashlib.sha256(public_key.split()[1].encode()).hexdigest()[:12]


def far_line(link: dict, public_key: str) -> str:
    """The authorized_keys line for the far machine: this link's ports and nothing else.
    Port 9 stands for none: an unprivileged user can never listen on it."""
    listens = [item.split(":")[0] for item in link.get("remote", [])] or ["9"]
    opens = [item.split(":")[1] for item in link.get("local", [])] or ["9"]
    options = ["restrict", "port-forwarding",
               *(f'permitlisten="127.0.0.1:{port}"' for port in listens),
               *(f'permitopen="127.0.0.1:{port}"' for port in opens),
               f'command="$HOME/.hermes/mesh/mesh-hold.sh {hold_name(public_key)}"']
    return ",".join(options) + " " + " ".join(public_key.split()[:3])


def _keygen(argv: list[str]) -> str:
    done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if done.returncode != 0:
        raise ValueError(f"ssh-keygen failed: {(done.stderr or done.stdout).strip()[:200]}")
    return done.stdout


def key(state: Path, name: str, link: dict) -> list[str]:
    """Make the link's key if it is missing, and say what the far machine needs."""
    path = Path(os.path.expanduser(link["identity"]))
    made = not path.exists()
    if made:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _keygen(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"mesh-{name}", "-f", str(path)])
    pub = Path(f"{path}.pub")
    public = pub.read_text().strip() if pub.exists() else _keygen(["ssh-keygen", "-y", "-f", str(path)]).strip()
    pinned = ""
    if (state / "known_hosts").exists():
        found = subprocess.run(["ssh-keygen", "-F", name, "-l", "-f", str(state / "known_hosts")],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        pinned = "; ".join(" ".join(row.split()[1:3]) for row in found.stdout.splitlines()
                           if row.strip() and not row.startswith("#"))
    return [
        f"{name}: key {link['identity']}" + (" (made now)" if made else ""),
        f"On the far machine, as {link['user']}:",
        "  1. copy scripts/mesh-hold.sh to ~/.hermes/mesh/mesh-hold.sh, mode 700",
        "  2. add this line to ~/.ssh/authorized_keys:",
        far_line(link, public),
        f"Host key for {name}: {pinned} (pinned)" if pinned else
        f"Host key for {name}: not pinned. Read it on the far machine (ssh-keygen -lf "
        f"/etc/ssh/ssh_host_ed25519_key.pub), then add it to {state / 'known_hosts'} under the name {name}.",
    ]


def down(state: Path, name: str, link: dict) -> None:
    path = _socket(state, name)
    if not os.path.exists(path):
        return
    _run(state, name, ["ssh", "-S", path, "-O", "exit", name])
    for _ in range(20):
        if not os.path.exists(path):
            return
        time.sleep(0.1)
    os.unlink(path)  # a dead master leaves its socket behind


def check(state: Path, name: str, link: dict) -> bool:
    path = _socket(state, name)
    return os.path.exists(path) and _run(state, name, ["ssh", "-S", path, "-O", "check", name])[0] == 0
