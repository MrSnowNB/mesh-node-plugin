"""Link type ``openssh``: carries the chat ports over one OpenSSH connection.

A link type is a file named ``link_<type>.py`` beside this one. It must provide:

    up(state, name, link, spec) -> str     connect; '' or the reason it failed
    down(state, name, link) -> None        disconnect; harmless when already down
    check(state, name, link) -> bool       is it connected now

and may provide ``validate(link, spec)`` (raise ValueError) and ``answers(spec) -> bool``.

``state`` is a private directory, ``spec`` is the channel (``{"type": ..., "address": ...}``).
Its whole job is to carry ``link["local"]`` and ``link["remote"]`` between the two machines'
127.0.0.1 ports, encrypted, and only to the machine it is meant for.
"""

from __future__ import annotations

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
            return f"claim failed: {why or f'exit {code}'}"
        if "forward" not in why.lower():
            break
        _run(state, name, ["ssh", "-F", "/dev/null", "-T", "-S", "none",
                           *_login_argv(state, name, link, spec), "release"])
        time.sleep(1 + attempt)
    return why or "ssh failed"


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
