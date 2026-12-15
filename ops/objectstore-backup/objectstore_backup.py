#!/usr/bin/env python3
"""Copy object storage buckets into a locked backup bucket and keep the locks alive."""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import subprocess
import sys
import zlib
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
import httpx
from botocore.config import Config as BotoConfig
from botocore.exceptions import ClientError
from dotenv import load_dotenv

LOGGER = logging.getLogger("objectstore_backup")

LOCK_PATH = Path("/tmp/objectstore-backup.lock")
STATUS_SUCCESS = "success"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
RETENTION_MODE = "COMPLIANCE"
LOCK_CONFIG_MISSING_CODES = {
    "NoSuchObjectLockConfiguration",
    "ObjectLockConfigurationNotFoundError",
}


class TargetNotLockedError(Exception):
    pass


@dataclass(frozen=True)
class S3Endpoint:
    endpoint: str
    region: str
    access_key_id: str
    secret_access_key: str
    bucket: str


@dataclass(frozen=True)
class Source:
    name: str
    s3: S3Endpoint
    target: S3Endpoint
    target_prefix: str


@dataclass(frozen=True)
class Config:
    sources: list[Source]
    rclone_binary: str
    rclone_transfers: int
    rclone_checkers: int
    is_rclone_fast_list_enabled: bool
    lock_retention_days: int
    lock_cycle_days: int
    lock_workers: int
    is_orphan_pruning_enabled: bool
    max_pruned_orphans_per_run: int
    state_path: Path
    report_url: str
    report_token: str
    healthcheck_url: str
    is_dry_run: bool


@dataclass
class SourceResult:
    name: str
    bucket: str
    target_bucket: str = ""
    status: str = STATUS_SUCCESS
    files_copied: int = 0
    bytes_copied: int = 0
    files_checked: int = 0
    copy_errors: int = 0
    locks_extended: int = 0
    lock_errors: int = 0
    orphans_found: int = 0
    orphans_pruned: int = 0
    duration_seconds: int = 0
    messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TargetVersion:
    key: str
    version_id: str


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing required environment variable {name}")
    return value


def read_bool_env(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes"}


def read_int_env(name: str, default: int, minimum: int = 1) -> int:
    value = os.environ.get(name, "").strip()
    number = int(value) if value else default
    if number < minimum:
        raise SystemExit(f"{name} must be >= {minimum}")
    return number


def load_s3_endpoint(prefix: str) -> S3Endpoint:
    endpoint = require_env(f"{prefix}_ENDPOINT")
    if not endpoint.startswith("https://"):
        raise SystemExit(f"{prefix}_ENDPOINT must start with https://")
    return S3Endpoint(
        endpoint=endpoint,
        region=require_env(f"{prefix}_REGION"),
        access_key_id=require_env(f"{prefix}_ACCESS_KEY_ID"),
        secret_access_key=require_env(f"{prefix}_SECRET_ACCESS_KEY"),
        bucket=require_env(f"{prefix}_BUCKET"),
    )


def load_config() -> Config:
    source_names = [
        name.strip() for name in require_env("SOURCES").split(",") if name.strip()
    ]
    sources: list[Source] = []
    targets_by_env_prefix: dict[str, S3Endpoint] = {}
    for name in source_names:
        env_prefix = f"SOURCE_{name.upper()}"
        # SOURCE_<NAME>_TARGET=FSN1 selects the TARGET_FSN1_* block; without it TARGET_*.
        target_name = os.environ.get(f"{env_prefix}_TARGET", "").strip().upper()
        target_env_prefix = f"TARGET_{target_name}" if target_name else "TARGET"
        if target_env_prefix not in targets_by_env_prefix:
            targets_by_env_prefix[target_env_prefix] = load_s3_endpoint(
                target_env_prefix
            )
        target_prefix = (
            os.environ.get(f"{env_prefix}_TARGET_PREFIX", "").strip() or name.lower()
        )
        sources.append(
            Source(
                name=name.lower(),
                s3=load_s3_endpoint(env_prefix),
                target=targets_by_env_prefix[target_env_prefix],
                target_prefix=target_prefix.strip("/"),
            ),
        )

    lock_retention_days = read_int_env("LOCK_RETENTION_DAYS", 30)
    lock_cycle_days = read_int_env("LOCK_CYCLE_DAYS", 14)
    if lock_cycle_days * 2 > lock_retention_days:
        raise SystemExit("LOCK_CYCLE_DAYS must be at most half of LOCK_RETENTION_DAYS")

    return Config(
        sources=sources,
        rclone_binary=os.environ.get("RCLONE_BINARY", "").strip() or "rclone",
        rclone_transfers=read_int_env("RCLONE_TRANSFERS", 16),
        rclone_checkers=read_int_env("RCLONE_CHECKERS", 32),
        is_rclone_fast_list_enabled=read_bool_env("RCLONE_FAST_LIST", False),
        lock_retention_days=lock_retention_days,
        lock_cycle_days=lock_cycle_days,
        lock_workers=read_int_env("LOCK_WORKERS", 32),
        is_orphan_pruning_enabled=read_bool_env("PRUNE_ORPHANS", True),
        max_pruned_orphans_per_run=read_int_env(
            "MAX_PRUNED_ORPHANS_PER_RUN", 2000, minimum=0
        ),
        state_path=Path(
            os.environ.get("STATE_PATH", "").strip()
            or "/var/lib/objectstore-backup/state.json",
        ),
        report_url=os.environ.get("CRM_REPORT_URL", "").strip(),
        report_token=os.environ.get("CRM_REPORT_TOKEN", "").strip(),
        healthcheck_url=os.environ.get("HEALTHCHECK_URL", "").strip(),
        is_dry_run=read_bool_env("DRY_RUN", False),
    )


def create_s3_client(s3: S3Endpoint, max_connections: int = 10) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=s3.endpoint,
        region_name=s3.region,
        aws_access_key_id=s3.access_key_id,
        aws_secret_access_key=s3.secret_access_key,
        config=BotoConfig(
            max_pool_connections=max_connections,
            retries={"max_attempts": 5, "mode": "standard"},
        ),
    )


def build_rclone_env(source: Source) -> dict[str, str]:
    """Pass both remotes through the environment so no secret reaches argv or disk."""
    env = dict(os.environ)
    for remote, s3 in (("SRC", source.s3), ("DST", source.target)):
        env[f"RCLONE_CONFIG_{remote}_TYPE"] = "s3"
        env[f"RCLONE_CONFIG_{remote}_PROVIDER"] = "Other"
        env[f"RCLONE_CONFIG_{remote}_ENDPOINT"] = s3.endpoint
        env[f"RCLONE_CONFIG_{remote}_REGION"] = s3.region
        env[f"RCLONE_CONFIG_{remote}_ACCESS_KEY_ID"] = s3.access_key_id
        env[f"RCLONE_CONFIG_{remote}_SECRET_ACCESS_KEY"] = s3.secret_access_key
    return env


def build_rclone_command(config: Config, source: Source) -> list[str]:
    command = [
        config.rclone_binary,
        "copy",
        f"SRC:{source.s3.bucket}",
        f"DST:{source.target.bucket}/{source.target_prefix}",
        # ETag comparison comes from the listing; modtime would need one HEAD per object.
        "--checksum",
        "--transfers",
        str(config.rclone_transfers),
        "--checkers",
        str(config.rclone_checkers),
        "--use-json-log",
        "--log-level",
        "NOTICE",
        "--stats",
        "10m",
        "--stats-log-level",
        "NOTICE",
    ]
    if config.is_rclone_fast_list_enabled:
        # Holds the whole listing of both buckets in memory: about 1 GB per million objects.
        command.append("--fast-list")
    if config.is_dry_run:
        command.append("--dry-run")
    return command


def parse_rclone_stats(
    log_lines: Iterable[str],
    on_progress: Callable[[dict[str, int]], None] | None = None,
) -> dict[str, int]:
    """rclone repeats cumulative stats; the last stats line holds the totals."""
    totals = {"transfers": 0, "bytes": 0, "checks": 0, "errors": 0}
    for line in log_lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        stats = entry.get("stats") if isinstance(entry, dict) else None
        if isinstance(stats, dict):
            for key, previous_total in totals.items():
                totals[key] = int(stats.get(key, previous_total) or 0)
            if on_progress is not None:
                on_progress(totals)
    return totals


def copy_source(config: Config, source: Source, result: SourceResult) -> None:
    # The log is read line by line: a first run or a dry run writes one line per object,
    # and holding millions of lines would exhaust the memory of the backup host.
    with subprocess.Popen(
        build_rclone_command(config, source),
        env=build_rclone_env(source),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        stats = parse_rclone_stats(
            process.stderr or [],
            lambda totals: LOGGER.info(
                "%s: %s files, %.1f GB copied, %s checked, %s errors so far",
                source.name,
                totals["transfers"],
                totals["bytes"] / 1e9,
                totals["checks"],
                totals["errors"],
            ),
        )
    result.files_copied = stats["transfers"]
    result.bytes_copied = stats["bytes"]
    result.files_checked = stats["checks"]
    result.copy_errors = stats["errors"]
    if process.returncode != 0:
        result.status = STATUS_FAILED
        result.messages.append(f"rclone exited with code {process.returncode}")
        LOGGER.error(
            "rclone copy failed",
            extra={"source": source.name, "exit_code": process.returncode},
        )


def list_source_keys(client: Any, bucket: str) -> Iterator[str]:
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        for entry in page.get("Contents", []):
            yield entry["Key"]


def list_latest_target_versions(
    client: Any, bucket: str, prefix: str
) -> Iterator[TargetVersion]:
    paginator = client.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket, Prefix=f"{prefix}/"):
        for version in page.get("Versions", []):
            if version.get("IsLatest"):
                yield TargetVersion(key=version["Key"], version_id=version["VersionId"])


def match_target_versions(
    source_keys: Iterator[str],
    target_versions: Iterator[TargetVersion],
    target_prefix: str,
) -> Iterator[tuple[TargetVersion, bool]]:
    """Merge-join two key-ordered listings; yields each target version with is_in_source."""
    prefix = f"{target_prefix}/"
    source_key = next(source_keys, None)
    for version in target_versions:
        relative_key = version.key[len(prefix) :]
        while source_key is not None and source_key.encode() < relative_key.encode():
            source_key = next(source_keys, None)
        yield version, source_key == relative_key


def get_slot(key: str, cycle_days: int) -> int:
    return zlib.crc32(key.encode()) % cycle_days


def get_due_slots(today: date, last_run: date | None, cycle_days: int) -> set[int]:
    """Slots since the last successful run, so a missed night is caught up."""
    if last_run is None or last_run >= today:
        missed_days = 1
    else:
        missed_days = min((today - last_run).days, cycle_days)
    return {(today.toordinal() - offset) % cycle_days for offset in range(missed_days)}


def read_last_run(state_path: Path, source_name: str) -> date | None:
    try:
        state = json.loads(state_path.read_text())
        return date.fromisoformat(state[source_name])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def write_last_run(state_path: Path, source_name: str, run_date: date) -> None:
    try:
        state = json.loads(state_path.read_text())
    except (OSError, ValueError):
        state = {}
    state[source_name] = run_date.isoformat()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = state_path.with_suffix(".tmp")
    temporary_path.write_text(json.dumps(state))
    temporary_path.replace(state_path)


def extend_lock(
    client: Any, bucket: str, version: TargetVersion, retain_until: datetime
) -> bool:
    try:
        client.put_object_retention(
            Bucket=bucket,
            Key=version.key,
            VersionId=version.version_id,
            Retention={"Mode": RETENTION_MODE, "RetainUntilDate": retain_until},
        )
    except ClientError as error:
        LOGGER.warning(
            "lock extension failed (%s)", error.response.get("Error", {}).get("Code")
        )
        return False
    return True


def is_lock_expired(
    client: Any, bucket: str, version: TargetVersion, now: datetime
) -> bool:
    try:
        retention = client.get_object_retention(
            Bucket=bucket,
            Key=version.key,
            VersionId=version.version_id,
        )
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        return code in LOCK_CONFIG_MISSING_CODES
    retain_until = retention.get("Retention", {}).get("RetainUntilDate")
    return retain_until is None or retain_until <= now


def refresh_locks(
    config: Config, source: Source, result: SourceResult, now: datetime
) -> None:
    source_client = create_s3_client(source.s3)
    target_client = create_s3_client(source.target, max_connections=config.lock_workers)
    today = now.date()
    due_slots = get_due_slots(
        today,
        read_last_run(config.state_path, source.name),
        config.lock_cycle_days,
    )
    # Counted from here, not from the run start: files copied in this run are already locked
    # for the full period from their upload, and a compliance lock cannot be shortened.
    retain_until = datetime.now(UTC) + timedelta(days=config.lock_retention_days)

    due_versions: list[TargetVersion] = []
    orphans: list[TargetVersion] = []
    matches = match_target_versions(
        list_source_keys(source_client, source.s3.bucket),
        list_latest_target_versions(
            target_client, source.target.bucket, source.target_prefix
        ),
        source.target_prefix,
    )
    for version, is_in_source in matches:
        if not is_in_source:
            orphans.append(version)
        elif get_slot(version.key, config.lock_cycle_days) in due_slots:
            due_versions.append(version)

    result.orphans_found = len(orphans)
    if config.is_dry_run:
        result.messages.append(
            f"dry run: {len(due_versions)} locks due, nothing changed"
        )
        return

    with ThreadPoolExecutor(max_workers=config.lock_workers) as executor:
        outcomes = list(
            executor.map(
                lambda version: extend_lock(
                    target_client, source.target.bucket, version, retain_until
                ),
                due_versions,
            ),
        )
    result.locks_extended = sum(outcomes)
    result.lock_errors = len(outcomes) - result.locks_extended
    if result.lock_errors:
        result.status = STATUS_PARTIAL
        result.messages.append(f"{result.lock_errors} lock extensions failed")
    else:
        write_last_run(config.state_path, source.name, today)

    prune_orphans(config, target_client, source.target.bucket, orphans, result, now)


def prune_orphans(
    config: Config,
    target_client: Any,
    target_bucket: str,
    orphans: list[TargetVersion],
    result: SourceResult,
    now: datetime,
) -> None:
    """Objects deleted in the source leave the backup once their lock has run out."""
    if not config.is_orphan_pruning_enabled or not orphans:
        return
    if len(orphans) > config.max_pruned_orphans_per_run:
        result.status = STATUS_PARTIAL
        result.messages.append(
            f"{len(orphans)} objects missing in source exceed the pruning limit "
            f"of {config.max_pruned_orphans_per_run}; nothing pruned, check the source bucket",
        )
        return
    for version in orphans:
        if not is_lock_expired(target_client, target_bucket, version, now):
            continue
        try:
            target_client.delete_object(
                Bucket=target_bucket,
                Key=version.key,
                VersionId=version.version_id,
            )
            result.orphans_pruned += 1
        except ClientError as error:
            LOGGER.warning(
                "orphan pruning failed",
                extra={"error_code": error.response.get("Error", {}).get("Code")},
            )


def has_default_lock_rule(client: Any, bucket: str) -> bool:
    """New uploads are only locked from the first second if the bucket has a default rule."""
    try:
        response = client.get_object_lock_configuration(Bucket=bucket)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code", "") in LOCK_CONFIG_MISSING_CODES:
            return False
        raise
    configuration = response.get("ObjectLockConfiguration", {})
    retention = configuration.get("Rule", {}).get("DefaultRetention", {})
    return (
        configuration.get("ObjectLockEnabled") == "Enabled"
        and retention.get("Mode") == RETENTION_MODE
        and bool(retention.get("Days") or retention.get("Years"))
    )


def list_distinct_targets(config: Config) -> list[S3Endpoint]:
    return list(dict.fromkeys(source.target for source in config.sources))


def set_up_targets(config: Config) -> int:
    """Set the default lock rule on target buckets that have none. Never changes an existing rule."""
    exit_code = 0
    for target in list_distinct_targets(config):
        client = create_s3_client(target)
        try:
            if has_default_lock_rule(client, target.bucket):
                LOGGER.info("%s: default lock rule already set", target.bucket)
                continue
            if config.is_dry_run:
                LOGGER.info("%s: dry run, default lock rule is missing", target.bucket)
                continue
            client.put_object_lock_configuration(
                Bucket=target.bucket,
                ObjectLockConfiguration={
                    "ObjectLockEnabled": "Enabled",
                    "Rule": {
                        "DefaultRetention": {
                            "Mode": RETENTION_MODE,
                            "Days": config.lock_retention_days,
                        },
                    },
                },
            )
            LOGGER.info(
                "%s: default lock rule set to %s, %s days",
                target.bucket,
                RETENTION_MODE,
                config.lock_retention_days,
            )
        except ClientError as error:
            exit_code = 1
            LOGGER.error(
                "%s: lock rule setup failed (%s)",
                target.bucket,
                error.response.get("Error", {}).get("Code"),
            )
    return exit_code


def back_up_source(config: Config, source: Source, now: datetime) -> SourceResult:
    result = SourceResult(
        name=source.name, bucket=source.s3.bucket, target_bucket=source.target.bucket
    )
    started = datetime.now(UTC)
    try:
        if not has_default_lock_rule(
            create_s3_client(source.target), source.target.bucket
        ):
            message = "target bucket has no default lock rule; run with --setup-targets"
            if not config.is_dry_run:
                raise TargetNotLockedError(message)
            result.messages.append(message)
        copy_source(config, source, result)
        if result.status != STATUS_FAILED:
            refresh_locks(config, source, result, now)
    except TargetNotLockedError as error:
        result.status = STATUS_FAILED
        result.messages.append(str(error))
        LOGGER.error("%s: %s", source.name, error)
    except Exception as error:
        result.status = STATUS_FAILED
        result.messages.append(f"unexpected {type(error).__name__}")
        LOGGER.exception("source backup failed", extra={"source": source.name})
    result.duration_seconds = int((datetime.now(UTC) - started).total_seconds())
    return result


def summarize_status(results: list[SourceResult]) -> str:
    statuses = {result.status for result in results}
    if statuses == {STATUS_SUCCESS}:
        return STATUS_SUCCESS
    if statuses == {STATUS_FAILED}:
        return STATUS_FAILED
    return STATUS_PARTIAL


def build_report(
    results: list[SourceResult],
    started_at: datetime,
    finished_at: datetime,
    is_dry_run: bool,
) -> dict[str, Any]:
    return {
        "host": socket.gethostname(),
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "status": summarize_status(results),
        "is_dry_run": is_dry_run,
        "sources": [asdict(result) for result in results],
    }


def send_report(config: Config, report: dict[str, Any]) -> None:
    if not config.report_url:
        return
    try:
        response = httpx.post(
            config.report_url,
            json=report,
            headers={"X-Backup-Report-Token": config.report_token},
            timeout=30,
        )
        response.raise_for_status()
    except httpx.HTTPError as error:
        LOGGER.error(
            "report delivery failed", extra={"error_type": type(error).__name__}
        )


def ping_healthcheck(config: Config, status: str) -> None:
    if not config.healthcheck_url or config.is_dry_run:
        return
    try:
        httpx.get(
            config.healthcheck_url,
            params={"status": "ok" if status == STATUS_SUCCESS else "error"},
            timeout=15,
        )
    except httpx.HTTPError as error:
        LOGGER.error(
            "healthcheck ping failed", extra={"error_type": type(error).__name__}
        )


def acquire_lock() -> Any:
    import fcntl

    lock_file = LOCK_PATH.open("w")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return None
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    return lock_file


def run(config: Config) -> int:
    lock_file = acquire_lock()
    if lock_file is None:
        LOGGER.info("another objectstore-backup run holds the lock; exiting")
        return 0

    started_at = datetime.now(UTC)
    try:
        results = [
            back_up_source(config, source, started_at) for source in config.sources
        ]
    finally:
        lock_file.close()

    report = build_report(results, started_at, datetime.now(UTC), config.is_dry_run)
    LOGGER.info("run finished: %s", json.dumps(report))
    send_report(config, report)
    ping_healthcheck(config, report["status"])
    return 0 if report["status"] == STATUS_SUCCESS else 1


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--setup-targets",
        action="store_true",
        help="set the default lock rule on the target buckets, then exit",
    )
    arguments = parser.parse_args()
    load_dotenv(Path(__file__).with_name(".env"))
    config = load_config()
    sys.exit(set_up_targets(config) if arguments.setup_targets else run(config))


if __name__ == "__main__":
    main()
