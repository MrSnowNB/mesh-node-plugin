"""One call to this machine's gateway: ``groups.*`` over its WebSocket RPC.

``hermes gateway attach`` mints a single-use ticket (30 s) for ``/api/ws`` (protocol
``hermes-gateway-v1``). Every call attaches as the install root, the host-scoped caller: it is
the only scope that sees the room this plugin hosts and may seat bots from other machines.

Facts the room contract rests on (verified live):

- ``groups.create`` needs an explicit ``room_id`` matching ``ROOM_ID_RE`` and 2 to 6 members.
- ``groups.members.update`` replaces the whole roster, fenced by ``expected_revision``.
- A bot on another machine is a ``target.kind == "peer"`` member, bound by
  ``groups.peer.register`` to an invite that bot's gateway issued.

Callers run off the event loop (``mesh_sync.slash_command`` uses a thread), so each call owns
its own loop.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess

ROOM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
GATEWAY_PROTOCOL = "hermes-gateway-v1"
TICKET_PREFIX = "hermes-gateway-ticket."


def _root_home() -> str:
    home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
    return home.rstrip("/").rsplit("/profiles/", 1)[0] if "/profiles/" in home else home


def _attach() -> dict:
    proc = subprocess.run(["hermes", "gateway", "attach", "--json"], capture_output=True, text=True,
                          timeout=60, env={**os.environ, "HERMES_HOME": _root_home()})
    if proc.returncode != 0:
        raise RuntimeError(f"gateway attach failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    attached = json.loads(proc.stdout)
    if attached.get("state") != "ready":
        raise RuntimeError(f"gateway not ready: {attached.get('state')}")
    return attached


def rooms_call(method: str, params: dict, timeout: float = 20.0) -> dict:
    """One attach, one connection, one RPC call. Returns the raw JSON-RPC reply."""
    import websockets  # declared in plugin.yaml pip_dependencies

    attached = _attach()

    async def run() -> dict:
        async with websockets.connect(
                attached["url"], subprotocols=[GATEWAY_PROTOCOL, TICKET_PREFIX + attached["ticket"]]) as ws:
            try:
                await ws.recv()  # gateway.ready
            except Exception:
                pass
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
            while True:
                frame = json.loads(await ws.recv())
                if frame.get("id") == 1:
                    return frame

    return asyncio.run(asyncio.wait_for(run(), timeout))


def _unwrap(reply: dict) -> dict:
    if "result" in reply:
        return reply["result"]
    err = reply.get("error") or {}
    raise RuntimeError(f"{err.get('message', 'rpc error')}: {json.dumps(err.get('data') or {})[:200]}")
