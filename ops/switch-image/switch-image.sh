#!/bin/bash
# Switches the running Databasus container to another image. See README.md.
# Usage: switch-image.sh check|switch|rollback
set -euo pipefail

COMPOSE_DIR="${COMPOSE_DIR:-/data/databites}"
CURRENT_IMAGE="${CURRENT_IMAGE:-ghcr.io/saurluca/databasus:sha-9789a92}"
NEW_IMAGE="${NEW_IMAGE:-ghcr.io/databiteslab/databasus:sha-9fd480d}"
CONTAINER="${CONTAINER:-databasus}"
VOLUME="${VOLUME:-databites_databasus-data}"
VOLUME_COPY="${VOLUME_COPY:-databasus-data-before-switch}"
COMPOSE_FILE="$COMPOSE_DIR/docker-compose.yml"
COMPOSE_COPY="$COMPOSE_FILE.before-switch"
COUNTS_FILE="$COMPOSE_DIR/databasus-counts.before-switch"

fail() {
  echo "ABORTED: $*" >&2
  exit 1
}

query() {
  docker exec "$CONTAINER" /usr/lib/postgresql/17/bin/psql \
    "postgres://postgres:Q1234567@localhost:5437/databasus" -v ON_ERROR_STOP=1 -tA -c "$1"
}

# The new image renames three tables, so the first existing name counts.
get_table() {
  local table
  for table in "$@"; do
    if [ "$(query "SELECT to_regclass('public.$table') IS NOT NULL")" = t ]; then
      echo "$table"
      return
    fi
  done
  fail "none of the tables $* exists"
}

print_counts() {
  local configs backups postgres_databases
  configs=$(get_table logical_backup_configs backup_configs)
  backups=$(get_table logical_backups backups)
  postgres_databases=$(get_table postgresql_logical_databases postgresql_databases)
  echo "workspaces=$(query 'SELECT count(*) FROM workspaces')"
  echo "databases=$(query 'SELECT count(*) FROM databases')"
  echo "postgres_databases=$(query "SELECT count(*) FROM $postgres_databases")"
  echo "scheduled=$(query "SELECT count(*) FROM $configs WHERE is_backups_enabled")"
  echo "storages=$(query 'SELECT count(*) FROM storages')"
  echo "completed_backups=$(query "SELECT count(*) FROM $backups WHERE status = 'COMPLETED'")"
}

ensure_no_backup_runs() {
  local unit processes
  # Read into a variable: with pipefail, a pipe into grep -q can hide a match.
  # A container that is down or crash-looping runs no dump and must not block the rollback.
  processes=$(docker top "$CONTAINER" 2>/dev/null) || processes=""
  if pgrep -x pg_dump >/dev/null || [[ "$processes" == *pg_dump* ]]; then
    fail "a pg_dump is running"
  fi
  if command -v systemctl >/dev/null; then
    for unit in objectstore-backup.service objectstore-backup-klein.service; do
      case "$(systemctl show "$unit" -p ActiveState --value)" in
        inactive | failed) ;;
        *) fail "$unit is running" ;;
      esac
    done
  fi
}

ensure_daytime() {
  local hour
  hour=$((10#$(date -u +%H)))
  if [ "$hour" -lt 6 ] || [ "$hour" -ge 18 ]; then
    fail "only between 06:00 and 18:00 UTC, the database backups run at night"
  fi
}

check() {
  local wal_column longest_minutes free_mb volume_mb
  [ "$(id -u)" = 0 ] || fail "run as root"
  ensure_daytime
  ensure_no_backup_runs
  grep -qF "image: $CURRENT_IMAGE" "$COMPOSE_FILE" || fail "$COMPOSE_FILE does not use $CURRENT_IMAGE"
  [ "$(grep -c '^    environment:$' "$COMPOSE_FILE")" = 1 ] || fail "expected one environment block in $COMPOSE_FILE"
  [ "$(docker inspect -f '{{.Config.Image}}' "$CONTAINER")" = "$CURRENT_IMAGE" ] || fail "the container runs another image"
  [ "$(docker inspect -f '{{.State.Status}}' "$CONTAINER")" = running ] || fail "the container is not running"
  docker volume inspect "$VOLUME" >/dev/null || fail "volume $VOLUME not found"

  wal_column=$(query "SELECT count(*) FROM information_schema.columns WHERE table_name = 'postgresql_databases' AND column_name = 'backup_type'")
  if [ "$wal_column" != 0 ] &&
    [ "$(query "SELECT count(*) FROM postgresql_databases WHERE backup_type = 'WAL_V1'")" != 0 ]; then
    fail "WAL_V1 databases exist, the new image does not start with them"
  fi
  longest_minutes=$(query "SELECT COALESCE(ceil(max(backup_duration_ms) / 60000.0), 0) FROM backups WHERE status = 'COMPLETED' AND created_at > now() - interval '30 days'")
  echo "longest backup in 30 days: $longest_minutes min (the new image stops a pg_dump after 120 min)"
  [ "$longest_minutes" -lt 100 ] || fail "set BACKUP_PG_DUMP_MAX_DURATION_HOURS in $COMPOSE_FILE first"

  # Measured in the container: the volume lies on the Docker disk, which may not be that of COMPOSE_DIR.
  free_mb=$(docker exec "$CONTAINER" df -Pm /databasus-data | awk 'NR==2 {print $4}')
  volume_mb=$(docker exec "$CONTAINER" du -sm /databasus-data | awk '{print $1}')
  echo "volume: $volume_mb MB, free: $free_mb MB"
  [ "$free_mb" -gt $((volume_mb + 5000)) ] || fail "not enough space for the copy of the volume and the new image"
  docker image inspect "$NEW_IMAGE" >/dev/null 2>&1 || docker pull "$NEW_IMAGE" ||
    fail "cannot load $NEW_IMAGE, run 'docker login ghcr.io' with a read:packages token first"
  print_counts
  echo "CHECK OK"
}

copy_volume() {
  docker run --rm --network none --entrypoint sh -v "$1:/from:ro" -v "$2:/to" "$CURRENT_IMAGE" \
    -c 'find /to -mindepth 1 -delete && cp -a /from/. /to/ && [ -s /to/pgdata/PG_VERSION ]'
}

# Waits for the HTTP port and the internal database; both images lack a common health check.
is_ready() {
  for _ in $(seq 1 90); do
    if docker exec "$CONTAINER" bash -c '</dev/tcp/127.0.0.1/4005' 2>/dev/null &&
      query 'SELECT 1' >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

start_container() {
  (cd "$COMPOSE_DIR" && docker compose up -d --no-deps databasus)
}

rollback() {
  [ "$(id -u)" = 0 ] || fail "run as root"
  [ -f "$COMPOSE_COPY" ] || fail "$COMPOSE_COPY is missing, nothing to roll back"
  docker volume inspect "$VOLUME_COPY" >/dev/null || fail "volume $VOLUME_COPY is missing"
  ensure_no_backup_runs
  docker stop -t 60 "$CONTAINER" >/dev/null
  copy_volume "$VOLUME_COPY" "$VOLUME"
  cp -p "$COMPOSE_COPY" "$COMPOSE_FILE"
  start_container
  is_ready || fail "the old image does not start, see 'docker logs $CONTAINER'"
  echo "ROLLED BACK to $CURRENT_IMAGE"
}

switch() {
  check
  [ ! -e "$COMPOSE_COPY" ] || fail "$COMPOSE_COPY exists from an earlier switch"
  ! docker volume inspect "$VOLUME_COPY" >/dev/null 2>&1 || fail "volume $VOLUME_COPY exists from an earlier switch"
  print_counts >"$COUNTS_FILE"

  ensure_no_backup_runs
  docker stop -t 60 "$CONTAINER" >/dev/null
  docker volume create "$VOLUME_COPY" >/dev/null
  if ! copy_volume "$VOLUME" "$VOLUME_COPY"; then
    docker start "$CONTAINER" >/dev/null
    docker volume rm "$VOLUME_COPY" >/dev/null
    fail "the copy of the volume failed, the old container runs again"
  fi
  cp -p "$COMPOSE_FILE" "$COMPOSE_COPY"

  sed -i "s|image: $CURRENT_IMAGE|image: $NEW_IMAGE|" "$COMPOSE_FILE"
  grep -q IS_DISABLE_ANONYMOUS_TELEMETRY "$COMPOSE_FILE" ||
    sed -i 's|^    environment:$|&\n      IS_DISABLE_ANONYMOUS_TELEMETRY: "true"|' "$COMPOSE_FILE"

  if start_container && is_ready && print_counts | diff "$COUNTS_FILE" -; then
    echo "SWITCHED to $(docker inspect -f '{{.Config.Image}}' "$CONTAINER")"
    echo "All counts are the same as before. Keep the volume $VOLUME_COPY for a week."
    return
  fi
  echo "The new image failed or the counts differ. Last log lines:" >&2
  docker logs --tail 40 "$CONTAINER" >&2 || true
  rollback
  exit 1
}

case "${1:-}" in
  check | switch | rollback) "$1" ;;
  *) fail "usage: $0 check|switch|rollback" ;;
esac
