#!/bin/sh
# Forced command for a mesh chat key, on the far machine. It never runs what the client sends.
#   claim    remember which sshd process carries this key's current link
#   release  end that one process, so a dead link stops holding the chat port
# authorized_keys: command="$HOME/.hermes/mesh/mesh-hold.sh <link>",restrict,port-forwarding,... ssh-ed25519 ...
name=$1
case "$name" in ''|*[!A-Za-z0-9._-]*) exit 2 ;; esac
file="$HOME/.hermes/mesh/hold-$name"

started() {  # tells a process from a later one that reused its pid
    if [ -r "/proc/$1/stat" ]; then sed 's/.*) //' "/proc/$1/stat" | cut -d' ' -f20
    else ps -o lstart= -p "$1"; fi
}
is_sshd() { case "$(ps -o args= -p "$1" 2>/dev/null)" in sshd*|*/sshd*) return 0 ;; *) return 1 ;; esac; }

case "$SSH_ORIGINAL_COMMAND" in
claim)
    pid=$PPID
    while [ "$pid" -gt 1 ] && ! is_sshd "$pid"; do pid=$(ps -o ppid= -p "$pid" | tr -d ' '); done
    [ "$pid" -gt 1 ] || exit 1
    umask 077; echo "$pid $(started "$pid")" > "$file" ;;
release)
    [ -r "$file" ] || exit 1
    read -r pid when < "$file"
    case "$pid" in ''|*[!0-9]*) exit 1 ;; esac
    is_sshd "$pid" && [ "$(started "$pid")" = "$when" ] || exit 1
    kill "$pid"
    for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    rm -f "$file" ;;
*) exit 1 ;;
esac
