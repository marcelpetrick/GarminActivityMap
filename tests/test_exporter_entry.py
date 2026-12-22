"""Entry points, login and local environment handling of the exporters."""

from __future__ import annotations

import builtins
import os
import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import garminconnect
import pytest

from garmin_export import cli, year_range
from garmin_export.cli import ExportConfig, ExportResult
from garmin_export.request_errors import ExportFailed, ExportStopped

CLIENT = cast(cli.GarminClient, object())


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GARMIN_TOKENSTORE", "/tokens")
    monkeypatch.setenv("GARMIN_EMAIL", "test@example.invalid")


def result(failed: int) -> ExportResult:
    return ExportResult(
        "out", "", 4, True, None, None, None, [], 1, failed, 0, downloaded_count=3
    )


@pytest.mark.parametrize(("failed", "status"), [(0, 0), (1, 1)])
def test_cli_main_passes_every_option(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed: int,
    status: int,
) -> None:
    calls: list[object] = []

    def export(client: object, config: ExportConfig) -> ExportResult:
        calls.extend((client, config))
        return result(failed)

    def authenticate(tokenstore: str | None) -> cli.GarminClient:
        calls.append(tokenstore)
        return CLIENT

    monkeypatch.setattr(cli, "authenticate_client", authenticate)
    monkeypatch.setattr(cli, "export_activities", export)
    arguments = (
        "--output-dir o --page-size 7 --no-details --activity-type running "
        "--start-date 2026-01-02 --end-date 2026-02-03 --tokenstore t "
        "--detail-delay 0.5 --detail-jitter 0.25 --no-skip-existing --verbose "
        "--request-interval 1.5 --max-retries 3 --backoff-initial 4 --backoff-max 8.5"
    )

    assert cli.main(arguments.split()) == status

    assert calls == [
        "t",
        CLIENT,
        ExportConfig(
            output_dir=Path("o"),
            page_size=7,
            include_details=False,
            activity_type="running",
            start_date="2026-01-02",
            end_date="2026-02-03",
            tokenstore="t",
            detail_delay_seconds=0.5,
            detail_jitter_seconds=0.25,
            skip_existing=False,
            verbose=True,
            request_interval_seconds=1.5,
            max_retries=3,
            backoff_initial_seconds=4.0,
            backoff_max_seconds=8.5,
        ),
    ]
    expected = "Exported 4 activities to out; manifest: o/manifest.json\n"
    assert capsys.readouterr().out == expected


@pytest.mark.parametrize("error", [ExportFailed("no list"), ExportStopped("refused")])
def test_expected_failures_are_printed_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    def fail(*_args: object) -> cli.GarminClient:
        raise error

    monkeypatch.setattr(cli, "authenticate_client", fail)
    monkeypatch.setattr(year_range, "authenticate_client", fail)

    assert cli.main([]) == 1
    assert year_range.main([]) == 1
    assert capsys.readouterr().out == f"{error}\n" * 2


@pytest.mark.parametrize(("failed", "status"), [((0, 0), 0), ((0, 2), 1)])
def test_year_range_main_prints_the_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed: tuple[int, ...],
    status: int,
) -> None:
    results = [result(count) for count in failed]
    calls: list[object] = []

    def export(*args: object) -> list[ExportResult]:
        calls.extend(args)
        return results

    monkeypatch.setattr(
        year_range, "authenticate_client", lambda store: (CLIENT, store)
    )
    monkeypatch.setattr(year_range, "export_year_range", export)

    assert year_range.main(["--tokenstore", "t", "--page-size", "7"]) == status

    assert calls == [
        (CLIENT, "t"),
        year_range.parse_args(["--tokenstore", "t", "--page-size", "7"]),
    ]
    assert capsys.readouterr().out.splitlines() == list(
        year_range.describe_year_range_results(results)
    )


@pytest.mark.parametrize("module", ["garmin_export", "garmin_export.year_range"])
def test_modules_are_executable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], module: str
) -> None:
    monkeypatch.setattr(sys, "argv", ["export", "--help"])
    # A fresh module avoids the warning about executing an imported one.
    monkeypatch.delitem(sys.modules, module)

    with pytest.raises(SystemExit) as stopped:
        runpy.run_module(module, run_name="__main__")

    assert stopped.value.code == 0
    assert capsys.readouterr().out.startswith("usage: export")


class FakeGarmin:
    def __init__(self, *credentials: str, **options: Any) -> None:
        self.credentials = credentials
        self.options = options


def test_cached_login_needs_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(garminconnect, "Garmin", FakeGarmin)

    client = cast(FakeGarmin, cli.build_client(prompt_credentials=False))

    assert client.credentials == ()
    assert client.options == {"retry_attempts": 0}


@pytest.mark.parametrize("email", ["test@example.invalid", ""])
def test_credentials_are_prompted(monkeypatch: pytest.MonkeyPatch, email: str) -> None:
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return f"answer {len(prompts)}"

    monkeypatch.setenv("GARMIN_EMAIL", email)
    monkeypatch.setattr(garminconnect, "Garmin", FakeGarmin)
    monkeypatch.setattr(builtins, "input", answer)
    monkeypatch.setattr("getpass.getpass", answer)

    client = cast(FakeGarmin, cli.build_client())
    code = client.options.pop("prompt_mfa")()

    first = [] if email else ["Garmin email: "]
    assert prompts == [*first, "Garmin password: ", "Garmin MFA code: "]
    assert client.credentials == (
        (email, "answer 1") if email else ("answer 1", "answer 2")
    )
    assert code == f"answer {len(prompts)}"
    assert client.options == {"retry_attempts": 0}


def test_missing_sdk_explains_the_installation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "garminconnect", None)

    with pytest.raises(SystemExit) as stopped:
        cli.build_client()

    assert stopped.value.code == (
        "Missing dependency: run `python -m pip install -r requirements.txt`."
    )


def test_rejected_cached_login_falls_back_to_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logins: list[tuple[bool, object]] = []

    def build(*, prompt_credentials: bool = True) -> object:
        def login(tokenstore: object) -> None:
            logins.append((prompt_credentials, tokenstore))
            if not prompt_credentials:
                raise garminconnect.GarminConnectAuthenticationError("expired")

        return SimpleNamespace(login=login, prompted=prompt_credentials)

    monkeypatch.setattr(cli, "build_client", build)

    client = cast(SimpleNamespace, cli.authenticate_client("store"))

    assert client.prompted is True
    assert logins == [(False, "store"), (True, "store")]


@pytest.mark.parametrize("status", [403, 427, 429])
def test_refused_login_stops(status: int) -> None:
    def login(_tokenstore: object) -> None:
        raise RuntimeError(f"HTTP {status}")

    client = cast(cli.GarminClient, SimpleNamespace(login=login))

    with pytest.raises(ExportStopped) as stopped:
        cli.login_with_stop(client, None)
    assert str(stopped.value) == (
        f"Stopped login after HTTP {status}; try again later."
    )


def test_other_login_errors_are_passed_on() -> None:
    def login(_tokenstore: object) -> None:
        raise RuntimeError("HTTP 500")

    with pytest.raises(RuntimeError, match="^HTTP 500$"):
        cli.login_with_stop(cast(cli.GarminClient, SimpleNamespace(login=login)), None)


def test_local_environment_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GARMIN_TOKENSTORE")
    path = tmp_path / "local.env"
    path.write_text(
        "\n# GARMIN_TOKENSTORE=/comment\nno assignment\nOTHER_KEY=x\n"
        "GARMIN_EMAIL=ignored@example.invalid\n"
        ' GARMIN_TOKENSTORE = "/with=equals" \n',
        encoding="utf-8",
    )

    cli.load_local_env(path)
    cli.load_local_env(tmp_path / "missing")

    assert os.environ["GARMIN_TOKENSTORE"] == "/with=equals"
    assert os.environ["GARMIN_EMAIL"] == "test@example.invalid"
    assert "OTHER_KEY" not in os.environ


def test_local_environment_can_allow_other_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("GARMIN_TOKENSTORE")
    monkeypatch.setenv("OTHER_KEY", "")
    monkeypatch.delenv("OTHER_KEY")
    path = tmp_path / "local.env"
    path.write_text("OTHER_KEY='x'\nGARMIN_TOKENSTORE=/file\n", encoding="utf-8")

    cli.load_local_env(path, {"OTHER_KEY"})

    assert os.environ["OTHER_KEY"] == "x"
    assert "GARMIN_TOKENSTORE" not in os.environ
