#!/usr/bin/env bash
# switch.sh --to <green|blue> [--dry-run] [--no-sync] [--purge-queues]
# Blue/green cut-over: freeze writers, final data sync, flip dnsmasq names, restart
# host clients, post-check. Idempotent; --dry-run prints the ordered steps only.
set -euo pipefail

TO=""; DRY=0; NOSYNC=0; PURGE=0
while [ $# -gt 0 ]; do case "$1" in
  --to) TO="$2"; shift 2;;
  --dry-run) DRY=1; shift;;
  --no-sync) NOSYNC=1; shift;;
  --purge-queues) PURGE=1; shift;;
  *) echo "unknown arg: $1"; exit 2;;
esac; done
[ "$TO" = green ] || [ "$TO" = blue ] || { echo "usage: switch.sh --to <green|blue>"; exit 2; }

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO=/home/tina/karaoke
STATE="$HOME/.config/karaoke/active-cluster"
HOSTS=/etc/dnsmasq.karaoke-hosts
FROM="$(sed -n 's/^color=//p' "$STATE" 2>/dev/null || echo blue)"
ctx() { [ "$1" = blue ] && echo kind-karaoke || echo "kind-karaoke-$1"; }
TO_CTX="$(ctx "$TO")"; FROM_CTX="$(ctx "$FROM")"
# per-colour OpenSearch over the fixed IP (names may still point at FROM)
os_url() { [ "$1" = blue ] && echo http://172.30.0.11:30920 || echo http://172.30.0.12:30920; }
WRITERS="karaoke-celery-worker karaoke-celery-clap karaoke-celery-sync karaoke-queue-follow"

say() { echo "[switch $FROM->$TO] $*"; }
run() { if [ "$DRY" = 1 ]; then echo "  + $*"; else eval "$*"; fi; }

say "1. preflight: target $TO_CTX ready"
if [ "$DRY" = 0 ]; then
  kubectl --context "$TO_CTX" wait --for=condition=Ready pod --all -A --timeout=180s >/dev/null
  "$REPO/.venv/bin/python" "$HERE/verify.py" --a-os "$(os_url "$FROM")" --b-os "$(os_url "$TO")" \
    --out "/tmp/restore-test-$(date -u +%Y%m%dT%H%M%SZ).md" || { echo "verify failed; aborting"; exit 1; }
fi

say "2. freeze writers on host"
for u in $WRITERS; do run "systemctl --user stop $u || true"; done
if [ "$PURGE" = 1 ]; then
  run "curl -fsS -u guest:guest -X DELETE http://mq.$FROM.karaoke.internal:30156/api/queues/%2F/celery/contents || true"
else
  say "   (not purging; ensure queues drained manually if needed)"
fi

if [ "$NOSYNC" = 0 ]; then
  say "3. final sync $FROM -> $TO (OpenSearch + Postgres)"
  run "\"$REPO/.venv/bin/python\" \"$HERE/os_dump.py\" dump --url $(os_url "$FROM") --out /tmp/switch-os-$TO --include 'karaoke-*' 'tracks*'"
  run "\"$REPO/.venv/bin/python\" \"$HERE/os_dump.py\" load --url $(os_url "$TO") --in /tmp/switch-os-$TO --recreate"
  run "bash \"$HERE/pg_backup.sh\" $FROM_CTX"
  run "pg_dump -Fc -d karaoke_k8s | kubectl --context $TO_CTX -n karaoke exec -i deploy/postgres -- pg_restore --clean --no-owner -d karaoke || true"
else
  say "3. --no-sync: skipping final data sync"
fi

say "4. flip dnsmasq names -> $TO"
run "python3 \"$HERE/hosts.py\" $TO | sudo tee $HOSTS >/dev/null"
run "sudo pkill -HUP dnsmasq || true"
run "mkdir -p $(dirname "$STATE")"
run "printf 'color=%s\\ncontext=%s\\nswitched_at=%s\\n' $TO $TO_CTX \"$(date -u +%FT%TZ)\" > $STATE"
if [ "$DRY" = 0 ]; then
  got="$(dig +short os.active.karaoke.internal @127.0.0.1 | head -1)"
  say "   os.active -> $got (want $(os_url "$TO" | sed -E 's#http://([^:]+):.*#\1#'))"
fi

say "5. restart host clients"
run "systemctl --user restart karaoke.target"

say "6. post-checks"
if [ "$DRY" = 0 ]; then
  sleep 5
  curl -fsS "http://api.active.karaoke.internal:30800/health" && echo || echo "   API health FAILED"
fi
say "done. $FROM left idle for rollback. Re-enable writers when confident:"
echo "   for u in $WRITERS; do systemctl --user start \$u; done"
