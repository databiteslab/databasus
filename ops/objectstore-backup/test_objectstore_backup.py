from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

import objectstore_backup as backup

NOW = datetime(2026, 12, 1, 2, 30, tzinfo=UTC)


class FakeTargetClient:
    def __init__(self, retain_until_by_key: dict[str, datetime] | None = None) -> None:
        self.retain_until_by_key = retain_until_by_key or {}
        self.extended_keys: list[str] = []
        self.deleted_keys: list[str] = []
        self.failing_keys: set[str] = set()

    def put_object_retention(self, **request: Any) -> None:
        if request["Key"] in self.failing_keys:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObjectRetention")
        assert request["Retention"]["Mode"] == "COMPLIANCE"
        self.retain_until_by_key[request["Key"]] = request["Retention"][
            "RetainUntilDate"
        ]
        self.extended_keys.append(request["Key"])

    def get_object_retention(self, **request: Any) -> dict[str, Any]:
        return {
            "Retention": {"RetainUntilDate": self.retain_until_by_key[request["Key"]]}
        }

    def delete_object(self, **request: Any) -> None:
        self.deleted_keys.append(request["Key"])


def make_config(tmp_path: Path, **overrides: Any) -> backup.Config:
    endpoint = backup.S3Endpoint(
        "https://example.invalid", "r", "id", "secret", "bucket"
    )
    values: dict[str, Any] = {
        "sources": [
            backup.Source(
                name="databites",
                s3=endpoint,
                target=endpoint,
                target_prefix="databites",
            )
        ],
        "rclone_binary": "rclone",
        "rclone_transfers": 16,
        "rclone_checkers": 32,
        "is_rclone_fast_list_enabled": False,
        "lock_retention_days": 30,
        "lock_cycle_days": 14,
        "lock_workers": 4,
        "is_orphan_pruning_enabled": True,
        "max_pruned_orphans_per_run": 2,
        "state_path": tmp_path / "state.json",
        "report_url": "",
        "report_token": "",
        "healthcheck_url": "",
        "is_dry_run": False,
    }
    values.update(overrides)
    return backup.Config(**values)


def make_versions(*relative_keys: str) -> list[backup.TargetVersion]:
    return [
        backup.TargetVersion(key=f"databites/{key}", version_id="v1")
        for key in relative_keys
    ]


def test_match_target_versions_flags_objects_missing_in_source() -> None:
    matches = list(
        backup.match_target_versions(
            iter(["a/1.pdf", "a/3.pdf", "b/1.pdf"]),
            iter(make_versions("a/1.pdf", "a/2.pdf", "a/3.pdf", "c/9.pdf")),
            "databites",
        ),
    )

    assert [(version.key, is_in_source) for version, is_in_source in matches] == [
        ("databites/a/1.pdf", True),
        ("databites/a/2.pdf", False),
        ("databites/a/3.pdf", True),
        ("databites/c/9.pdf", False),
    ]


def test_match_target_versions_handles_objects_not_yet_copied() -> None:
    matches = list(
        backup.match_target_versions(
            iter(["a/0.pdf", "a/1.pdf"]),
            iter(make_versions("a/1.pdf")),
            "databites",
        ),
    )

    assert [is_in_source for _, is_in_source in matches] == [True]


def test_get_due_slots_covers_every_slot_once_per_cycle() -> None:
    first_day = date(2026, 12, 1)
    covered_slots: set[int] = set()
    for offset in range(14):
        today = first_day + timedelta(days=offset)
        yesterday = today - timedelta(days=1)
        covered_slots |= backup.get_due_slots(today, yesterday, 14)

    assert covered_slots == set(range(14))


def test_get_due_slots_catches_up_missed_nights() -> None:
    today = date(2026, 12, 10)

    assert len(backup.get_due_slots(today, today - timedelta(days=1), 14)) == 1
    assert len(backup.get_due_slots(today, today - timedelta(days=3), 14)) == 3
    assert len(backup.get_due_slots(today, today - timedelta(days=60), 14)) == 14
    assert len(backup.get_due_slots(today, None, 14)) == 1


def test_every_key_falls_into_exactly_one_slot() -> None:
    slots = {backup.get_slot(f"tenant/{index}.pdf", 14) for index in range(1000)}

    assert slots == set(range(14))


def test_parse_rclone_stats_uses_last_cumulative_line() -> None:
    log_lines = [
        json.dumps(
            {"msg": "progress", "stats": {"transfers": 3, "bytes": 30, "checks": 5}}
        ),
        "not json",
        json.dumps({"msg": "copied", "object": "a"}),
        json.dumps(
            {
                "msg": "done",
                "stats": {"transfers": 7, "bytes": 70, "checks": 9, "errors": 1},
            },
        ),
    ]

    progress: list[int] = []

    assert backup.parse_rclone_stats(
        log_lines, lambda totals: progress.append(totals["transfers"])
    ) == {
        "transfers": 7,
        "bytes": 70,
        "checks": 9,
        "errors": 1,
    }
    assert progress == [3, 7]


def test_rclone_command_copies_and_never_syncs(tmp_path: Path) -> None:
    config = make_config(tmp_path, is_dry_run=True)

    command = backup.build_rclone_command(config, config.sources[0])

    assert command[1] == "copy"
    assert "sync" not in command
    assert command[2:4] == ["SRC:bucket", "DST:bucket/databites"]
    assert "--dry-run" in command
    assert "--fast-list" not in command
    assert "secret" not in " ".join(command)


def test_extend_lock_reports_failure_without_raising() -> None:
    client = FakeTargetClient()
    client.failing_keys = {"databites/a/2.pdf"}
    retain_until = NOW + timedelta(days=30)
    locked, failed = make_versions("a/1.pdf", "a/2.pdf")

    assert backup.extend_lock(client, "bucket", locked, retain_until) is True
    assert backup.extend_lock(client, "bucket", failed, retain_until) is False
    assert client.retain_until_by_key == {"databites/a/1.pdf": retain_until}


def test_prune_orphans_deletes_only_expired_locks(tmp_path: Path) -> None:
    client = FakeTargetClient(
        {
            "databites/a/expired.pdf": NOW - timedelta(days=1),
            "databites/a/locked.pdf": NOW + timedelta(days=5),
        },
    )
    result = backup.SourceResult(name="databites", bucket="bucket")

    backup.prune_orphans(
        make_config(tmp_path),
        client,
        "bucket",
        make_versions("a/expired.pdf", "a/locked.pdf"),
        result,
        NOW,
    )

    assert client.deleted_keys == ["databites/a/expired.pdf"]
    assert result.orphans_pruned == 1
    assert result.status == backup.STATUS_SUCCESS


def test_prune_orphans_refuses_mass_deletion(tmp_path: Path) -> None:
    orphans = make_versions("a/1.pdf", "a/2.pdf", "a/3.pdf")
    client = FakeTargetClient(
        {orphan.key: NOW - timedelta(days=1) for orphan in orphans}
    )
    result = backup.SourceResult(name="databites", bucket="bucket")

    backup.prune_orphans(make_config(tmp_path), client, "bucket", orphans, result, NOW)

    assert client.deleted_keys == []
    assert result.status == backup.STATUS_PARTIAL
    assert "pruning limit" in result.messages[0]


def test_prune_orphans_does_nothing_when_disabled(tmp_path: Path) -> None:
    orphans = make_versions("a/1.pdf")
    client = FakeTargetClient({orphans[0].key: NOW - timedelta(days=1)})
    result = backup.SourceResult(name="databites", bucket="bucket")

    backup.prune_orphans(
        make_config(tmp_path, is_orphan_pruning_enabled=False),
        client,
        "bucket",
        orphans,
        result,
        NOW,
    )

    assert client.deleted_keys == []


def test_state_file_round_trip(tmp_path: Path) -> None:
    state_path = tmp_path / "nested" / "state.json"

    assert backup.read_last_run(state_path, "databites") is None
    backup.write_last_run(state_path, "databites", date(2026, 12, 1))
    backup.write_last_run(state_path, "ats", date(2026, 12, 2))

    assert backup.read_last_run(state_path, "databites") == date(2026, 12, 1)
    assert backup.read_last_run(state_path, "ats") == date(2026, 12, 2)


def test_report_status_summarizes_sources() -> None:
    succeeded = backup.SourceResult(name="a", bucket="a")
    failed = backup.SourceResult(name="b", bucket="b", status=backup.STATUS_FAILED)

    assert backup.summarize_status([succeeded]) == backup.STATUS_SUCCESS
    assert backup.summarize_status([failed]) == backup.STATUS_FAILED
    assert backup.summarize_status([succeeded, failed]) == backup.STATUS_PARTIAL

    report = backup.build_report(
        [succeeded, failed], NOW, NOW + timedelta(minutes=5), False
    )
    assert report["status"] == backup.STATUS_PARTIAL
    assert [source["name"] for source in report["sources"]] == ["a", "b"]
    assert json.dumps(report)


class FakeLockConfigClient:
    def __init__(self, configuration: dict[str, Any] | None) -> None:
        self.configuration = configuration
        self.put_requests: list[dict[str, Any]] = []

    def get_object_lock_configuration(self, **request: Any) -> dict[str, Any]:
        if self.configuration is None:
            raise ClientError(
                {"Error": {"Code": "ObjectLockConfigurationNotFoundError"}},
                "GetObjectLockConfiguration",
            )
        return {"ObjectLockConfiguration": self.configuration}

    def put_object_lock_configuration(self, **request: Any) -> None:
        self.put_requests.append(request)
        self.configuration = request["ObjectLockConfiguration"]


LOCKED_CONFIGURATION = {
    "ObjectLockEnabled": "Enabled",
    "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 30}},
}


def set_source_env(monkeypatch: Any, name: str) -> None:
    for field_name in ("ENDPOINT", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"):
        monkeypatch.setenv(f"{name}_{field_name}", "https://example.invalid")
    monkeypatch.setenv(f"{name}_BUCKET", name.lower())


def test_load_config_picks_one_target_per_source(monkeypatch: Any) -> None:
    monkeypatch.setenv("SOURCES", "databites,ats,personalakte")
    for name in ("SOURCE_DATABITES", "SOURCE_ATS", "SOURCE_PERSONALAKTE"):
        set_source_env(monkeypatch, name)
    for name in ("TARGET_FSN1", "TARGET_NBG1"):
        set_source_env(monkeypatch, name)
    monkeypatch.setenv("SOURCE_DATABITES_TARGET", "fsn1")
    monkeypatch.setenv("SOURCE_ATS_TARGET", "nbg1")
    monkeypatch.setenv("SOURCE_PERSONALAKTE_TARGET", "nbg1")

    config = backup.load_config()

    assert [source.target.bucket for source in config.sources] == [
        "target_fsn1",
        "target_nbg1",
        "target_nbg1",
    ]
    assert [target.bucket for target in backup.list_distinct_targets(config)] == [
        "target_fsn1",
        "target_nbg1",
    ]
    command = backup.build_rclone_command(config, config.sources[1])
    assert command[3] == "DST:target_nbg1/ats"


def test_load_config_falls_back_to_default_target(monkeypatch: Any) -> None:
    monkeypatch.setenv("SOURCES", "databites")
    set_source_env(monkeypatch, "SOURCE_DATABITES")
    set_source_env(monkeypatch, "TARGET")
    monkeypatch.delenv("SOURCE_DATABITES_TARGET", raising=False)

    assert backup.load_config().sources[0].target.bucket == "target"


def test_has_default_lock_rule_requires_compliance_rule() -> None:
    assert backup.has_default_lock_rule(FakeLockConfigClient(LOCKED_CONFIGURATION), "b")
    assert not backup.has_default_lock_rule(FakeLockConfigClient(None), "b")
    assert not backup.has_default_lock_rule(
        FakeLockConfigClient({"ObjectLockEnabled": "Enabled"}), "b"
    )
    assert not backup.has_default_lock_rule(
        FakeLockConfigClient(
            {
                "ObjectLockEnabled": "Enabled",
                "Rule": {"DefaultRetention": {"Mode": "GOVERNANCE", "Days": 30}},
            },
        ),
        "b",
    )


def test_set_up_targets_sets_missing_rule_and_keeps_existing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    unlocked = FakeLockConfigClient({"ObjectLockEnabled": "Enabled"})
    monkeypatch.setattr(backup, "create_s3_client", lambda *_: unlocked)

    assert backup.set_up_targets(make_config(tmp_path)) == 0
    assert unlocked.put_requests[0]["ObjectLockConfiguration"] == LOCKED_CONFIGURATION

    assert backup.set_up_targets(make_config(tmp_path)) == 0
    assert len(unlocked.put_requests) == 1


def test_back_up_source_refuses_target_without_lock_rule(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(
        backup, "create_s3_client", lambda *_: FakeLockConfigClient(None)
    )
    monkeypatch.setattr(
        backup, "copy_source", lambda *_: (_ for _ in ()).throw(AssertionError)
    )
    config = make_config(tmp_path)

    result = backup.back_up_source(config, config.sources[0], NOW)

    assert result.status == backup.STATUS_FAILED
    assert "--setup-targets" in result.messages[0]


def test_copy_source_reads_a_long_rclone_log_as_a_stream(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fake_rclone = tmp_path / "fake_rclone.py"
    fake_rclone.write_text(
        "import json, sys\n"
        "for index in range(50000):\n"
        "    print(json.dumps({'msg': 'Skipped copy', 'object': str(index)}), file=sys.stderr)\n"
        "print(json.dumps({'stats': {'transfers': 50000, 'bytes': 5, 'checks': 7}}), file=sys.stderr)\n"
        "sys.exit(3)\n",
    )
    monkeypatch.setattr(
        backup, "build_rclone_command", lambda *_: [sys.executable, str(fake_rclone)]
    )
    config = make_config(tmp_path)
    result = backup.SourceResult(name="databites", bucket="bucket")

    backup.copy_source(config, config.sources[0], result)

    assert (result.files_copied, result.bytes_copied, result.files_checked) == (
        50000,
        5,
        7,
    )
    assert result.status == backup.STATUS_FAILED
    assert result.messages == ["rclone exited with code 3"]


class FakeComplianceClient(FakeTargetClient):
    """Rejects shortening a lock, as the storage does in COMPLIANCE mode."""

    def get_object_lock_configuration(self, **request: Any) -> dict[str, Any]:
        return {"ObjectLockConfiguration": LOCKED_CONFIGURATION}

    def put_object_retention(self, **request: Any) -> None:
        current = self.retain_until_by_key[request["Key"]]
        if request["Retention"]["RetainUntilDate"] < current:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObjectRetention")
        super().put_object_retention(**request)


def test_back_up_source_extends_locks_of_files_uploaded_in_the_same_run(
    tmp_path: Path, monkeypatch: Any
) -> None:
    client = FakeComplianceClient()
    run_started_at = datetime.now(UTC) - timedelta(hours=10)

    def copy_new_file(*_: Any) -> None:
        # The default rule of the bucket locks for 30 days from the upload, not the run start.
        client.retain_until_by_key["databites/a/new.pdf"] = datetime.now(
            UTC
        ) + timedelta(days=30)

    monkeypatch.setattr(backup, "create_s3_client", lambda *_, **__: client)
    monkeypatch.setattr(backup, "copy_source", copy_new_file)
    monkeypatch.setattr(backup, "list_source_keys", lambda *_: iter(["a/new.pdf"]))
    monkeypatch.setattr(
        backup,
        "list_latest_target_versions",
        lambda *_: iter(make_versions("a/new.pdf")),
    )
    monkeypatch.setattr(backup, "get_due_slots", lambda *_: set(range(14)))
    config = make_config(tmp_path)

    result = backup.back_up_source(config, config.sources[0], run_started_at)

    assert (result.locks_extended, result.lock_errors) == (1, 0)
    assert result.status == backup.STATUS_SUCCESS
    assert backup.read_last_run(config.state_path, "databites") == run_started_at.date()


def test_extend_lock_logs_the_error_code(caplog: Any) -> None:
    client = FakeTargetClient()
    client.failing_keys = {"databites/a/1.pdf"}

    backup.extend_lock(client, "bucket", make_versions("a/1.pdf")[0], NOW)

    assert "AccessDenied" in caplog.text
    assert "a/1.pdf" not in caplog.text
