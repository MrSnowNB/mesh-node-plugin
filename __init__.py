"""mesh-node: one room per machine, seated with bots from other machines, carried by a swappable link."""

from __future__ import annotations

from typing import Any

from . import mesh_sync


def register(ctx: Any) -> None:
    """One slash command. No model tools: the mesh runs without the model."""
    if hasattr(ctx, "register_command"):
        ctx.register_command("mesh", mesh_sync.slash_command,
                             description="Seat this machine's room, or move the group chat to another channel",
                             args_hint="[nearby | sync | channel <name> | up | down | key] [link]")


__all__ = ["register"]
