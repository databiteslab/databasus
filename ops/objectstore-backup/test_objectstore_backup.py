from __future__ import annotations

import json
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
            backup.Source(name="databites", s3=endpoint, target_prefix="databites")
        ],
        "target": endpoint,
        "rclone_binary": "rclone",
        "rclone_transfers": 16,
        "rclone_checkers": 32,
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

    assert backup.parse_rclone_stats(log_lines) == {
        "transfers": 7,
        "bytes": 70,
        "checks": 9,
        "errors": 1,
    }


def test_rclone_command_copies_and_never_syncs(tmp_path: Path) -> None:
    config = make_config(tmp_path, is_dry_run=True)

    command = backup.build_rclone_command(config, config.sources[0])

    assert command[1] == "copy"
    assert "sync" not in command
    assert command[2:4] == ["SRC:bucket", "DST:bucket/databites"]
    assert "--dry-run" in command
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

    backup.prune_orphans(make_config(tmp_path), client, orphans, result, NOW)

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
