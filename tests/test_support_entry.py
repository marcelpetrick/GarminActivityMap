"""Application start, tile requests and retained path details."""

from __future__ import annotations

import importlib
import runpy
import sys
from pathlib import Path
from typing import Any, Self
from urllib.request import Request

import pytest
from PyQt6.QtWidgets import QApplication
from pytestqt.qtbot import QtBot

import activity_map.app as app
import activity_map.tiles as tiles
from activity_map.geo import ProjectedPoint
from activity_map.qt_render import polyline_path, prepare_backdrop_paths
from activity_map.tiles import TileCache, TileCoordinate
from garmin_export import cli

pytestmark = pytest.mark.usefixtures("qapp")


class RecordingWindow:
    calls: list[tuple[object, ...]]

    def __getattr__(self, name: str) -> Any:
        return lambda *args: self.calls.append((name, *args))


@pytest.fixture
def calls(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[object, ...]]:
    RecordingWindow.calls = []
    monkeypatch.setattr(app, "MainWindow", RecordingWindow)
    monkeypatch.setattr(QApplication, "exec", lambda *_args: 7)
    return RecordingWindow.calls


@pytest.mark.parametrize(
    ("arguments", "status", "expected"),
    [
        ([], 7, [("load_last_directory",), ("show",)]),
        (["data"], 7, [("load_path", Path("data")), ("show",)]),
        (["--smoke-test"], 0, [("resize", 960, 640), ("show",)]),
        (
            ["data", "--smoke-test"],
            0,
            [("load_path_sync", Path("data")), ("resize", 960, 640), ("show",)],
        ),
    ],
)
def test_start_modes(
    calls: list[tuple[object, ...]],
    arguments: list[str],
    status: int,
    expected: list[tuple[object, ...]],
) -> None:
    assert app.main(arguments) == status
    assert calls == expected


def test_smoke_test_selects_the_offscreen_platform(
    calls: list[tuple[object, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    environment: dict[str, str] = {}
    monkeypatch.setattr(app.os, "environ", environment)  # type: ignore[attr-defined]

    app.main([])
    assert environment == {}
    app.main(["--smoke-test"])
    assert environment == {"QT_QPA_PLATFORM": "offscreen"}
    environment["QT_QPA_PLATFORM"] = "xcb"
    app.main(["--smoke-test"])
    assert environment == {"QT_QPA_PLATFORM": "xcb"}


def test_application_is_created_with_the_program_name(
    calls: list[tuple[object, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[list[str]] = []

    class NewApplication:
        @staticmethod
        def instance() -> None:
            return None

        def __init__(self, arguments: list[str]) -> None:
            created.append(arguments)

        def exec(self) -> int:
            return 3

    monkeypatch.setattr(app, "QApplication", NewApplication)
    monkeypatch.setattr(sys, "argv", ["map", "data"])

    assert app.main([]) == 3
    assert created == [["map"]]


def test_help(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COLUMNS", "100")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(sys, "argv", ["map", "--help"])

    with pytest.raises(SystemExit) as stopped:
        runpy.run_module("activity_map", run_name="__main__")

    assert stopped.value.code == 0
    assert " ".join(capsys.readouterr().out.split()) == (
        "usage: map [-h] [--smoke-test] [directory] "
        "Visualize local Garmin activity exports on an offline map. "
        "positional arguments: directory Directory containing exported Garmin JSON "
        "files. options: -h, --help show this help message and exit --smoke-test "
        "Create the GUI in offscreen mode and exit without starting the event loop."
    )


def test_package_entry_points_do_nothing_on_import() -> None:
    for package, main in (("activity_map", app.main), ("garmin_export", cli.main)):
        module = importlib.import_module(f"{package}.__main__")

        assert module.main is main


def test_tile_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    requests: list[tuple[str, str | None, float]] = []

    class Response:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_error: object) -> None:
            return None

        def read(self) -> bytes:
            return b"tile"

    def urlopen(request: Request, *, timeout: float) -> Response:
        agent = request.get_header("User-agent")
        requests.append((request.full_url, agent, timeout))
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    cache = TileCache(
        root=tmp_path,
        url_template="https://tiles.invalid/{z}/{x}/{y}",
        user_agent="a/1",
    )

    assert cache._download_tile(TileCoordinate(3, 1, 2)) == b"tile"
    assert requests == [("https://tiles.invalid/3/1/2", "a/1", 8.0)]


def test_tile_timing_helpers_use_the_standard_library(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr("time.sleep", sleeps.append)
    monkeypatch.setattr("time.monotonic", lambda: 12.5)

    tiles.sleep_seconds(1.5)

    assert sleeps == [1.5]
    assert tiles.monotonic_seconds() == 12.5


def test_single_points_draw_no_line(qtbot: QtBot) -> None:
    point = ProjectedPoint(0.1, 0.2)
    line = (ProjectedPoint(0.3, 0.4), ProjectedPoint(0.5, 0.6))

    path = polyline_path(((point,), line, ()))

    elements = [path.elementAt(index) for index in range(path.elementCount())]
    assert [(e.x, e.y, e.isMoveTo()) for e in elements] == [
        (0.3, 0.4, True),
        (0.5, 0.6, False),
    ]


def test_backdrop_covers_the_world_every_thirty_degrees() -> None:
    paths = prepare_backdrop_paths()
    grid = [paths.grid.elementAt(index) for index in range(paths.grid.elementCount())]
    starts = [(round(e.x, 6), round(e.y, 6)) for e in grid if e.isMoveTo()]
    bounds = paths.grid.boundingRect()

    assert prepare_backdrop_paths() is paths
    # 13 meridians of 31 points and 4 parallels of 73 points.
    assert len(grid) == 13 * 31 + 4 * 73
    assert [x for x, _ in starts] == [
        *(pytest.approx(index / 12, abs=1e-6) for index in range(13)),
        *([0.0] * 4),
    ]
    assert (bounds.left(), bounds.right()) == (0.0, 1.0)
    # Web Mercator y of 75 degrees north and south.
    assert (bounds.top(), bounds.bottom()) == pytest.approx(
        (0.177299, 0.822701), abs=1e-6
    )
    assert [y for _, y in starts[13:]] == pytest.approx(
        [0.709608, 0.587426, 0.412574, 0.290392], abs=1e-5
    )
    assert paths.equator.elementCount() == 73
    equator = paths.equator.boundingRect()
    assert (equator.left(), equator.right()) == (0.0, 1.0)
    assert equator.top() == equator.bottom() == pytest.approx(0.5)
