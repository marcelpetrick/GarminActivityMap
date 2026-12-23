"""Regression tests for inputs and environments that used to abort the app."""

from __future__ import annotations

import http.client
import json
import os
from datetime import date
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtCore import QPoint, QPointF, Qt
from PyQt6.QtGui import QWheelEvent
from pytestqt.qtbot import QtBot

import activity_map.loader as loader
import activity_map.loading as loading
import activity_map.prepared_cache as prepared_cache
from activity_map.geo import haversine_distance_meters, project_point
from activity_map.loader import load_directory
from activity_map.models import ActivityTrack, TrackPoint
from activity_map.render import prepare_tracks
from activity_map.settings import AppSettings, SettingsStore
from activity_map.tiles import TileCache, TileCoordinate
from activity_map.widgets import MainWindow, MapCanvas
from tests.gui_helpers import configure_gui_environment, make_activity_directory

GOOD_POLYLINE = [{"lat": 52.0 + step / 1_000, "lon": 13.0} for step in range(4)]


def write_activity(path: Path, **payload: Any) -> None:
    path.write_text(json.dumps({"polyline": GOOD_POLYLINE, **payload}), "utf-8")


def metric_payload(index: Any, key: Any = "directLatitude") -> str:
    return json.dumps(
        {
            "metricDescriptors": [
                {"key": key, "metricsIndex": index},
                {"key": "directLongitude", "metricsIndex": 1},
            ],
            "activityDetailMetrics": [{"metrics": [52.0, 13.0]}],
        }
    )


@pytest.mark.parametrize(
    "content",
    [
        metric_payload(-9),
        metric_payload(True),
        metric_payload(0, key=["directLatitude"]),
        '{"lat": 1' + "0" * 400 + ', "lon": 13}',
        '{"lat": 52, "lon": 13, "time": 1' + "0" * 400 + ', "altitude": 1e999}',
        '{"nested": ' + "[" * 200_000 + "]" * 200_000 + "}",
    ],
    ids=["negative", "boolean", "list-key", "huge", "huge-time", "deep"],
)
def test_one_hostile_file_never_aborts_the_archive(
    tmp_path: Path, content: str
) -> None:
    write_activity(tmp_path / "good.json", activityId=1)
    (tmp_path / "hostile.json").write_text(content, encoding="utf-8")

    report = load_directory(tmp_path)

    assert "1" in {track.activity_id for track in report.tracks}
    assert report.files_read == 2
    assert not any(warning.retryable for warning in report.warnings)


def test_unexpected_parser_error_is_reported_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_activity(tmp_path / "one.json")

    def broken(*_args: object, **_kwargs: object) -> None:
        raise LookupError

    monkeypatch.setattr(loader, "load_activity_file", broken)

    assert [w.message for w in load_directory(tmp_path).warnings] == ["LookupError"]


def test_unreadable_file_is_retried_instead_of_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", str(tmp_path / "cache"))
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    write_activity(dataset / "one.json", activityId=1)
    original = Path.read_text

    def denied(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.parent == dataset:
            raise PermissionError("denied")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", denied)
        blocked = loading.load_and_prepare_directory(dataset)
    repaired = loading.load_and_prepare_directory(dataset)

    assert blocked.report.warnings[0].retryable
    assert blocked.report.tracks == ()
    assert len(repaired.report.tracks) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"startTimeLocal": "2026-01-01 00:30:00"},
        {"summary": {"startTimeLocal": "2026-01-01 00:30:00"}},
        {"activity": {"startTimeLocal": "2026-01-01 00:30:00"}},
        {"activity": {"summaryDTO": {"startTimeLocal": "2026-01-01T00:30:00.0"}}},
        {
            "startTimeLocal": "not a date",
            "summary": {"startTimeLocal": "2026-01-01 00:30:00"},
        },
    ],
)
def test_activity_day_is_the_local_day_and_survives_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    monkeypatch.setenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", str(tmp_path / "cache"))
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    timed = [
        {**point, "time": f"2025-12-31T23:3{index}:00Z"}
        for index, point in enumerate(GOOD_POLYLINE)
    ]
    write_activity(dataset / "one.json", **{**payload, "polyline": timed})

    fresh = loading.load_and_prepare_directory(dataset)
    cached = loading.load_and_prepare_directory(dataset)

    assert fresh.render_tracks[0].start_date == date(2026, 1, 1)
    assert cached == fresh


def test_utc_day_is_used_without_a_local_start(tmp_path: Path) -> None:
    timed = [{**point, "time": "2025-12-31T23:30:00Z"} for point in GOOD_POLYLINE]
    write_activity(tmp_path / "one.json", polyline=timed, summary={"startTimeLocal": 5})

    track = prepare_tracks(load_directory(tmp_path).tracks)[0]

    assert track.start_date == date(2025, 12, 31)


def test_track_across_the_antimeridian_is_one_line_without_a_world_wide_step() -> None:
    points = tuple(
        TrackPoint(-17.0, longitude)
        for longitude in (179.998, 179.999, -179.999, -179.998)
    )
    track = prepare_tracks((ActivityTrack("1", "Fiji", Path("f.json"), points),))[0]

    assert [len(segment) for segment in track.segments] == [4]
    for start, end in pairwise(track.segments[0]):
        assert 0.0 < end.x - start.x < 0.001
    assert min(track.marker.x, 1.0 - track.marker.x) < 0.001
    assert track.marker.y == pytest.approx(project_point(points[0]).y)


def test_marker_is_the_plain_mean_away_from_the_antimeridian() -> None:
    points = tuple(TrackPoint(10.0, longitude) for longitude in (-1.0, 0.0, 4.0))
    track = prepare_tracks((ActivityTrack("1", "A", Path("a.json"), points),))[0]

    assert track.marker.x == pytest.approx(181.0 / 360.0)


def test_antipodal_distance_is_finite() -> None:
    for latitude in range(-90, 91):
        distance = haversine_distance_meters(
            TrackPoint(float(latitude), 0.0), TrackPoint(float(-latitude), 180.0)
        )
        assert distance == pytest.approx(20_015_086.8, rel=1e-6)


def test_cache_key_follows_the_parser_tables(monkeypatch: pytest.MonkeyPatch) -> None:
    original = prepared_cache.geometry_signature()
    for name, value in (
        ("COORDINATE_KEY_PAIRS", (("a", "b"),)),
        ("LATITUDE_METRIC_KEYS", frozenset({"a"})),
        ("LONGITUDE_METRIC_KEYS", frozenset({"a"})),
        ("TIMESTAMP_KEYS", ("a",)),
        ("TIMESTAMP_METRIC_KEYS", frozenset({"a"})),
        ("ALTITUDE_KEYS", ("a",)),
        ("ALTITUDE_METRIC_KEYS", frozenset({"a"})),
        ("LOCAL_START_KEY", "a"),
        ("ACTIVITY_CONTROL_FILENAMES", frozenset({"a"})),
        ("DEFAULT_MAX_SEGMENT_SPEED_KMH", 1.0),
        ("ACTIVITY_SPEED_LIMITS_KMH", ()),
    ):
        with monkeypatch.context() as patched:
            patched.setattr(loader, name, value)
            assert prepared_cache.geometry_signature() != original, name
    assert prepared_cache.geometry_signature() == original


@pytest.mark.parametrize("content", [b"\xff\xfe{", b"[" * 200_000])
def test_undecodable_settings_fall_back_and_are_reported(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    settings_path = configure_gui_environment(monkeypatch, tmp_path)
    settings_path.write_bytes(content)

    window = MainWindow()
    qtbot.addWidget(window)

    assert window.settings.track_color == AppSettings().track_color
    assert window.settings_label.text().startswith("Could not load settings:")
    backup = settings_path.with_name("settings.json.unreadable-1")
    assert backup.read_bytes() == content


def test_directory_name_that_is_not_utf8_can_be_remembered(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_path = configure_gui_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", str(tmp_path / "cache"))
    settings_path.write_text('{"last_track_directory": "\\udcfc"}', encoding="utf-8")
    directory = tmp_path / "T\udcfcr"
    directory.mkdir()
    (directory / "b\udcfcd.json").write_text("[]", encoding="utf-8")

    window = MainWindow()
    qtbot.addWidget(window)
    assert window.settings.last_track_directory == "\udcfc"
    window.load_path_sync(directory)

    assert window.warning_label.toolTip() == (
        "<p>b\udcfcd.json: Activity file must contain a JSON object</p>"
    )
    assert window.settings_label.text() == ""
    assert window.settings_store.load().last_track_directory == str(directory)


def test_unwritable_settings_directory_does_not_stop_the_app(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")

    window = MainWindow(SettingsStore(blocker / "nested" / "settings.json"))
    qtbot.addWidget(window)

    assert window.settings_label.text().startswith("Could not save settings:")


@pytest.mark.parametrize("color", ["#+12345", "#12 456", "#1234567", "#12345\n"])
def test_malformed_colors_use_the_default(tmp_path: Path, color: str) -> None:
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"track_color": color}), encoding="utf-8")

    assert SettingsStore(path).load().track_color == AppSettings().track_color


class OfflineTiles(TileCache):
    def __init__(self, root: Path, result: bytes | Exception) -> None:
        super().__init__(root=root, minimum_download_interval_seconds=0.0)
        self.result = result

    def _download_tile(self, coordinate: TileCoordinate) -> bytes:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def test_truncated_tile_download_is_a_failed_download(tmp_path: Path) -> None:
    cache = OfflineTiles(tmp_path, http.client.IncompleteRead(b"half"))

    assert cache.fetch_tile(TileCoordinate(1, 0, 0)) is None


def test_tile_is_returned_when_the_cache_cannot_be_written(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("", encoding="utf-8")

    assert OfflineTiles(blocker, b"tile").fetch_tile(TileCoordinate(1, 0, 0)) == b"tile"


def test_broken_tile_that_cannot_be_deleted_does_not_stop_painting(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    canvas = MapCanvas()
    qtbot.addWidget(canvas)
    canvas.tile_cache = OfflineTiles(tmp_path / "tiles", b"downloaded")
    coordinate = TileCoordinate(1, 0, 0)
    path = canvas.tile_cache.tile_path(coordinate)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"truncated")

    def denied(_self: Path, **_kwargs: object) -> None:
        raise PermissionError("read-only")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", denied)
        assert canvas._tile_pixmap(coordinate) is None
        canvas._store_tile(coordinate, b"not an image")

    assert path.read_bytes() == b"truncated"
    assert canvas.tile_cache.fetch_tile(coordinate) == b"downloaded"
    canvas.shutdown_tiles()


def test_failed_tile_task_releases_the_tile_for_a_retry(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    canvas = MapCanvas()
    qtbot.addWidget(canvas)
    coordinate = TileCoordinate(1, 0, 0)

    def explode(_coordinate: TileCoordinate) -> bytes:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(canvas.tile_cache, "fetch_tile", explode)
    canvas._request_tile(coordinate)

    qtbot.waitUntil(lambda: coordinate not in canvas.pending_tiles)
    canvas.shutdown_tiles()


def test_horizontal_scrolling_leaves_the_viewport_alone(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    canvas = MapCanvas()
    qtbot.addWidget(canvas)
    before = canvas.viewport
    position = QPointF(100.0, 100.0)
    event = QWheelEvent(
        position,
        position,
        QPoint(),
        QPoint(120, 0),
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase,
        False,
    )

    canvas.wheelEvent(event)

    assert canvas.viewport == before
    assert not canvas.viewport_adjusted_by_user
    assert not event.isAccepted()


def test_last_directory_is_remembered_as_an_absolute_path(
    qtbot: QtBot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    directory = make_activity_directory(tmp_path, track_count=1)
    monkeypatch.chdir(tmp_path)
    window = MainWindow()
    qtbot.addWidget(window)

    window.load_path_sync(Path(os.path.relpath(directory, tmp_path)))

    assert window.settings.last_track_directory == str(directory.resolve())
