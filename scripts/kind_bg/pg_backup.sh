#!/usr/bin/env bash
# pg_backup.sh <kube-context> [backup-dir]
# Dump the in-cluster Postgres and load it into a SEPARATE host database
# (karaoke_k8s), swapping atomically only after a clean restore. Never writes the
# live host DBs. Also drops the dump into the current backup dir if given.
set -euo pipefail

CTX="${1:-kind-karaoke}"
OUTDIR="${2:-}"
DST=karaoke_k8s
TMP=karaoke_k8s_restore_tmp
PREV=karaoke_k8s_prev

for forbidden in karaoke karaoke_test; do
  [ "$DST" = "$forbidden" ] && { echo "refusing: target DB '$DST' is protected"; exit 2; }
done

work="$(mktemp -d)"; trap 'rm -rf "$work"' EXIT
dump="$work/karaoke-k8s.dump"

if ! kubectl --context "$CTX" -n karaoke get deploy/postgres >/dev/null 2>&1; then
  echo "[pg] no in-cluster postgres in $CTX; nothing to back up"; exit 0
fi
echo "[pg] dumping in-cluster postgres ($CTX)"
kubectl --context "$CTX" -n karaoke exec deploy/postgres -- pg_dump -Fc -U karaoke karaoke > "$dump"
[ -s "$dump" ] || { echo "[pg] empty dump, abort"; exit 1; }

echo "[pg] restore into $TMP on host"
dropdb --if-exists "$TMP"
createdb "$TMP"
pg_restore --no-owner -d "$TMP" "$dump"

echo "[pg] atomic swap -> $DST"
psql -d postgres -c "ALTER DATABASE $DST RENAME TO $PREV" 2>/dev/null || true
psql -d postgres -c "ALTER DATABASE $TMP RENAME TO $DST"
dropdb --if-exists "$PREV"

cnt="$(psql -d "$DST" -Atc 'select count(*) from tracks' 2>/dev/null || echo '?')"
echo "[pg] host $DST ready (tracks=$cnt)"

if [ -n "$OUTDIR" ]; then
  mkdir -p "$OUTDIR/postgres"; cp "$dump" "$OUTDIR/postgres/karaoke-k8s.dump"
  echo "[pg] dump copied into $OUTDIR/postgres/"
fi
