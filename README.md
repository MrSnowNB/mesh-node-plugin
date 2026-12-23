# mesh-node

**The Mesh-Node update: nodes that find each other.** A Hermes plugin workflow where an
agent scans the local network, discovers other Hermes gateways, connects them as peers, and
seats them into a hosted group chat for coordination.

A **node** computes and communicates. The stock `api_server` platform is already the mesh
transport — every gateway answers `/v1/capabilities`, and a keyed gateway's own 401
`gateway_auth_error` fingerprint proves it is Hermes *without any credential*. No mDNS
needed for a first join; the scan is the beacon.

## Tools

| Tool | What it does |
|---|---|
| `mesh_scan` | Sweep subnets/tailnet for Hermes gateways (fingerprint via the 401); merge in `hermes peer list` |
| `mesh_connect` | Fingerprint pre-check → `hermes peer add` with the URL only → reports whether the operator has stored the peer's key |
| `mesh_chat` | Join handshake: `hermes peer dm` each peer the join template |
| `mesh_room` | Hosted group chat over the gateway's `groups.*` WS RPC: create / send / list / log / read / state / disband. `read` reduces a log to the discussion and follows the cursor to the end of it |

## Sync: one room per machine

`/mesh sync` makes this machine's room exist and seats the bots listed for it. It keeps everyone
already in the room, never edits another machine's room, stops at six seats, and renews invites. An idle
seat's invite lapses after 24 hours; the service below renews it. Format: top of `mesh_sync.py`.

Each listed bot needs its own `API_SERVER_KEY`, approvals on, and `gateway.room_link_url` set to the
address the room home uses. Save its key on the home as `HERMES_PEER_<NAME>_KEY` in the root `.env`.

## Channels: change what carries the chat

A bot's room address stays `http://127.0.0.1:<port>` on the room home. `/mesh channel` changes only
the SSH connection behind it, so the seat, invite and gateway are left alone. OpenSSH is the only
link type shipped; Tailscale is one optional channel.

```
/mesh                          show links and channels
/mesh channel <name> [link]    move the chat to another channel
/mesh up | down [link]         reconnect or disconnect
```

Links live in `~/.hermes/mesh/channels.json` (format: top of `mesh_channel.py`). Pin the far
machine's host key in `~/.hermes/mesh/known_hosts` under the link's name; every channel must present
that key. A failed switch goes back to the previous channel. On the far machine, limit the key:

```
restrict,port-forwarding,permitlisten="127.0.0.1:18661",permitopen="127.0.0.1:9",command="$HOME/.hermes/mesh/mesh-hold.sh <link>" ssh-ed25519 ...
```

If the far machine also hosts bots for this one's room, set `permitopen` to its gateway port instead.

Copy `scripts/mesh-hold.sh` there first (mode 700). It never runs what the client sends: it only marks
this key's live link and ends a dead one that still holds the port.

## Link types: the technology is replaceable too

A channel is an address plus the link type that carries it. A plain address means `openssh`. Another
technology is one file, `link_<type>.py`, with three functions: `up`, `down` and `check` (contract at
the top of `link_openssh.py`). It has to carry the same 127.0.0.1 ports, encrypted, to the right
machine. Then it is one more channel:

```
"channels": {"lan": "192.0.2.10", "other": {"type": "sometype", "address": "..."}}
```

One end dials. The other end uses `"links": {}` and still runs its own room with `/mesh sync`.

## Staying up

`systemd/mesh-link.service` runs `mesh_sync.py watch`: it checks links every 5 seconds and seats every
10 minutes, with no model involved. A dropped link reconnects on its channel, or on the next one
listed. It stays there until you run `/mesh channel`. `/mesh down` keeps a link off until `/mesh up`.
A link that dies silently takes about 15 seconds to notice, plus the time to try the dead channel.

## The workflow

1. **Scan** — `mesh_scan` with the planes in play (local /24s; named tailnet /24s — a /10
   is 65k hosts, the cap refuses >4096).
2. **Connect** — `mesh_connect` each hit. The operator stores each peer's key in a terminal
   (`hermes peer add <name> --url <url> --key <key>`), or the room uses Desktop grants. Keys stay
   out of tool calls and chat.
3. **Join the chat** — `mesh_chat` DMs the join template; peers answer with name + URL;
   connect them back. `mesh_room action=create` seats the roster into a real group chat —
   the room driver runs member turns, so agents coordinate in the room.

## The room contract (verified live)

The gateway serves JSON-RPC on `/api/ws` (`hermes-gateway-v1`); `hermes gateway attach`
mints a single-use 30 s ticket (root `HERMES_HOME` for the host-scoped caller):

- `groups.create {room_id, name, members}` — room_id **required**
  (`^[A-Za-z0-9][A-Za-z0-9._:-]*$`), 2–6 members `{member_id, profile, handle}`.
- Seating: a profile-bound caller seats its own profile + `hosted_rooms.profiles` entries;
  a host-scoped caller seats any served sibling.
- `groups.send {room_id, event_id, payload: {thread_id, text}}` — event_id **required**;
  `thread_id: "main"`; the driver then runs member turns.
- `groups.log` answers `{authority, cursor, events, has_more, latest_seq}` — one window
  per call. `mesh_room action=read` reduces the window to the discussion (message text
  only; driver events like `turn.settled` dropped and counted) and then **follows the
  cursor** page by page (cap 20, deduped by seq) until the log is exhausted, so one call
  returns the whole discussion instead of a snapshot window.
- Cross-gateway members (`target.kind: peer`) need the scoped-grant flow
  (`groups.peer.invite`/`register`) + a room_link capability; until enabled, other machines
  coordinate over `hermes peer dm`.

## Install

```bash
hermes plugins install MrSnowNB/mesh-node-plugin
# or drop the directory into ~/.hermes/plugins/ (or the profile's plugins/) and:
hermes plugins enable mesh-node
```

Config (`mesh_node.*`): `subnets`, `ports` (default 8642), `timeout` — scalars or block/flow
YAML lists; tool arguments win over the config.

Sibling seating (root config, once per house):

```bash
hermes config set hosted_rooms.profiles.<name> ~/.hermes/profiles/<name>
```

## Layout

```
plugin.yaml        manifest v2 + config schema
__init__.py        register(ctx): 4 tools + setup skill
mesh.py            scan / connect / peers (stdlib only)
mesh_rooms.py      groups.* over the gateway WS RPC (websockets)
skills/setup/      the join/leave workflow + trust models + pitfalls
docs/              gateway_connections.py deep dive
```

Stdlib only for discovery; `websockets` is the single declared dependency (present in every
Hermes venv).

## Scope (honest claim)

Verified end-to-end on one install: **local multi-profile coordination** — one multiplexed
gateway seating several profiles in a hosted room, with the room driver running member
turns. Cross-host coordination (independently administered gateways sharing one room) is the
next step: peers connect and DM each other today; true cross-gateway *room* membership needs
the scoped-grant flow (`groups.peer.invite`/`register`) and a room_link capability the peer
gateway enables. The two modes are not conflated: `mesh_chat` + `mesh_connect` cover the
multi-host plane; `mesh_room` seats the local roster today.

MIT — Mark Snow Jr (GarageAGI)