"""Failures must be recorded with a reason and end in a clean exit status."""

from __future__ import annotations

import errno
import io
import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from garmin_export import cli, year_range
from garmin_export.request_errors import ExportFailed, ExportStopped
from tests.test_export import FakeClient, dated_config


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


COMMANDS = [
    (cli, ["--output-dir"]),
    (year_range, ["--start-year", "2020", "--end-year", "2020", "--output-root"]),
]


def run_command(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    arguments: list[str],
    output: Path,
    client: FakeClient,
) -> int:
    monkeypatch.chdir(output.parent)
    monkeypatch.setattr(module, "authenticate_client", lambda _tokenstore: client)
    unpaced = ["--detail-delay", "0", "--detail-jitter", "0", "--request-interval", "0"]
    status: int = module.main([*unpaced, *arguments, str(output)])
    return status


def fill_disk(
    monkeypatch: pytest.MonkeyPatch,
    is_full: Callable[[Path], bool],
    code: int = errno.ENOSPC,
) -> None:
    """Let every write fail as soon as the condition holds for a file."""
    write = cli.write_json

    def write_json(path: Path, payload: Any) -> None:
        if is_full(path):
            raise OSError(code, os.strerror(code))
        write(path, payload)

    monkeypatch.setattr(cli, "write_json", write_json)


@pytest.mark.parametrize(("module", "arguments"), COMMANDS)
def test_commands_report_a_disk_that_is_full_from_the_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: Any,
    arguments: list[str],
) -> None:
    fill_disk(monkeypatch, lambda _path: True)
    client = FakeClient()

    assert run_command(monkeypatch, module, arguments, tmp_path / "out", client) == 1

    message = capsys.readouterr().out.splitlines()[-1]
    assert message.startswith(f"Could not write the export to {tmp_path / 'out'}")
    assert "No space left on device" in message
    assert message.endswith("Run the same command again to resume.")
    assert client.detail_calls == []


@pytest.mark.parametrize(("module", "arguments"), COMMANDS)
def test_commands_report_an_output_folder_that_is_a_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    module: Any,
    arguments: list[str],
) -> None:
    output = tmp_path / "out"
    output.write_text("keep", encoding="utf-8")

    assert run_command(monkeypatch, module, arguments, output, FakeClient()) == 1

    message = capsys.readouterr().out.splitlines()[-1]
    assert message.startswith(f"Could not write the export to {output}")
    assert output.read_text(encoding="utf-8") == "keep"


def test_disk_that_fills_up_stops_the_run_at_the_first_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeClient()
    fill_disk(monkeypatch, lambda _path: bool(client.detail_calls))
    output = tmp_path / "out"

    assert run_command(monkeypatch, cli, ["--output-dir"], output, client) == 1

    assert "No space left on device" in capsys.readouterr().out.splitlines()[-1]
    # The other activities could not be saved, so Garmin is not asked for them.
    assert client.detail_calls == [("summary", "101")]
    assert not (output / "manifest.json").exists()


def test_unwritable_manifest_is_recorded_in_the_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fill_disk(monkeypatch, lambda path: path.name == "manifest.json")

    with pytest.raises(ExportFailed, match="No space left on device") as failure:
        cli.export_activities(FakeClient(), dated_config(tmp_path))

    recorded = state(tmp_path)
    assert recorded["status"] == "failed"
    assert recorded["stopped_reason"] == str(failure.value)
    assert recorded["completed"] == recorded["total"] > 0


@pytest.mark.parametrize(
    ("error", "expected"),
    [("HTTP 403", ExportStopped), ("offline", ExportFailed)],
)
def test_unwritable_state_does_not_hide_the_original_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: str,
    expected: type[Exception],
) -> None:
    client = ListingClient([RuntimeError(error)])
    fill_disk(monkeypatch, lambda _path: not client.pages)
    config = replace(dated_config(tmp_path), max_retries=0)

    with pytest.raises(expected, match=error):
        cli.export_activities(client, config)  # type: ignore[arg-type]


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT, errno.EROFS])
@pytest.mark.parametrize("folder", ["activities", ".partial"])
def test_disk_without_room_for_activities_stops_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, folder: str
) -> None:
    config = replace(dated_config(tmp_path), start_date=None, end_date=None)
    client = FakeClient()
    with monkeypatch.context() as patch:
        # The small state file still fits, only the large activity files do not.
        fill_disk(patch, lambda path: path.parent.name == folder, code)
        with pytest.raises(ExportFailed, match="Could not write the export"):
            cli.export_activities(client, config)

    assert {activity_id for _, activity_id in client.detail_calls} == {"101"}
    recorded = state(tmp_path)
    assert recorded["status"] == "failed"
    assert os.strerror(code) in recorded["stopped_reason"]
    assert (recorded["failures"], recorded["pending"]) == (0, 3)
    assert recorded["failed_activity_ids"] == []
    # Only work that was really done is taken off the remaining requests.
    done = 2 if folder == "activities" else 0
    assert recorded["download_estimate"]["remaining_requests"] == 6 - done
    assert not (tmp_path / "manifest.json").exists()

    assert cli.export_activities(client, config).activity_count == 3
    assert state(tmp_path)["status"] == "complete"


def test_write_error_of_a_single_file_does_not_stop_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = replace(dated_config(tmp_path), start_date=None, end_date=None)
    fill_disk(monkeypatch, lambda path: path.stem == "101", errno.ENAMETOOLONG)

    result = cli.export_activities(FakeClient(), config)

    assert (result.failed_count, result.activity_count) == (1, 2)
    assert os.strerror(errno.ENAMETOOLONG) in result.failure_reasons["101"]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(errno.ECONNRESET, "reset"),
        BrokenPipeError(errno.EPIPE, "request pipe"),
        TimeoutError("timed out"),
        # The timeout of libcurl has the same number as a full disk.
        OSError(errno.ENOSPC, "curl timeout"),
    ],
)
def test_request_error_is_not_mistaken_for_a_local_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError
) -> None:
    client = FakeClient()
    fetch = client.get_activity

    def get_activity(activity_id: str) -> dict[str, Any]:
        if activity_id == "101":
            raise error
        return fetch(activity_id)

    monkeypatch.setattr(client, "get_activity", get_activity)
    config = replace(
        dated_config(tmp_path), start_date=None, end_date=None, max_retries=0
    )

    result = cli.export_activities(client, config)

    assert result.failure_reasons == {"101": str(error)}
    assert result.activity_count == 2
    assert state(tmp_path)["status"] == "incomplete"


PERIOD_2020 = {
    cli: ["--start-date", "2020-01-01", "--end-date", "2020-12-31", "--output-dir"],
    year_range: COMMANDS[1][1],
}


class ClosingPipe(io.TextIOWrapper):
    """A real pipe whose reader leaves as soon as it is sent a certain text."""

    def __init__(self, marker: str) -> None:
        self.reader, writer = os.pipe()
        self.marker = marker
        self.is_closed_by_reader = False
        super().__init__(os.fdopen(writer, "wb"), encoding="utf-8")

    def write(self, text: str) -> int:
        if self.marker in text and not self.is_closed_by_reader:
            self.is_closed_by_reader = True
            os.close(self.reader)
        return super().write(text)


def run_with_closing_pipe(
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    output: Path,
    client: FakeClient,
    marker: str,
) -> int:
    arguments = PERIOD_2020[module]
    with monkeypatch.context() as patch, ClosingPipe(marker) as pipe:
        patch.setattr(sys, "stdout", pipe)
        status = run_command(patch, module, ["--verbose", *arguments], output, client)
        assert pipe.is_closed_by_reader
        # The interpreter does the same at exit and would complain on an error.
        pipe.flush()
    return status


@pytest.mark.parametrize("module", [cli, year_range])
@pytest.mark.parametrize(
    ("marker", "completed"),
    [
        ("Collecting Garmin activity list", 0),
        ("Collecting date window 2020-02-01", 0),
        ("Export plan", 0),
        ("Fetch activity payload", 0),
        ("Fetch details payload", 0),
        ("wrote activities/201.json", 1),
    ],
)
def test_closed_output_stops_the_run_and_stays_resumable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    marker: str,
    completed: int,
) -> None:
    output = tmp_path / "out"
    folder = output if module is cli else output / "activities-2020"
    client = FakeClient()

    assert run_with_closing_pipe(monkeypatch, module, output, client, marker) == 1

    recorded = state(folder)
    assert recorded["status"] == "stopped"
    assert "output was closed" in recorded["stopped_reason"]
    assert (recorded["failures"], recorded["failure_reasons"]) == (0, {})
    assert recorded["completed"] == completed
    assert recorded["pending"] == recorded["total"] - completed
    assert not (folder / "manifest.json").exists()

    arguments = PERIOD_2020[module]
    assert run_command(monkeypatch, module, arguments, output, client) == 0
    assert state(folder)["status"] == "complete"
    # Nothing that was already downloaded is requested again.
    assert client.detail_calls == [("summary", "201"), ("details", "201")]


@pytest.mark.parametrize("module", [cli, year_range])
def test_closed_output_keeps_the_state_of_a_finished_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: Any
) -> None:
    output = tmp_path / "out"
    folder = output if module is cli else output / "activities-2020"

    status = run_with_closing_pipe(
        monkeypatch, module, output, FakeClient(), "Export finished"
    )

    assert status == 1
    assert state(folder)["status"] == "complete"
    assert state(folder)["stopped_reason"] is None
    assert (folder / "manifest.json").exists()


class FullDevice(io.TextIOWrapper):
    """A buffered output on a real full device, starting at a certain text."""

    def __init__(self, path: Path, marker: str) -> None:
        self.marker = marker
        self.is_full = False
        super().__init__(path.open("wb"), encoding="utf-8")

    def write(self, text: str) -> int:
        if self.marker in text and not self.is_full:
            self.is_full = True
            with open("/dev/full", "wb") as full:
                os.dup2(full.fileno(), self.fileno())
        return super().write(text)


@pytest.mark.parametrize(
    ("module", "marker", "folder"),
    [
        (cli, "Collecting Garmin activity list", "."),
        (cli, "Export plan", "."),
        # The first line of a year range comes before any year has a state.
        (year_range, "Garmin year export", None),
        (year_range, "Collecting Garmin activity list", "activities-2020"),
    ],
)
def test_unwritable_output_stops_the_run_with_its_own_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    module: Any,
    marker: str,
    folder: str | None,
) -> None:
    output = tmp_path / "out"
    client = FakeClient()
    arguments = PERIOD_2020[module]
    with (
        monkeypatch.context() as patch,
        FullDevice(tmp_path / "log", marker) as device,
    ):
        patch.setattr(sys, "stdout", device)
        assert run_command(patch, module, arguments, output, client) == 1
        assert device.is_full
        # The interpreter flushes the kept text at exit in the same way.
        device.flush()

    assert capfd.readouterr() == ("", "")
    assert client.detail_calls == []
    if folder is None:
        assert not output.exists()
    else:
        recorded = state(output / folder)
        assert recorded["status"] == "stopped"
        assert recorded["stopped_reason"] == (
            "Stopped export because its output could not be written: "
            f"[Errno {errno.ENOSPC}] {os.strerror(errno.ENOSPC)}; "
            "remaining activities are pending. Resume later."
        )
        assert not (output / folder / "manifest.json").exists()

    assert run_command(monkeypatch, module, arguments, output, client) == 0
    assert state(output / (folder or "activities-2020"))["status"] == "complete"
