---
name: mesh-node-setup
description: "Use when joining or leaving a mesh network, scanning the LAN/tailnet for Hermes gateways, registering a peer, or bootstrapping the mesh group chat."
metadata:
  hermes:
    tags: [mesh, peers, gateway, network, discovery]
---

# Mesh Node — join workflow

A **node** computes and communicates. The stock `api_server` platform is the mesh transport:
every gateway already answers `/v1/capabilities`, and a keyed gateway's own 401
`gateway_auth_error` fingerprint proves it is Hermes without any credential.

## Join (the autonomous workflow)

1. **Scan** — `mesh_scan` with subnets covering the planes in play:
   - LAN: the local /24 (default) or e.g. `192.168.1.0/24`
   - Tailnet: the CGNAT range `100.64.0.0/10` is too wide (cap 4096 hosts) — sweep the
     known /24s or name nodes explicitly.
   Hits come back `{host, port, hermes: true, auth: "keyed"|"open"}`.
2. **Connect** — `mesh_connect name url`. It confirms the URL is a Hermes gateway, then
   registers it with `hermes peer add` using the URL only. The result's `key_set` says
   whether the peer's key is stored. When it is false, hand the operator the
   `operator_step` line: the operator runs it in a terminal with the target gateway's
   `API_SERVER_KEY`, which keeps the key out of tool calls, transcripts and process lists.
   The first `hermes peer dm` is the keyed check.
3. **Join the chat** — `mesh_chat action=join` DMs the join template to every peer via
   `hermes peer dm`. Peers answer with their name + URL; connect them back. That is the
   mesh: every node knows every other node.

## Group chat (hosted rooms) — the `groups.*` surface

A **group chat** is a gateway-hosted room. The gateway serves JSON-RPC on `/api/ws`
(protocol `hermes-gateway-v1`); `hermes gateway attach` mints a single-use ticket (30 s,
root `HERMES_HOME` for the host-scoped caller), and the `groups.*` methods are the same
surface Desktop and the TUI drive:

- `groups.create {room_id, name, members}` — **room_id required**
  (`^[A-Za-z0-9][A-Za-z0-9._:-]*$`), roster 2–6 members `{member_id, profile, handle,
  display_name?}`.
- **Seating rule:** a profile-bound caller seats its own profile plus the profiles its
  `hosted_rooms.profiles` entries name; a host-scoped caller seats any served sibling.
  Siblings need `hosted_rooms.profiles.<name> = <profile home>` in the root config.
- `groups.send {room_id, event_id, payload: {thread_id, text}}` — **event_id required**
  (any client string; the server normalizes it to `user:<sha>`); `thread_id: "main"`.
  The room driver then runs member turns — members really answer.
- `groups.list` / `groups.log {room_id, limit}` / `groups.state` / `groups.disband`.

The `mesh_room` tool wraps all of it (attach → one WS connection per `groups.*` call).
`groups.log` returns one window (`cursor`/`has_more`); `action=read` reduces the window
to the discussion and follows the cursor page by page (cap 20) to the end of the log, so
one call returns the whole discussion instead of a snapshot.

**Cross-gateway members** (`target.kind == "peer"`) need the scoped-grant flow
(`groups.peer.invite`/`groups.peer.register`, protocol v2 — Desktop bootstraps the
invitation, the target gateway verifies the grant) plus a room_link capability the peer
gateway enables. Until then the mesh coordinates other machines over `hermes peer dm`
and seats its local (multiplexed) roster in the room.

## Leave

`hermes peer remove <name>` (drops bot_peers + the key), or remove the connection row in
Desktop (the registry is `gateway-connections.json`; peers and saved connections are
separate lists that meet at the dial).

## Trust models (pick one, document it)

| Model | How nodes get keys |
|---|---|
| Manual | The operator stores each peer's own `API_SERVER_KEY` once per pairing, in a terminal |
| Desktop grant | Rooms carry scoped grants; no raw key exchange |

Each gateway keeps its own key, and keys travel between operators directly, outside chat.

## Pitfalls

- Scanning a /10 tailnet blindly = 65k hosts; the cap refuses >4096. Name the /24s.
- A gateway bound to `127.0.0.1:8642` (loopback-only) is invisible to a LAN scan — it needs
  a tailscale bind or an SSH-plane peer entry (`http://127.0.0.1:<forwarded>`).
- `hermes peer add` is idempotent (register-or-update); re-scanning never duplicates.
- The 401 fingerprint needs no key. `mesh_connect` registers the URL, the operator stores the
  key, and the first `hermes peer dm` is the keyed check — scan finds, connect joins.
- Peer names are `^[a-z0-9][a-z0-9_-]{0,63}$`; the env var uppercases and dash→underscore.
- WS tickets are single-use, 30 s: mint one per connection.
- `groups.create` without `room_id` → bare `invalid_params` (owner-claim check); same for
  `groups.send` without `event_id`. Both required.
- A profile-bound attach fails at the forward layer; attach with root `HERMES_HOME` for the
  host-scoped caller that seats siblings.