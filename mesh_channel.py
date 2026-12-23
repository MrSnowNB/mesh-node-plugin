"""mesh channel: swap what carries the group chat, like turning a walkie-talkie dial.

A bot's room address never changes: ``http://127.0.0.1:<port>`` on the room home. The home pins
that address when it seats the bot, so changing it would cost a new invite. This module changes
only the link *behind* the address. A channel is one way to reach the same machine: an address, and
the link type that carries it. Link types are the ``link_<type>.py`` files; ``openssh`` is the default.

Config, ``<root>/mesh/channels.json``::

    {"links": {"gpu-box": {
        "user": "me", "identity": "~/.ssh/id_mesh_channel",
        "channel": "lan",
        "channels": {"lan": "192.0.2.10", "tailnet": "100.64.0.10",
                     "other": {"type": "sometype", "address": "..."}},
        "remote": ["18661:8642"],      # port on the far side -> port here
        "local": []}}}                 # port here -> port on the far side

Host keys for ``openssh`` live in ``<root>/mesh/known_hosts`` under the link's name, not its address,
so every channel must reach the same machine or SSH refuses it. An address may carry a port:
``192.0.2.10:2222``. ``"links": {}`` is right for a machine whose links are dialed from the other end.

``watch`` (mesh_sync.py) calls ``repair`` every few seconds: a dropped link reconnects on its channel,
or on the next one listed. It stays where it lands; only ``/mesh channel`` moves it back. The model is
never involved.
"""

from __future__ import annotations

import fcntl
import importlib
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
FORWARD_RE = re.compile(r"^(\d{1,5}):(\d{1,5})$")

USAGE = ("/mesh                          show links and channels\n"
         "/mesh channel <name> [link]    move the chat to another channel\n"
         "/mesh up [link]                reconnect on the current channel\n"
         "/mesh down [link]              disconnect (seats stay in the room)\n"
         "/mesh key [link]               what the far machine needs for this link")


class ChannelError(RuntimeError):
    pass


def mesh_dir() -> Path:
    home = (os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")).rstrip("/")
    return Path(home.rsplit("/profiles/", 1)[0] if "/profiles/" in home else home) / "mesh"


def _spec(link: dict, channel: str) -> dict:
    value = link["channels"][channel]
    return value if isinstance(value, dict) else {"type": "openssh", "address": value}


def _kind(kind: str):
    """The module for one link type."""
    if not TYPE_RE.fullmatch(str(kind)):
        raise ChannelError(f"bad link type {kind!r}")
    module = f"link_{kind}"
    try:
        found = importlib.import_module(f"{__package__}.{module}" if __package__ else module)
    except ModuleNotFoundError as exc:
        if (exc.name or "").rsplit(".", 1)[-1] != module:
            raise
        raise ChannelError(f"no link type {kind!r}: {module}.py is missing") from None
    if not all(callable(getattr(found, action, None)) for action in ("up", "down", "check")):
        raise ChannelError(f"{module}.py must provide up, down and check")
    return found


def _validate(name: str, link: dict) -> None:
    if not NAME_RE.fullmatch(name):
        raise ChannelError(f"bad link name: {name!r}")
    channels = link.get("channels") if isinstance(link, dict) else None
    if not isinstance(channels, dict) or not channels:
        raise ChannelError(f"{name}: no channels")
    for channel in channels:
        if not NAME_RE.fullmatch(channel):
            raise ChannelError(f"{name}: bad channel {channel!r}")
        spec = _spec(link, channel)
        validate = getattr(_kind(spec.get("type")), "validate", None)
        try:
            if validate:
                validate(link, spec)
        except ValueError as exc:
            raise ChannelError(f"{name}: {channel}: {exc}") from None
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
    if not isinstance(links, dict) or not (links or data.get("room")):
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


def is_up(name: str, link: dict) -> bool:
    return _kind(_spec(link, link["channel"])["type"]).check(mesh_dir(), name, link)


def _hang_up(name: str, link: dict) -> None:
    for kind in {_spec(link, channel)["type"] for channel in link["channels"]}:
        _kind(kind).down(mesh_dir(), name, link)


def _dial(name: str, link: dict, channel: str) -> str:
    """Connect; return '' or the reason it failed."""
    spec = _spec(link, channel)
    return _kind(spec["type"]).up(mesh_dir(), name, link, spec)


def _pick(data: dict, only: str) -> dict:
    if not data["links"]:
        raise ChannelError("no links are dialed from here; use /mesh on the machine that dials them")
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
            if before == channel and is_up(name, link):
                lines.append(f"{name}: already on {channel}")
                continue
            started = time.monotonic()
            _hang_up(name, link)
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
            _hang_up(name, link)
    return [f"{name}: disconnected" for name in picked]


def repair() -> list[str]:
    """Reconnect links that dropped: the current channel first, then the others in listed order."""
    lines = []
    with _lock():
        data = load()
        for name, link in data["links"].items():
            if link.get("off") or is_up(name, link):
                continue
            before, failed = link["channel"], []
            _hang_up(name, link)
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


def key(only: str = "") -> list[str]:
    """For each link: its key, made if missing, and what to set up on the far machine."""
    lines = []
    with _lock():
        for name, link in _pick(load(), only).items():
            for kind in sorted({_spec(link, channel)["type"] for channel in link["channels"]}):
                make = getattr(_kind(kind), "key", None)
                try:
                    lines += make(mesh_dir(), name, link) if make else [f"{name}: {kind} has no key to set up"]
                except ValueError as exc:
                    lines.append(f"{name}: {exc}")
    return lines


def _label(link: dict, channel: str) -> str:
    spec = _spec(link, channel)
    answers = getattr(_kind(spec["type"]), "answers", None)
    return channel if answers is None or answers(spec) else f"{channel} (no answer)"


def status() -> str:
    links = load()["links"]
    if not links:
        return "no links are dialed from here"
    rows = [("LINK", "CHANNEL", "STATE", "CAN SWITCH TO")]
    for name, link in links.items():
        others = [_label(link, channel) for channel in link["channels"] if channel != link["channel"]]
        state = "up" if is_up(name, link) else "off" if link.get("off") else "DOWN"
        rows.append((name, link["channel"], state, ", ".join(others) or "-"))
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
        if args[0] == "key" and len(args) <= 2:
            return "\n".join(key(args[1] if len(args) == 2 else ""))
        return USAGE
    except (ChannelError, OSError) as exc:
        return f"mesh: {exc}"
