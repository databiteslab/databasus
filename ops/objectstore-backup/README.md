# Object storage backup

Python (`uv`) script that copies the application buckets into backup buckets
protected by S3 Object Lock, keeps those locks alive, and reports every run to
the CRM backup page. It runs on the backup host next to Databasus; it is not part
of the Databasus container.

Design and decisions: `docs/tenantsystem/OBJECT_STORAGE_BACKUP_PLAN.md` in the
`databites_new` repo (CRM ticket 4956).

## What one run does

For every source in `SOURCES`:

1. `rclone copy` source bucket → `<target bucket of the source>/<source name>/`.
   `copy`, never `sync`: a deletion in the source never removes anything from
   the backup. A target bucket without a default lock rule is refused.
2. Lock refresh. The bucket default lock only covers 30 days after upload, and an
   unchanged file is never uploaded again. So each night the objects of the due
   slots (`crc32(key) % LOCK_CYCLE_DAYS`) get their lock moved to
   `now + LOCK_RETENTION_DAYS`. Only objects that still exist in the source are
   refreshed. A missed night is caught up from the state file.
3. Orphan pruning. Objects that are gone from the source are deleted from the
   backup once their lock has expired (at most `LOCK_RETENTION_DAYS` after the
   last refresh). If more than `MAX_PRUNED_ORPHANS_PER_RUN` objects are missing,
   nothing is pruned and the run is reported as `partial` - a mass deletion in
   the source must be looked at by a human first.

Afterwards the run report is posted to `CRM_REPORT_URL` and `HEALTHCHECK_URL` is
pinged.

## Target buckets (once)

Every source is copied to a bucket at another location than the source. The
buckets live in the separate Hetzner project "Backup Objectstorage", so the
application keys cannot see them:

| Source | Source location | Target bucket | Target location |
|---|---|---|---|
| `databites` | nbg1 | `databites-objectstore-backup-fsn1` | fsn1 |
| `databites-ats-docs-prod` | fsn1 | `databites-objectstore-backup-nbg1` | nbg1 |
| `databites-personalakte` | fsn1 | `databites-objectstore-backup-nbg1` | nbg1 |

Object Lock can only be enabled when a bucket is created (both were created
with it on 2026-12-08). The default rule (COMPLIANCE, `LOCK_RETENTION_DAYS`)
cannot be set in the Hetzner console; set it once with the filled `.env`:

```bash
uv run objectstore_backup.py --setup-targets
```

It only adds a missing rule and never changes an existing one. With
`DRY_RUN=true` it only reports whether the rule is there.

Replaced files leave non-current versions behind. Expire them with a lifecycle
rule (`NoncurrentVersionExpiration`, 30 days) if the provider supports it.

## Setup

Needs `rclone` and `uv` on the host (Rocky: `dnf install rclone uv`, both from
EPEL). On db-backup the folder lives in `/opt/databasus/ops/objectstore-backup`.

```bash
cd ops/objectstore-backup
uv sync --frozen --no-dev
cp .env.example .env
chmod 600 .env
# fill in .env
```

## Run

Always start with a dry run. It lists and compares, but writes nothing to the
backup bucket and changes no lock:

```bash
DRY_RUN=true uv run objectstore_backup.py
```

First full copy (about 800 GB, 1.8 million objects - more than one night). Start
it by hand before enabling the timer; a second start exits immediately while the
lock file `/tmp/objectstore-backup.lock` is held:

```bash
systemd-run --unit objectstore-backup-initial -p MemoryHigh=1536M -p MemoryMax=2G --working-directory "$PWD" /usr/bin/uv run --frozen --no-dev objectstore_backup.py
```

Daily timer:

```bash
bash install-timers.sh
```

It installs the units from `systemd/` and enables two timers (all times UTC):

| Time | Unit | Why |
|---|---|---|
| 06:00 | `objectstore-backup.timer` | After the security updates at 05:00, which are skipped while this job runs. A run takes about 14 hours |
| 23:45 | `objectstore-backup-stop.timer` | Ends a run that is still going before the database backups start at 00:00 |

A run is skipped while a `pg_dump` is active. A stopped or missed run is caught up
by the next one. Adjust `WorkingDirectory` and the `uv` path in the service file to
the host. Logs: `journalctl -u objectstore-backup`.

## Restore one file

```bash
rclone copyto DST:databites-objectstore-backup-fsn1/databites/<tenant>/<file> ./restored-file
```

with the `DST` remote configured from the `TARGET_FSN1_*` values (ATS and
Personalakte: bucket `databites-objectstore-backup-nbg1`, `TARGET_NBG1_*`). Record the test in
the CRM under System → Backup → Restore-Tests (type "Datei aus Object Storage").

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `SOURCES` | - | Comma-separated source names |
| `SOURCE_<NAME>_ENDPOINT` / `_REGION` / `_ACCESS_KEY_ID` / `_SECRET_ACCESS_KEY` / `_BUCKET` | - | One block per source; endpoint must be the base endpoint, not a bucket virtual host |
| `SOURCE_<NAME>_TARGET_PREFIX` | source name | Folder inside the backup bucket |
| `SOURCE_<NAME>_TARGET` | empty | Target block of this source, e.g. `FSN1` → `TARGET_FSN1_*`; empty → `TARGET_*` |
| `TARGET_<NAME>_*` / `TARGET_*` | - | Backup bucket, same five fields |
| `LOCK_RETENTION_DAYS` | `30` | Lock length set on every refresh |
| `LOCK_CYCLE_DAYS` | `14` | Every object is refreshed once per cycle; at most half the retention |
| `LOCK_WORKERS` | `32` | Parallel lock refresh calls |
| `PRUNE_ORPHANS` | `true` | Delete expired backup objects that left the source |
| `MAX_PRUNED_ORPHANS_PER_RUN` | `2000` | Safety limit, see above |
| `STATE_PATH` | `/var/lib/objectstore-backup/state.json` | Last successful refresh per source |
| `CRM_REPORT_URL` / `CRM_REPORT_TOKEN` | empty | Run report endpoint and its shared token |
| `HEALTHCHECK_URL` | empty | Cron monitor, called with `?status=ok` or `error` |
| `RCLONE_BINARY` / `RCLONE_TRANSFERS` / `RCLONE_CHECKERS` | `rclone` / `16` / `32` | rclone tuning |
| `RCLONE_FAST_LIST` | `false` | Fewer list requests, but the whole listing of both buckets is held in memory (about 1 GB per million objects). Leave off on the backup host (3.5 GB RAM, 1.8 million objects) |
| `DRY_RUN` | `false` | No writes to the backup bucket |

## Notes

- Secrets reach rclone through its environment only, never through argv or a
  config file. Secrets, tokens and object keys are never logged.
- Compliance locks can be extended but never shortened, so a bug in the refresh
  cannot unlock anything.
- Data deleted on purpose (for example a GDPR erasure) stays in the backup for at
  most `LOCK_RETENTION_DAYS` after its last refresh, then it is pruned.
- Exit code is `1` unless every source succeeded.

## Tests

```bash
uv run pytest
```
