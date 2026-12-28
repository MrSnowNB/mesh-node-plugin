# mesh-node

A group chat manager for Hermes. Each machine hosts one room and seats bots from other machines in
it. The bot's room address stays `http://127.0.0.1:<port>` on the room home; only the link behind
that address changes, so moving the chat to another path never touches a seat.

Hermes already does the rest: the room, delivery, history, and members who are offline. This plugin
does two things.

1. **Keep a pipe up.** `127.0.0.1:<port>` on the room home reaches the other machine's gateway.
2. **Keep the seats filled.** Invite, register, renew.

There are no model tools. The mesh runs without the model.

```
/mesh                          show links and channels, and anything wrong with the service
/mesh nearby                   show trusted machines and others on this network
/mesh sync                     seat this room's bots, renew their invites
/mesh channel <name> [link]    move the chat to another channel
/mesh up | down [link]         the on/off switch for a link
/mesh key [link]               make the link's key and print what the far machine needs
```

## Discovery: machines find each other

`mesh_discover.py watch` finds the trusted machines on the current network and puts them in Hermes's
machine list, so their agents appear in Desktop. No model is involved.

A machine is its Hermes install ID and host key. An address is only what was observed last, and it is
stored in one generated file, `~/.ssh/hermes_mesh_config`. The machine list dials `hermes-<id>`, so a
new address changes nothing there. A reused address that reaches another machine is refused.

It looks for LAN announcements (`avahi` or `dns-sd`), then the direct addresses Tailscale has found,
then tailnet addresses. Tailscale is optional. A working route is kept.

Trust is yours, once: `~/.hermes/mesh/machines.json` lists each machine (format: top of
`mesh_discover.py`), and each machine's `~/.ssh/id_hermes_mesh.pub` goes in the others'
`authorized_keys`. That key opens a shell, because Desktop runs Hermes on the far machine. Tailscale
SSH is not used, so run OpenSSH on another port where it holds 22.

Unknown machines are shown, never added. An offline machine stays listed. To drop a machine, remove it
from `machines.json` first; otherwise the next pass lists it again.

```bash
cp ~/.hermes/plugins/mesh-node/systemd/mesh-discover.service ~/.config/systemd/user/
systemctl --user enable --now mesh-discover
```

## Sync: one room per machine

`/mesh sync` makes this machine's room exist and seats the bots listed for it. It keeps everyone
already in the room, never edits another machine's room, stops at six seats, and renews invites. An
idle seat's invite lapses after 24 hours; the service below renews it. Format: top of `mesh_sync.py`.

Each listed bot needs its own `API_SERVER_KEY`, approvals on, and `gateway.room_link_url` set to the
address the room home uses. Save its key on the home as `HERMES_PEER_<NAME>_KEY` in the root `.env`.

Six seats per room means a full mesh, where every bot sits in every room, tops out at six machines.

## Channels: change what carries the chat

`/mesh channel` changes only the connection behind the room address, so the seat, invite and
gateway are left alone. A failed switch goes back to the previous channel.

Links live in `~/.hermes/mesh/channels.json` (format: top of `mesh_channel.py`). Each link names the
key it may use (`identity`, required). Then run `/mesh key <link>`. It makes that key if it is
missing and prints the far machine's setup:

1. Copy `scripts/mesh-hold.sh` to `~/.hermes/mesh/mesh-hold.sh` there, mode 700.
2. Add the printed line to that user's `~/.ssh/authorized_keys`. It allows only this link's ports and
   no shell:

```
restrict,port-forwarding,permitlisten="127.0.0.1:18661",permitopen="127.0.0.1:9",command="$HOME/.hermes/mesh/mesh-hold.sh k1a2b3c4d5e6f" ssh-ed25519 ...
```

Port 9 stands for none. The name after `mesh-hold.sh` comes from the key, so two machines that share a
hostname never share a hold file. `mesh-hold.sh` never runs what the client sends: it only marks this
key's live link and ends a dead one that still holds the port. A link that cannot make that mark is
not counted as up.

`/mesh key` also says whether the far machine's host key is pinned in `~/.hermes/mesh/known_hosts`
under the link's name. Every channel must present that key. Read the fingerprint on the far machine
before you pin it.

A failed dial names its cause: the key is not accepted yet, nothing answers on that address (the
network, a firewall, or a tailnet access rule; a tagged tailnet node can ping a machine and still be
denied TCP to it), no SSH server, or a host key that is missing or changed.

A channel that reaches Tailscale SSH is refused before dialing: Tailscale SSH ignores
`authorized_keys`, so the key's limits would not apply. Run OpenSSH on another port on the tailnet
address and give the channel as `100.x.y.z:2222`.

## Link types: the technology is replaceable too

A channel is an address plus the link type that carries it. A plain address means `openssh`, the only
link type shipped. Another technology is one file, `link_<type>.py`, with three functions: `up`,
`down` and `check` (contract at the top of `link_openssh.py`). It has to carry the same 127.0.0.1
ports, encrypted, to the right machine. Then it is one more channel:

```
"channels": {"lan": "192.0.2.10", "other": {"type": "sometype", "address": "..."}}
```

One end dials. The other end uses `"links": {}` and still runs its own room with `/mesh sync`.

## Staying up

`systemd/mesh-link.service` runs `mesh_sync.py watch`: it checks links every 5 seconds and seats every
10 minutes, with no model involved. A dropped link reconnects on its channel, or on the next one
listed. It stays there until you run `/mesh channel`. `/mesh down` keeps a link off until `/mesh up`.
A link that dies silently takes about 15 seconds to notice, plus the time to try the dead channel.

The service is a user unit, so run `loginctl enable-linger $USER` once (needs sudo) or it stops at
logout and does not start after a reboot. `/mesh` says so when the service is not running, is running
but not enabled, or linger is off.

## Install

```bash
hermes plugins install MrSnowNB/mesh-node-plugin
hermes plugins enable mesh-node
cp ~/.hermes/plugins/mesh-node/systemd/mesh-link.service ~/.config/systemd/user/
systemctl --user enable --now mesh-link
```

## Layout

```
plugin.yaml            manifest
__init__.py            register(ctx): the /mesh command
mesh_discover.py       finds trusted machines and lists them
mesh_sync.py           /mesh sync, the command entry point, and the watch loop
mesh_channel.py        links, channels, switching and failover
link_openssh.py        the openssh link type (up, down, check)
mesh_rooms.py          one groups.* call to this machine's gateway
scripts/mesh-hold.sh   forced command for the chat key on the far machine
systemd/               the watch service
```

`websockets` is the only dependency, and every Hermes venv has it.

MIT — Mark Snow Jr (GarageAGI)
