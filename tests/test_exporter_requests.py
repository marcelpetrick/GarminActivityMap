"""Pacing, retries, error interpretation and activity list collection."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any, cast

import pytest

from garmin_export import cli
from garmin_export.cli import ExportConfig, ExportProgress, RequestExecutor
from garmin_export.request_errors import (
    ExportStopped,
    parse_retry_after,
    retry_after_seconds,
    status_code,
)


class Response:
    def __init__(self, status: object, headers: dict[str, str] | None = None) -> None:
        self.status_code = status
        self.headers = headers or {}


class HttpError(Exception):
    def __init__(self, status: object, headers: dict[str, str] | None = None) -> None:
        super().__init__("request failed")
        self.response = Response(status, headers)


def named_error(name: str) -> Exception:
    return cast(Exception, type(name, (Exception,), {})("denied"))


class Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(cli, "monotonic_seconds", lambda: clock.now)
    monkeypatch.setattr(cli, "sleep_seconds", clock.sleep)
    monkeypatch.setattr(cli, "jitter_seconds", lambda maximum: maximum / 4)
    return clock


def config(**changes: Any) -> ExportConfig:
    values: dict[str, Any] = {
        "output_dir": Path("unused"),
        "page_size": 2,
        "include_details": True,
        "activity_type": None,
        "start_date": None,
        "end_date": None,
        "tokenstore": None,
        "detail_delay_seconds": 0.0,
        "detail_jitter_seconds": 0.0,
        "skip_existing": True,
        "max_retries": 3,
        "backoff_max_seconds": 5.0,
    }
    return ExportConfig(**(values | changes))


def failing(*outcomes: Exception | str) -> Callable[[], str]:
    remaining = iter(outcomes)

    def operation() -> str:
        outcome = next(remaining)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return operation


def test_retries_back_off_exponentially_up_to_the_maximum(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    progress = ExportProgress("", "")
    executor = RequestExecutor(config(verbose=True), progress)
    error = TimeoutError("slow")

    assert executor.call(failing(error, error, error, "done"), "page") == "done"

    assert clock.sleeps == [2.0, 4.0, 5.0]
    assert progress.retries == 3
    lines = [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        "Retry 1/3 for page after 2s: slow",
        "Retry 2/3 for page after 4s: slow",
        "Retry 3/3 for page after 5s: slow",
    ]


def test_retries_are_limited(clock: Clock) -> None:
    executor = RequestExecutor(config(max_retries=1), ExportProgress("", ""))
    error = TimeoutError("slow")

    with pytest.raises(TimeoutError, match="^slow$"):
        executor.call(failing(error, error, "late"), "page")
    assert clock.sleeps == [2.0]


def test_permanent_errors_are_not_retried(clock: Clock) -> None:
    executor = RequestExecutor(config(), ExportProgress("", ""))

    with pytest.raises(HttpError):
        executor.call(failing(HttpError(404), "late"), "page")
    assert clock.sleeps == []


@pytest.mark.parametrize(
    ("error", "delay"),
    [
        (HttpError(429), 60.0),
        (HttpError(429, {"Retry-After": "7"}), 7.0),
        (HttpError(503, {"Retry-After": "1"}), 2.0),
        (HttpError(503, {"Retry-After": "90"}), 90.0),
        (HttpError(500), 2.0),
    ],
)
def test_server_requested_delay_extends_the_backoff(
    clock: Clock, error: Exception, delay: float
) -> None:
    executor = RequestExecutor(config(), ExportProgress("", ""))

    assert executor.call(failing(error, "done"), "page") == "done"
    assert clock.sleeps == [delay]


@pytest.mark.parametrize(
    ("status", "retries"), [(401, 3), (403, 3), (427, 3), (429, 0)]
)
def test_refusals_stop_all_further_requests(
    clock: Clock, status: int, retries: int
) -> None:
    executor = RequestExecutor(config(max_retries=retries), ExportProgress("", ""))
    message = (
        f"Stopped export after HTTP {status} for page; "
        "remaining activities are pending. Resume later."
    )

    with pytest.raises(ExportStopped) as first:
        executor.call(failing(HttpError(status)), "page")
    with pytest.raises(ExportStopped) as second:
        executor.call(failing("never requested"), "other")

    assert str(first.value) == message
    assert second.value is first.value
    assert clock.sleeps == []


def test_requests_keep_a_minimum_interval(clock: Clock) -> None:
    executor = RequestExecutor(
        config(request_interval_seconds=3.0), ExportProgress("", "")
    )

    executor.call(failing("a"), "a")
    clock.now += 1.0
    executor.call(failing("b"), "b")
    clock.now += 3.0
    executor.call(failing("c"), "c")

    assert clock.sleeps == [2.0]


def test_failed_requests_count_for_the_interval(clock: Clock) -> None:
    executor = RequestExecutor(
        config(request_interval_seconds=3.0, max_retries=0), ExportProgress("", "")
    )

    with pytest.raises(HttpError):
        executor.call(failing(HttpError(404)), "a")
    executor.call(failing("b"), "b")

    assert clock.sleeps == [3.0]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (HttpError(418), 418),
        (HttpError("418"), None),
        (named_error("GarminConnectTooManyRequestsError"), 429),
        (named_error("GarminConnectAuthenticationError"), 401),
        (RuntimeError("API error 401 received"), 401),
        (RuntimeError("API error 403"), 403),
        (RuntimeError("427: blocked"), 427),
        (RuntimeError("got 429"), 429),
        (RuntimeError("status 503"), 503),
        (RuntimeError("activity 15031"), None),
        (RuntimeError("status 404"), None),
        (RuntimeError("Too Many Requests"), 429),
        (RuntimeError("other"), None),
    ],
)
def test_status_code(error: Exception, status: int | None) -> None:
    assert status_code(error) == status


def test_status_code_searches_the_error_chain() -> None:
    wrapped = RuntimeError("status 500")
    wrapped.__cause__ = RuntimeError("outer")
    wrapped.__cause__.__context__ = HttpError(403)
    assert status_code(wrapped) == 403

    looping = RuntimeError("a")
    looping.__cause__ = RuntimeError("b")
    looping.__cause__.__cause__ = looping
    assert status_code(looping) is None


def test_retry_after_uses_the_first_usable_header() -> None:
    outer = HttpError(503, {"Retry-After": "soon"})
    outer.__cause__ = HttpError(503, {"retry-after": "12"})

    assert retry_after_seconds(outer) == 12.0
    assert retry_after_seconds(HttpError(503)) is None
    assert retry_after_seconds(RuntimeError()) is None


@pytest.mark.parametrize(
    ("value", "delay"),
    [("1.5", 1.5), ("-3", 0.0), ("inf", None), ("nan", None), ("soon", None)],
)
def test_parse_retry_after_seconds(value: str, delay: float | None) -> None:
    assert parse_retry_after(value) == delay


@pytest.mark.parametrize("suffix", ["GMT", "-0000"])
def test_parse_retry_after_date(suffix: str) -> None:
    moment = datetime.now(UTC) + timedelta(minutes=10)
    text = format_datetime(moment, usegmt=True).replace("GMT", suffix)

    delay = parse_retry_after(text)

    assert delay == pytest.approx(600.0, abs=30.0)
    past = format_datetime(moment - timedelta(hours=1), usegmt=True)
    assert parse_retry_after(past) == 0.0


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (HttpError(429), True),
        (HttpError(499), False),
        (HttpError(500), True),
        (HttpError(599), True),
        (HttpError(600), False),
        (TimeoutError(), True),
        (ConnectionError(), True),
        (OSError(), True),
        (RuntimeError("Read TIMEOUT"), True),
        (RuntimeError("Request timed out"), True),
        (RuntimeError("Connection reset"), True),
        (RuntimeError("Network unreachable"), True),
        (RuntimeError("Service temporarily unavailable"), True),
        (RuntimeError("invalid payload"), False),
    ],
)
def test_retryable_errors(error: Exception, retryable: bool) -> None:
    assert cli.is_retryable_error(error) is retryable


def test_rate_limit_errors() -> None:
    assert cli.is_rate_limit_error(HttpError(429)) is True
    assert cli.is_rate_limit_error(HttpError(503)) is False


@pytest.mark.parametrize(
    ("delay", "jitter", "sleeps"),
    [(3.0, 2.0, [3.5]), (0.0, 2.0, [0.5]), (1.0, 0.0, [1.0]), (0.0, 0.0, [])],
)
def test_detail_delay_includes_jitter(
    clock: Clock, delay: float, jitter: float, sleeps: list[float]
) -> None:
    cli.throttle_before_detail(
        config(detail_delay_seconds=delay, detail_jitter_seconds=jitter)
    )

    assert clock.sleeps == sleeps


def test_timing_helpers_use_the_standard_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    monkeypatch.setattr("time.monotonic", lambda: 12.5)
    monkeypatch.setattr("random.uniform", lambda low, high: (low, high))

    cli.sleep_seconds(1.5)

    assert sleeps == [1.5]
    assert cli.monotonic_seconds() == 12.5
    assert cast(object, cli.jitter_seconds(4.0)) == (0.0, 4.0)


class ListClient:
    """Serves activity pages by offset and records the queries."""

    def __init__(self, *ids: int) -> None:
        self.ids = ids
        self.queries: list[object] = []

    def get_activities(
        self, start: int, *, limit: int, activitytype: str | None
    ) -> list[dict[str, Any]]:
        self.queries.append((start, limit, activitytype))
        return [{"activityId": i} for i in self.ids[start : start + limit]]

    def connectapi(self, path: str, *, params: dict[str, str]) -> object:
        self.queries.append((path, params))
        start, limit = int(params["start"]), int(params["limit"])
        return [{"activityId": i} for i in self.ids[start : start + limit]]


def test_activities_without_dates_are_listed_page_by_page(clock: Clock) -> None:
    client = ListClient(1, 2, 3)

    activities = cli.collect_activities(
        cast(cli.GarminClient, client), config(activity_type="running")
    )

    assert activities == [{"activityId": 1}, {"activityId": 2}, {"activityId": 3}]
    assert client.queries == [(0, 2, "running"), (2, 2, "running"), (3, 2, "running")]


def test_date_ranges_are_queried_by_month(
    clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    client = ListClient(1)
    settings = config(
        start_date="2026-01-30",
        end_date="2026-02-02",
        activity_type="running",
        verbose=True,
    )

    activities = cli.collect_activities(cast(cli.GarminClient, client), settings)

    path = "/activitylist-service/activities/search/activities"
    expected = [
        (
            path,
            {
                "startDate": start,
                "start": offset,
                "limit": "2",
                "endDate": end,
                "activityType": "running",
            },
        )
        for start, end in (("2026-01-30", "2026-01-31"), ("2026-02-01", "2026-02-02"))
        for offset in ("0", "1")
    ]
    assert activities == [{"activityId": 1}]
    assert client.queries == expected
    lines = [line.partition("] ")[2] for line in capsys.readouterr().out.splitlines()]
    assert lines == [
        "Collecting date window 2026-01-30 to 2026-01-31",
        "Found 1 activities in 2026-01-30 to 2026-01-31",
        "Collecting date window 2026-02-01 to 2026-02-02",
        "Found 1 activities in 2026-02-01 to 2026-02-02",
    ]


def test_open_ended_date_query_has_no_end(clock: Clock) -> None:
    client = ListClient()

    cli.collect_activities_by_date(
        cast(cli.GarminClient, client), config(start_date="2026-01-30")
    )

    assert client.queries == [
        (
            "/activitylist-service/activities/search/activities",
            {"startDate": "2026-01-30", "start": "0", "limit": "2"},
        )
    ]
    assert (
        cli.collect_activities_by_date(cast(cli.GarminClient, client), config()) == []
    )


@pytest.mark.parametrize("page", [{"activities": []}, None, [{"id": 1}, "x"]])
def test_malformed_pages_are_rejected(page: object) -> None:
    class BrokenClient(ListClient):
        def connectapi(self, path: str, *, params: dict[str, str]) -> object:
            return page

    with pytest.raises(ValueError) as error:
        cli.fetch_date_page(
            cast(cli.GarminClient, BrokenClient()), config(), "2026-01-01", None, 0
        )
    assert str(error.value) == "Garmin activity page must be a list of activity objects"


def test_page_requests_are_described_for_error_messages(clock: Clock) -> None:
    def fetch(offset: int) -> list[dict[str, Any]]:
        if offset:
            raise HttpError(403)
        return [{"activityId": 1}, {"activityId": 2}, {"activityId": 2}]

    executor = RequestExecutor(config(), ExportProgress("", ""))
    with pytest.raises(ExportStopped, match="HTTP 403 for my pages at offset 3;"):
        cli.collect_activity_pages(fetch, executor, "my pages")

    client = ListClient()
    client.get_activities = lambda *_args, **_options: fetch(1)  # type: ignore[method-assign]
    with pytest.raises(ExportStopped, match="for activities page at offset 0;"):
        cli.collect_activities(cast(cli.GarminClient, client), config())

    client.connectapi = lambda *_args, **_options: fetch(1)  # type: ignore[method-assign]
    with pytest.raises(ExportStopped, match="for activities 2026-01-01 to None at"):
        cli.collect_activities(
            cast(cli.GarminClient, client), config(start_date="2026-01-01")
        )


def test_pagination_always_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError) as stuck:
        cli.collect_activity_pages(lambda _offset: [{"id": 1}], None, "")
    assert str(stuck.value) == "Garmin pagination made no progress; stopping export"

    assert cli.MAX_ACTIVITY_PAGES == 10_000
    monkeypatch.setattr(cli, "MAX_ACTIVITY_PAGES", 2)
    with pytest.raises(ValueError) as endless:
        cli.collect_activity_pages(lambda offset: [{"id": offset + 1}], None, "")
    assert str(endless.value) == "Garmin pagination exceeded 2 pages"


def test_month_ranges() -> None:
    assert cli.month_ranges("2025-11-15", "2026-01-01") == (
        ("2025-11-15", "2025-11-30"),
        ("2025-12-01", "2025-12-31"),
        ("2026-01-01", "2026-01-01"),
    )
    with pytest.raises(ValueError, match="^end_date must not be before start_date$"):
        cli.month_ranges("2026-01-02", "2026-01-01")
    assert cli.first_day_of_next_month(date(2025, 12, 5)) == date(2026, 1, 1)
    assert cli.first_day_of_next_month(date(2025, 11, 5)) == date(2025, 12, 1)


def test_activity_ids() -> None:
    assert cli.extract_activity_id({"activityId": 5, "id": 6}) == "5"
    assert cli.extract_activity_id({"activityId": 0, "activity_id": "a"}) == "a"
    assert cli.extract_activity_id({"id": 7}) == "7"
    with pytest.raises(ValueError) as error:
        cli.extract_activity_id({"name": "x"})
    assert str(error.value) == "Activity is missing an id field: {'name': 'x'}"


@pytest.mark.parametrize(
    ("activity", "expected"),
    [
        ({"startTimeLocal": "2026-01-02 08:00:00"}, "2026-01-02"),
        ({"startTimeLocal": "2026-01-02", "startTimeGMT": "2026-01-01"}, "2026-01-02"),
        (
            {"startTimeLocal": "02.01.2026 08:00", "startTimeGMT": "2026-01-01"},
            "2026-01-01",
        ),
        ({"startTimeLocal": "2026-1-2", "startDate": "2026-01-03"}, "2026-01-03"),
        ({"beginTimestamp": 1_767_312_000}, "2026-01-02"),
        ({"beginTimestamp": 1_767_312_000_000}, "2026-01-02"),
        ({"beginTimestamp": 10_000_000_000}, "2286-11-20"),
        ({"startDate": 1e300, "beginTimestamp": 0}, "1970-01-01"),
        ({"beginTimestamp": True}, None),
        ({}, None),
    ],
)
def test_activity_start_date(activity: dict[str, Any], expected: str | None) -> None:
    assert cli.activity_start_date(activity) == expected
