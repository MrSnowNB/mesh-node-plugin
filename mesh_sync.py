"""mesh sync: make this machine's room exist and seat the bots it lists.

One room per machine. The room is described in ``<root>/mesh/channels.json`` next to the links::

    "room": {"id": "my-room", "name": "My room", "host": "default",
             "bots": {"gpu-bot": "http://127.0.0.1:18664/p/mesh"}}

Each bot's own API key is ``HERMES_PEER_<NAME>_KEY`` in the root ``.env`` (GPU_BOT here). It is sent
only to that bot's address, only to ask for an invite, and is never printed.

Rules: start from the room's current members, never remove one, never touch another machine's room,
stop at six seats. A second run with nothing new changes nothing.

``mesh_sync.py watch`` keeps it that way without a model: links every few seconds, seats every ten
minutes. Run it as a service (``systemd/mesh-link.service``).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    from . import mesh_channel, mesh_discover, mesh_rooms
except ImportError:  # run as a script
    import mesh_channel
    import mesh_discover
    import mesh_rooms

MAX_SEATS = 6                    # gateway/hosted_room_discussion.py MAX_DISCUSSION_MEMBERS
DISPATCH_TTL_S = 24 * 60 * 60    # the gateway's limits for one invite
RENEWABLE_S = 30 * 24 * 60 * 60
RENEW_BEFORE_S = 12 * 60 * 60    # an idle seat's grant lapses after a day; renew it in time
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
SERVICE = "mesh-link"

USAGE = "/mesh nearby                   show trusted machines and others on this network\n/mesh sync                     seat this room's bots, renew their invites\n" + mesh_channel.USAGE


class SyncError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # the bot's key goes to the configured address and nowhere else


def _room_config(data: dict) -> dict:
    room = data.get("room")
    if not isinstance(room, dict) or not mesh_rooms.ROOM_ID_RE.fullmatch(str(room.get("id", ""))):
        raise SyncError("channels.json has no valid room id")
    bots = room.get("bots")
    if not isinstance(bots, dict) or not bots:
        raise SyncError("the room lists no bots")
    for name, url in bots.items():
        parts = urllib.parse.urlsplit(str(url))
        if not mesh_channel.NAME_RE.fullmatch(name):
            raise SyncError(f"bad bot name: {name!r}")
        if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOOPBACK):
            raise SyncError(f"{name}: address must be https, or http on this machine")
    return room


def _key(name: str) -> str:
    env = f"HERMES_PEER_{re.sub(r'[^A-Z0-9]', '_', name.upper())}_KEY"
    try:
        lines = (mesh_channel.mesh_dir().parent / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        if line.startswith(env + "="):
            return line.split("=", 1)[1].strip().strip("'\"")
    raise SyncError(f"needs its API key: set {env} in the root .env")


def _invite(url: str, key: str, body: dict) -> dict:
    request = urllib.request.Request(
        url.rstrip("/") + "/v1/room-members/invitations", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=15) as response:
            invite = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise SyncError("its gateway refused the saved API key") from None
        try:
            detail = json.loads(exc.read())["error"]["message"]
        except Exception:
            detail = ""
        raise SyncError(f"invite refused (HTTP {exc.code}) {detail}".strip()) from None
    except (OSError, ValueError) as exc:
        raise SyncError(f"no answer at {url} ({getattr(exc, 'reason', exc)}); is its link up?") from None
    endpoint = (invite.get("catalog") or {}).get("endpoint") or {}
    if endpoint.get("url") != url.rstrip("/"):
        raise SyncError(f"it advertises {endpoint.get('url') or 'no room address'}, not {url}; "
                        "set gateway.room_link_url on that bot")
    return invite


def _rpc(method: str, params: dict) -> dict:
    return mesh_rooms._unwrap(mesh_rooms.rooms_call(method, params, timeout=60))


def _find_room(room_id: str) -> dict | None:
    offset = 0
    while True:
        page = _rpc("groups.list", {"limit": 100, "offset": offset}).get("rooms", [])
        if any(room["room_id"] == room_id for room in page):
            return _rpc("groups.state", {"room_id": room_id})
        if len(page) < 100:
            return None
        offset += 100


def _load_expiry() -> dict:
    try:
        return json.loads((mesh_channel.mesh_dir() / "seats.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_expiry(data: dict) -> None:
    path = mesh_channel.mesh_dir() / "seats.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _seat(name: str, invite: dict) -> dict:
    catalog, profile = invite["catalog"], invite["target_profile"]
    return {"member_id": name, "profile": profile, "handle": name, "target": {
        "kind": "peer", "peer_id": catalog["installation_id"], "installation_id": catalog["installation_id"],
        "profile": profile, "capability_digest": catalog["catalog_digest"]}}


def sync() -> list[str]:
    with mesh_channel._lock("sync"):  # its own lock: a slow gateway must not delay a reconnect
        config = _room_config(mesh_channel.load())
        room_id, lines = config["id"], []
        me = _rpc("groups.capabilities", {})["authority_gateway_id"]
        state = _find_room(room_id)
        expiry = _load_expiry()
        for name, url in config["bots"].items():
            room = (state or {}).get("room")
            members = list(room["members"]) if room else []
            seated = next((m for m in members if m["member_id"] == name), None)
            routes = ((state or {}).get("driver_status") or {}).get("peer_routes") or []
            ready = any(r["member_id"] == name and r["status"] in ("ready", "unavailable") for r in routes)  # unavailable: link, not invite
            mark = f"{room_id}/{name}"
            if seated and ready and expiry.get(mark, 0) > time.time() + RENEW_BEFORE_S:
                lines.append(f"{name}: already in the room")
                continue
            if not seated and len(members) >= MAX_SEATS:
                lines.append(f"{name}: room is full ({MAX_SEATS} seats)")
                continue
            try:
                invite = _invite(url, _key(name), {
                    "room_id": room_id, "home_install_id": me, "authority_gateway_id": me,
                    "authority_epoch": room["authority_epoch"] if room else 1, "member_id": name,
                    "ttl_seconds": DISPATCH_TTL_S, "status_ttl_seconds": RENEWABLE_S})
                seat = _seat(name, invite)
                if room is None:
                    host = config.get("host", "default")
                    _rpc("groups.create", {"room_id": room_id, "name": config.get("name") or room_id, "members": [
                        {"member_id": host, "profile": host, "handle": config.get("handle") or host}, seat]})
                elif not seated or seated.get("target") != seat["target"]:
                    if seated:  # its settings changed: same seat, new fingerprint
                        members = [{**m, "target": seat["target"], "profile": seat["profile"]}
                                   if m is seated else m for m in members]
                    else:
                        members.append(seat)
                    _rpc("groups.members.update", {
                        "room_id": room_id, "event_id": f"mesh-{uuid.uuid4().hex[:12]}",
                        "expected_revision": room["revision"], "members": members})
                _rpc("groups.peer.register", {
                    "room_id": room_id, "member_id": name, "target_url": url.rstrip("/"),
                    "target_profile": invite["target_profile"], "grant": invite["grant"],
                    "catalog": invite["catalog"]})
                expiry[mark] = float(invite["expires_at"])
                _save_expiry(expiry)
                lines.append(f"{name}: {'renewed' if seated else 'joined'}")
            except (SyncError, RuntimeError) as exc:
                lines.append(f"{name}: not {'renewed' if seated else 'seated'}: {exc}")
            state = _find_room(room_id)
        seats = len(state["room"]["members"]) if state else 0
        return [f"room {room_id}: {seats}/{MAX_SEATS} seats", *lines]


def _ask(argv: list[str]) -> str:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def service_notes() -> list[str]:
    """What would keep the watch service from repairing links: not running, not started at boot,
    or stopped at logout. Silent where there is no systemd to ask."""
    if not shutil.which("systemctl"):
        return []
    active = _ask(["systemctl", "--user", "is-active", SERVICE])
    enabled = _ask(["systemctl", "--user", "is-enabled", SERVICE])
    notes = []
    if active in ("inactive", "failed"):
        notes.append(f"{SERVICE} is not running, so a dropped link is not repaired and invites are not "
                     f"renewed: systemctl --user enable --now {SERVICE}")
    elif active == "active" and enabled not in ("enabled", ""):
        notes.append(f"{SERVICE} is running but not enabled, so a reboot stops it: "
                     f"systemctl --user enable {SERVICE}")
    if _ask(["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value"]) == "no":
        notes.append("linger is off, so the service stops at logout: loginctl enable-linger $USER (needs sudo)")
    return notes


def mesh_command(raw_args: str = "") -> str:
    args = (raw_args or "").split()
    if args == ["sync"]:
        try:
            return "\n".join(sync())
        except Exception as exc:
            return f"mesh: {str(exc)[:300]}"
    if args == ["nearby"]:
        try:
            return mesh_discover.nearby()
        except (OSError, ValueError, KeyError) as exc:
            return f"mesh: {str(exc)[:300]}"
    out = mesh_channel.mesh_command(raw_args)
    if out == mesh_channel.USAGE:
        return USAGE
    return "\n".join([out, *service_notes()]) if not args else out


def watch(tick: float = 5, seats_every: float = 600) -> None:
    said: dict[str, list[str]] = {}

    def say(topic: str, lines: list[str]) -> None:
        if lines and lines != said.get(topic):
            print("\n".join(lines), flush=True)
        said[topic] = lines

    next_sync = 0.0
    while True:
        try:
            say("links", mesh_channel.repair())
            if time.monotonic() >= next_sync:
                lines = sync()
                next_sync = time.monotonic() + (60 if any(": not " in line for line in lines) else seats_every)
                say("seats", lines)
        except Exception as exc:  # keep watching: the gateway may be restarting
            next_sync = max(next_sync, time.monotonic() + 60)
            say("error", [f"mesh: {str(exc)[:300]}"])
        time.sleep(tick)


async def slash_command(raw_args: str = "") -> str:
    """``/mesh`` in chat. Off the event loop: sync calls the gateway this command runs inside."""
    return await asyncio.to_thread(mesh_command, raw_args)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] == ["watch"]:
        watch()
    print(mesh_command(" ".join(sys.argv[1:])))
