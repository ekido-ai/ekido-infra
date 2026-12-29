#!/usr/bin/env bash
# Proves that a backup can really be restored, with the scripts the server uses: postgres.sh, ekido-backup.sh and ekido-restore.sh.
# The services' code and migrations are the exact commits in deploy.live.json. ONLY for a throwaway machine (GitHub's runner):
# it writes to /opt/ekido and /etc/ekido and deletes databases, so it refuses to run anywhere else.
set -euo pipefail
[ "${GITHUB_ACTIONS:-}" = true ] && [ ! -e /etc/ekido ] && [ ! -e /opt/ekido ] || { echo "only for a throwaway CI machine"; exit 2; }
HERE=$(cd "$(dirname "$0")/.." && pwd)   # server/
step() { echo; echo "=== $*"; }
as_root() { sudo "$@"; }

step "the code live runs"
as_root install -d -o "$USER" /opt/ekido /opt/ekido/apps /opt/ekido/packages
fetch() {  # fetch <name in deploy.live.json> <folder>
  local repo ref
  repo=$(jq -r --arg n "$1" '.repos[] | select(.name == $n) | .repo' "$HERE/../deploy.live.json")
  ref=$(jq -r --arg n "$1" '.repos[] | select(.name == $n) | .ref' "$HERE/../deploy.live.json")
  git init -q "$2"; git -C "$2" fetch -q --depth 1 "https://github.com/$repo" "$ref"; git -C "$2" checkout -q FETCH_HEAD
  echo "$1 $ref"
}
fetch coordinator /opt/ekido/apps/coordinator
fetch platform /opt/ekido/apps/platform
fetch core /tmp/core
mv /tmp/core/packages/ekido_core /opt/ekido/packages/ekido_core
python3 -m venv /opt/ekido/venv
grep -vE '^torch==|^--extra-index-url' "$HERE/requirements.txt" > /tmp/requirements.txt   # the server's own pins; nothing here trains
/opt/ekido/venv/bin/pip install -q -r /tmp/requirements.txt

step "a new server's database: postgres.sh"
as_root env NO_RESTART=1 bash "$HERE/postgres.sh"
as_root env ONLY=devices bash "$HERE/postgres.sh"   # the phone service's login, as install-devices.sh makes it

LOCAL_WRAP_IDENTITY=$(/opt/ekido/venv/bin/python -c "import pyrage; print(pyrage.x25519.Identity.generate())"); export LOCAL_WRAP_IDENTITY
data() {  # data <service> seed|check: as that service, with its own login
  local file=/etc/ekido/database.env url; [ "$1" = platform ] && file=/etc/ekido/database-platform.env
  url=$(as_root cat "$file"); url=${url#DATABASE_URL=}
  ( cd /tmp && DATABASE_URL="$url" PYTHONPATH="/opt/ekido/apps/$1:/opt/ekido/packages/ekido_core" /opt/ekido/venv/bin/python "$HERE/tests/restore_drill_seed.py" "$1" "$2" )
}
root_sql() { ( cd /; as_root runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -tA -d "$1" -c "$2" ); }
# Every row of every table of both services, as one line per table: rows and a hash of all their contents.
fingerprint() {
  ( cd /; as_root runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -tA -d "$1" ) <<'SQL'
SELECT format('SELECT %L, count(*), md5(coalesce(string_agg(t::text, chr(10) ORDER BY t::text), %L)) FROM %I.%I t', schemaname || '.' || tablename, '', schemaname, tablename)
FROM pg_tables WHERE schemaname IN ('coordinator', 'platform', 'devices') ORDER BY schemaname, tablename \gexec
SQL
}
data coordinator seed
data platform seed
# The phone service keeps its tables itself, so a stand-in table is enough: made with its own login, in its own schema.
devices_sql() { local url; url=$(as_root cat /etc/ekido/database-devices.env); psql "${url#DATABASE_URL=}" -X -v ON_ERROR_STOP=1 -tA -c "$1"; }
devices_sql "CREATE TABLE pieces (id int PRIMARY KEY, answer text); INSERT INTO pieces SELECT n, 'जवाब ' || n FROM generate_series(1, 50) n"
fingerprint ekido > /tmp/before.txt
grep '^devices.pieces|50|' /tmp/before.txt
grep -vE '\|0\|' /tmp/before.txt

step "stand-ins for the two services, so that stopping and starting is real"
for s in "coordinator 8003" "platform 8010"; do set -- $s
  printf '[Service]\nExecStart=/usr/bin/python3 -m http.server %s --bind 127.0.0.1 --directory /tmp/ready\n' "$2" | as_root tee "/etc/systemd/system/ekido-$1.service" > /dev/null
done
mkdir -p /tmp/ready && echo ok > /tmp/ready/readyz
as_root systemctl daemon-reload; as_root systemctl start ekido-coordinator ekido-platform

step "backup: ekido-backup.sh"
as_root bash "$HERE/ops/ekido-backup.sh"
DUMP=$(as_root sh -c 'ls -t /var/backups/ekido/db/*.pgdump | head -1')
[ "$(as_root stat -c '%a %U' "$DUMP")" = "600 root" ] || { echo "the dump can be read by others"; exit 1; }

step "drill mode: compares, changes nothing, cleans up after itself"
as_root bash "$HERE/ops/ekido-restore.sh" "$DUMP"
[ "$(root_sql postgres "SELECT count(*) FROM pg_database WHERE datname LIKE 'ekido%'")" = 1 ]
fingerprint ekido | diff /tmp/before.txt - && echo "live database untouched"

step "a broken file is refused, and the live database survives"
SIZE=$(as_root stat -c %s "$DUMP")
echo "the whole dump is $SIZE bytes"
as_root cp "$DUMP.sha256" /tmp/broken.pgdump.sha256
for part in 20000 $((SIZE * 9 / 10)) $((SIZE - 1)); do   # cut off early, near the end, and by one byte
  as_root sh -c "head -c $part '$DUMP' > /tmp/broken.pgdump"
  if as_root bash "$HERE/ops/ekido-restore.sh" /tmp/broken.pgdump --swap; then echo "a broken file was accepted"; exit 1; fi
  fingerprint ekido | diff /tmp/before.txt - && echo "$part bytes: refused, live database untouched"
  [ "$(root_sql postgres "SELECT count(*) FROM pg_database WHERE datname LIKE 'ekido%'")" = 1 ] || { echo "a half-made database was left behind"; exit 1; }
done
# What Postgres alone notices, for backups made before the checksums. Shown, not required.
as_root rm /tmp/broken.pgdump.sha256
for part in $((SIZE / 2)) $((SIZE * 9 / 10)); do
  as_root sh -c "head -c $part '$DUMP' > /tmp/broken.pgdump"
  if as_root bash "$HERE/ops/ekido-restore.sh" /tmp/broken.pgdump; then echo "without a checksum, $part of $SIZE bytes: ACCEPTED"; else echo "without a checksum, $part of $SIZE bytes: refused"; fi
done
fingerprint ekido | diff /tmp/before.txt - && echo "live database untouched"

step "disaster 1: rows and a table are gone, the server still stands"
root_sql ekido "TRUNCATE coordinator.jobs CASCADE; DROP TABLE platform.datasets CASCADE; DROP TABLE devices.pieces"
START=$(date +%s)
as_root bash "$HERE/ops/ekido-restore.sh" "$DUMP" --swap
echo "restored in $(( $(date +%s) - START )) s"
fingerprint ekido | diff /tmp/before.txt - && echo "every row is back, byte for byte"
[ "$(root_sql postgres "SELECT count(*) FROM pg_database WHERE datname LIKE 'ekido_before_%'")" = 1 ] || { echo "the damaged database was not kept"; exit 1; }
data coordinator check; data platform check

step "disaster 2: a new, empty server. Only the backup file is left"
as_root systemctl stop ekido-coordinator ekido-platform
for db in $(root_sql postgres "SELECT datname FROM pg_database WHERE datname LIKE 'ekido%'"); do root_sql postgres "DROP DATABASE $db" > /dev/null; done
root_sql postgres "DROP ROLE ekido_coordinator" > /dev/null; root_sql postgres "DROP ROLE ekido_platform" > /dev/null; root_sql postgres "DROP ROLE ekido_devices" > /dev/null
as_root rm /etc/ekido/database.env /etc/ekido/database-platform.env /etc/ekido/database-devices.env   # their passwords are lost with the server
as_root env NO_RESTART=1 bash "$HERE/postgres.sh" > /tmp/postgres.log 2>&1 || { cat /tmp/postgres.log; exit 1; }
if as_root bash "$HERE/ops/ekido-restore.sh" "$DUMP" --swap > /tmp/no-login.txt; then echo "restored without the phone service's login"; exit 1; fi
grep "ONLY=devices" /tmp/no-login.txt
as_root env ONLY=devices bash "$HERE/postgres.sh"
as_root bash "$HERE/ops/ekido-restore.sh" "$DUMP" --swap
fingerprint ekido | diff /tmp/before.txt - && echo "every row is back, byte for byte"
data coordinator check; data platform check

step "each service still sees only its own tables"
URL=$(as_root cat /etc/ekido/database-platform.env); URL=${URL#DATABASE_URL=postgresql+psycopg}
if psql "postgresql$URL" -c "SELECT count(*) FROM coordinator.jobs" 2> /tmp/refused.txt; then echo "the platform can read the coordinator's jobs"; exit 1; fi
grep "permission denied" /tmp/refused.txt
[ "$(devices_sql "SELECT count(*) FROM pieces")" = 50 ]
if devices_sql "SELECT count(*) FROM platform.users" 2> /tmp/refused.txt; then echo "the phone service can read the platform's users"; exit 1; fi
grep "permission denied" /tmp/refused.txt

echo; echo "RESTORE DRILL PASSED"
