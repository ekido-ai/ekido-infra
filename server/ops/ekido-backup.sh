#!/usr/bin/env bash
# Daily backup of the Base Sepolia coordinator: a consistent SQLite snapshot (online backup API, safe while
# the service runs) and a copy of the content-addressed artifacts. Copies older than 30 days are deleted, except
# artifacts the service still has: a customer's deleted data must leave the backups too.
# The local copy protects against corruption and mistakes. If /etc/ekido/backup.env sets BACKUP_S3_BUCKET, each
# snapshot and any new artifacts are also copied to that S3 bucket, which protects against losing the disk.
# The upload never deletes anything in the bucket; the bucket's own lifecycle rules expire old copies.
set -euo pipefail
BACKUP_S3_BUCKET=""   # Amazon S3 bucket name
DATABASE_URL=""
[ -f /etc/ekido/backup.env ] && . /etc/ekido/backup.env
[ -f /etc/ekido/database.env ] && . /etc/ekido/database.env   # Set when the server runs on Postgres (postgres.sh).
SRC_DB=/var/lib/ekido-coordinator/jobs.db
SRC_ART=/var/lib/ekido-coordinator/artifacts
DEST=/var/backups/ekido
STAMP=$(date -u +%Y%m%d-%H%M%S)
# A dump holds every customer's data: only root may read it. The locked folder also covers the copies made before this rule.
umask 077
mkdir -p "$DEST/db" "$DEST/artifacts"
chmod 700 "$DEST" "$DEST/db" "$DEST/artifacts"
if [[ "$DATABASE_URL" == postgresql* ]]; then
  # The whole database (every service's schema), as the postgres admin: each service's own user can see only its
  # schema. Postgres's compressed custom format.
  SNAP="$DEST/db/ekido-$STAMP.pgdump"
  runuser -u postgres -- pg_dump --format=custom ekido > "$SNAP"
  pg_restore --file=/dev/null "$SNAP"   # reads all the data, not only the list of tables
else
SNAP="$DEST/db/jobs-$STAMP.db.gz"
python3 - "$SRC_DB" "$DEST/db/jobs-$STAMP.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if ok != "ok":
    raise SystemExit(f"backup failed its integrity check: {ok}")
PY
gzip -9 "$DEST/db/jobs-$STAMP.db"
fi
# ekido-restore.sh compares this first: a copy that was cut off or damaged later can still look like a good dump.
sha256sum < "$SNAP" > "$SNAP.sha256"
# Artifacts are named by their hash and never change, so copying only new files is enough.
cp -rn "$SRC_ART/." "$DEST/artifacts/" 2>/dev/null || true
# Only reached when today's snapshot is good (set -e above).
KEEP_DAYS=30
find "$DEST/db" -maxdepth 1 -type f -name '*-[0-9]*.*' -mtime "+$KEEP_DAYS" -delete
if [ -n "$(find "$SRC_ART" -type f -print -quit 2>/dev/null)" ]; then   # an empty live store may be a lost disk: keep every copy then
  # An old copy goes only when the live store no longer has the file. It must go before the sync below, which would upload it again.
  (cd "$DEST/artifacts" && find . -type f -mtime "+$KEEP_DAYS" -print0 | while IFS= read -r -d '' f; do [ -e "$SRC_ART/$f" ] || rm -f -- "$f"; done)
fi
echo "backup ok: $SNAP ($(du -sh "$DEST" | cut -f1) total)"
if [ -n "$BACKUP_S3_BUCKET" ]; then
  # Each snapshot name is unique (UTC timestamp), so nothing is overwritten. `sync` without --delete only adds
  # new artifacts, which are named by their hash and never change. The instance role must not allow s3:DeleteObject.
  aws s3 cp "$SNAP" "s3://$BACKUP_S3_BUCKET/db/"
  aws s3 cp "$SNAP.sha256" "s3://$BACKUP_S3_BUCKET/db/"
  aws s3 sync "$DEST/artifacts" "s3://$BACKUP_S3_BUCKET/artifacts"
  echo "off-site ok: s3://$BACKUP_S3_BUCKET/db/$(basename "$SNAP")"
fi
