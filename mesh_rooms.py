"""Hosted group chats over the gateway's WS RPC (``groups.*``).

The gateway serves a JSON-RPC surface on ``/api/ws`` (protocol ``hermes-gateway-v1``); a
single-use ticket from ``hermes gateway attach`` opens it, and the ``groups.*`` methods
create/send/list/log/disband hosted rooms — the same surface Desktop and the TUI drive.

Contract facts learned live (2026-12-22, this install):

- ``groups.create`` needs an explicit ``room_id`` (``^[A-Za-z0-9][A-Za-z0-9._:-]*$``) and a
  roster of 2–6 members ``{member_id, profile, handle, display_name?}``.
- Seating: a **profile-bound** caller seats its own profile plus the profiles its
  ``hosted_rooms.profiles`` entries name; a **host-scoped** caller seats any served sibling.
  ``hermes gateway attach`` run with ``HERMES_HOME`` at the install root yields the host
  caller; siblings need a ``hosted_rooms.profiles.<name> = <home>`` entry in the root config.
- ``groups.send`` needs ``event_id`` (a client string; the server normalizes it to
  ``user:<sha>``) and ``payload {thread_id, text}``; ``thread_id: "main"`` works.
- Tickets are single-use and expire in 30 s: mint one per connection.
- Cross-gateway members (``target.kind == "peer"``) need the scoped-grant flow
  (``groups.peer.invite``/``register``) and a room_link capability; until a gateway enables
  it, the mesh coordinates other machines over ``hermes peer dm`` and seats its local roster
  here.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from typing import Any, Optional

ROOM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
GATEWAY_PROTOCOL = "hermes-gateway-v1"
TICKET_PREFIX = "hermes-gateway-ticket."


def _root_home() -> str:
    """The install root (the host gateway's home), from HERMES_HOME if it points at a profile."""
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return home.rstrip("/").rsplit("/profiles/", 1)[0] if "/profiles/" in home else home


def _attach() -> dict:
    """``hermes gateway attach`` with the root home: the host-scoped caller that seats siblings."""
    env = dict(os.environ, HERMES_HOME=_root_home())
    proc = subprocess.run(["hermes", "gateway", "attach", "--json"],
                          capture_output=True, text=True, timeout=60, env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"gateway attach failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    att = json.loads(proc.stdout)
    if att.get("state") != "ready":
        raise RuntimeError(f"gateway not ready: {att.get('state')}")
    return att


def _members(spec: list, caller_profile: str = "drake") -> list[dict]:
    """Normalize member specs: full dicts pass through; 'profile' strings expand."""
    members = []
    for item in spec:
        if isinstance(item, str):
            item = {"profile": item}
        profile = item["profile"]
        members.append({
            "member_id": item.get("member_id") or re.sub(r"[^a-z0-9]+", "-", profile.lower()).strip("-"),
            "profile": profile,
            "handle": item.get("handle") or profile,
            **({"display_name": item["display_name"]} if item.get("display_name") else {}),
        })
    return members


def rooms_call(method: str, params: dict, timeout: float = 20.0) -> dict:
    """One attach + one WS connection + one RPC call."""
    import websockets  # declared in plugin.yaml pip_dependencies

    att = _attach()

    async def _run():
        async with websockets.connect(
                att["url"], subprotocols=[GATEWAY_PROTOCOL, TICKET_PREFIX + att["ticket"]]) as ws:
            try:
                await ws.recv()  # gateway.ready event
            except Exception:
                pass
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
            while True:
                frame = json.loads(await ws.recv())
                if frame.get("id") == 1:
                    return frame

    import asyncio
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():  # inside a plugin host with a live loop
            import concurrent.futures
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                return pool.submit(asyncio.run, _run()).result(timeout + 5)
        return loop.run_until_complete(asyncio.wait_for(_run(), timeout))
    except RuntimeError:
        return asyncio.run(asyncio.wait_for(_run(), timeout))


def _unwrap(reply: dict) -> dict:
    if "result" in reply:
        return reply["result"]
    err = reply.get("error") or {}
    raise RuntimeError(f"{err.get('message', 'rpc error')}: {json.dumps(err.get('data') or {})[:200]}")


def create(room_id: str, name: str, members: list, caller_profile: str = "drake") -> dict:
    if not ROOM_ID_RE.fullmatch(room_id or ""):
        raise ValueError(f"room_id must match {ROOM_ID_RE.pattern}")
    roster = _members(members, caller_profile)
    if not 2 <= len(roster) <= 6:
        raise ValueError("a room seats 2 to 6 members")
    return _unwrap(rooms_call("groups.create", {"room_id": room_id, "name": name, "members": roster}))


def send(room_id: str, text: str, thread_id: str = "main") -> dict:
    return _unwrap(rooms_call("groups.send", {
        "room_id": room_id,
        "event_id": f"evt-{uuid.uuid4().hex[:12]}",
        "payload": {"thread_id": thread_id, "text": text}}))


def list_rooms(include_disbanded: bool = False) -> dict:
    return _unwrap(rooms_call("groups.list", {"include_disbanded": include_disbanded}))


def log(room_id: str, limit: int = 20) -> dict:
    return _unwrap(rooms_call("groups.log", {"room_id": room_id, "limit": limit}))


def state(room_id: str) -> dict:
    return _unwrap(rooms_call("groups.state", {"room_id": room_id}))


def disband(room_id: str) -> dict:
    return _unwrap(rooms_call("groups.disband", {"room_id": room_id}))


# ── tool schema + handler ────────────────────────────────────────────────────

ROOM_SCHEMA = {
    "name": "mesh_room",
    "description": "Hosted group chat over the gateway's groups.* RPC: create a room, send a "
                   "message, list/log/state/disband. Create needs room_id + 2-6 member profiles "
                   "served by this gateway (siblings need hosted_rooms.profiles entries).",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["create", "send", "list", "log", "state", "disband"]},
            "room_id": {"type": "string", "description": "room id, ^[A-Za-z0-9][A-Za-z0-9._:-]*$"},
            "name": {"type": "string", "description": "room name (create)"},
            "members": {"type": "array", "items": {"type": "string"},
                        "description": "member profiles (create); e.g. ['default', 'drake', 'ink']"},
            "text": {"type": "string", "description": "message text (send)"},
            "thread_id": {"type": "string", "description": "thread (send, default 'main')"},
            "limit": {"type": "integer", "description": "log limit (log, default 20)"},
        },
        "required": ["action"],
    },
}


def room_handler(args, **kwargs):
    try:
        action = args.get("action")
        room_id = args.get("room_id") or ""
        if action == "create":
            out = create(room_id, args.get("name") or room_id,
                         args.get("members") or ["default", "drake"])
        elif action == "send":
            out = send(room_id, args.get("text") or "", args.get("thread_id") or "main")
        elif action == "list":
            out = list_rooms()
        elif action == "log":
            out = log(room_id, int(args.get("limit") or 20))
        elif action == "state":
            out = state(room_id)
        elif action == "disband":
            out = disband(room_id)
        else:
            return json.dumps({"ok": False, "error": f"unknown action '{action}'"})
        return json.dumps({"ok": True, "action": action, "room_id": room_id or None, "result": out})
    except Exception as exc:
        return json.dumps({"ok": False, "action": args.get("action"), "error": str(exc)[:300]})