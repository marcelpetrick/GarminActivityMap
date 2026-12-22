"""Command line contract of both exporters: defaults, help, limits and errors."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from garmin_export import cli, year_range

Parse = Callable[[Sequence[str]], object]

COMMON_HELP = {
    "page-size": "--page-size PAGE_SIZE Activities to request per Garmin API page. "
    "Default: 100",
    "no-details": "--no-details Only export paged activity summaries, not per-activity "
    "detail payloads.",
    "activity-type": "--activity-type ACTIVITY_TYPE Optional Garmin activity type "
    "filter such as running, cycling, or swimming.",
    "tokenstore": "--tokenstore TOKENSTORE Token directory. Default: GARMIN_TOKENSTORE "
    "or ~/.garminconnect.",
    "verbose": "--verbose Print timestamped progress while collecting and exporting "
    "activities.",
    "request-interval": "--request-interval REQUEST_INTERVAL Minimum seconds between "
    "Garmin requests. Default: 1 second.",
}


def delay_help(delay: str) -> tuple[str, str]:
    return (
        "--detail-delay DETAIL_DELAY Seconds to wait before downloading details for "
        f"each activity. Default: {delay}",
        "--detail-jitter DETAIL_JITTER Additional random seconds added to each detail "
        "wait. Default: 2.0",
    )


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GARMIN_TOKENSTORE", "/tokens")
    monkeypatch.setenv("GARMIN_EMAIL", "test@example.invalid")
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("NO_COLOR", "1")


def help_text(parse: Parse, capsys: pytest.CaptureFixture[str]) -> tuple[str, str]:
    """Return the description and the options with normalized whitespace."""
    with pytest.raises(SystemExit) as stopped:
        parse(["--help"])
    assert stopped.value.code == 0
    text = capsys.readouterr().out.partition("\n\n")[2]
    description, _, options = text.partition("options:")
    return " ".join(description.split()), " ".join(options.split())


def assert_rejected(
    parse: Parse, arguments: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as stopped:
        parse(arguments.split())
    assert stopped.value.code == 2
    assert capsys.readouterr().err.endswith(f": error: {message}\n")


def test_cli_defaults() -> None:
    assert vars(cli.parse_args([])) == {
        "output_dir": Path("data/garmin/activities"),
        "page_size": 100,
        "no_details": False,
        "activity_type": None,
        "start_date": None,
        "end_date": None,
        "tokenstore": "/tokens",
        "detail_delay": 3.0,
        "detail_jitter": 2.0,
        "no_skip_existing": False,
        "verbose": False,
        "request_interval": 1.0,
        "max_retries": 5,
        "backoff_initial": 2.0,
        "backoff_max": 60.0,
    }


def test_cli_accepts_every_option() -> None:
    arguments = (
        "--output-dir out --page-size 7 --no-details --activity-type running "
        "--start-date 2026-01-02 --end-date 2026-02-03 --tokenstore t "
        "--detail-delay 0.5 --detail-jitter 0.25 --no-skip-existing --verbose "
        "--request-interval 1.5 --max-retries 3 --backoff-initial 4 --backoff-max 8.5"
    )

    assert vars(cli.parse_args(arguments.split())) == {
        "output_dir": Path("out"),
        "page_size": 7,
        "no_details": True,
        "activity_type": "running",
        "start_date": "2026-01-02",
        "end_date": "2026-02-03",
        "tokenstore": "t",
        "detail_delay": 0.5,
        "detail_jitter": 0.25,
        "no_skip_existing": True,
        "verbose": True,
        "request_interval": 1.5,
        "max_retries": 3,
        "backoff_initial": 4.0,
        "backoff_max": 8.5,
    }


def test_cli_help(capsys: pytest.CaptureFixture[str]) -> None:
    description, options = help_text(cli.parse_args, capsys)

    assert description == (
        "Export Garmin Connect activities to ignored local JSON files."
    )
    assert options == " ".join(
        (
            "-h, --help show this help message and exit",
            "--output-dir OUTPUT_DIR Directory for JSON exports. "
            "Default: data/garmin/activities",
            COMMON_HELP["page-size"],
            COMMON_HELP["no-details"],
            COMMON_HELP["activity-type"],
            "--start-date START_DATE Optional export start date in YYYY-MM-DD format.",
            "--end-date END_DATE Optional export end date in YYYY-MM-DD format.",
            COMMON_HELP["tokenstore"],
            *delay_help("3.0"),
            "--no-skip-existing Re-download activity files even when they already "
            "exist.",
            COMMON_HELP["verbose"],
            COMMON_HELP["request-interval"],
            "--max-retries MAX_RETRIES Retries for transient Garmin failures. "
            "Default: 5",
            "--backoff-initial BACKOFF_INITIAL Initial exponential retry delay in "
            "seconds.",
            "--backoff-max BACKOFF_MAX Maximum exponential retry delay in seconds.",
        )
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ("--page-size 0", "--page-size must be at least 1"),
        ("--detail-delay -0.5", "--detail-delay must be at least 0"),
        ("--detail-jitter -0.5", "--detail-jitter must be at least 0"),
        ("--request-interval -0.5", "--request-interval must be at least 0"),
        ("--max-retries -1", "--max-retries must be at least 0"),
        ("--backoff-initial -0.5", "backoff values must be at least 0"),
        ("--backoff-initial 0 --backoff-max -0.5", "backoff values must be at least 0"),
        (
            "--backoff-initial 2 --backoff-max 1.5",
            "--backoff-max must be at least --backoff-initial",
        ),
        ("--start-date 2026-02-30", "--start-date must use YYYY-MM-DD format"),
        (
            "--start-date 2026-01-01 --end-date tomorrow",
            "--end-date must use YYYY-MM-DD format",
        ),
        ("--end-date 2026-01-01", "--end-date requires --start-date"),
    ],
)
def test_cli_rejects_invalid_values(
    arguments: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert_rejected(cli.parse_args, arguments, message, capsys)


SMALLEST = (
    "--page-size 1 --detail-delay 0 --detail-jitter 0 --request-interval 0 "
    "--max-retries 0 --backoff-initial 0 --backoff-max 0"
)


def test_smallest_values_are_accepted() -> None:
    args = cli.parse_args(SMALLEST.split())
    years = year_range.parse_args(SMALLEST.split())

    assert (args.page_size, args.max_retries, args.backoff_max) == (1, 0, 0.0)
    assert (years.page_size, years.max_retries, years.backoff_max_seconds) == (1, 0, 0)


def test_tokenstore_falls_back_to_the_home_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert cli.default_tokenstore() == "/tokens"

    monkeypatch.delenv("GARMIN_TOKENSTORE")
    assert cli.default_tokenstore() == str(tmp_path / ".garminconnect")


def year_config(**changes: Any) -> year_range.YearRangeConfig:
    values: dict[str, Any] = {
        "start_year": 2025,
        "end_year": 2017,
        "output_root": Path("data/garmin"),
        "page_size": 100,
        "include_details": True,
        "activity_type": None,
        "tokenstore": "/tokens",
        "detail_delay_seconds": 2.0,
        "detail_jitter_seconds": 2.0,
        "verbose": False,
        "request_interval_seconds": 1.0,
        "max_retries": 5,
        "backoff_initial_seconds": 2.0,
        "backoff_max_seconds": 60.0,
    }
    return year_range.YearRangeConfig(**(values | changes))


def test_year_range_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(year_range, "default_start_year", lambda: 2025)

    assert year_range.parse_args([]) == year_config()


def test_default_start_year_is_the_current_year() -> None:
    before = date.today().year
    assert before <= year_range.default_start_year() <= date.today().year


def test_year_range_accepts_every_option() -> None:
    arguments = (
        "--start-year 1900 --end-year 2200 --output-root out --page-size 7 "
        "--no-details --activity-type running --tokenstore t --detail-delay 0.5 "
        "--detail-jitter 0.25 --verbose --request-interval 1.5 --max-retries 3 "
        "--backoff-initial 4 --backoff-max 8.5"
    )

    assert year_range.parse_args(arguments.split()) == year_config(
        start_year=1900,
        end_year=2200,
        output_root=Path("out"),
        page_size=7,
        include_details=False,
        activity_type="running",
        tokenstore="t",
        detail_delay_seconds=0.5,
        detail_jitter_seconds=0.25,
        verbose=True,
        request_interval_seconds=1.5,
        max_retries=3,
        backoff_initial_seconds=4.0,
        backoff_max_seconds=8.5,
    )


def test_year_range_help(capsys: pytest.CaptureFixture[str]) -> None:
    description, options = help_text(year_range.parse_args, capsys)

    assert description == (
        "Export Garmin activities year by year with one login and resumable "
        "per-activity JSON files."
    )
    assert options == " ".join(
        (
            "-h, --help show this help message and exit",
            "--start-year START_YEAR First year to export. Default: the current "
            "calendar year.",
            "--end-year END_YEAR Last year to export. Default: 2017",
            "--output-root OUTPUT_ROOT Parent directory for activities-YYYY folders. "
            "Default: data/garmin",
            COMMON_HELP["page-size"],
            COMMON_HELP["no-details"],
            COMMON_HELP["activity-type"],
            COMMON_HELP["tokenstore"],
            *delay_help("2.0"),
            COMMON_HELP["verbose"],
            COMMON_HELP["request-interval"],
            "--max-retries MAX_RETRIES",
            "--backoff-initial BACKOFF_INITIAL",
            "--backoff-max BACKOFF_MAX",
        )
    )


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ("--page-size 0", "--page-size must be at least 1"),
        ("--detail-delay -0.5", "--detail-delay must be at least 0"),
        ("--detail-jitter -0.5", "--detail-jitter must be at least 0"),
        ("--request-interval -0.5", "request interval and retries must be at least 0"),
        ("--max-retries -1", "request interval and retries must be at least 0"),
        ("--backoff-initial -0.5", "invalid backoff range"),
        ("--backoff-initial 2 --backoff-max 1.5", "invalid backoff range"),
        ("--start-year 1899", "years must be between 1900 and 2200"),
        ("--end-year 2201", "years must be between 1900 and 2200"),
    ],
)
def test_year_range_rejects_invalid_values(
    arguments: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert_rejected(year_range.parse_args, arguments, message, capsys)


@pytest.mark.parametrize("parse", [cli.parse_args, year_range.parse_args])
def test_options_read_the_local_environment_file(
    parse: Parse, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GARMIN_TOKENSTORE")
    (tmp_path / ".env").write_text("GARMIN_TOKENSTORE=/from-file\n", encoding="utf-8")

    parsed = parse([])

    values = vars(parsed) if isinstance(parsed, argparse.Namespace) else {}
    if isinstance(parsed, year_range.YearRangeConfig):
        values = asdict(parsed)
    assert values["tokenstore"] == "/from-file"
