#!/usr/bin/env bash
# Restores a database backup made by ekido-backup.sh. Run as root on the server.
#
#   ekido-restore.sh <file.pgdump>          a drill: restores into a scratch database, compares it with the live one, removes the
#                                           scratch database again. Safe while everything runs.
#   ekido-restore.sh <file.pgdump> --swap   the real thing: stops the services, restores into a new database, and only when that
#                                           worked gives it the live name. The old database is kept as ekido_before_<stamp>.
#
# On a new server, run postgres.sh first (it makes the logins; a dump does not hold them). Job keys and locked datasets in the
# database also need the same KMS key as before: without it they cannot be opened.
set -euo pipefail
DUMP="${1:?usage: ekido-restore.sh <file.pgdump> [--swap]}"
MODE="${2:-}"
[ -z "$MODE" ] || [ "$MODE" = --swap ] || { echo "unknown option: $MODE"; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run this as root"; exit 2; }
[ -s "$DUMP" ] || { echo "no such file, or it is empty: $DUMP"; exit 2; }
DUMP=$(realpath "$DUMP")
cd /
STAMP=$(date -u +%Y%m%d_%H%M%S)
NEW="ekido_restore_$STAMP"
SERVICES=(ekido-coordinator ekido-platform)
SCHEMAS=(coordinator platform)
pg() { runuser -u postgres -- "$@"; }
sql() { pg psql -X -v ON_ERROR_STOP=1 -tA -d "$1" -c "$2"; }
# One line per table: schema.table rows. \gexec runs each query that the first one writes.
counts() {
  pg psql -X -v ON_ERROR_STOP=1 -tA -d "$1" <<'SQL'
SELECT format('SELECT %L || count(*) FROM %I.%I', schemaname || '.' || tablename || ' ', schemaname, tablename)
FROM pg_tables WHERE schemaname IN ('coordinator', 'platform', 'devices') ORDER BY schemaname, tablename \gexec
SQL
}

if [ -s "$DUMP.sha256" ]; then
  [ "$(sha256sum < "$DUMP" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$DUMP.sha256")" ] || { echo "this file is damaged: it does not match $DUMP.sha256"; exit 1; }
else
  echo "WARNING: no $DUMP.sha256, so a cut-off or damaged file may go unnoticed. Compare the row counts below with care."
fi
pg_restore --file=/dev/null "$DUMP" || { echo "this file is not a readable Postgres dump"; exit 1; }
# The phone service is only on servers where install-devices.sh ran, so it counts when it is in the backup or on this server.
if [ -s /etc/ekido/database-devices.env ] || pg_restore --list "$DUMP" | grep ' SCHEMA - devices ' > /dev/null; then SCHEMAS+=(devices); fi
if systemctl is-active --quiet ekido-devices; then SERVICES+=(ekido-devices); fi
for role in "${SCHEMAS[@]/#/ekido_}"; do
  [ "$(sql postgres "SELECT 1 FROM pg_roles WHERE rolname = '$role'")" = 1 ] || { echo "the login $role is missing: run postgres.sh first$([ "$role" != ekido_devices ] || echo " with ONLY=devices")"; exit 1; }
done

if [ "$MODE" = --swap ]; then
  # Stopped before the restore, so nothing is written to the old database while the new one is made.
  systemctl stop "${SERVICES[@]}"
  trap 'pg dropdb --if-exists "$NEW"; echo "NOT restored: the live database was not changed. Start the services again with: systemctl start ${SERVICES[*]}"' ERR
else
  trap 'pg dropdb --if-exists "$NEW"' EXIT
fi

echo "== restoring into $NEW"
pg createdb --template=template0 "$NEW"
# All or nothing: one failed statement undoes the whole restore. Root reads the file, so its folder can stay closed to postgres.
pg pg_restore --exit-on-error --single-transaction -d "$NEW" < "$DUMP"
# Kept outside a dump of one database, so set again as postgres.sh does.
sql "$NEW" "REVOKE CREATE ON SCHEMA public FROM PUBLIC" > /dev/null
[[ " ${SCHEMAS[*]} " != *" devices "* ]] || sql "$NEW" "CREATE SCHEMA IF NOT EXISTS devices AUTHORIZATION ekido_devices" > /dev/null   # a backup from before the phone service
for service in "${SCHEMAS[@]}"; do sql "$NEW" "ALTER ROLE ekido_$service IN DATABASE $NEW SET search_path = $service" > /dev/null; done
sql "$NEW" "ANALYZE" > /dev/null

RESTORED=$(counts "$NEW")
[ -n "$RESTORED" ] || { echo "the backup holds no Ekido tables"; false; }
if [ "$(sql postgres "SELECT 1 FROM pg_database WHERE datname = 'ekido'")" = 1 ]; then LIVE=$(counts ekido); else LIVE=""; fi
echo "== rows that differ: '<' only in the live database, '>' only in the backup (rows added after the backup are normal)"
diff <(echo "$LIVE") <(echo "$RESTORED") || true
echo "== $(echo "$RESTORED" | wc -l) tables, $(echo "$RESTORED" | awk '{n += $2} END {print n}') rows restored"

if [ "$MODE" = --swap ]; then
  if [ -n "$(sql postgres "SELECT 1 FROM pg_database WHERE datname = 'ekido'")" ]; then
    # In one transaction: there is never a moment without a database called ekido.
    pg psql -X -q -v ON_ERROR_STOP=1 -d postgres <<SQL
BEGIN;
ALTER DATABASE ekido RENAME TO ekido_before_$STAMP;
ALTER DATABASE $NEW RENAME TO ekido;
COMMIT;
SQL
    echo "== swapped; the old database is kept as ekido_before_$STAMP"
  else
    sql postgres "ALTER DATABASE $NEW RENAME TO ekido" > /dev/null
  fi
  trap - ERR
  systemctl start "${SERVICES[@]}"
  for port in 8003 8010; do
    for _ in $(seq 1 "${READY_TRIES:-60}"); do [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:$port/readyz")" = 200 ] && break; sleep 2; done
    echo "readyz on $port: $(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://127.0.0.1:$port/readyz")"
  done
else
  echo "== drill done; the live database was not touched"
fi
