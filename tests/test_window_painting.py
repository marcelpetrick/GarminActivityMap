"""Painter calls and tile bookkeeping of the map canvas."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRect, QRectF, Qt
from PyQt6.QtGui import (
    QColor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QTransform,
)
from pytestqt.qtbot import QtBot

import activity_map.widgets as widgets
from activity_map.geo import ProjectedPoint, ScreenPoint, Viewport
from activity_map.lod import LodSelection
from activity_map.models import ActivityTrack, TrackPoint
from activity_map.qt_render import snap_to_device
from activity_map.render import RenderTrack
from activity_map.tiles import TileCoordinate
from activity_map.widgets import MapCanvas
from tests.gui_helpers import configure_gui_environment

Call = tuple[str, tuple[object, ...]]
# World coordinate 0.5 is the screen center; 0.1 world units are 100 pixels.
VIEW = Viewport(ProjectedPoint(0.5, 0.5), 1_000.0, 400, 300)
VIEW_TRANSFORM = QTransform(1_000.0, 0.0, 0.0, 1_000.0, -300.0, -350.0)
SAVE: Call = ("save", ())
RESTORE: Call = ("restore", ())
NO_PEN: Call = ("setPen", (Qt.PenStyle.NoPen,))
TILE = TileCoordinate(1, 0, 0)
OTHER_TILE = TileCoordinate(1, 1, 0)


class RecordingPainter:
    """Collects every painter call instead of drawing."""

    RenderHint = QPainter.RenderHint

    def __init__(self, *_device: object) -> None:
        self.calls: list[Call] = []

    def __getattr__(self, name: str) -> Callable[..., None]:
        return lambda *args: self.calls.append((name, args))

    def deviceTransform(self) -> QTransform:
        return QTransform()

    def named(self, name: str) -> list[tuple[object, ...]]:
        return [args for called, args in self.calls if called == name]


def record(draw: Callable[..., object], *args: object) -> RecordingPainter:
    painter = RecordingPainter()
    draw(cast(QPainter, painter), *args)
    return painter


class PendingExecutor:
    """Hands out futures that the test completes itself."""

    def __init__(self, **options: int) -> None:
        self.options = options
        self.submitted: list[tuple[object, ...]] = []
        self.futures: list[Future[bytes | None]] = []
        self.shutdowns: list[dict[str, bool]] = []

    def submit(self, *work: object) -> Future[bytes | None]:
        self.submitted.append(work)
        self.futures.append(Future())
        return self.futures[-1]

    def shutdown(self, **options: bool) -> None:
        self.shutdowns.append(options)


@pytest.fixture
def canvas(qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MapCanvas:
    configure_gui_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("ACTIVITY_MAP_TILE_CACHE_DIR", str(tmp_path / "tiles"))
    monkeypatch.setattr(widgets, "ThreadPoolExecutor", PendingExecutor)
    widget = MapCanvas()
    qtbot.addWidget(widget)
    widget.setMinimumSize(0, 0)
    widget.resize(400, 300)
    widget.viewport = VIEW
    return widget


def executor(canvas: MapCanvas) -> PendingExecutor:
    return cast(PendingExecutor, canvas.tile_executor)


def activity(name: str, step: float = 0.01) -> ActivityTrack:
    """A track around 0 N 0 E; steps above 0.05 degrees are split into nothing."""
    points = tuple(TrackPoint(0.0, step * offset) for offset in (-1, 0, 1))
    return ActivityTrack(name, name, Path(f"{name}.json"), points)


def load(canvas: MapCanvas, *tracks: ActivityTrack, zoom: float = 1_000.0) -> None:
    canvas.set_tracks(tracks)
    canvas.viewport = Viewport(ProjectedPoint(0.5, 0.5), zoom, 400, 300)


def png(color: str = "#abcdef") -> bytes:
    pixmap = QPixmap(4, 2)
    pixmap.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert pixmap.save(buffer, "PNG")
    return data.data()


def cosmetic_pen(color: QColor, width: float) -> QPen:
    pen = QPen(color, width)
    pen.setCosmetic(True)
    return pen


def test_paint_event_draws_the_layers_in_order(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(canvas, activity("a"), activity("b"))
    canvas.replay_active = True
    canvas.replay_indexes = frozenset({1})
    painter = RecordingPainter()
    create = Mock(return_value=painter, RenderHint=QPainter.RenderHint)
    monkeypatch.setattr(widgets, "QPainter", create)
    layers: list[tuple[object, ...]] = []
    for name in (
        "_draw_backdrop",
        "_draw_tiles",
        "_draw_tracks",
        "_draw_track_names",
        "_draw_scale_bar",
        "_draw_attribution",
    ):
        monkeypatch.setattr(
            canvas, name, lambda *args, name=name: layers.append((name, *args))
        )

    canvas.paintEvent(None)

    assert layers == [
        ("_draw_backdrop", painter),
        ("_draw_tiles", painter),
        ("_draw_tracks", painter, (1,)),
        ("_draw_track_names", painter, (1,)),
        ("_draw_scale_bar", painter),
        ("_draw_attribution", painter),
    ]
    assert canvas.visible_track_count == 1

    layers.clear()
    canvas.begin_gesture()
    layers.clear()
    canvas.paintEvent(None)
    assert layers == []


@pytest.mark.parametrize(("height", "gradient_end"), [(300, 300.0), (0, 1.0)])
def test_background_is_a_vertical_gradient(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    height: int,
    gradient_end: float,
) -> None:
    painter = RecordingPainter()

    class PainterFactory:
        RenderHint = QPainter.RenderHint

        def __new__(cls, _device: object) -> RecordingPainter:  # type: ignore[misc]
            return painter

    canvas.resize(400, height)
    monkeypatch.setattr(widgets, "QPainter", PainterFactory)

    canvas.paintEvent(None)

    assert painter.calls[0] == (
        "setRenderHint",
        (QPainter.RenderHint.Antialiasing,),
    )
    ((area, gradient),) = painter.named("fillRect")
    assert area == QRect(0, 0, 400, height)
    assert isinstance(gradient, QLinearGradient)
    assert gradient.start() == QPointF(0.0, 0.0)
    assert gradient.finalStop() == QPointF(0.0, gradient_end)
    assert gradient.stops() == [
        (0.0, QColor(8, 17, 31)),
        (1.0, QColor(13, 31, 44)),
    ]


def test_rendered_canvas_is_opaque_and_starts_with_the_gradient_color(
    canvas: MapCanvas,
) -> None:
    image = canvas.render_to_pixmap().toImage()

    assert (image.width(), image.height()) == (400, 300)
    corner = image.pixelColor(0, 0)
    assert corner.alpha() == 255
    assert corner.blue() > corner.red()


def test_gesture_cache_is_drawn_through_the_view_change(canvas: MapCanvas) -> None:
    snapshot = QPixmap(4, 4)
    canvas._gesture_pixmap = snapshot
    # Without the matching viewport the snapshot cannot be placed.
    assert canvas._draw_gesture_cache(cast(QPainter, RecordingPainter())) is False

    canvas._gesture_viewport = VIEW
    canvas.viewport = VIEW.pan(100.0, 50.0)
    painter = RecordingPainter()

    assert canvas._draw_gesture_cache(cast(QPainter, painter)) is True
    ((transform,),) = painter.named("setWorldTransform")
    assert isinstance(transform, QTransform)
    assert (transform.m11(), transform.m22()) == (1.0, 1.0)
    assert (transform.dx(), transform.dy()) == pytest.approx((100.0, 50.0))
    painter.calls.remove(("setWorldTransform", (transform,)))
    assert painter.calls == [
        SAVE,
        ("setRenderHint", (QPainter.RenderHint.SmoothPixmapTransform,)),
        ("drawPixmap", (0, 0, snapshot)),
        RESTORE,
    ]


def test_no_gesture_cache_is_drawn_without_a_snapshot(canvas: MapCanvas) -> None:
    painter = RecordingPainter()
    canvas._gesture_viewport = VIEW

    assert canvas._draw_gesture_cache(cast(QPainter, painter)) is False
    assert painter.calls == []


def test_backdrop_draws_grid_equator_and_land(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Latitude 66.513... projects to a quarter of the world height.
    monkeypatch.setattr(
        widgets, "rough_land_rects", lambda: ((-90.0, 0.0, 90.0, 66.51326044311186),)
    )

    painter = record(canvas._draw_backdrop)

    assert painter.calls == [
        SAVE,
        ("setWorldTransform", (VIEW_TRANSFORM,)),
        ("setPen", (cosmetic_pen(QColor(55, 85, 120, 90), 1),)),
        ("drawPath", (canvas.backdrop_paths.grid,)),
        ("setPen", (cosmetic_pen(QColor(78, 125, 170, 135), 1),)),
        ("drawPath", (canvas.backdrop_paths.equator,)),
        RESTORE,
        SAVE,
        ("setBrush", (QColor(22, 45, 59, 180),)),
        NO_PEN,
        ("drawRoundedRect", (QRectF(-50.0, -100.0, 500.0, 250.0), 8, 8)),
        RESTORE,
    ]


def test_land_areas_are_west_south_east_north_boxes() -> None:
    assert dict(
        zip(
            (
                "north america",
                "south america",
                "europe",
                "africa",
                "asia",
                "australia",
            ),
            widgets.rough_land_rects(),
            strict=True,
        )
    ) == {
        "north america": (-168, 15, -52, 72),
        "south america": (-82, -56, -34, 13),
        "europe": (-10, 35, 40, 70),
        "africa": (-20, -35, 52, 35),
        "asia": (35, 5, 150, 72),
        "australia": (110, -45, 155, -10),
    }


def test_tracks_are_markers_up_to_the_marker_zoom(canvas: MapCanvas) -> None:
    load(canvas, activity("a"), activity("b"), zoom=8_000.0)
    canvas.set_track_color(QColor("#102030"))
    canvas.set_track_opacity(50)
    canvas.last_path_draw_calls = 9
    canvas.last_lod_tolerance = 9.0
    color = QColor(16, 32, 48, 105)

    painter = record(canvas._draw_tracks, (0, 1))

    marker: Call = ("drawEllipse", (QPointF(200.0, 150.0), 3.0, 3.0))
    assert painter.calls == [
        SAVE,
        ("setPen", (cosmetic_pen(color, 2.2),)),
        ("setBrush", (color,)),
        NO_PEN,
        marker,
        marker,
        RESTORE,
    ]
    assert canvas.path_draw_call_count == 0
    assert canvas.selected_point_count == 2
    assert canvas.last_lod_tolerance == 0.0


def test_tracks_are_paths_of_the_selected_detail_above_the_marker_zoom(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    load(canvas, activity("a"), activity("b", 0.02), activity("c", 0.03), zoom=8_001.0)
    requests: list[tuple[object, ...]] = []

    def choose(
        tracks: tuple[RenderTrack, ...], visible: tuple[int, ...], zoom: float
    ) -> LodSelection:
        requests.append((tracks, visible, zoom))
        return LodSelection(level_index=2, tolerance_world=0.25, point_count=77)

    monkeypatch.setattr(widgets, "select_lod", choose)
    canvas.last_path_draw_calls = 9

    painter = record(canvas._draw_tracks, (0, 2))

    assert requests == [(canvas.render_tracks, (0, 2), 8_001.0)]
    assert painter.calls == [
        SAVE,
        ("setPen", (cosmetic_pen(QColor(45, 220, 255, 151), 2.2),)),
        (
            "setWorldTransform",
            (QTransform(8_001.0, 0.0, 0.0, 8_001.0, -3_800.5, -3_850.5),),
        ),
        ("drawPath", (canvas.retained_track_paths[0].path_for(2),)),
        ("drawPath", (canvas.retained_track_paths[2].path_for(2),)),
        RESTORE,
    ]
    assert canvas.path_draw_call_count == 2
    assert canvas.selected_point_count == 77
    assert canvas.last_lod_tolerance == 0.25


def test_transparent_or_missing_tracks_are_not_drawn(canvas: MapCanvas) -> None:
    assert record(canvas._draw_tracks, ()).calls == []

    load(canvas, activity("a"))
    canvas.set_track_opacity(0)
    assert record(canvas._draw_tracks, (0,)).calls == []

    canvas.set_track_opacity(1)
    assert len(record(canvas._draw_tracks, (0,)).named("drawEllipse")) == 1


def test_track_names_have_a_dark_halo_and_skip_tracks_without_lines(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeMetrics:
        def __init__(self, font: QFont) -> None:
            assert font == QFont("Sans Serif", 8)

        def elidedText(self, text: str, mode: Qt.TextElideMode, width: int) -> str:
            assert mode == Qt.TextElideMode.ElideRight
            return f"{text} in {width}"

    monkeypatch.setattr(widgets, "QFontMetrics", FakeMetrics)
    load(canvas, activity("scattered", 10.0), activity("line", 0.036))
    canvas.set_track_names_visible(True)

    painter = record(canvas._draw_track_names, (0, 1))

    # The anchor is the lower left corner, 0.0001 world units left of the center.
    area = QRectF(203.9, 132.0, 180.0, 16.0)
    alignment = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
    assert painter.calls == [
        SAVE,
        ("setFont", (QFont("Sans Serif", 8),)),
        ("setPen", (QPen(QColor(8, 17, 31, 230), 3),)),
        ("drawText", (area, alignment, "line in 180")),
        ("setPen", (QColor(247, 251, 255),)),
        ("drawText", (area, alignment, "line in 180")),
        RESTORE,
    ]


def test_track_names_need_the_option_and_tracks(canvas: MapCanvas) -> None:
    canvas.set_track_names_visible(True)
    assert record(canvas._draw_track_names, ()).calls == []

    load(canvas, activity("a"))
    canvas.set_track_names_visible(False)
    assert record(canvas._draw_track_names, (0,)).calls == []


@pytest.mark.parametrize(("bar_width", "left"), [(60.0, 322.0), (10.0, 354.0)])
def test_scale_bar_is_anchored_to_the_lower_right_corner(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    bar_width: float,
    left: float,
) -> None:
    monkeypatch.setattr(
        widgets, "choose_scale_bar", lambda *_args, **_limits: (5_000.0, bar_width)
    )

    painter = record(canvas._draw_scale_bar)

    lines: list[Call] = [
        ("drawLine", (QPointF(left, 274.0), QPointF(382.0, 274.0))),
        ("drawLine", (QPointF(left, 266.0), QPointF(left, 275.0))),
        ("drawLine", (QPointF(382.0, 266.0), QPointF(382.0, 275.0))),
    ]
    assert painter.calls == [
        SAVE,
        ("setRenderHint", (QPainter.RenderHint.Antialiasing, False)),
        ("setFont", (QFont("Sans Serif", 9),)),
        ("setPen", (QPen(QColor(8, 17, 31, 220), 5),)),
        *lines,
        ("setPen", (QPen(QColor(232, 241, 255), 2),)),
        *lines,
        (
            "drawText",
            (
                QRectF(left, 249.0, 382.0 - left, 16.0),
                Qt.AlignmentFlag.AlignCenter,
                "5 km",
            ),
        ),
        RESTORE,
    ]


@pytest.mark.parametrize(
    ("canvas_width", "target", "maximum"), [(400, 100.0, 144.0), (1_000, 180.0, 360.0)]
)
def test_scale_bar_length_follows_latitude_zoom_and_canvas_width(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    canvas_width: int,
    target: float,
    maximum: float,
) -> None:
    requests: list[tuple[float, float, float, float]] = []

    def choose(
        latitude: float, zoom: float, *, target_width: float, max_width: float
    ) -> tuple[float, float]:
        requests.append((latitude, zoom, target_width, max_width))
        return 1_000.0, 50.0

    monkeypatch.setattr(widgets, "choose_scale_bar", choose)
    canvas.resize(canvas_width, 300)
    canvas.viewport = Viewport(ProjectedPoint(0.5, 0.25), 2_000.0, canvas_width, 300)

    record(canvas._draw_scale_bar)

    (request,) = requests
    assert request == pytest.approx((66.51326044311186, 2_000.0, target, maximum))


def test_attribution_belongs_to_the_tile_layer(canvas: MapCanvas) -> None:
    assert record(canvas._draw_attribution).calls == []

    canvas.set_tile_layer_enabled(True)

    assert record(canvas._draw_attribution).calls == [
        SAVE,
        ("setFont", (QFont("Sans Serif", 8),)),
        ("setPen", (QColor(20, 28, 38, 210),)),
        (
            "drawText",
            (
                QRect(0, 0, 392, 292),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
                "Map data (c) OpenStreetMap contributors",
            ),
        ),
        RESTORE,
    ]


def test_tiles_are_drawn_and_missing_or_stale_ones_requested(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing, fresh, stale, retried = (
        TileCoordinate(1, x, y) for x, y in ((0, 0), (1, 0), (0, 1), (1, 1))
    )
    pixmap = QPixmap(4, 2)
    requested: list[TileCoordinate] = []
    views: list[Viewport] = []

    def visible(viewport: Viewport) -> tuple[TileCoordinate, ...]:
        views.append(viewport)
        return missing, fresh, stale, retried

    monkeypatch.setattr(widgets, "visible_tiles", visible)
    monkeypatch.setattr(canvas, "_request_tile", requested.append)
    monkeypatch.setattr(
        canvas, "_tile_pixmap", lambda tile: None if tile == missing else pixmap
    )
    monkeypatch.setattr(
        canvas.tile_cache, "is_cached_tile_fresh", lambda tile: tile == fresh
    )
    canvas.tile_refresh_attempted[retried] = None

    assert record(canvas._draw_tiles).calls == []

    canvas.set_tile_layer_enabled(True)
    canvas.set_tile_opacity(40)
    painter = record(canvas._draw_tiles)

    source = QRectF(0.0, 0.0, 4.0, 2.0)
    assert painter.calls == [
        SAVE,
        ("setOpacity", (0.4,)),
        ("drawPixmap", (QRectF(200.0, -350.0, 500.0, 500.0), pixmap, source)),
        ("drawPixmap", (QRectF(-300.0, 150.0, 500.0, 500.0), pixmap, source)),
        ("drawPixmap", (QRectF(200.0, 150.0, 500.0, 500.0), pixmap, source)),
        RESTORE,
    ]
    assert views == [VIEW]
    assert requested == [missing, stale]
    assert list(canvas.tile_refresh_attempted) == [retried, stale]


def painted_tile_values(canvas: MapCanvas, ratio: float, shift: float) -> set[int]:
    """Return the distinct pixels of the tile layer on a transparent image."""
    image = QImage(
        round(canvas.width() * ratio),
        round(canvas.height() * ratio),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    image.setDevicePixelRatio(ratio)
    image.fill(0)
    painter = QPainter(image)
    # As in the paint event, and moved like a canvas inside a scaled window.
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.translate(shift, shift)
    canvas._draw_tiles(painter)
    painter.end()
    bits = image.constBits()
    assert bits is not None
    return set(memoryview(bits.asstring(image.sizeInBytes())).cast("I"))


@pytest.mark.parametrize("shift", [0.0, -0.4])
@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
def test_neighbouring_tiles_leave_no_gap_and_do_not_overlap(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch, ratio: float, shift: float
) -> None:
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor("#c86432"))
    monkeypatch.setattr(canvas, "_tile_pixmap", lambda _: pixmap)
    monkeypatch.setattr(canvas, "_request_tile", lambda _: None)
    canvas.set_tile_layer_enabled(True)
    # Half transparent: a gap is lighter and a double-painted line is darker.
    canvas.set_tile_opacity(50)
    canvas.resize(401, 301)

    seams = []
    for step in range(12):
        zoom = 256.0 * 2.0 ** (4.0 + step * 1.23)
        # The first view has a tile corner in its middle, on half a pixel.
        for offset in (0.0, 0.3, 77.77):
            center = 0.5 + offset / zoom
            canvas.viewport = Viewport(ProjectedPoint(center, center), zoom, 401, 301)
            values = painted_tile_values(canvas, ratio, shift)
            if len(values) != 1 or 0 in values:
                seams.append((zoom, offset))

    assert seams == []


@pytest.mark.parametrize("ratio", [1.0, 1.25, 1.5, 2.0])
def test_snapped_points_stay_within_half_a_physical_pixel(ratio: float) -> None:
    to_device = QTransform(ratio, 0.0, 0.0, ratio, 0.3, -0.7)

    for step in range(200):
        point = ScreenPoint(step * 1.37 - 90.0, 120.0 - step * 0.83)
        snapped = to_device.map(snap_to_device(point, to_device))
        exact = to_device.map(QPointF(point.x, point.y))

        assert snapped.x() == pytest.approx(round(snapped.x()), abs=1e-9)
        assert snapped.y() == pytest.approx(round(snapped.y()), abs=1e-9)
        assert abs(snapped.x() - exact.x()) <= 0.5 + 1e-9
        assert abs(snapped.y() - exact.y()) <= 0.5 + 1e-9


def test_points_between_two_pixels_snap_to_the_right_and_down() -> None:
    snapped = snap_to_device(ScreenPoint(2.5, -1.5), QTransform())

    assert snapped == QPointF(3.0, -1.0)


def test_reading_a_tile_marks_it_as_recently_used(canvas: MapCanvas) -> None:
    first, second = QPixmap(1, 1), QPixmap(1, 1)
    canvas.tile_pixmaps[TILE] = first
    canvas.tile_pixmaps[OTHER_TILE] = second

    assert canvas._tile_pixmap(TILE) is first
    assert list(canvas.tile_pixmaps) == [OTHER_TILE, TILE]


def test_disk_tile_is_decoded_once_and_kept(canvas: MapCanvas) -> None:
    path = canvas.tile_cache.tile_path(TILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(png())

    loaded = canvas._tile_pixmap(TILE)

    assert loaded is not None
    assert (loaded.width(), loaded.height()) == (4, 2)
    path.unlink()
    assert canvas._tile_pixmap(TILE) is loaded
    assert canvas._tile_pixmap(OTHER_TILE) is None


def test_stored_tiles_evict_the_least_recently_stored(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(widgets, "MAX_MEMORY_TILE_PIXMAPS", 2)
    third = TileCoordinate(1, 1, 1)
    for tile in (TILE, OTHER_TILE, TILE):
        canvas._store_tile(tile, png())
    assert list(canvas.tile_pixmaps) == [OTHER_TILE, TILE]

    canvas._store_tile(third, png())
    assert list(canvas.tile_pixmaps) == [TILE, third]


def test_tile_state_is_bounded_by_recency(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(widgets, "MAX_TILE_STATE_ENTRIES", 2)
    entries: OrderedDict[TileCoordinate, None] = OrderedDict()
    third = TileCoordinate(1, 1, 1)
    for tile in (TILE, OTHER_TILE, TILE):
        canvas._remember_tile_state(entries, tile)
    assert list(entries.items()) == [(OTHER_TILE, None), (TILE, None)]

    canvas._remember_tile_state(entries, third)
    assert list(entries) == [TILE, third]


def test_requested_tile_is_fetched_once_and_stored(canvas: MapCanvas) -> None:
    pool = executor(canvas)
    assert pool.options == {"max_workers": 2}

    canvas._request_tile(TILE)
    canvas._request_tile(TILE)
    assert pool.submitted == [(canvas.tile_cache.fetch_tile, TILE)]
    assert canvas.pending_tiles == {TILE}

    pool.futures[0].set_result(png())
    assert list(canvas.tile_pixmaps) == [TILE]
    assert canvas.pending_tiles == set()
    assert not canvas.unusable_tiles


def test_unusable_download_is_discarded_and_never_requested_again(
    canvas: MapCanvas,
) -> None:
    path = canvas.tile_cache.tile_path(TILE)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not an image")
    canvas._request_tile(TILE)
    executor(canvas).futures[0].set_result(b"not an image")

    assert list(canvas.unusable_tiles) == [TILE]
    assert canvas.pending_tiles == set()
    assert not canvas.tile_pixmaps
    assert not path.exists()

    canvas._request_tile(TILE)
    assert len(executor(canvas).submitted) == 1


@pytest.mark.parametrize("error", [None, OSError("offline")])
def test_failed_download_can_be_requested_again(
    canvas: MapCanvas, error: Exception | None
) -> None:
    canvas._request_tile(TILE)
    future = executor(canvas).futures[0]
    if error is None:
        future.set_result(None)
    else:
        future.set_exception(error)

    assert canvas.pending_tiles == set()
    assert not canvas.unusable_tiles
    canvas._request_tile(TILE)
    assert len(executor(canvas).submitted) == 2


def test_shutdown_cancels_queued_tiles_without_waiting(canvas: MapCanvas) -> None:
    canvas.shutdown_tiles()

    assert executor(canvas).shutdowns == [{"wait": False, "cancel_futures": True}]
