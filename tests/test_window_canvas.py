"""State, navigation and gesture behaviour of the map canvas."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from PyQt6.QtCore import QPointF, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QMouseEvent, QPixmap, QResizeEvent
from pytestqt.qtbot import QtBot

from activity_map.geo import ProjectedPoint, ScreenPoint, Viewport
from activity_map.models import ActivityTrack, TrackPoint
from activity_map.render import combined_projected_bounds, prepare_tracks
from activity_map.widgets import MapCanvas, gesture_transform
from tests.gui_helpers import (
    configure_gui_environment,
    drag_canvas,
    mouse_event,
    wheel_canvas,
)

LEFT = Qt.MouseButton.LeftButton
RIGHT = Qt.MouseButton.RightButton
NO_BUTTON = Qt.MouseButton.NoButton
PRESS = QMouseEvent.Type.MouseButtonPress
MOVE = QMouseEvent.Type.MouseMove
RELEASE = QMouseEvent.Type.MouseButtonRelease
DOUBLE_CLICK = QMouseEvent.Type.MouseButtonDblClick


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    configure_gui_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("ACTIVITY_MAP_TILE_CACHE_DIR", str(tmp_path / "tiles"))


@pytest.fixture
def canvas(qtbot: QtBot) -> MapCanvas:
    widget = MapCanvas()
    qtbot.addWidget(widget)
    return widget


def activity(name: str, day: int | None, longitude: float) -> ActivityTrack:
    stamp = None if day is None else datetime(2026, 6, day, tzinfo=UTC)
    points = tuple(
        TrackPoint(10.0 + step * 0.01, longitude + step * 0.01, stamp)
        for step in range(3)
    )
    return ActivityTrack(name, name, Path(f"{name}.json"), points)


TRACKS = (
    activity("second", 2, 10.0),
    activity("ninth", 9, 20.0),
    activity("undated", None, 30.0),
)


def names(canvas: MapCanvas) -> list[str]:
    return [track.name for track in canvas.filtered_render_tracks()]


def test_new_canvas_shows_an_empty_world(canvas: MapCanvas) -> None:
    assert canvas.minimumSize() == QSize(720, 420)
    assert canvas.hasMouseTracking()
    assert canvas.viewport == Viewport(ProjectedPoint(0.5, 0.5), 540, 960, 540)
    assert canvas.viewport_adjusted_by_user is False
    assert (canvas.tracks, canvas.render_tracks) == ((), ())
    assert canvas.retained_track_paths == ()
    assert canvas.total_track_count == 0
    assert canvas.filtered_track_count == 0
    assert canvas.visible_track_count == 0
    assert canvas.path_draw_call_count == 0
    assert canvas.selected_point_count == 0
    assert canvas.last_lod_tolerance == 0.0


def test_new_canvas_has_default_filter_replay_and_style(canvas: MapCanvas) -> None:
    assert canvas.date_filter_start is None
    assert canvas.date_filter_end is None
    assert canvas.filtered_indexes is None
    assert canvas.replay_active is False
    assert canvas.replay_cutoff is None
    assert canvas.replay_indexes == frozenset()
    assert canvas.track_color == QColor(45, 220, 255, 150)
    assert canvas.track_opacity == 0.72
    assert canvas.track_names_visible is False
    assert canvas.tile_opacity == 0.82
    assert canvas.pending_tiles == set()
    assert not canvas.tile_pixmaps
    assert not canvas.unusable_tiles
    assert not canvas.tile_refresh_attempted
    (timer,) = canvas.findChildren(QTimer)
    assert timer.isSingleShot()


@pytest.mark.parametrize(
    ("value", "enabled"), [(None, True), ("0", True), ("", True), ("1", False)]
)
def test_environment_can_disable_the_tile_layer(
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    enabled: bool,
) -> None:
    if value is None:
        monkeypatch.delenv("ACTIVITY_MAP_DISABLE_TILES")
    else:
        monkeypatch.setenv("ACTIVITY_MAP_DISABLE_TILES", value)
    widget = MapCanvas()
    qtbot.addWidget(widget)

    assert widget.tile_layer_enabled is enabled


def test_set_tracks_prepares_geometry_and_the_spatial_index(canvas: MapCanvas) -> None:
    canvas.set_replay_cutoff(date(2026, 6, 9))
    canvas.set_tracks(TRACKS)

    assert canvas.tracks == TRACKS
    assert canvas.render_tracks == prepare_tracks(TRACKS)
    assert [paths.track for paths in canvas.retained_track_paths] == list(
        canvas.render_tracks
    )
    assert canvas.spatial_index.query(canvas.render_tracks[1].bounds) == (1,)
    assert canvas.total_track_count == 3
    assert canvas.replay_active is False


def test_appended_tracks_extend_every_collection(canvas: MapCanvas) -> None:
    canvas.set_date_filter(date(2026, 6, 9), None)
    canvas.set_tracks(TRACKS[:1])
    assert names(canvas) == []

    canvas.append_prepared_tracks(TRACKS[1:], prepare_tracks(TRACKS[1:]))

    assert canvas.tracks == TRACKS
    assert canvas.render_tracks == prepare_tracks(TRACKS)
    assert [paths.track.name for paths in canvas.retained_track_paths] == [
        "second",
        "ninth",
        "undated",
    ]
    assert canvas.spatial_index.query(canvas.render_tracks[2].bounds) == (2,)
    assert names(canvas) == ["ninth"]


@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (None, None, ["second", "ninth", "undated"]),
        (date(2026, 6, 2), None, ["second", "ninth"]),
        (date(2026, 6, 3), None, ["ninth"]),
        (None, date(2026, 6, 8), ["second"]),
        (date(2026, 6, 3), date(2026, 6, 8), []),
    ],
)
def test_date_filter_selects_tracks_in_dataset_order(
    canvas: MapCanvas, start: date | None, end: date | None, expected: list[str]
) -> None:
    canvas.set_tracks(TRACKS)
    canvas.set_date_filter(start, end)

    assert (canvas.date_filter_start, canvas.date_filter_end) == (start, end)
    assert names(canvas) == expected
    assert canvas.filtered_track_count == len(expected)
    assert canvas.total_track_count == 3


def test_selected_indexes_follow_replay_then_filter(canvas: MapCanvas) -> None:
    canvas.set_tracks(TRACKS)
    assert canvas.selected_indexes((0, 2)) == (0, 2)

    canvas.set_date_filter(None, date(2026, 6, 9))
    assert canvas.selected_indexes((1, 2)) == (1,)

    canvas.set_replay_cutoff(date(2026, 6, 2))
    assert canvas.replay_active is True
    assert canvas.replay_cutoff == date(2026, 6, 2)
    assert canvas.selected_indexes((0, 1, 2)) == (0,)

    canvas.set_date_filter(date(2026, 6, 9), None)
    canvas.set_replay_cutoff(date(2026, 6, 9))
    assert canvas.selected_indexes((0, 1, 2)) == (1,)

    canvas.clear_replay()
    assert canvas.replay_active is False
    assert canvas.replay_cutoff is None
    assert canvas.replay_indexes == frozenset()


def test_reset_view_fits_the_filtered_tracks_with_padding(canvas: MapCanvas) -> None:
    canvas.resize(1000, 500)
    canvas.set_tracks(TRACKS)
    canvas.viewport_adjusted_by_user = True

    canvas.set_date_filter(date(2026, 6, 9), None)

    bounds = combined_projected_bounds(canvas.render_tracks[1:2])
    assert bounds is not None
    top_left = canvas.viewport.world_to_screen(
        ProjectedPoint(bounds.min_x, bounds.min_y)
    )
    bottom_right = canvas.viewport.world_to_screen(
        ProjectedPoint(bounds.max_x, bounds.max_y)
    )
    assert canvas.viewport_adjusted_by_user is False
    assert (canvas.viewport.width, canvas.viewport.height) == (1000, 500)
    assert top_left.x + bottom_right.x == pytest.approx(1000.0)
    assert (top_left.y, bottom_right.y) == pytest.approx((60.0, 440.0))


@pytest.mark.parametrize("tracks", [(), TRACKS], ids=["empty", "loaded"])
def test_a_collapsed_canvas_keeps_a_one_pixel_viewport(
    canvas: MapCanvas, tracks: tuple[ActivityTrack, ...]
) -> None:
    canvas.setMinimumSize(0, 0)
    canvas.resize(0, 0)
    canvas.set_tracks(tracks)
    assert (canvas.viewport.width, canvas.viewport.height) == (1, 1)

    canvas.viewport = Viewport(ProjectedPoint(0.25, 0.75), 300.0, 50, 60)
    canvas.resizeEvent(QResizeEvent(QSize(0, 0), QSize(50, 60)))
    assert canvas.viewport == Viewport(ProjectedPoint(0.25, 0.75), 300.0, 1, 1)


def test_empty_view_uses_the_current_canvas_size(canvas: MapCanvas) -> None:
    canvas.resize(900, 600)
    canvas.reset_view()

    assert canvas.viewport == Viewport(ProjectedPoint(0.5, 0.5), 600, 900, 600)


def test_resize_keeps_center_and_zoom(canvas: MapCanvas) -> None:
    canvas.resize(900, 600)
    canvas.viewport = Viewport(ProjectedPoint(0.25, 0.75), 300.0, 50, 60)

    canvas.resizeEvent(QResizeEvent(QSize(900, 600), QSize(50, 60)))

    assert canvas.viewport == Viewport(ProjectedPoint(0.25, 0.75), 300.0, 900, 600)


def test_style_setters_convert_percentages(canvas: MapCanvas) -> None:
    canvas.set_track_opacity(35)
    canvas.set_tile_opacity(100)
    canvas.set_track_color(QColor("#102030"))
    canvas.set_track_names_visible(True)
    canvas.set_tile_layer_enabled(True)

    assert canvas.track_opacity == 0.35
    assert canvas.tile_opacity == 1.0
    assert canvas.track_color == QColor("#102030")
    assert canvas.track_names_visible is True
    assert canvas.tile_layer_enabled is True

    canvas.set_track_color(QColor())
    assert canvas.track_color == QColor("#102030")


@pytest.mark.parametrize(
    ("change", "edge_check_pending"),
    [
        (lambda canvas: canvas.set_track_opacity(10), True),
        (lambda canvas: canvas.set_tile_opacity(10), True),
        (lambda canvas: canvas.set_track_color(QColor("#102030")), True),
        (lambda canvas: canvas.set_track_names_visible(True), True),
        (lambda canvas: canvas.set_tile_layer_enabled(False), True),
        (lambda canvas: canvas.set_replay_cutoff(None), True),
        # A new view checks the edge of the world itself.
        (lambda canvas: canvas.set_tracks(TRACKS), False),
        (lambda canvas: canvas.reset_view(), False),
        (
            lambda canvas: canvas.resizeEvent(QResizeEvent(QSize(9, 9), QSize(8, 8))),
            False,
        ),
    ],
)
def test_visible_changes_drop_the_gesture_snapshot(
    canvas: MapCanvas,
    change: Callable[[MapCanvas], None],
    edge_check_pending: bool,
) -> None:
    wheel_canvas(canvas, QPointF(10.0, 10.0), 120)
    (timer,) = canvas.findChildren(QTimer)
    assert canvas._gesture_pixmap is not None

    change(canvas)

    assert canvas._gesture_pixmap is None
    assert canvas._gesture_viewport is None
    assert timer.isActive() is edge_check_pending


def test_gesture_keeps_the_first_snapshot(canvas: MapCanvas) -> None:
    canvas.resize(800, 500)
    original = canvas.viewport
    canvas.begin_gesture()
    snapshot = canvas._gesture_pixmap
    assert isinstance(snapshot, QPixmap)
    assert snapshot.size() == QSize(800, 500)

    canvas.viewport = original.pan(5.0, 5.0)
    canvas.begin_gesture()

    assert canvas._gesture_pixmap is snapshot
    # Painting the snapshot applies the pending resize but not the later pan.
    assert canvas._gesture_viewport is not None
    assert canvas._gesture_viewport.center == original.center


def test_dragging_pans_by_each_pointer_step(canvas: MapCanvas) -> None:
    canvas.viewport = Viewport(ProjectedPoint(0.5, 0.5), 1_000.0, 720, 420)
    canvas.mousePressEvent(mouse_event(PRESS, QPointF(100, 100), LEFT, LEFT))
    canvas.mouseMoveEvent(mouse_event(MOVE, QPointF(150, 120), NO_BUTTON, LEFT))
    assert canvas.viewport.center.x == pytest.approx(0.45)
    assert canvas.viewport.center.y == pytest.approx(0.48)
    assert canvas.viewport_adjusted_by_user is True

    canvas.mouseMoveEvent(mouse_event(MOVE, QPointF(140, 150), NO_BUTTON, LEFT))
    assert canvas.viewport.center.x == pytest.approx(0.46)
    assert canvas.viewport.center.y == pytest.approx(0.45)

    canvas.mouseReleaseEvent(mouse_event(RELEASE, QPointF(140, 150), RIGHT, LEFT))
    assert canvas._gesture_pixmap is not None
    canvas.mouseReleaseEvent(mouse_event(RELEASE, QPointF(140, 150), LEFT, NO_BUTTON))
    assert canvas._gesture_pixmap is None

    released = canvas.viewport
    canvas.mouseMoveEvent(mouse_event(MOVE, QPointF(300, 300), NO_BUTTON, NO_BUTTON))
    assert canvas.viewport == released


def test_other_buttons_neither_drag_nor_reset(canvas: MapCanvas) -> None:
    before = Viewport(ProjectedPoint(0.4, 0.4), 1_000.0, 720, 420)
    canvas.viewport = before

    canvas.mousePressEvent(mouse_event(PRESS, QPointF(100, 100), RIGHT, RIGHT))
    canvas.mouseMoveEvent(mouse_event(MOVE, QPointF(150, 120), NO_BUTTON, RIGHT))
    canvas.mouseDoubleClickEvent(mouse_event(DOUBLE_CLICK, QPointF(1, 1), RIGHT, RIGHT))

    assert canvas.viewport == before
    assert canvas.viewport_adjusted_by_user is False
    assert canvas._gesture_pixmap is None


def test_double_click_fits_the_view_again(canvas: MapCanvas) -> None:
    canvas.resize(800, 500)
    drag_canvas(canvas, QPointF(10, 10), QPointF(60, 60))
    assert canvas.viewport_adjusted_by_user is True

    canvas.mouseDoubleClickEvent(mouse_event(DOUBLE_CLICK, QPointF(1, 1), LEFT, LEFT))

    assert canvas.viewport == Viewport(ProjectedPoint(0.5, 0.5), 500, 800, 500)
    assert canvas.viewport_adjusted_by_user is False


@pytest.mark.parametrize(("delta", "zoom"), [(1, 1_180.0), (-1, 847.457627)])
def test_wheel_zooms_around_the_pointer(
    canvas: MapCanvas, delta: int, zoom: float
) -> None:
    before = Viewport(ProjectedPoint(0.5, 0.5), 1_000.0, 720, 420)
    canvas.resize(720, 420)
    canvas.viewport = before
    pointer = ScreenPoint(500.0, 100.0)

    wheel_canvas(canvas, QPointF(pointer.x, pointer.y), delta)

    fixed = canvas.viewport.world_to_screen(before.screen_to_world(pointer))
    assert canvas.viewport.zoom == pytest.approx(zoom)
    assert (fixed.x, fixed.y) == pytest.approx((500.0, 100.0))
    assert canvas.viewport_adjusted_by_user is True


def test_wheel_snapshot_settles_after_sixty_milliseconds(canvas: MapCanvas) -> None:
    wheel_canvas(canvas, QPointF(10.0, 10.0), 120)
    (timer,) = canvas.findChildren(QTimer)
    assert timer.isActive()
    assert timer.interval() == 60

    timer.timeout.emit()

    assert not timer.isActive()
    assert canvas._gesture_pixmap is None


def test_gesture_transform_scales_and_shifts_both_axes() -> None:
    source = Viewport(ProjectedPoint(0.5, 0.25), 1_000.0, 800, 600)
    target = Viewport(ProjectedPoint(0.25, 0.375), 2_000.0, 400, 200)

    transform = gesture_transform(source, target)

    assert (transform.m11(), transform.m12()) == (2.0, 0.0)
    assert (transform.m21(), transform.m22()) == (0.0, 2.0)
    # x: 0.25 * 2000 + 200 - 800; y: -0.125 * 2000 + 100 - 600
    assert (transform.dx(), transform.dy()) == (-100.0, -750.0)
