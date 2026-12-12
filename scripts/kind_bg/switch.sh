#!/usr/bin/env bash
# switch.sh --to <green|blue> [--dry-run] [--no-sync] [--purge-queues]
# Blue/green cut-over: freeze writers, final data sync (while frozen), parity
# verify, flip dnsmasq names, restart host clients, post-check, restart writers.
# Idempotent; --dry-run prints the ordered steps only.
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
# per-colour fixed IP: names may still point at FROM when we verify/sync
os_url() { [ "$1" = blue ] && echo http://172.30.0.11:30920 || echo http://172.30.0.12:30920; }
mq_url() { [ "$1" = blue ] && echo http://172.30.0.11:30156 || echo http://172.30.0.12:30156; }
# RabbitMQ management login: from the environment (systemd gets it from OpenBao via bao-karaoke-env.service) or the
# rendered tmpfs file. No default login. curl reads the user from a config stream, so the password is not in `ps`.
_mq_env() {
  [ -n "${RABBITMQ_USER:-}" ] && return 0
  local f="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/karaoke/secrets.env"
  [ -r "$f" ] && { set -a; . "$f"; set +a; }
  return 0
}
mq_curl() {
  _mq_env
  curl -K <(printf 'user = "%s:%s"\n' "${RABBITMQ_USER:?RABBITMQ_USER not set (run bao_env.py)}" "${RABBITMQ_PASS:?RABBITMQ_PASS not set}") "$@"
}
# OpenSearch logins, least privilege per step: dump + verify read as `backup` (OS_USER/OS_PASSWORD from the tmpfs backup.env, exported
# here), the load into the new cluster runs as the service login (`karaoke_app`), and only the Dashboards repair uses `admin`.
# The wrappers read the environment when the command RUNS, so a --dry-run never prints a password.
_os_env() {
  local d="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/karaoke" f
  for f in "$d/secrets.env" "$d/backup.env"; do [ -r "$f" ] && { set -a; . "$f"; set +a; }; done
  return 0
}
_os_env
as_app() { OS_USER="${OPENSEARCH_USER:?OPENSEARCH_USER not set (run bao_env.py)}" OS_PASSWORD="${OPENSEARCH_PASSWORD:?OPENSEARCH_PASSWORD not set}" "$@"; }
as_admin() { OS_USER=admin OS_PASSWORD="$(python3 "$HERE/../os_login.py" admin)" "$@"; }
# dashboard/webtui are included: the dashboard's POST /api/follow (and the TUI's
# follow key) can restart karaoke-queue-follow mid-sync and cause count drift.
WRITERS="karaoke-celery-worker karaoke-celery-clap karaoke-celery-sync karaoke-relay karaoke-queue-follow karaoke-dashboard karaoke-webtui"

STATE_DIR="$(dirname "$STATE")"
say() { echo "[switch $FROM->$TO] $*"; }
run() { if [ "$DRY" = 1 ]; then echo "  + $*"; else eval "$*"; fi; }

# The logical dump/load does not preserve aliases or dashboard time ranges.
repair_dashboards() {
  as_admin "$REPO/.venv/bin/python" "$HERE/repair_dashboards.py" \
    --source "$1" --target "$2" --context "$3"
}

say "1. preflight: target $TO_CTX ready"
if [ "$DRY" = 0 ]; then
  kubectl --context "$TO_CTX" wait --for=condition=Ready pod --all -A --timeout=180s >/dev/null
fi

say "2. freeze writers on host"
for u in $WRITERS; do run "systemctl --user stop $u || true"; done
if [ "$DRY" = 0 ]; then
  # safety net: if anything below aborts, do not leave the writers stopped
  trap 'for u in $WRITERS; do systemctl --user start "$u" >/dev/null 2>&1 || true; done' EXIT
fi
if [ "$DRY" = 0 ]; then
  sleep 5
  ready="$(mq_curl -fsS "$(mq_url "$FROM")/api/queues" | \
    python3 -c 'import json,sys; print(sum(q.get("messages_ready",0) for q in json.load(sys.stdin)))')"
  if [ "$ready" -gt 0 ]; then
    if [ "$PURGE" = 1 ]; then
      say "   $ready queued messages: purging (--purge-queues)"
      run "mq_curl -fsS -X DELETE $(mq_url "$FROM")/api/queues/%2F/celery/contents || true"
    else
      echo "ABORT: $ready messages ready on $FROM; drain them or rerun with --purge-queues" >&2
      for u in $WRITERS; do systemctl --user start "$u" || true; done
      exit 1
    fi
  else
    say "   queues drained"
  fi
fi

if [ "$NOSYNC" = 0 ]; then
  say "3. final sync $FROM -> $TO (OpenSearch + Postgres)"
  run "\"$REPO/.venv/bin/python\" \"$HERE/os_dump.py\" dump --url $(os_url "$FROM") --out /tmp/switch-os-$TO --include 'karaoke-*' 'tracks*'"
  run "as_app \"$REPO/.venv/bin/python\" \"$HERE/os_dump.py\" load --url $(os_url "$TO") --in /tmp/switch-os-$TO --recreate"
  if [ "$DRY" = 0 ]; then
    repair_dashboards "$(os_url "$FROM")" "$(os_url "$TO")" "$TO_CTX"
  else
    echo "  + repair dashboards aliases and time ranges on $TO_CTX"
  fi
  run "bash \"$HERE/pg_backup.sh\" $FROM_CTX"
  run "sudo -n -u postgres pg_dump -Fc -d karaoke_k8s | kubectl --context $TO_CTX -n karaoke exec -i deploy/postgres -- pg_restore -U karaoke --clean --no-owner --no-privileges -d karaoke"
else
  say "3. --no-sync: skipping final data sync"
fi

say "4. verify parity AFTER freeze/sync"
if [ "$DRY" = 0 ]; then
  "$REPO/.venv/bin/python" "$HERE/verify.py" --a-os "$(os_url "$FROM")" --b-os "$(os_url "$TO")" \
    --out "/tmp/restore-test-$(date -u +%Y%m%dT%H%M%SZ).md" || { echo "verify failed; aborting (writers left stopped)" >&2; exit 1; }
fi

say "5. flip dnsmasq names -> $TO"
run "sudo -n python3 \"$HERE/hosts.py\" $TO --out $HOSTS"
run "sudo pkill -HUP dnsmasq || true"
run "mkdir -p \"$STATE_DIR\""
run "printf 'color=%s\\ncontext=%s\\nswitched_at=%s\\n' $TO $TO_CTX \"$(date -u +%FT%TZ)\" > $STATE"
if [ "$DRY" = 0 ]; then
  got="$(dig +short os.active.karaoke.internal @127.0.0.1 | head -1)"
  say "   os.active -> $got (want $(os_url "$TO" | sed -E 's#http://([^:]+):.*#\1#'))"
fi

say "6. restart host clients"
run "systemctl --user restart karaoke.target || true"

say "7. post-checks"
if [ "$DRY" = 0 ]; then
  sleep 5
  curl -fsS "$(os_url "$TO" | sed -E 's#:30920#:30800#')/health" && echo || echo "   API health FAILED"
  for u in $WRITERS; do systemctl --user start "$u" || true; done
  trap - EXIT
  say "   writers restarted"
fi
say "done. $FROM left idle for the rollback window."
