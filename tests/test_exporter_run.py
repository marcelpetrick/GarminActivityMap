"""Complete export runs: files, saved state, printed plan and summary."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, date, datetime, tzinfo
from pathlib import Path
from typing import Any, Self, cast

import pytest

from garmin_export import cli, year_range
from garmin_export.cli import ExportConfig, ExportPlan, ExportProgress, ExportResult
from garmin_export.request_errors import ExportFailed, ExportStopped

NOW = "2026-06-22T12:00:00+00:00"


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls(2026, 6, 22, 12, 0, 0, 500_000, tzinfo=tz or UTC)


class FixedDate(date):
    @classmethod
    def today(cls) -> Self:
        return cls(2026, 6, 22)


class Client:
    """Serves synthetic activities; ids in `broken` return invalid details."""

    def __init__(self, *activities: dict[str, Any], broken: str = "") -> None:
        self.activities = list(activities)
        self.broken = broken
        self.requests: list[str] = []

    def get_activities(
        self, start: int, *, limit: int, activitytype: str | None
    ) -> list[dict[str, Any]]:
        return self.activities[start : start + limit]

    def connectapi(self, path: str, *, params: dict[str, str]) -> list[dict[str, Any]]:
        year = params["startDate"][:4]
        rows = [a for a in self.activities if a["startTimeLocal"].startswith(year)]
        return (
            rows if params["start"] == "0" and "-01-01" in params["startDate"] else []
        )

    def get_activity(self, activity_id: str) -> dict[str, Any]:
        self.requests.append(f"activity {activity_id}")
        return {"type": "activity", "id": activity_id}

    def get_activity_details(self, activity_id: str) -> Any:
        self.requests.append(f"details {activity_id}")
        if activity_id == self.broken:
            return "not an object"
        return {"type": "details", "id": activity_id}


def garmin(client: object) -> cli.GarminClient:
    return cast(cli.GarminClient, client)


def summary(activity_id: int, day: str = "2026-01-02") -> dict[str, Any]:
    return {"activityId": activity_id, "startTimeLocal": f"{day} 08:00:00"}


def exported(activity_id: int, day: str = "2026-01-02") -> dict[str, Any]:
    return {
        "summary": summary(activity_id, day),
        "activity": {"type": "activity", "id": str(activity_id)},
        "details": {"type": "details", "id": str(activity_id)},
    }


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Only waiting advances the clock."""
    clock = [100.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(cli, "datetime", FixedDatetime)
    monkeypatch.setattr(year_range, "date", FixedDate)
    monkeypatch.setattr(cli, "monotonic_seconds", lambda: clock[0])
    monkeypatch.setattr(cli, "sleep_seconds", sleep)
    monkeypatch.setattr(cli, "jitter_seconds", lambda maximum: maximum / 4)
    return clock


def make_config(output: Path, **changes: Any) -> ExportConfig:
    values: dict[str, Any] = {
        "output_dir": output,
        "page_size": 10,
        "include_details": True,
        "activity_type": None,
        "start_date": None,
        "end_date": None,
        "tokenstore": None,
        "detail_delay_seconds": 3.0,
        "detail_jitter_seconds": 2.0,
        "skip_existing": True,
        "request_interval_seconds": 1.0,
    }
    return ExportConfig(**(values | changes))


def read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def verbose_lines(output: str) -> list[str]:
    prefix = f"[{FixedDatetime.now().astimezone().replace(microsecond=0).isoformat()}] "
    return [
        line.removeprefix(prefix)
        for line in output.splitlines()
        if line.startswith(prefix)
    ]


def test_mixed_run_reports_every_outcome(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "deep" / "out"
    files = output / "activities"
    files.mkdir(parents=True)
    (files / "1.json").write_text(json.dumps(exported(1)), encoding="utf-8")
    client = Client(
        summary(1), summary(2, "2026-01-05"), summary(3, "2026-01-04"), broken="3"
    )
    states: list[dict[str, Any]] = []
    write_progress = cli.write_progress

    def record(output_dir: Path, progress: ExportProgress) -> None:
        states.append(asdict(progress))
        write_progress(output_dir, progress)

    monkeypatch.setattr(cli, "write_progress", record)

    result = cli.export_activities(garmin(client), make_config(output, verbose=True))

    reason = "Invalid details payload for activity 3"
    assert client.requests == ["activity 2", "details 2", "activity 3", "details 3"]
    assert read(files / "2.json") == exported(2, "2026-01-05")
    assert not (files / "3.json").exists()
    assert [path.name for path in (output / ".partial").iterdir()] == ["3.part"]
    assert result == ExportResult(
        output_dir=str(output),
        exported_at=NOW,
        activity_count=2,
        include_details=True,
        activity_type=None,
        start_date=None,
        end_date=None,
        files=["activities/1.json", "activities/2.json"],
        skipped_existing_count=1,
        failed_count=1,
        retry_count=0,
        downloaded_count=1,
        first_activity_date="2026-01-02",
        last_activity_date="2026-01-05",
        failure_reasons={"3": reason},
    )
    assert read(output / "manifest.json") == asdict(result)

    steps = [
        (
            state["status"],
            state["completed"],
            state["pending"],
            state["failures"],
            (state["estimated_completion_at"] or "")[11:19],
        )
        for state in states
    ]
    assert steps == [
        ("collecting", 0, 0, 0, ""),
        ("downloading", 0, 3, 0, ""),
        ("downloading", 0, 3, 0, "12:00:16"),
        ("downloading", 1, 2, 0, "12:00:16"),
        ("downloading", 1, 2, 0, "12:00:11"),
        ("downloading", 1, 2, 0, "12:00:07"),
        ("downloading", 2, 1, 0, "12:00:07"),
        ("downloading", 2, 1, 0, "12:00:04"),
        ("downloading", 2, 0, 1, ""),
        ("incomplete", 2, 0, 1, "12:00:00"),
    ]
    assert read(output / "export-state.json") == {
        "started_at": NOW,
        "updated_at": NOW,
        "total": 3,
        "completed": 2,
        "pending": 0,
        "failures": 1,
        "retries": 0,
        "estimated_completion_at": NOW,
        "failed_activity_ids": ["3"],
        "failure_reasons": {"3": reason},
        "status": "incomplete",
        "stopped_reason": None,
        "download_estimate": {
            "remaining_requests": 0,
            "expected_wait_seconds": 4.0,
            "completed_requests": 3,
            "elapsed_seconds": 10.5,
        },
    }

    printed = capsys.readouterr().out
    assert [line for line in printed.splitlines() if not line.startswith("[")] == [
        "Collecting Garmin activity list for all available dates ...",
        "Export plan for all available dates",
        f"  Output directory  : {output}",
        "  Activities listed : 3 from 2026-01-02 to 2026-01-05",
        "  Already on disk   : 1 (skipped)",
        "  Still to download : 2",
        "  Estimated pacing  : 16s (network and disk time additional)",
        # Four requests of 3.5 s, and one second before the last, empty list page.
        f"Export finished for {output} in 15s",
        "  Downloaded        : 1",
        "  Already present   : 1",
        "  Failed            : 1 (retried 0 times)",
        f"    3: {reason}",
        "  Manifest entries  : 2",
    ]
    assert verbose_lines(printed) == [
        "Collecting activities for all available dates",
        "Found 3 activities",
        "1/3 skip existing activity 1",
        "2/3 export activity 2",
        "Fetch activity payload for activity 2",
        "Fetch details payload for activity 2",
        "2/3 wrote activities/2.json",
        "3/3 export activity 3",
        "Fetch activity payload for activity 3",
        "Fetch details payload for activity 3",
        f"3/3 failed activity 3: {reason}",
    ]


def test_every_tenth_download_reports_progress(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Client(*(summary(number) for number in range(1, 22)))

    result = cli.export_activities(
        garmin(client), make_config(tmp_path, include_details=False)
    )

    assert client.requests == []
    assert (result.downloaded_count, result.failed_count) == (21, 0)
    assert read(tmp_path / "activities" / "21.json") == {"summary": summary(21)}
    assert read(tmp_path / "export-state.json")["status"] == "complete"
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if "processed" in line] == [
        f"  {count}/21 activities processed; {count} downloaded, 0 already present, "
        "0 failed"
        for count in (10, 20)
    ]
    assert "  Remaining work    : local file writes only" in lines


def test_progress_lines_include_the_estimate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Client(*(summary(number) for number in range(1, 12)))

    cli.export_activities(garmin(client), make_config(tmp_path))

    assert (
        "  10/11 activities processed; 10 downloaded, 0 already present, 0 failed; "
        "estimated completion 2026-06-22T12:00:07+00:00"
    ) in capsys.readouterr().out.splitlines()


def test_interrupted_activity_resumes_from_its_checkpoint(tmp_path: Path) -> None:
    failing = Client(summary(1), broken="1")
    assert (
        cli.export_activities(garmin(failing), make_config(tmp_path)).failed_count == 1
    )

    client = Client(summary(1))
    result = cli.export_activities(garmin(client), make_config(tmp_path))

    assert client.requests == ["details 1"]
    assert read(tmp_path / "activities" / "1.json") == exported(1)
    assert not (tmp_path / ".partial" / "1.part").exists()
    assert result.failed_count == 0


def test_no_skip_existing_downloads_everything_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = make_config(tmp_path, skip_existing=False)
    cli.export_activities(garmin(Client(summary(1))), config)
    client = Client(summary(1))

    result = cli.export_activities(garmin(client), config)

    assert client.requests == ["activity 1", "details 1"]
    assert (result.downloaded_count, result.skipped_existing_count) == (1, 0)
    assert (
        "  Already on disk   : re-downloading, --no-skip-existing is set"
        in capsys.readouterr().out.splitlines()
    )


def test_refusal_during_details_stops_and_keeps_the_state(tmp_path: Path) -> None:
    class RefusedClient(Client):
        def get_activity_details(self, activity_id: str) -> Any:
            raise RuntimeError("HTTP 403")

    config = make_config(tmp_path)
    with pytest.raises(ExportStopped) as stopped:
        cli.export_activities(garmin(RefusedClient(summary(1), summary(2))), config)

    state = read(tmp_path / "export-state.json")
    assert str(stopped.value).startswith("Stopped export after HTTP 403 for details 1;")
    assert state["status"] == "stopped"
    assert state["stopped_reason"] == str(stopped.value)
    assert state["estimated_completion_at"] is None
    assert (state["updated_at"], state["pending"], state["failures"]) == (NOW, 2, 0)
    # The abandoned request is still outstanding, so the estimate keeps it.
    assert state["download_estimate"]["remaining_requests"] == 3
    assert not (tmp_path / "manifest.json").exists()


def test_failed_listing_is_recorded(tmp_path: Path) -> None:
    class BrokenClient(Client):
        def get_activities(
            self, start: int, *, limit: int, activitytype: str | None
        ) -> list[dict[str, Any]]:
            raise KeyError

    with pytest.raises(ExportFailed) as failed:
        cli.export_activities(garmin(BrokenClient()), make_config(tmp_path))

    message = (
        "Could not collect activities for all available dates: KeyError. "
        "Run the same command again to resume."
    )
    state = read(tmp_path / "export-state.json")
    assert str(failed.value) == message
    assert (state["status"], state["stopped_reason"]) == ("failed", message)


def test_plan_counts_partial_and_undated_activities(tmp_path: Path) -> None:
    config = make_config(tmp_path, start_date="2026-01-01", end_date="2026-01-31")
    files = tmp_path / "activities"
    files.mkdir()
    (files / "1.json").write_text(json.dumps(exported(1)), encoding="utf-8")
    partial = exported(2)
    del partial["details"]
    (files / "2.json").write_text(json.dumps(partial), encoding="utf-8")
    (files / "3.json").write_text("[]", encoding="utf-8")
    activities = [summary(1), summary(2), summary(3), {"id": 4}, {"id": 5}]

    plan = cli.build_export_plan(activities, config)

    assert plan == ExportPlan(5, 1, 4, 2, "2026-01-02", "2026-01-02", 2, 7)
    assert cli.describe_plan(plan, config) == (
        "Export plan for 2026-01-01 to 2026-01-31",
        f"  Output directory  : {tmp_path}",
        "  Activities listed : 5 on 2026-01-02",
        "  Already on disk   : 1 (skipped)",
        "  Still to download : 4",
        "  Summary only      : 2 (details will be fetched)",
        "  Without a date    : 2",
        "  Estimated pacing  : 28s (network and disk time additional)",
    )
    fresh = make_config(tmp_path, skip_existing=False, include_details=False)
    assert cli.build_export_plan(activities, fresh) == ExportPlan(
        5, 0, 5, 0, "2026-01-02", "2026-01-02", 2, 0
    )
    empty = cli.build_export_plan([], config)
    assert empty == ExportPlan(0, 0, 0, 0, None, None, 0, 0)
    assert cli.describe_plan(empty, config)[2:] == (
        "  Activities listed : 0",
        "  Already on disk   : 0 (skipped)",
        "  Still to download : 0",
        "  Nothing to download; the local export is already complete.",
    )


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (-5, "0s"),
        (59.9, "59s"),
        (60, "1m 00s"),
        (3_599, "59m 59s"),
        (3_600, "1h 00m 00s"),
        (90_061, "25h 01m 01s"),
    ],
)
def test_format_duration(seconds: float, text: str) -> None:
    assert cli.format_duration(seconds) == text


def test_date_range_labels(tmp_path: Path) -> None:
    labels = [
        cli.date_range_label(make_config(tmp_path, start_date=start, end_date=end))
        for start, end in ((None, None), ("a", None), ("a", "b"), (None, "b"))
    ]

    assert labels == ["all available dates", "from a", "a to b", "all available dates"]


def test_written_json_is_readable_and_stable(tmp_path: Path) -> None:
    path = tmp_path / "file.json"

    cli.write_json(path, {"b": "Ä", "a": 1})

    assert path.read_bytes() == '{\n  "a": 1,\n  "b": "Ä"\n}\n'.encode()
    with pytest.raises(TypeError):
        cli.write_json(path, object())
    assert [entry.name for entry in tmp_path.iterdir()] == ["file.json"]
    assert read(path) == {"a": 1, "b": "Ä"}


def test_lone_surrogates_are_written_as_json_escapes(tmp_path: Path) -> None:
    named = summary(1) | {"activityName": "Ä \ud83d"}

    result = cli.export_activities(
        garmin(Client(named, summary(2))), make_config(tmp_path, include_details=False)
    )

    path = tmp_path / "activities" / "1.json"
    assert '"activityName": "Ä \\ud83d"'.encode() in path.read_bytes()
    assert read(path) == {"summary": named}
    assert (result.downloaded_count, result.failed_count) == (2, 0)
    assert read(tmp_path / "export-state.json")["status"] == "complete"


def test_failed_summary_write_does_not_stop_the_run(tmp_path: Path) -> None:
    # A directory at the target path makes replacing the file fail.
    (tmp_path / "activities" / "1.json").mkdir(parents=True)
    config = make_config(tmp_path, include_details=False, skip_existing=False)

    result = cli.export_activities(garmin(Client(summary(1), summary(2))), config)

    assert result.files == ["activities/2.json"]
    assert list(result.failure_reasons) == ["1"]
    assert read(tmp_path / "export-state.json")["status"] == "incomplete"


def year_config(output: Path, **changes: Any) -> year_range.YearRangeConfig:
    values: dict[str, Any] = {
        "start_year": 2027,
        "end_year": 2025,
        "output_root": output,
        "page_size": 10,
        "include_details": False,
        "activity_type": None,
        "tokenstore": None,
        "detail_delay_seconds": 0.0,
        "detail_jitter_seconds": 0.0,
    }
    return year_range.YearRangeConfig(**(values | changes))


def test_year_range_skips_future_years(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = Client(summary(1), summary(2, "2025-03-04"), summary(3, "2025-03-05"))

    results = year_range.export_year_range(
        garmin(client), year_config(tmp_path, verbose=True)
    )

    assert [(Path(r.output_dir).name, r.activity_count) for r in results] == [
        ("activities-2026", 1),
        ("activities-2025", 2),
    ]
    printed = capsys.readouterr().out
    lines = printed.splitlines()
    assert lines[:3] == [
        f"Garmin year export: 2 years (2026 to 2025) into {tmp_path}",
        "Existing activity files are kept and skipped, so only activities missing "
        "on disk are downloaded.",
        "Year 2026 (1/2)",
    ]
    assert "Year 2025 (2/2)" in lines
    log = verbose_lines(printed)
    assert log[0] == "Exporting Garmin activities for 2026"
    assert log[-1] == (
        "Finished 2025: 2 manifest entries, 0 existing files skipped, "
        f"output {tmp_path / 'activities-2025'}"
    )


def test_only_future_years_export_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = year_config(tmp_path, start_year=2028, end_year=2027)

    assert year_range.export_year_range(garmin(Client()), config) == []
    assert capsys.readouterr().out == "No years to export on or before 2026-06-22.\n"
    assert list(tmp_path.iterdir()) == []


def test_refusal_reports_completed_years(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    class RefusedClient(Client):
        def connectapi(
            self, path: str, *, params: dict[str, str]
        ) -> list[dict[str, Any]]:
            if params["startDate"].startswith("2025"):
                raise RuntimeError("HTTP 403")
            return super().connectapi(path, params=params)

    with pytest.raises(ExportStopped):
        year_range.export_year_range(
            garmin(RefusedClient(summary(1))), year_config(tmp_path)
        )

    assert capsys.readouterr().out.splitlines()[-4:] == [
        "Finished Garmin year export: 1 years, 1 manifest entries, "
        "0 existing activity files skipped.",
        "  Newly downloaded  : 1",
        "  Failed activities : 0",
        "  activities-2026: 1 new, 0 present, 0 failed (2026-01-02 to 2026-01-02)",
    ]


def test_year_configuration_covers_the_year_until_today(tmp_path: Path) -> None:
    config = year_config(
        tmp_path,
        include_details=True,
        activity_type="running",
        tokenstore="t",
        detail_delay_seconds=1.5,
        detail_jitter_seconds=2.5,
        verbose=True,
        request_interval_seconds=3.5,
        max_retries=4,
        backoff_initial_seconds=5.5,
        backoff_max_seconds=6.5,
    )

    assert year_range.export_config_for_year(config, 2026) == ExportConfig(
        output_dir=tmp_path / "activities-2026",
        page_size=10,
        include_details=True,
        activity_type="running",
        start_date="2026-01-01",
        end_date="2026-06-22",
        tokenstore="t",
        detail_delay_seconds=1.5,
        detail_jitter_seconds=2.5,
        skip_existing=True,
        verbose=True,
        request_interval_seconds=3.5,
        max_retries=4,
        backoff_initial_seconds=5.5,
        backoff_max_seconds=6.5,
    )
    assert year_range.export_config_for_year(config, 2025).end_date == "2025-12-31"
    with pytest.raises(ValueError, match="^Cannot export a future year$"):
        year_range.export_config_for_year(config, 2027)


@pytest.mark.parametrize(
    ("start", "end", "years"),
    [
        (2026, 2024, (2026, 2025, 2024)),
        (2024, 2025, (2024, 2025)),
        (2024, 2024, (2024,)),
    ],
)
def test_years_run_in_either_direction(
    start: int, end: int, years: tuple[int, ...]
) -> None:
    assert year_range.years_inclusive(start, end) == years


def year_result(name: str, **changes: Any) -> ExportResult:
    values: dict[str, Any] = {
        "output_dir": f"root/{name}",
        "exported_at": NOW,
        "activity_count": 5,
        "include_details": True,
        "activity_type": None,
        "start_date": None,
        "end_date": None,
        "files": [],
        "skipped_existing_count": 3,
        "failed_count": 1,
        "retry_count": 0,
        "downloaded_count": 2,
    }
    return ExportResult(**(values | changes))


def test_year_summary_adds_up_all_years() -> None:
    dated = {"first_activity_date": "2026-01-01", "last_activity_date": "2026-02-01"}
    results = [year_result("activities-2026", **dated), year_result("activities-2025")]

    assert year_range.describe_year_range_results(results) == (
        "Finished Garmin year export: 2 years, 10 manifest entries, "
        "6 existing activity files skipped.",
        "  Newly downloaded  : 4",
        "  Failed activities : 2",
        "  activities-2026: 2 new, 3 present, 1 failed (2026-01-01 to 2026-02-01)",
        "  activities-2025: 2 new, 3 present, 1 failed",
        "  Failed activities are not written to disk and are retried on the next run "
        "of the same command.",
    )


def test_result_lists_at_most_ten_failures() -> None:
    reasons = {str(number): f"reason {number}" for number in range(12)}
    result = year_result("a", failed_count=12, retry_count=4, failure_reasons=reasons)

    assert cli.describe_result(result, 61.0) == (
        "Export finished for root/a in 1m 01s",
        "  Downloaded        : 2",
        "  Already present   : 3",
        "  Failed            : 12 (retried 4 times)",
        *(f"    {number}: reason {number}" for number in range(10)),
        "    ... and 2 more in manifest.json",
        "  Manifest entries  : 5",
    )
