"""mesh-node: scan the network, connect gateways as peers, join the mesh chat."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from . import mesh
from . import mesh_channel
from . import mesh_rooms
from . import mesh_sync

logger = logging.getLogger(__name__)

_SETUP_SKILL = Path(__file__).resolve().parent / "skills" / "setup" / "SKILL.md"
_SETUP_SKILL_DESCRIPTION = (
    "Use when joining or leaving a mesh network, scanning the LAN/tailnet for Hermes gateways, "
    "registering a peer, or bootstrapping the mesh group chat."
)


def register(ctx: Any) -> None:
    """Register the mesh tools and the setup skill (plugin context path)."""
    if hasattr(ctx, "register_tool"):
        ctx.register_tool(name="mesh_scan", toolset="mesh", schema=mesh.SCAN_SCHEMA,
                          handler=mesh._scan_handler,
                          description="Sweep subnets for Hermes gateways and list known peers")
        ctx.register_tool(name="mesh_connect", toolset="mesh", schema=mesh.CONNECT_SCHEMA,
                          handler=mesh._connect_handler,
                          description="Register a discovered gateway as a verified peer")
        ctx.register_tool(name="mesh_chat", toolset="mesh", schema=mesh.CHAT_SCHEMA,
                          handler=mesh._chat_handler,
                          description="Send the mesh join handshake to peers")
        ctx.register_tool(name="mesh_room", toolset="mesh", schema=mesh_rooms.ROOM_SCHEMA,
                          handler=mesh_rooms.room_handler,
                          description="Hosted group chat: create, send, list, log, read, state, disband")
    if hasattr(ctx, "register_command"):
        ctx.register_command("mesh", mesh_sync.slash_command,
                             description="Seat this machine's room, or move the group chat to another channel",
                             args_hint="[sync | channel <name> | up | down] [link]")
    if hasattr(ctx, "register_skill") and hasattr(ctx, "plugin_id"):
        try:
            ctx.register_skill("setup", _SETUP_SKILL, _SETUP_SKILL_DESCRIPTION)
        except Exception as exc:
            logger.warning("mesh-node setup skill not registered: %s", exc)


__all__ = ["mesh", "mesh_channel", "mesh_rooms", "mesh_sync", "register"]