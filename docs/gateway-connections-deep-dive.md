# Deep dive: `gateway_connections.py` — and the Mesh-Node update

*Source read: `Work/lal-043/hermes-agent/hermes_cli/gateway_connections.py` (504 lines),
`gateway_connections_normalize.py` (598), `web_routers/gateway_connections.py` (117),
`subcommands/peer.py`, `gateway/hosted_rooms.py`, `gateway/hosted_room_peer.py`,
`gateway/platforms/api_server.py`. Live-tested against this install.*

---

## 1. What the module is

**The machine's saved gateway connections: ONE list that native Desktop and every browser
on the machine's Webapp read and write.** It is the registry behind Desktop's Connections
page — not the peer list, not the mesh; the canonical memory of *every gateway this machine
knows how to dial*.

Two files, one lock contract, beside the UI preferences store (profile home names the root):

| File | Contents |
|---|---|
| `<root>/gateway-connections.json` | The v2 connection registry + `revision` + `importedFrom` |
| `<root>/gateway-connection-tokens.json` | OAuth sign-ins: `tokens` (by connection id) + `unbound` (by base URL) |

Mode 0600. The Electron twin is `electron/gateway-connections-store.ts`; the normalizer is
the Python twin of `apps/desktop/electron/connection-registry.ts`, and a shared fixture file
(`tests/fixtures/gateway_connections/normalize_cases.json`) runs through both — change one,
change both.

## 2. The durability contract (the part worth stealing)

Every writer, Desktop or Python, obeys the same rules:

- **Directory lock** `<store>.lock` (reuses `ui_preferences._store_lock`). A lock held past
  the stale limit and broken by another writer is detected via `still_ours()` — the write is
  *refused* (`ConnectionStoreBusy`), not forced, so a takeover never drops the other writer's
  save.
- **Replace the file whole** by temp + rename (`atomic_json_write`). No in-place edits, ever.
- **Corrupt file ≠ empty store.** Unparseable content is copied aside as `.corrupt-<ms>` and
  then treated as no store; only a *missing* file means "no store". An unreadable file refuses
  (`ConnectionStoreBusy`) rather than reading as empty.
- **`revision` counter** increments on every landed change; an unchanged registry writes
  nothing. Consumers can diff stores by revision.
- **`importedFrom`** records which Desktop userData dirs were merged in, so a connection
  removed here is never re-imported.
- **Carried keys** (`importedFrom`, `importNotices`, `quarantinedOverflow`) survive every
  rewrite verbatim — quarantined user data is never lost.

## 3. Secrets

- Stored as envelopes: `{"encoding": "plain", "value": ...}`. The one exception: a secret
  Desktop could not decrypt at import time stays a `safeStorage` envelope (named in
  `importNotices`), reads as *unset* in Python, and Desktop converts it to plain on its next
  write once its keychain answers.
- `_plain()` is the single read path; `_token_preview()` leaks at most `...last6`.
- **`public_registry()`** is Electron's `sanitizeConnectionsRegistry` shape: `tokenSet` (bool),
  `tokenPreview`, `headerNames` — never a token or header value crosses to a client. The web
  router answers only in this shape.
- Forbidden headers (`authorization`, `host`, `cookie`, `x-hermes-session-token`, ...) are
  dropped at normalize time; header values are CR/LF-stripped.

## 4. The normalizer (pure functions, TS parity)

`normalize_registry` guarantees, on every read:

- **Exactly one `local` entry** (id `local`, reserved; inserted if absent).
- **Kinds**: `local | remote | cloud | ssh`. Anything else quarantines
  (`entry-unrecognized-kind`).
- **Labels**: required, ≤64 chars, uniqued by suffix (`"Homelab 2"`), never dropped. Ids are
  label slugs (`connection_id_for_label`), collision-suffixed, never `local`.
- **Malformed entries never abort the load** — each bad row quarantines with a reason
  (`entry-missing-url`, `entry-normalization-failed`, ...), cap 20, overflow carried verbatim.
- **`primary`/`lastUsed` always name an entry** (else fall back to `local`/primary).
- **Dedup at save**: label collision, URL collision (`_url_key`), and SSH target collision
  (`user@host:port::remoteProfile`) each raise `DuplicateConnection`.
- **URL normalization**: scheme-less gets `http://`, query/fragment/trailing slash stripped,
  http(s) only, default ports dropped, IPv6 bracketed.
- **SSH config**: host/user/port/keyPath/remoteHermesPath/remoteProfile; reserved remote
  profiles (`hermes`, `test`, `tmp`, `root`, `sudo`) rejected; `agentExec` flag.
- **`merge_connection_input`**: fields the editor doesn't carry survive an edit (inherit on
  absent key), and a row that *moves URL* drops its cloud machine link so the next listing
  can't move it back.

## 5. The OAuth token store (binding discipline)

- `tokens` keyed by connection id; `unbound` keyed by base URL (a sign-in for a URL no entry
  names yet). Each set carries the `baseUrl` it was issued by.
- **A set read for an entry naming another URL reads as signed out** — re-point protection.
- `write_tokens(..., issued_by=...)` re-reads the entry under the tokens lock and refuses a
  set whose issuer it no longer names: *a re-point landing while the remote answered never
  binds one host's tokens to another.*
- Registry writes that remove an entry or change `url`/`authMode` drop that entry's token set
  (`_signed_in_ids_gone` + `drop_tokens`, with `machinePassSource` care for cloud passes).
- `dial_snapshot(id)` is the one-read dial contract: `{entry, url, token, headers, tokens}` —
  callers dial `url` and nothing else, because credentials read by id in a second lookup could
  belong to an address the entry was re-pointed to meanwhile.

## 6. Server fields (the sync's private columns)

`SERVER_FIELDS = (cloudAccountId, cloudMachineId, autoDiscovered, cloudSelfAccountId,
cloudSelfLabel)` — written only by `cloud_agents.sync`, never from a client save: a save drops
them, an edit keeps the stored row's (unless the row moved address). `mutate_registry(change)`
is the sync's own whole-registry writer under the same lock.

## 7. Surface map

```
Desktop (Electron)  ──┐
Webapp /api/gateway-connections ──┤──► gateway_connections.py ──► gateway-connections.json
hermes peer CLI (separate list)   │         │                     gateway-connection-tokens.json
                                  │         ├── probe: GET /api/status, X-Hermes-Session-Token / Bearer
                                  │         ├── reach: relay proxy resolve_target (per-request dial)
                                  │         └── ssh: managed tunnel + owned serve session token
                                  └── cloud_agents.sync ──► mutate_registry (machine rows)
```

- **Web router**: GET (list + stale cloud reconcile), POST save (closes relayed sockets when
  the dial ends up different), DELETE (forgets reach cache + machine pass), launch-mode,
  last-used, primary, and `/{id}/test` → `probe_connection`.
- **Probe**: `GET <url>/api/status` with the entry's credential — `X-Hermes-Session-Token`
  (token mode), `Authorization: Bearer` (oauth), machine pass for cloud rows; 401/403 =
  "refused the saved credential". **This is the fingerprint the mesh scan reuses** (against
  `/v1/capabilities`, whose 401 body says `gateway_auth_error`).
- **`local_machine_display_name`**: presentation-only heuristic that rejects URL/IPv6/
  host:port/user@host shapes from the `local` row's label, so an untitled profile reads as
  the machine's real name on the machine named that.

## 8. This machine right now

`~/.hermes/gateway-connections.json` (revision 35): `local` + three **ssh** rows —
node-a (`<tailnet-ip>`), node-b (`<tailnet-ip>`), node-c (`<tailnet-ip>`) — all
tailnet IPs, key paths + remote hermes paths. Separately, `config.yaml → bot_peers` +
`HERMES_PEER_*_KEY` in `.env` hold the **peer** list (a LAN entry `<lan-ip>:<port>`,
tailnet peers, ssh-plane forwards). **Saved connections and peers are two lists that meet at
the dial**: Desktop dials the registry; `hermes peer dm` dials bot_peers; hosted rooms want
both.

## 9. The Mesh-Node update

Mesh doctrine: **a node computes and communicates.** The stock `api_server` platform is
already the mesh transport — every gateway answers `/v1/capabilities`, and a keyed gateway's
own 401 `gateway_auth_error` fingerprint *proves* it is Hermes without any credential. No
mDNS needed for a first join; the scan is the beacon.

**Workflow (now the `mesh-node` plugin):**

1. `mesh_scan(subnets, ports)` — sweep LAN /24s and named tailnet /24s (cap 4096 hosts;
   a /10 is 65k, so name the subnets). Hits: `{host, port, hermes, auth}`. Merges in
   `hermes peer list`.
2. `mesh_connect(name, url)` — **keyless by design**: unkeyed fingerprint pre-check, then
   `hermes peer add` with the URL only. A peer key would land in the tool call, the chat
   transcript and the process list, so the operator stores it with
   `hermes peer add <name> --url <url> --key <key>` in a terminal; the result reports
   `key_set` and the exact operator command.
3. `mesh_chat(action=join)` — the join handshake: `hermes peer dm` each peer the join
   template; peers answer with name + URL; connect them back. Keys travel between operators,
   outside chat.

**Group chat = the `groups.*` WS RPC surface (verified live 2026-12-22).** The gateway serves
JSON-RPC on `/api/ws` (protocol `hermes-gateway-v1`); `hermes gateway attach` mints a
single-use 30 s ticket — run with the **root** `HERMES_HOME` for the host-scoped caller.
`mesh_rooms.py` wraps it (`mesh_room` tool):

- `groups.create {room_id, name, members}` — **room_id required**
  (`^[A-Za-z0-9][A-Za-z0-9._:-]*$`; without it the owner-claim check answers a bare
  `invalid_params`), roster 2–6 `{member_id, profile, handle, display_name?}`.
- Seating (`gateway/session_hosted_members.py`): a profile-bound caller seats its own
  profile plus the profiles its `hosted_rooms.profiles` entries name; a host-scoped caller
  seats any served sibling. A profile-bound attach from a multiplexed profile fails at the
  forward layer — attach at root.
- `groups.send {room_id, event_id, payload: {thread_id, text}}` — **event_id required**
  (any client string, normalized to `user:<sha>`); `thread_id: "main"`. The room driver
  then runs member turns — members really answer (observed: `message.member` at seq 2).
- `groups.list` / `groups.log` / `groups.state` / `groups.disband`.
- Cross-gateway members (`target.kind: peer`) need the scoped-grant flow
  (`groups.peer.invite`/`register`, protocol v2 — Desktop bootstraps, the target gateway
  verifies) plus a room_link capability; this gateway reports it disabled
  (`execution_policy_unsupported`) today, so the multi-host plane runs on `hermes peer dm`
  while `mesh_room` seats the local (multiplexed) roster.

**Scope, honestly:** verified end-to-end on one install = local multi-profile coordination.
Cross-host *room* membership is the next step, not a proven claim.

**Pitfalls learned live:**

- `HERMES_HOME` points at a profile; peer keys live in the **install root** `.env` — resolve
  profile first, then root.
- A gateway bound to `127.0.0.1:8642` is invisible to LAN scans (this one binds tailscale +
  loopback); it joins via the ssh plane or a tailscale bind instead.
- `hermes peer add` is idempotent (register-or-update); `peer remove` keeps the env key line.
- Scan finds, connect joins: the 401 fingerprint needs no key, the registration does.