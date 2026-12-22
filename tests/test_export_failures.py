"""Failures must be recorded with a reason and end in a clean exit status."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from garmin_export import cli, year_range
from garmin_export.request_errors import ExportFailed
from tests.test_export import dated_config


class ListingClient:
    def __init__(self, pages: list[Any]) -> None:
        self.pages = pages

    def connectapi(self, _path: str, *, params: dict[str, str]) -> Any:
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def get_activity(self, activity_id: str) -> dict[str, Any]:
        raise ValueError(f"no payload for {activity_id}" if activity_id != "3" else "")

    get_activity_details = get_activity


def state(path: Path) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads((path / "export-state.json").read_text())
    return payload


@pytest.mark.parametrize(
    ("page", "reason"),
    [
        (RuntimeError("HTTP 503"), "HTTP 503"),
        (KeyError(), "KeyError"),
        ({"unexpected": 1}, "Garmin activity page must be a list"),
        ([{"name": "without id"}], "missing an id"),
    ],
)
def test_listing_failure_is_recorded_before_it_is_raised(
    tmp_path: Path, page: Any, reason: str
) -> None:
    config = replace(dated_config(tmp_path), max_retries=0)

    with pytest.raises(ExportFailed, match=reason) as failure:
        cli.export_activities(ListingClient([page]), config)  # type: ignore[arg-type]

    recorded = state(config.output_dir)
    assert recorded["status"] == "failed"
    assert recorded["stopped_reason"] == str(failure.value)
    assert "Run the same command again" in recorded["stopped_reason"]
    assert not (config.output_dir / "manifest.json").exists()


def test_failed_activities_are_listed_with_their_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [{"activityId": number} for number in range(1, 13)]
    config = replace(dated_config(tmp_path), max_retries=0)

    result = cli.export_activities(
        ListingClient([rows, *[[]] * 12]),  # type: ignore[arg-type]
        config,
    )

    assert result.failed_count == 12
    assert result.failure_reasons["1"] == "no payload for 1"
    assert result.failure_reasons["3"] == "ValueError"
    assert state(config.output_dir)["failure_reasons"] == result.failure_reasons
    output = capsys.readouterr().out
    assert "    1: no payload for 1\n" in output
    assert "    10: no payload for 10\n" in output
    assert "    11:" not in output
    assert "... and 2 more in manifest.json" in output


@pytest.mark.parametrize("module", [cli, year_range])
def test_commands_print_a_listing_failure_and_return_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: Any,
) -> None:
    def fail(*_args: object) -> None:
        raise ExportFailed("could not list")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "authenticate_client", lambda _tokenstore: object())
    monkeypatch.setattr(
        module, "export_activities" if module is cli else "export_year_range", fail
    )

    assert module.main([]) == 1
    assert capsys.readouterr().out == "could not list\n"


def test_completed_years_are_summarised_before_a_later_year_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    config = year_range.parse_args(["--start-year", "2020", "--end-year", "2019"])
    config = replace(config, request_interval_seconds=0.0, max_retries=0)
    client = ListingClient([[]] * 12 + [RuntimeError("offline")])

    with pytest.raises(ExportFailed, match="2019-01-01 to 2019-12-31: offline"):
        year_range.export_year_range(client, config)  # type: ignore[arg-type]

    output = capsys.readouterr().out
    assert "Finished Garmin year export: 1 years" in output
    assert "activities-2020: 0 new" in output
