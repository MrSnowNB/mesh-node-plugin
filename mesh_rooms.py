"""Hosted group chats over the gateway's WS RPC (``groups.*``).

The gateway serves a JSON-RPC surface on ``/api/ws`` (protocol ``hermes-gateway-v1``); a
single-use ticket from ``hermes gateway attach`` opens it, and the ``groups.*`` methods
create/send/list/log/disband hosted rooms — the same surface Desktop and the TUI drive.

Contract facts learned live (2026-12-22, this install):

- ``groups.create`` needs an explicit ``room_id`` (``^[A-Za-z0-9][A-Za-z0-9._:-]*$``) and a
  roster of 2–6 members ``{member_id, profile, handle, display_name?}``.
- Seating: a **profile-bound** caller seats its own profile plus the profiles named in
  **that caller's** ``hosted_rooms.profiles`` map (its own config, not the root). A
  **host-scoped** caller seats any served sibling; only the install-root config map backs
  that caller. A profile with no ``hosted_rooms`` map can seat only itself.
- Attach: ``_attach()`` preserves ``HERMES_HOME``, so a profile import stays profile-bound.
  ``_attach(host=True)`` forces the install root. Forcing the root from a sibling used to
  hide this split — the module looked host-scoped no matter who imported it.
- ``groups.send`` needs ``event_id`` (a client string; the server normalizes it to
  ``user:<sha>``) and ``payload {thread_id, text}``; ``thread_id: "main"`` works.
- A **profile-bound** ``groups.send`` on a host-owned room is ``permission_denied``; the
  host-scoped caller sends it, and it lands as ``message.user`` with actor ``desktop``,
  not a member line. Member lines come from member-identity sends.
- Tombstone reads (verified live 2026-12-22): ``groups.log`` on a disbanded room needs
  ``include_disbanded`` — without it a bare ``invalid_params``; ``groups.state`` silently
  answers ``{}`` without it. Both then read fine from either scope. The gateway's
  per-method field whitelist (``session_group_controls``) is list
  ``{limit, offset, include_disbanded}``, state ``{room_id, include_disbanded}``, log
  ``{room_id, since_seq, limit, include_disbanded}`` — an off-whitelist key is
  ``invalid_params`` too.
- ``groups.log`` result shape (verified live 2026-12-23): ``{authority, cursor, events,
  has_more, latest_seq}``. Event kinds seen on a live room: ``message.user`` (actor
  ``desktop``), ``message.member`` (actor carries member_id/profile/display_name), and
  driver bookkeeping ``turn.settled`` / ``turn.tools`` / ``turn.cancelled`` /
  ``room.activity`` / ``room.stop_requested`` / ``room.disbanded`` — on a 34-event room
  only 12 were messages. The ``read`` action reduces a log to the discussion lines and
  reports the noise it dropped, and follows the cursor page by page (cap 20) to the end
  of the log — one call returns the whole discussion, not a window.
- Tickets are single-use and expire in 30 s: mint one per connection.
- Profile-created rooms live in the creator's partition. Host-scoped list, state, log, and
  disband cannot see them. Disband from the creating scope.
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


def _attach(*, host: bool = False) -> dict:
    """Attach as the current caller, or force the install root when ``host`` is set.

    Preserving ``HERMES_HOME`` keeps a profile seat profile-bound. Forcing the root is the
    host-scoped caller: it seats any served sibling, and it is the only scope that can see
    rooms created from the host. A profile-created room is invisible here — disband it from
    the profile that created it.
    """
    env = dict(os.environ)
    if host:
        env["HERMES_HOME"] = _root_home()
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


def rooms_call(method: str, params: dict, timeout: float = 20.0, *, host: bool = False) -> dict:
    """One attach + one WS connection + one RPC call.

    ``host=False`` (default) preserves ``HERMES_HOME``. ``host=True`` forces the install root.
    """
    import websockets  # declared in plugin.yaml pip_dependencies

    att = _attach(host=host)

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


def create(room_id: str, name: str, members: list, caller_profile: str = "drake", *, host: bool = False) -> dict:
    if not ROOM_ID_RE.fullmatch(room_id or ""):
        raise ValueError(f"room_id must match {ROOM_ID_RE.pattern}")
    roster = _members(members, caller_profile)
    if not 2 <= len(roster) <= 6:
        raise ValueError("a room seats 2 to 6 members")
    return _unwrap(rooms_call("groups.create", {"room_id": room_id, "name": name, "members": roster}, host=host))


def send(room_id: str, text: str, thread_id: str = "main", *, host: bool = False) -> dict:
    return _unwrap(rooms_call("groups.send", {
        "room_id": room_id,
        "event_id": f"evt-{uuid.uuid4().hex[:12]}",
        "payload": {"thread_id": thread_id, "text": text}}, host=host))


def list_rooms(include_disbanded: bool = False, limit: Optional[int] = None, offset: int = 0,
               *, host: bool = False) -> dict:
    params: dict = {"include_disbanded": include_disbanded, "offset": int(offset)}
    if limit is not None:
        params["limit"] = int(limit)
    return _unwrap(rooms_call("groups.list", params, host=host))


def log(room_id: str, limit: int = 20, since_seq: int = 0, include_disbanded: bool = False,
        *, host: bool = False) -> dict:
    """Read a room log. ``include_disbanded`` is required to read a tombstoned room."""
    return _unwrap(rooms_call("groups.log", {
        "room_id": room_id, "limit": int(limit), "since_seq": int(since_seq),
        "include_disbanded": include_disbanded}, host=host))


def state(room_id: str, *, include_disbanded: bool = False, host: bool = False) -> dict:
    """Room + authority state. A disbanded room answers ``{}`` without the flag."""
    return _unwrap(rooms_call("groups.state", {
        "room_id": room_id, "include_disbanded": include_disbanded}, host=host))


def disband(room_id: str, *, host: bool = False) -> dict:
    return _unwrap(rooms_call("groups.disband", {"room_id": room_id}, host=host))


# ── discussion view ───────────────────────────────────────────────────────────

MESSAGE_KINDS = ("message.user", "message.member")


def discussion(events: list, *, include_system: bool = False) -> dict:
    """Reduce ``groups.log`` events to the discussion, dropping driver bookkeeping.

    A room log interleaves ``message.user``/``message.member`` text with driver
    events (``turn.settled``, ``turn.tools``, ``turn.cancelled``, ``room.activity``,
    ``room.stop_requested``, ``room.disbanded``). On a live 34-event room only 12
    were messages. Each line keeps seq, author (member id, or the actor id for
    user messages), profile/display_name when the actor carries them, thread and
    text. ``include_system`` keeps the dropped kinds as ``{kind, seq}`` stubs so a
    caller can see what was filtered without re-reading the raw log.
    """
    lines: list[dict] = []
    dropped: list[dict] = []
    for ev in events or []:
        kind = ev.get("kind") or ""
        payload = ev.get("payload") or {}
        if kind in MESSAGE_KINDS:
            actor = ev.get("actor") or {}
            line = {
                "seq": ev.get("seq"),
                "author": actor.get("id") or payload.get("member_id") or "?",
                "thread_id": payload.get("thread_id"),
                "text": payload.get("text") or "",
                "created_at": ev.get("created_at"),
            }
            if actor.get("profile"):
                line["profile"] = actor["profile"]
            if actor.get("display_name"):
                line["display_name"] = actor["display_name"]
            lines.append(line)
        elif include_system:
            dropped.append({"kind": kind, "seq": ev.get("seq")})
    return {"lines": lines, "events_seen": len(events or []),
            "noise_dropped": len(events or []) - len(lines), "system": dropped}


MAX_READ_PAGES = 20


def read(room_id: str, limit: int = 50, since_seq: int = 0, include_disbanded: bool = False,
         *, include_system: bool = False, host: bool = False,
         max_pages: int = MAX_READ_PAGES) -> dict:
    """Discussion view of a room log, following the cursor to the end.

    Same parameters as :func:`log` (the gateway whitelist is unchanged — filtering and
    pagination happen client-side), plus ``include_system`` and ``max_pages``.

    One ``groups.log`` call returns one window: ``limit`` events and ``has_more`` when
    the log ran past it. The mesh-test review kept re-reading at different limits and
    getting different snapshots (34/12 → 35/13 → 38/14 → 41/15 → 50/18; 55 events by
    close, past the default window). ``read`` now walks the cursor: every page asks for
    events after the previous page's cursor, events are deduped by seq, and the walk
    stops when the log is exhausted, the cursor stops advancing past the request point,
    or ``max_pages`` is reached. One call returns the whole discussion; on a capped
    walk ``has_more`` stays true and ``cursor`` says where it stopped.
    """
    events: list[dict] = []
    seen: set = set()
    page_since = int(since_seq or 0)
    cursor: Optional[int] = None
    has_more = False
    latest_seq: Optional[int] = None
    pages = 0
    while pages < max(1, int(max_pages)):
        result = log(room_id, limit=limit, since_seq=page_since,
                     include_disbanded=include_disbanded, host=host)
        pages += 1
        for ev in result.get("events") or []:
            seq = ev.get("seq")
            if seq is None or seq not in seen:
                if seq is not None:
                    seen.add(seq)
                events.append(ev)
        has_more = bool(result.get("has_more"))
        latest_seq = result.get("latest_seq")
        page_cursor = result.get("cursor")
        if isinstance(page_cursor, int):
            cursor = page_cursor
        if not has_more:
            break
        if not isinstance(page_cursor, int) or page_cursor <= page_since:
            break  # cursor missing or stuck at the request point — no forward progress
        page_since = page_cursor
    out = discussion(events, include_system=include_system)
    out["room_id"] = room_id
    out["cursor"] = cursor
    out["has_more"] = has_more
    out["latest_seq"] = latest_seq
    out["pages_fetched"] = pages
    return out


# ── tool schema + handler ────────────────────────────────────────────────────

ROOM_SCHEMA = {
    "name": "mesh_room",
    "description": "Hosted group chat over the gateway's groups.* RPC: create a room, send a "
                   "message, list/log/read/state/disband. read is the discussion view of a "
                   "log — message text only, driver events (turn.settled, turn.tools, ...) "
                   "dropped and counted — and follows the gateway cursor to the end of the "
                   "log (page cap 20), so one call returns the whole discussion. Default "
                   "scope preserves HERMES_HOME "
                   "(profile-bound: seats self plus that profile's hosted_rooms.profiles). "
                   "scope=host forces the install root. Disband a profile-created room from "
                   "the scope that created it; the host cannot see it.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["create", "send", "list", "log", "read", "state", "disband"]},
            "room_id": {"type": "string", "description": "room id, ^[A-Za-z0-9][A-Za-z0-9._:-]*$"},
            "name": {"type": "string", "description": "room name (create)"},
            "members": {"type": "array", "items": {"type": "string"},
                        "description": "member profiles (create); e.g. ['default', 'drake', 'ink']"},
            "text": {"type": "string", "description": "message text (send)"},
            "thread_id": {"type": "string", "description": "thread (send, default 'main')"},
            "limit": {"type": "integer",
                      "description": "log/list limit (default 20); read defaults to 50"},
            "since_seq": {"type": "integer",
                          "description": "log delta: events after this seq (log, default 0)"},
            "offset": {"type": "integer", "description": "list pagination offset (list, default 0)"},
            "include_disbanded": {"type": "boolean",
                                  "description": "include disbanded rooms (list), or read a "
                                                 "tombstoned room's log/state — required there "
                                                 "(default false)"},
            "include_system": {"type": "boolean",
                               "description": "read: keep dropped driver events as {kind, seq} "
                                              "stubs (default false)"},
            "max_pages": {"type": "integer",
                          "description": "read: cap on cursor-following pages (default 20); "
                                         "has_more stays true when the cap truncated the walk"},
            "scope": {"type": "string", "enum": ["caller", "host"],
                      "description": "caller preserves HERMES_HOME (default); host forces the install root"},
        },
        "required": ["action"],
    },
}


def room_handler(args, **kwargs):
    try:
        action = args.get("action")
        room_id = args.get("room_id") or ""
        scope = args.get("scope") or "caller"
        if scope not in ("caller", "host"):
            return json.dumps({"ok": False, "error": f"unknown scope '{scope}'"})
        host = scope == "host"
        if action == "create":
            out = create(room_id, args.get("name") or room_id,
                         args.get("members") or ["default", "drake"], host=host)
        elif action == "send":
            out = send(room_id, args.get("text") or "", args.get("thread_id") or "main", host=host)
        elif action == "list":
            limit = args.get("limit")
            out = list_rooms(bool(args.get("include_disbanded")),
                             int(limit) if limit is not None else None,
                             int(args.get("offset") or 0), host=host)
        elif action == "log":
            out = log(room_id, int(args.get("limit") or 20), int(args.get("since_seq") or 0),
                      bool(args.get("include_disbanded")), host=host)
        elif action == "read":
            out = read(room_id, int(args.get("limit") or 50), int(args.get("since_seq") or 0),
                       bool(args.get("include_disbanded")),
                       include_system=bool(args.get("include_system")), host=host,
                       max_pages=int(args.get("max_pages") or MAX_READ_PAGES))
        elif action == "state":
            out = state(room_id, include_disbanded=bool(args.get("include_disbanded")), host=host)
        elif action == "disband":
            out = disband(room_id, host=host)
        else:
            return json.dumps({"ok": False, "error": f"unknown action '{action}'"})
        return json.dumps({"ok": True, "action": action, "room_id": room_id or None, "result": out})
    except Exception as exc:
        return json.dumps({"ok": False, "action": args.get("action"), "error": str(exc)[:300]})