"""mesh channel: swap what carries the group chat, like turning a walkie-talkie dial.

A bot's room address never changes: ``http://127.0.0.1:<port>`` on the room home. The home pins
that address when it seats the bot, so changing it would cost a new invite. This module changes
only the SSH connection *behind* the address. A channel is a host address for the same machine:
its LAN IP, its tailnet IP, a WireGuard IP. OpenSSH is the only requirement.

Config, ``<root>/mesh/channels.json``::

    {"links": {"gpu-box": {
        "user": "me", "identity": "~/.ssh/id_mesh_channel",
        "channel": "lan",
        "channels": {"lan": "192.0.2.10", "tailnet": "100.64.0.10"},
        "remote": ["18661:8642"],      # port on the far side -> port here
        "local": []}}}                 # port here -> port on the far side

Host keys live in ``<root>/mesh/known_hosts`` under the link's name, not its address, so every
channel must reach the same machine or SSH refuses it. A host may carry a port: ``192.0.2.10:2222``.

``watch`` (mesh_sync.py) calls ``repair`` every few seconds: a dropped link reconnects on its channel,
or on the next one listed. It stays where it lands; only ``/mesh channel`` moves it back. The model is
never involved. ``mesh-hold.sh`` on the far machine lets a new link evict the dead one it replaces.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:_-]{0,252}$")
FORWARD_RE = re.compile(r"^(\d{1,5}):(\d{1,5})$")
SSH_TIMEOUT_S = 25

USAGE = ("/mesh                          show links and channels\n"
         "/mesh channel <name> [link]    move the chat to another channel\n"
         "/mesh up [link]                reconnect on the current channel\n"
         "/mesh down [link]              disconnect (seats stay in the room)")


class ChannelError(RuntimeError):
    pass


def mesh_dir() -> Path:
    home = (os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")).rstrip("/")
    return Path(home.rsplit("/profiles/", 1)[0] if "/profiles/" in home else home) / "mesh"


def _validate(name: str, link: dict) -> None:
    if not NAME_RE.fullmatch(name):
        raise ChannelError(f"bad link name: {name!r}")
    if not isinstance(link, dict) or not NAME_RE.fullmatch(str(link.get("user", ""))):
        raise ChannelError(f"{name}: user is missing or invalid")
    channels = link.get("channels")
    if not isinstance(channels, dict) or not channels:
        raise ChannelError(f"{name}: no channels")
    for channel, host in channels.items():
        port = str(host).split(":")[1] if str(host).count(":") == 1 else "22"
        if not NAME_RE.fullmatch(channel) or not HOST_RE.fullmatch(str(host)) \
                or not (port.isdigit() and 0 < int(port) < 65536):
            raise ChannelError(f"{name}: bad channel {channel!r}")
    if link.get("channel") not in channels:
        raise ChannelError(f"{name}: channel {link.get('channel')!r} is not one of {', '.join(channels)}")
    forwards = [*link.get("remote", []), *link.get("local", [])]
    if not forwards:
        raise ChannelError(f"{name}: nothing to forward")
    for item in forwards:
        match = FORWARD_RE.fullmatch(str(item))
        if not match or not all(0 < int(port) < 65536 for port in match.groups()):
            raise ChannelError(f"{name}: bad forward {item!r}")


def load() -> dict:
    path = mesh_dir() / "channels.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ChannelError(f"no links yet: create {path}") from None
    except ValueError as exc:
        raise ChannelError(f"{path} is not valid JSON: {exc}") from None
    links = data.get("links") if isinstance(data, dict) else None
    if not isinstance(links, dict) or not links:
        raise ChannelError(f"{path} has no links")
    for name, link in links.items():
        _validate(name, link)
    return data


def save(data: dict) -> None:
    path = mesh_dir() / "channels.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


@contextmanager
def _lock(name: str = "channels"):
    mesh_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(mesh_dir() / f"{name}.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _socket(name: str) -> str:
    return str(mesh_dir() / f"{name}.sock")


def _run(argv: list[str]) -> tuple[int, str]:
    # stderr goes to a file: a backgrounded ssh keeps it open, and a pipe would never reach EOF.
    log = mesh_dir() / "ssh.log"
    with open(log, "w+") as err:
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


def _host_port(host: str) -> tuple[str, int]:
    if host.count(":") == 1:
        host, port = host.split(":")
        return host, int(port)
    return host, 22


def _login_argv(name: str, link: dict, channel: str) -> list[str]:
    host, port = _host_port(link["channels"][channel])
    argv = ["-p", str(port)]
    for option in ("BatchMode=yes", "IdentitiesOnly=yes", "StrictHostKeyChecking=yes",
                   f"UserKnownHostsFile={mesh_dir() / 'known_hosts'}", f"HostKeyAlias={name}",
                   "ExitOnForwardFailure=yes", "ConnectTimeout=8",
                   "ServerAliveInterval=5", "ServerAliveCountMax=3"):
        argv += ["-o", option]
    if link.get("identity"):
        argv += ["-i", os.path.expanduser(link["identity"])]
    return argv + [f"{link['user']}@{host}"]


def dial_argv(name: str, link: dict, channel: str) -> list[str]:
    *argv, target_host = _login_argv(name, link, channel)
    argv = ["ssh", "-F", "/dev/null", "-f", "-N", "-T", "-M", "-S", _socket(name), *argv]
    for flag, key in (("-R", "remote"), ("-L", "local")):
        for item in link.get(key, []):
            listen, target = item.split(":")
            argv += [flag, f"127.0.0.1:{listen}:127.0.0.1:{target}"]
    return argv + [target_host]


def is_up(name: str) -> bool:
    return os.path.exists(_socket(name)) and _run(["ssh", "-S", _socket(name), "-O", "check", name])[0] == 0


def _hang_up(name: str) -> None:
    if os.path.exists(_socket(name)):
        _run(["ssh", "-S", _socket(name), "-O", "exit", name])
        for _ in range(20):
            if not os.path.exists(_socket(name)):
                return
            time.sleep(0.1)
        os.unlink(_socket(name))  # a dead master leaves its socket behind


def _dial(name: str, link: dict, channel: str) -> str:
    """Connect; return '' or the reason it failed. A port still held by our dead link is released."""
    why = ""
    for attempt in range(3):
        code, why = _run(dial_argv(name, link, channel))
        if code == 0:
            _run(["ssh", "-S", _socket(name), name, "claim"])
            return ""
        if "forward" not in why.lower():
            break
        _run(["ssh", "-F", "/dev/null", "-T", "-S", "none", *_login_argv(name, link, channel), "release"])
        time.sleep(1 + attempt)
    return why or "ssh failed"


def _pick(data: dict, only: str) -> dict:
    if only and only not in data["links"]:
        raise ChannelError(f"unknown link {only!r}; have: {', '.join(data['links'])}")
    return {only: data["links"][only]} if only else data["links"]


def switch(channel: str, only: str = "") -> list[str]:
    """Move links to *channel*. A link that cannot get there goes back to the channel it had."""
    lines = []
    with _lock():
        data = load()
        picked = _pick(data, only)
        lacking = [name for name, link in picked.items() if channel not in link["channels"]]
        if lacking:  # refuse before touching anything
            raise ChannelError(f"no channel {channel!r} on: {', '.join(lacking)}")
        for name, link in picked.items():
            before = link["channel"]
            if link.pop("off", None):
                save(data)
            if before == channel and is_up(name):
                lines.append(f"{name}: already on {channel}")
                continue
            started = time.monotonic()
            _hang_up(name)
            why = _dial(name, link, channel)
            if not why:
                link["channel"] = channel
                save(data)
                lines.append(f"{name}: on {channel} ({time.monotonic() - started:.1f}s)")
            elif before == channel:
                lines.append(f"{name}: DOWN, {channel} failed: {why}")
            else:
                back = _dial(name, link, before)
                lines.append(f"{name}: {channel} failed: {why}; "
                             + (f"DOWN, {before} failed too: {back}" if back else f"back on {before}"))
    return lines


def up(only: str = "") -> list[str]:
    with _lock():
        targets = [(name, link["channel"]) for name, link in _pick(load(), only).items()]
    return [line for name, channel in targets for line in switch(channel, name)]


def down(only: str = "") -> list[str]:
    with _lock():
        data = load()
        picked = _pick(data, only)
        for name, link in picked.items():
            link["off"] = True  # so watch leaves it down
            save(data)
            _hang_up(name)
    return [f"{name}: disconnected" for name in picked]


def repair() -> list[str]:
    """Reconnect links that dropped: the current channel first, then the others in listed order."""
    lines = []
    with _lock():
        data = load()
        for name, link in data["links"].items():
            if link.get("off") or is_up(name):
                continue
            before, failed = link["channel"], []
            _hang_up(name)
            for channel in [before, *(c for c in link["channels"] if c != before)]:
                why = _dial(name, link, channel)
                if not why:
                    link["channel"] = channel
                    save(data)
                    lines.append(f"{name}: reconnected on {channel}"
                                 + (f" ({'; '.join(failed)})" if failed else ""))
                    break
                failed.append(f"{channel}: {why}")
            else:
                lines.append(f"{name}: DOWN ({'; '.join(failed)})")
    return lines


def _reachable(host: str) -> bool:
    try:
        with socket.create_connection(_host_port(host), timeout=1.5):
            return True
    except OSError:
        return False


def status() -> str:
    rows = [("LINK", "CHANNEL", "STATE", "CAN SWITCH TO")]
    for name, link in load()["links"].items():
        others = [f"{channel}{'' if _reachable(host) else ' (no answer)'}"
                  for channel, host in link["channels"].items() if channel != link["channel"]]
        rows.append((name, link["channel"], "up" if is_up(name) else "off" if link.get("off") else "DOWN", ", ".join(others) or "-"))
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip() for row in rows)


def mesh_command(raw_args: str = "") -> str:
    """The ``/mesh`` slash command."""
    args = (raw_args or "").split()
    try:
        if not args:
            return status()
        if args[0] == "channel" and len(args) in (2, 3):
            return "\n".join(switch(args[1], args[2] if len(args) == 3 else ""))
        if args[0] in ("up", "down") and len(args) <= 2:
            return "\n".join((up if args[0] == "up" else down)(args[1] if len(args) == 2 else ""))
        return USAGE
    except (ChannelError, OSError) as exc:
        return f"mesh: {exc}"


if __name__ == "__main__":
    import sys
    print(mesh_command(" ".join(sys.argv[1:])))
