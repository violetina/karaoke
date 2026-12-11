#!/usr/bin/env bash
# pg_backup.sh <kube-context> [backup-dir]
# Dump the in-cluster Postgres and load it into a SEPARATE host database
# (karaoke_k8s), swapping atomically only after a clean restore. Never writes the
# live host DBs. Also drops the dump into the current backup dir if given.
set -euo pipefail

CTX="${1:-kind-karaoke-green}"
OUTDIR="${2:-}"
DST=karaoke_k8s
TMP=karaoke_k8s_restore_tmp
PREV=karaoke_k8s_prev

for forbidden in karaoke karaoke_test; do
  [ "$DST" = "$forbidden" ] && { echo "refusing: target DB '$DST' is protected"; exit 2; }
done

# Host Postgres has no role for the desktop user: wrap the host-side psql tools.
# The systemd --user timer runs as tina, so use passwordless sudo to postgres.
if [ "$(id -un)" = postgres ]; then
  PSQL=(/usr/bin/psql); CREATEDB=(/usr/bin/createdb); DROPDB=(/usr/bin/dropdb); PGRESTORE=(/usr/bin/pg_restore)
else
  PSQL=(sudo -n -u postgres /usr/bin/psql)
  CREATEDB=(sudo -n -u postgres /usr/bin/createdb)
  DROPDB=(sudo -n -u postgres /usr/bin/dropdb)
  PGRESTORE=(sudo -n -u postgres /usr/bin/pg_restore)
fi

# Host-side tools run as postgres (sudo). postgres cannot traverse /home/tina (mode 750), so it must NOT be handed a
# file path under it: pg_restore reads the dump from STDIN (tina opens the file, postgres only receives the stream).
# Passing the path made every nightly run fail with "could not open input file: Permission denied" from 2026-12-06.
BACKUP_ROOT="${BACKUP_ROOT:-/home/tina/karaoke-backups}"
work="$(mktemp -d "$BACKUP_ROOT/.pgdump.XXXXXX")"; trap 'rm -rf "$work"' EXIT
chmod 755 "$work"
dump="$work/karaoke-k8s.dump"

if ! kubectl --context "$CTX" -n karaoke get deploy/postgres >/dev/null 2>&1; then
  echo "[pg] no in-cluster postgres in $CTX; nothing to back up"; exit 0
fi
echo "[pg] dumping in-cluster postgres ($CTX)"
kubectl --context "$CTX" -n karaoke exec deploy/postgres -- pg_dump -Fc -U karaoke karaoke > "$dump"
[ -s "$dump" ] || { echo "[pg] empty dump, abort"; exit 1; }
chmod 644 "$dump"

echo "[pg] restore into $TMP on host"
"${DROPDB[@]}" --if-exists "$TMP"
"${CREATEDB[@]}" "$TMP"
"${PGRESTORE[@]}" --no-owner -d "$TMP" < "$dump"

echo "[pg] atomic swap -> $DST"
"${PSQL[@]}" -d postgres -c "ALTER DATABASE $DST RENAME TO $PREV" 2>/dev/null || true
"${PSQL[@]}" -d postgres -c "ALTER DATABASE $TMP RENAME TO $DST"
"${DROPDB[@]}" --if-exists "$PREV"

cnt="$("${PSQL[@]}" -d "$DST" -Atc 'select count(*) from tracks' 2>/dev/null || echo '?')"
echo "[pg] host $DST ready (tracks=$cnt)"

if [ -n "$OUTDIR" ]; then
  mkdir -p "$OUTDIR/postgres"; cp "$dump" "$OUTDIR/postgres/karaoke-k8s.dump"
  echo "[pg] dump copied into $OUTDIR/postgres/"
fi
