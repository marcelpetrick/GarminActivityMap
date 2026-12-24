"""Tracks across longitude 180/-180, from the parsed file to the painted map."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from itertools import pairwise
from pathlib import Path

import pytest
from PyQt6.QtCore import QPointF, Qt, QTimer
from PyQt6.QtGui import QColor, QImage, QMouseEvent, QPixmap
from pytestqt.qtbot import QtBot

from activity_map.geo import (
    GeoBounds,
    ProjectedPoint,
    ScreenPoint,
    Viewport,
    coordinate_bounds,
    fit_projected_viewport,
    fit_viewport,
    project_point,
    range_contains_edge,
    whole_world_shifts,
    widest_gap_middle,
    world_left_edge,
)
from activity_map.loader import track_bounds
from activity_map.loading import load_and_prepare_directory
from activity_map.models import ActivityTrack, TrackPoint
from activity_map.render import (
    ProjectedBounds,
    RenderTrack,
    combined_projected_bounds,
    prepare_tracks,
)
from activity_map.replay import REPLAY_TICK_MILLISECONDS
from activity_map.spatial import visible_tracks, world_left_for_view, world_shift
from activity_map.tiles import TileCoordinate, visible_tiles
from activity_map.widgets import MapCanvas
from tests.gui_helpers import (
    configure_gui_environment,
    drag_canvas,
    mouse_event,
    wheel_canvas,
)

STEP = 0.002
CROSSING = tuple(179.99 + index * STEP for index in range(11))
BEFORE_LINE = tuple(179.96 + index * STEP for index in range(6))
AFTER_LINE = tuple(-179.98 + index * STEP for index in range(6))
TRACK_COLOR = "#ff0000"
TILE_COLOR = "#00ff00"


def activity(name: str, *longitudes: float, latitude: float = -17.0) -> ActivityTrack:
    """A track along a parallel; longitudes beyond 180 are wrapped like GPS data."""
    points = tuple(
        TrackPoint(latitude, value - 360.0 if value > 180.0 else value)
        for value in longitudes
    )
    return ActivityTrack(name, name, Path(f"{name}.json"), points)


def prepared(*tracks: ActivityTrack) -> tuple[RenderTrack, ...]:
    result = prepare_tracks(tracks)
    assert len(result) == len(tracks)
    return result


def merged(*tracks: ActivityTrack) -> ProjectedBounds:
    bounds = combined_projected_bounds(prepared(*tracks))
    assert bounds is not None
    return bounds


def world_x(longitude: float) -> float:
    return (longitude + 180.0) / 360.0


@pytest.fixture
def canvas(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[MapCanvas]:
    configure_gui_environment(monkeypatch, tmp_path)
    monkeypatch.setenv("ACTIVITY_MAP_TILE_CACHE_DIR", str(tmp_path / "tiles"))
    widget = MapCanvas()
    qtbot.addWidget(widget)
    widget.resize(800, 500)
    widget.set_track_color(QColor(TRACK_COLOR))
    widget.set_track_opacity(100)
    yield widget
    widget.shutdown_tiles()


def rendered(canvas: MapCanvas) -> QImage:
    return canvas.render_to_pixmap().toImage()


def track_columns(image: QImage) -> list[int]:
    """Columns with track color in the rows around the vertical center."""
    middle = image.height() // 2
    return [
        column
        for column in range(image.width())
        if any(
            image.pixelColor(column, row).red() > 140
            and image.pixelColor(column, row).green() < 60
            for row in range(middle - 3, middle + 4)
        )
    ]


# Preparation ---------------------------------------------------------------


@pytest.mark.parametrize("direction", [1, -1])
def test_crossing_track_is_one_line_in_every_level(direction: int) -> None:
    track = prepared(activity("a", *CROSSING[::direction]))[0]

    assert [len(segment) for segment in track.segments] == [len(CROSSING)]
    for level in track.levels:
        assert len(level.segments) == 1
        ends = sorted((level.segments[0][0].x, level.segments[0][-1].x))
        assert ends == pytest.approx([world_x(179.99), world_x(180.01)])
    columns = [point.x for point in track.segments[0]]
    steps = [abs(end - start) for start, end in pairwise(columns)]
    assert steps == pytest.approx([STEP / 360.0] * len(steps))


def test_crossing_track_has_its_real_extent() -> None:
    track = prepared(activity("a", *CROSSING))[0]

    assert track.bounds.min_x == pytest.approx(world_x(179.99))
    assert track.bounds.max_x == pytest.approx(world_x(180.01))
    assert track.label_anchor == ProjectedPoint(track.bounds.min_x, track.bounds.max_y)


@pytest.mark.parametrize("last", [180.01, 180.05])
def test_marker_lies_inside_the_track_bounds(last: float) -> None:
    longitudes = (*CROSSING[:4], *(180.0 + index * STEP for index in range(26)))
    selected = [value for value in longitudes if value <= last]

    track = prepared(activity("a", *selected))[0]

    mean = sum(selected) / len(selected)
    assert track.marker.x == pytest.approx(world_x(mean))
    assert track.bounds.min_x <= track.marker.x <= track.bounds.max_x


@pytest.mark.parametrize(
    ("line", "sparse", "marker"),
    [
        ((179.99, 179.992, 179.994), (180.2, 180.4, 180.6, 180.8), 179.994),
        ((180.006, 180.008, 180.01), (179.2, 179.4, 179.6, 179.8), -179.994),
        # Far across the ocean, from either side.
        ((174.8, 174.802, 174.804), (200.0, 215.0, 230.0, 241.0), 174.804),
        ((190.0, 190.002, 190.004), (175.0, 160.0, 145.0, 130.0), -170.0),
    ],
)
def test_marker_stays_at_the_drawn_part_of_the_track(
    line: tuple[float, ...], sparse: tuple[float, ...], marker: float
) -> None:
    # The sparse points lie across the line and are too far apart to be drawn.
    track = prepared(activity("a", *line, *sparse))[0]

    assert len(track.segments) == 1
    assert track.marker.x == pytest.approx(world_x(marker), abs=1e-9)
    assert track.bounds.min_x <= track.marker.x <= track.bounds.max_x


@pytest.mark.parametrize("direction", [1, -1])
def test_marker_beside_the_drawn_part_stays_away_from_the_line(direction: int) -> None:
    longitudes = [10.0, 10.002, 10.004, 20.0, 30.0, 40.0, 50.0]

    track = prepared(activity("a", *(direction * value for value in longitudes)))[0]

    mean = direction * sum(longitudes) / len(longitudes)
    assert track.marker.x == pytest.approx(world_x(mean))
    assert not track.bounds.min_x <= track.marker.x <= track.bounds.max_x


def test_marker_inside_a_line_around_the_globe_stays() -> None:
    longitudes = [float(value) for value in range(-160, 521, 40)]
    points = tuple(
        TrackPoint(0.0, (value + 180.0) % 360.0 - 180.0) for value in longitudes
    )
    track = ActivityTrack("sail", "sail", Path("sail.json"), points)

    render_track = prepare_tracks((track,), 1e9)[0]

    bounds = render_track.bounds
    assert bounds.max_x - bounds.min_x > 1.5
    mean = sum(point.longitude for point in points) / len(points)
    assert render_track.marker.x == pytest.approx(world_x(mean))


def test_recording_gap_on_the_line_keeps_the_extent_tight() -> None:
    # Neither part crosses the line; about ten kilometres between them are missing.
    track = prepared(activity("a", 179.94, 179.95, -179.96, -179.95))[0]

    assert [len(segment) for segment in track.segments] == [2, 2]
    assert track.bounds.min_x == pytest.approx(world_x(179.94))
    assert track.bounds.max_x == pytest.approx(world_x(180.05))


def test_dropped_gps_spikes_do_not_move_later_parts_to_another_world() -> None:
    # The single far points turn once around the globe and are never drawn.
    track = prepared(activity("a", 0.0, 0.01, 120.0, -120.0, 0.02, 0.03))[0]

    assert track.bounds.min_x == world_x(0.0)
    assert track.bounds.max_x == pytest.approx(world_x(0.03))


def test_track_touching_the_line_stays_on_its_side() -> None:
    west = prepared(activity("a", 179.98, 179.99, 180.0))[0]
    east = prepared(activity("a", 180.0, -179.99, -179.98))[0]
    on_line = prepared(activity("a", 180.0, 180.0, 180.0))[0]

    assert (west.bounds.min_x, west.bounds.max_x) == (world_x(179.98), 1.0)
    assert (east.bounds.min_x, east.bounds.max_x) == pytest.approx(
        (0.0, world_x(-179.98))
    )
    assert (on_line.bounds.min_x, on_line.bounds.max_x) == (1.0, 1.0)


def test_crossing_track_is_prepared_like_its_twin_away_from_the_line() -> None:
    crossing = prepared(activity("a", *CROSSING))[0]
    twin = prepared(activity("a", *(value - 90.0 for value in CROSSING)))[0]

    assert [level.point_count for level in crossing.levels] == [
        level.point_count for level in twin.levels
    ]
    assert crossing.bounds.max_x - crossing.bounds.min_x == pytest.approx(
        twin.bounds.max_x - twin.bounds.min_x
    )


# Geographic bounds ---------------------------------------------------------


def test_geographic_bounds_cross_the_line() -> None:
    points = activity("a", *CROSSING).points

    parsed = track_bounds(points)
    generic = coordinate_bounds(points)

    assert parsed is not None and generic is not None
    assert parsed.width == pytest.approx(0.02)
    assert (parsed.min_longitude, parsed.max_longitude) == pytest.approx(
        (179.99, 180.01)
    )
    assert (generic.min_longitude, generic.max_longitude) == (
        parsed.min_longitude,
        parsed.max_longitude,
    )


def test_wide_track_that_does_not_cross_keeps_its_bounds() -> None:
    points = tuple(TrackPoint(0.0, float(value)) for value in range(-100, 101, 10))

    parsed = track_bounds(points)

    assert parsed is not None
    assert (parsed.min_longitude, parsed.max_longitude) == (-100.0, 100.0)


def test_fit_viewport_accepts_bounds_across_the_line() -> None:
    crossing = fit_viewport(GeoBounds(-1.0, 1.0, 179.0, 181.0), 800, 500)
    twin = fit_viewport(GeoBounds(-1.0, 1.0, 89.0, 91.0), 800, 500)

    assert crossing.zoom == pytest.approx(twin.zoom)
    assert crossing.center.x == pytest.approx(1.0)


# World arrangement ---------------------------------------------------------


@pytest.mark.parametrize(
    ("spans", "shifts"),
    [
        (((0.4, 0.5),), (0,)),
        (((0.1, 0.2), (0.8, 0.9)), (1, 0)),
        (((0.8, 0.9), (0.1, 0.2)), (0, 1)),
        (((0.2, 0.3), (0.6, 0.7)), (0, 0)),
        # Two equally narrow arrangements keep the plain one.
        (((0.25, 0.25), (0.75, 0.75)), (0, 0)),
        # The widest gap decides, not the first one.
        (((0.1, 0.2), (0.3, 0.4), (0.9, 0.95)), (1, 1, 0)),
        (((0.0, 0.1), (0.35, 0.5), (0.75, 0.9)), (0, 0, 0)),
        # A long range covers the gap behind a shorter one that starts later.
        (((0.0, 0.7), (0.1, 0.2), (0.8, 0.9)), (0, 0, 0)),
        (((0.95, 1.05), (0.01, 0.02)), (0, 1)),
        # Narrower across the line, but only half a world justifies the change.
        (((0.1, 0.2), (0.55, 0.6), (0.9, 0.95)), (0, 0, 0)),
        (((0.02, 0.03), (0.5, 0.55), (0.98, 1.01)), (1, 0, 0)),
    ],
)
def test_ranges_are_arranged_closest_together(
    spans: tuple[tuple[float, float], ...], shifts: tuple[int, ...]
) -> None:
    assert whole_world_shifts(spans) == shifts


@pytest.mark.parametrize(
    ("span", "edge"),
    [
        ((0.2, 0.9), 0.0),
        ((0.2, 1.0), 0.0),
        ((0.9, 1.1), 0.5),
        ((1.0, 1.2), 0.6),
        ((1.1, 1.3), 0.0),
        # Wider than the world: the range still starts at the edge.
        ((0.2, 1.6), 0.2),
    ],
)
def test_world_edge_is_opposite_of_the_range(
    span: tuple[float, float], edge: float
) -> None:
    assert world_left_edge(*span) == pytest.approx(edge)


def test_track_around_the_globe_stays_one_line() -> None:
    longitudes = [float(value) for value in range(100, 180, 40)]
    longitudes += [-180.0, -140.0, -100.0, -60.0, -20.0, 20.0, 60.0, 100.0, 140.0]
    source = Path("sail.json")
    points = tuple(TrackPoint(0.0, value) for value in longitudes)
    track = ActivityTrack("sail", "sail", source, points)

    segment = prepare_tracks((track,), 1e9)[0].segments[0]

    assert segment[0].x == pytest.approx(world_x(100.0))
    assert segment[-1].x == pytest.approx(world_x(500.0))
    viewport = fit_projected_viewport(segment[0].x, segment[-1].x, 0.5, 0.5, 800, 500)
    assert viewport.world_left == segment[0].x


@pytest.mark.parametrize(
    ("edge", "span", "contained"),
    [
        (0.0, (0.9, 1.1), True),
        (0.0, (0.9, 1.0), False),
        (0.0, (0.0, 0.1), False),
        (0.5, (0.4, 0.6), True),
        (0.5, (0.5, 0.6), False),
        (0.5, (1.4, 1.6), True),
        (0.5, (0.6, 1.4), False),
        (0.5, (0.5, 1.6), True),
    ],
)
def test_edge_inside_a_range(
    edge: float, span: tuple[float, float], contained: bool
) -> None:
    assert range_contains_edge(edge, *span) is contained


@pytest.mark.parametrize(
    ("spans", "middle"),
    [
        (((0.4, 0.6),), 0.0),
        (((0.9, 1.1),), 0.5),
        (((0.1, 0.2), (0.7, 0.8)), 0.45),
        (((0.7, 0.8), (0.1, 0.2)), 0.45),
        (((0.3, 0.4), (0.5, 0.9)), 0.1),
        # A long range covers the gap behind a shorter one that starts later.
        (((0.0, 0.7), (0.1, 0.2)), 0.85),
        (((0.95, 1.25), (0.3, 0.4)), 0.675),
        (((1.1, 1.3),), 0.7),
        (((0.0, 0.5), (0.5, 1.0)), None),
        (((0.2, 1.6),), None),
    ],
)
def test_middle_of_the_widest_gap(
    spans: tuple[tuple[float, float], ...], middle: float | None
) -> None:
    found = widest_gap_middle(spans)

    assert found == (None if middle is None else pytest.approx(middle))


def spanning(min_x: float, max_x: float) -> RenderTrack:
    track = prepared(activity("a", 0.0, STEP, 2 * STEP))[0]
    return replace(track, bounds=ProjectedBounds(min_x, max_x, 0.5, 0.5))


@pytest.mark.parametrize(
    ("center", "world_left", "zoom", "spans", "expected"),
    [
        # Nothing to show and nothing in the way.
        (0.5, 0.3, 1e6, (), 0.3),
        (0.5, 0.0, 1e6, ((0.5, 0.6),), 0.0),
        # A view at the edge of an ordinary world does not move that edge.
        (0.99, 0.0, 1e6, ((0.3, 0.4),), 0.0),
        # The line stays open for a view close to it, but not for a distant one.
        (1.01, 0.5, 1e6, ((0.01, 0.02), (0.3, 0.31), (0.54, 0.55)), 0.425),
        (1.3, 0.5, 1e6, ((0.01, 0.02), (0.3, 0.31), (0.54, 0.55)), 0.0),
        # Hardly any room is left: the edge comes closer to the view.
        (0.48, 0.0, 1e6, ((0.7, 1.29),), 0.495),
        (0.4951, 0.0, 1e6, ((0.7, 1.29),), 0.392),
        # Tracks all around the globe, or all of the world in view.
        (0.5, 0.0, 1e6, ((0.2, 1.3),), 0.0),
        (0.5, 0.0, 400.0, ((0.95, 1.05),), 0.0),
        # The view reaches beyond the line, with and without a track across it.
        (0.99, 0.0, 1600.0, ((0.3, 0.4),), 0.569),
        (0.99, 0.0, 1600.0, (), 0.49),
        (0.8, 0.0, 1000.0, ((0.25, 0.26), (0.99, 1.01)), 0.328),
        # No edge spares all of the view: the map in it and the track stay whole.
        (0.9, 0.0, 1000.0, ((0.25, 0.55), (0.99, 1.01)), 0.13),
    ],
)
def test_world_edge_respects_the_view(
    center: float,
    world_left: float,
    zoom: float,
    spans: tuple[tuple[float, float], ...],
    expected: float,
) -> None:
    view = Viewport(ProjectedPoint(center, 0.5), zoom, 800, 500, world_left)

    edge = world_left_for_view(view, tuple(spanning(*span) for span in spans))

    assert edge == pytest.approx(expected, abs=1e-3)


def test_moving_the_world_edge_keeps_the_place() -> None:
    view = Viewport(ProjectedPoint(0.1, 0.4), 1_000.0, 800, 500)

    moved = view.with_world_left(0.5)

    assert moved == Viewport(ProjectedPoint(1.1, 0.4), 1_000.0, 800, 500, 0.5)
    assert moved.with_world_left(0.0).center.x == pytest.approx(0.1)
    assert view.with_world_left(0.05).center == view.center


# Merging and fitting -------------------------------------------------------


@pytest.mark.parametrize("order", [1, -1])
def test_tracks_on_both_sides_of_the_line_fit_together(order: int) -> None:
    tracks = (activity("w", *BEFORE_LINE), activity("e", *AFTER_LINE))[::order]

    bounds = merged(*tracks)

    assert bounds.min_x == pytest.approx(world_x(179.96))
    assert bounds.max_x == pytest.approx(world_x(180.03))


def test_crossing_track_merges_with_neighbours_on_both_sides() -> None:
    bounds = merged(
        activity("e", *AFTER_LINE),
        activity("x", *CROSSING),
        activity("w", *BEFORE_LINE),
    )

    assert bounds.min_x == pytest.approx(world_x(179.96))
    assert bounds.max_x == pytest.approx(world_x(180.03))


@pytest.mark.parametrize(
    "longitudes",
    [(13.0, 14.0), (-120.0, 10.0), (-118.0, 10.0, 151.0), (-89.0, 90.0)],
)
def test_merged_bounds_stay_plain_when_the_line_is_not_inside(
    longitudes: tuple[float, ...],
) -> None:
    tracks = prepared(
        *(activity(str(x), x, x + STEP, x + 2 * STEP) for x in longitudes)
    )

    bounds = combined_projected_bounds(tracks)

    assert bounds == ProjectedBounds(
        min(track.bounds.min_x for track in tracks),
        max(track.bounds.max_x for track in tracks),
        min(track.bounds.min_y for track in tracks),
        max(track.bounds.max_y for track in tracks),
    )


def test_pacific_archive_fits_the_narrower_side() -> None:
    bounds = merged(
        activity("japan", 140.0, 140.002, 140.004),
        activity("california", -120.0, -119.998, -119.996),
    )

    assert bounds.min_x == pytest.approx(world_x(140.0))
    assert bounds.max_x == pytest.approx(world_x(240.004))


def test_reset_view_fits_a_crossing_track_like_its_twin(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("a", *(value - 90.0 for value in CROSSING)),))
    twin = canvas.viewport

    canvas.set_tracks((activity("a", *CROSSING),))

    assert canvas.viewport.zoom == pytest.approx(twin.zoom)
    middle = canvas.viewport.screen_to_world(ScreenPoint(400.0, 250.0))
    assert middle.x == pytest.approx(1.0)


# Tiles and painting --------------------------------------------------------


@pytest.mark.parametrize(
    "longitudes",
    [
        CROSSING,
        # Entirely on one side, but the line is inside the padding of the view.
        tuple(value + 0.012 for value in CROSSING[:9]),
        tuple(value - 0.008 for value in CROSSING[:9]),
    ],
)
def test_tiles_are_visible_on_both_sides_of_the_line(
    canvas: MapCanvas, longitudes: tuple[float, ...]
) -> None:
    canvas.set_tracks((activity("a", *longitudes),))

    tiles = visible_tiles(canvas.viewport)

    count = 2 ** tiles[0].zoom
    assert {tile.x for tile in tiles} >= {count - 1, count}
    assert {tile.source.x for tile in tiles} >= {count - 1, 0}
    assert all(0 <= tile.source.x < count for tile in tiles)


def test_painted_track_is_continuous_over_tiles_on_both_sides(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    canvas.set_tracks((activity("a", *CROSSING),))
    canvas.set_tile_layer_enabled(True)
    canvas.set_tile_opacity(100)
    looked_up: list[TileCoordinate] = []
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor(TILE_COLOR))

    def tile_pixmap(coordinate: TileCoordinate) -> QPixmap:
        looked_up.append(coordinate)
        return pixmap

    monkeypatch.setattr(canvas, "_tile_pixmap", tile_pixmap)
    monkeypatch.setattr(canvas, "_request_tile", lambda _: None)

    image = rendered(canvas)

    assert canvas.visible_track_count == canvas.path_draw_call_count == 1
    assert canvas.selected_point_count >= 2
    columns = track_columns(image)
    # 12 percent padding on both sides, and no hole at the line in the middle.
    assert columns[0] == pytest.approx(96, abs=3)
    assert columns[-1] == pytest.approx(704, abs=3)
    assert columns == list(range(columns[0], columns[-1] + 1))
    for column in range(0, 800, 20):
        assert image.pixelColor(column, 60) == QColor(TILE_COLOR)
    zoom = looked_up[0].zoom
    assert {0, 2**zoom - 1} <= {tile.x for tile in looked_up}
    assert all(0 <= tile.x < 2**zoom for tile in looked_up)


def test_tracks_on_both_sides_are_painted_and_named(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("e", *AFTER_LINE), activity("w", *BEFORE_LINE)))
    canvas.set_track_names_visible(True)

    columns = track_columns(rendered(canvas))

    assert canvas.visible_track_count == canvas.path_draw_call_count == 2
    # West of the line on the left, east of it on the right, a gap in between.
    assert min(columns) == pytest.approx(96, abs=3)
    assert max(columns) == pytest.approx(704, abs=3)
    assert not [column for column in columns if 200 < column < 500]


def test_markers_of_a_pacific_archive_are_painted_on_both_sides(
    canvas: MapCanvas,
) -> None:
    canvas.set_tracks(
        (
            activity("japan", 140.0, 140.002, 140.004, latitude=0.0),
            activity("california", -120.0, -119.998, -119.996, latitude=0.0),
        )
    )

    columns = track_columns(rendered(canvas))

    assert canvas.visible_track_count == 2
    assert min(columns) == pytest.approx(96, abs=5)
    assert max(columns) == pytest.approx(704, abs=5)


@pytest.mark.parametrize("side", [-1, 1])
def test_culling_works_on_either_side_of_the_line(canvas: MapCanvas, side: int) -> None:
    canvas.set_tracks((activity("e", *AFTER_LINE), activity("w", *BEFORE_LINE)))

    canvas.viewport = canvas.viewport.zoom_at(
        4.0, ScreenPoint(400.0 + side * 400.0, 250.0)
    )
    columns = track_columns(rendered(canvas))

    assert canvas.visible_track_count == 1
    assert columns


def test_dragging_crosses_the_line_without_a_jump(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("a", *CROSSING),))
    fitted = canvas.viewport

    for distance in (300.0, -600.0):
        before = canvas.viewport
        drag_canvas(canvas, QPointF(400.0, 250.0), QPointF(400.0 + distance, 250.0))
        moved = (canvas.viewport.center.x - before.center.x) * fitted.zoom
        assert moved == pytest.approx(-distance)
        assert track_columns(rendered(canvas))


def test_world_edge_moves_away_from_the_fitted_tracks(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("a", *CROSSING),))
    middle = canvas.viewport.center.x

    west = canvas.viewport.pan(1e12, 0.0)
    east = canvas.viewport.pan(-1e12, 0.0)

    assert west.center.x == pytest.approx(middle - 0.5)
    assert east.center.x == pytest.approx(middle + 0.5)
    canvas.resize(700, 500)
    assert canvas.viewport.world_left == west.world_left


def test_new_batch_moves_the_world_edge_without_moving_the_user_view(
    canvas: MapCanvas,
) -> None:
    first, second = activity("e", *AFTER_LINE), activity("w", *BEFORE_LINE)
    canvas.set_tracks((first,))
    canvas.viewport_adjusted_by_user = True
    before = canvas.viewport
    assert before.world_left == 0.0

    canvas.append_prepared_tracks((second,), prepare_tracks((second,)))

    after = canvas.viewport
    assert after.world_left > 0.0
    assert after.zoom == before.zoom
    assert after.center.x == pytest.approx(before.center.x + 1.0)
    assert track_columns(rendered(canvas))


def cover_with_tiles(canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fill the shown world with one color, so that an empty area stands out."""
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor(TILE_COLOR))
    monkeypatch.setattr(canvas, "_tile_pixmap", lambda _: pixmap)
    monkeypatch.setattr(canvas, "_request_tile", lambda _: None)
    canvas.set_tile_layer_enabled(True)
    canvas.set_tile_opacity(100)


def empty_columns(image: QImage) -> list[int]:
    return [
        column
        for column in range(image.width())
        if image.pixelColor(column, 60) != QColor(TILE_COLOR)
    ]


def assert_every_track_can_be_reached(canvas: MapCanvas) -> None:
    view = canvas.viewport
    for index, track in enumerate(canvas.render_tracks):
        # Neither end of the track lies beyond the edge of the world.
        for end in (track.bounds.min_x, track.bounds.max_x):
            target = end + world_shift(track, view)
            moved = view.pan((view.center.x - target) * view.zoom, 0.0)
            assert moved.center.x == pytest.approx(target, abs=1e-9)
            moved = replace(moved, center=ProjectedPoint(target, track.bounds.min_y))
            assert index in visible_tracks(canvas.spatial_index, moved)


@pytest.mark.parametrize(
    ("first", "batch"),
    [
        # Both sides of the line, then the archive becomes worldwide.
        (
            (activity("w", *BEFORE_LINE), activity("e", *AFTER_LINE)),
            (
                activity("berlin", 13.0, 13.002, 13.004),
                activity("york", -74.0, -73.998, -73.996),
            ),
        ),
        # The line is only in the padding of the view, and stays there.
        (
            (activity("a", *(180.001 + index * STEP for index in range(6))),),
            (activity("b", *(180.013 + index * STEP for index in range(6))),),
        ),
        (
            (activity("a", *(179.989 + index * STEP for index in range(6))),),
            (activity("b", *(179.977 + index * STEP for index in range(6))),),
        ),
    ],
)
def test_new_batch_does_not_cut_the_user_view(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    first: tuple[ActivityTrack, ...],
    batch: tuple[ActivityTrack, ...],
) -> None:
    canvas.set_tracks(first)
    cover_with_tiles(canvas, monkeypatch)
    drag_canvas(canvas, QPointF(400.0, 250.0), QPointF(410.0, 250.0))
    before = canvas.viewport
    columns = track_columns(rendered(canvas))
    assert columns and before.world_left > 0.0

    canvas.append_prepared_tracks(batch, prepare_tracks(batch))

    image = rendered(canvas)
    assert canvas.viewport.zoom == before.zoom
    assert set(columns) <= set(track_columns(image))
    assert empty_columns(image) == []
    for distance in (200.0, -400.0):
        center = canvas.viewport.center.x
        drag_canvas(canvas, QPointF(400.0, 250.0), QPointF(400.0 + distance, 250.0))
        moved = (canvas.viewport.center.x - center) * before.zoom
        assert moved == pytest.approx(-distance)
        assert empty_columns(rendered(canvas)) == []
    assert_every_track_can_be_reached(canvas)


def test_new_batch_cuts_neither_the_view_nor_a_new_track(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    crossing = activity("x", *CROSSING)
    canvas.set_tracks((activity("a", 120.0, 120.002, 120.004),))
    cover_with_tiles(canvas, monkeypatch)
    # Exactly where the edge of the world would go for these two tracks.
    canvas.viewport = replace(canvas.viewport, center=ProjectedPoint(0.41668, 0.5))
    canvas.viewport_adjusted_by_user = True

    canvas.append_prepared_tracks((crossing,), prepare_tracks((crossing,)))

    assert canvas.viewport.center.x % 1.0 == pytest.approx(0.41668)
    assert empty_columns(rendered(canvas)) == []
    assert_every_track_can_be_reached(canvas)


def test_new_crossing_track_can_be_reached_from_a_view_of_the_whole_world(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    crossing = activity("x", *CROSSING)
    canvas.set_tracks((activity("a", 13.0, 13.002, 13.004),))
    cover_with_tiles(canvas, monkeypatch)
    canvas.viewport = Viewport(ProjectedPoint(0.5, 0.5), 400.0, 800, 500)
    wheel_canvas(canvas, QPointF(400.0, 250.0), -120)
    before = canvas.viewport

    canvas.append_prepared_tracks((crossing,), prepare_tracks((crossing,)))

    assert canvas.viewport == before
    line = project_point(crossing.points[5])
    # A power of two, so that the tiles meet between two pixels.
    zoom = 2.0**23
    canvas.viewport = replace(before, center=ProjectedPoint(1.0, line.y), zoom=zoom)
    for _ in range(2):
        drag_canvas(canvas, QPointF(400.0, 250.0), QPointF(100.0, 250.0))
    assert canvas.viewport.center.x == pytest.approx(1.0 + 600.0 / zoom, abs=1e-9)
    assert empty_columns(rendered(canvas)) == []
    assert_every_track_can_be_reached(canvas)


BERLIN = activity("berlin", 13.0, 13.002, 13.004)
ALASKA = activity("alaska", -140.0, -139.998, -139.996)
WHOLE_WORLD = Viewport(ProjectedPoint(0.5, 0.5), 400.0, 800, 500)
# In a view of the whole world the line is 200 pixels right of the center.
NEAR_LINE = QPointF(590.0, 250.0)
ARCHIVES = [
    (),
    (BERLIN,),
    (BERLIN, activity("x", *CROSSING, latitude=0.0)),
    (BERLIN, ALASKA, activity("x", *CROSSING, latitude=0.0)),
]


def show_whole_world(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    tracks: tuple[ActivityTrack, ...],
) -> None:
    """Load tracks into a view of the whole world, which keeps its edge."""
    cover_with_tiles(canvas, monkeypatch)
    rendered(canvas)
    canvas.viewport = WHOLE_WORLD
    canvas.viewport_adjusted_by_user = True
    canvas.append_prepared_tracks(tracks, prepare_tracks(tracks))
    assert canvas.viewport == WHOLE_WORLD


def zoom_and_settle(
    canvas: MapCanvas, qtbot: QtBot, position: QPointF, steps: int
) -> None:
    for _ in range(abs(steps)):
        wheel_canvas(canvas, position, 120 if steps > 0 else -120)
    qtbot.waitUntil(lambda: canvas._gesture_pixmap is None)


def blank_columns(image: QImage) -> list[int]:
    """Columns of areas without tiles; a single one is where two tiles meet."""
    empty = [image.pixelColor(x, 60).green() < 128 for x in range(image.width())]
    return [
        column for column, (left, right) in enumerate(pairwise(empty)) if left and right
    ]


def place_at(canvas: MapCanvas, position: QPointF) -> float:
    return canvas.viewport.screen_to_world(ScreenPoint(position.x(), 0.0)).x % 1.0


@pytest.mark.parametrize("tracks", ARCHIVES)
@pytest.mark.parametrize("steps", [5, 8, 11])
def test_zooming_in_from_the_whole_world_shows_both_sides_of_the_line(
    canvas: MapCanvas,
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    tracks: tuple[ActivityTrack, ...],
    steps: int,
) -> None:
    show_whole_world(canvas, monkeypatch, tracks)
    place = place_at(canvas, NEAR_LINE)

    zoom_and_settle(canvas, qtbot, NEAR_LINE, steps)

    assert blank_columns(rendered(canvas)) == []
    assert place_at(canvas, NEAR_LINE) == pytest.approx(place)
    assert canvas.viewport.zoom == pytest.approx(400.0 * 1.18**steps)


def test_zooming_in_requests_tiles_and_paints_the_track_beyond_the_line(
    canvas: MapCanvas, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    show_whole_world(canvas, monkeypatch, (BERLIN, activity("x", *CROSSING)))
    line = project_point(TrackPoint(-17.0, 180.0))
    canvas.viewport = replace(canvas.viewport, center=ProjectedPoint(0.5, line.y))
    requested: list[TileCoordinate] = []
    monkeypatch.setattr(canvas, "_tile_pixmap", lambda _: None)
    monkeypatch.setattr(canvas, "_request_tile", requested.append)

    zoom_and_settle(canvas, qtbot, QPointF(599.99, 250.0), 52)
    requested.clear()
    columns = track_columns(rendered(canvas))

    count = 2 ** requested[0].zoom
    assert {count - 1, 0} <= {tile.x for tile in requested}
    # The track spans 0.02 degrees and is centered on the line.
    middle = canvas.viewport.world_to_screen(ProjectedPoint(1.0, 0.0)).x
    half = canvas.viewport.zoom * 0.01 / 360.0
    assert half > 50.0
    assert columns[0] == pytest.approx(middle - half, abs=3)
    assert columns[-1] == pytest.approx(middle + half, abs=3)


@pytest.mark.parametrize("tracks", ARCHIVES)
def test_zooming_out_again_neither_jumps_nor_leaves_a_blank_area(
    canvas: MapCanvas,
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    tracks: tuple[ActivityTrack, ...],
) -> None:
    show_whole_world(canvas, monkeypatch, tracks)
    place = place_at(canvas, NEAR_LINE)
    zoom_and_settle(canvas, qtbot, NEAR_LINE, 12)

    for _ in range(12):
        zoom_and_settle(canvas, qtbot, NEAR_LINE, -1)

        assert place_at(canvas, NEAR_LINE) == pytest.approx(place)
        if canvas.viewport.zoom > canvas.width():
            assert blank_columns(rendered(canvas)) == []

    # The world is as wide as before and still in one piece.
    assert canvas.viewport.zoom == pytest.approx(400.0)
    assert len(blank_columns(rendered(canvas))) == pytest.approx(400, abs=2)


def test_world_edge_waits_for_the_end_of_a_zoom_gesture(
    canvas: MapCanvas, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    show_whole_world(canvas, monkeypatch, ARCHIVES[2])
    wheel_canvas(canvas, NEAR_LINE, 120)
    picture = canvas._gesture_pixmap

    for _ in range(8):
        wheel_canvas(canvas, NEAR_LINE, 120)
        # The cached picture is reused, so that no step paints the whole map.
        assert canvas._gesture_pixmap is picture
        assert canvas.viewport.world_left == 0.0

    qtbot.waitUntil(lambda: canvas._gesture_pixmap is None)
    assert canvas.viewport.world_left > 0.0


@pytest.mark.parametrize(
    "interrupt",
    [
        lambda canvas: canvas.set_replay_cutoff(date(2024, 1, 1)),
        lambda canvas: canvas.set_track_opacity(50),
        lambda canvas: canvas.set_track_color(QColor(TRACK_COLOR)),
        lambda canvas: canvas.set_track_names_visible(True),
        lambda canvas: canvas.set_tile_layer_enabled(True),
        lambda canvas: canvas.set_tile_opacity(100),
    ],
    ids=["replay", "track opacity", "color", "names", "tiles", "tile opacity"],
)
def test_change_right_after_zooming_in_keeps_both_sides_of_the_line(
    canvas: MapCanvas,
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    interrupt: Callable[[MapCanvas], None],
) -> None:
    show_whole_world(canvas, monkeypatch, ARCHIVES[2])
    place = place_at(canvas, NEAR_LINE)
    for _ in range(8):
        wheel_canvas(canvas, NEAR_LINE, 120)

    interrupt(canvas)

    # The change is painted at once instead of the cached picture.
    assert canvas._gesture_pixmap is None
    qtbot.waitUntil(lambda: canvas.viewport.world_left > 0.0, timeout=1_000)
    assert blank_columns(rendered(canvas)) == []
    assert place_at(canvas, NEAR_LINE) == pytest.approx(place)
    assert canvas.viewport.zoom == pytest.approx(400.0 * 1.18**8)


def test_zooming_in_while_replay_ticks_arrive_shows_both_sides_of_the_line(
    canvas: MapCanvas, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    show_whole_world(canvas, monkeypatch, ARCHIVES[2])
    place = place_at(canvas, NEAR_LINE)
    replay = QTimer(canvas)
    replay.timeout.connect(lambda: canvas.set_replay_cutoff(date(2024, 1, 1)))
    replay.start(REPLAY_TICK_MILLISECONDS)
    checks: list[float] = []

    def counted(view: Viewport, tracks: tuple[RenderTrack, ...]) -> float:
        checks.append(view.zoom)
        return world_left_for_view(view, tracks)

    monkeypatch.setattr("activity_map.widgets.world_left_for_view", counted)
    for _ in range(8):
        wheel_canvas(canvas, NEAR_LINE, 120)
        # A tick between two steps neither checks the edge nor cancels the check.
        canvas.set_replay_cutoff(date(2024, 1, 1))
        rendered(canvas)
    assert checks == []

    qtbot.waitUntil(lambda: canvas.viewport.world_left > 0.0, timeout=1_000)
    qtbot.wait(3 * REPLAY_TICK_MILLISECONDS)

    # The replay is still running, but only the end of the zoom was checked.
    assert replay.isActive()
    assert checks == pytest.approx([400.0 * 1.18**8])
    assert blank_columns(rendered(canvas)) == []
    assert place_at(canvas, NEAR_LINE) == pytest.approx(place)


@pytest.mark.parametrize(
    "replace_view",
    [
        lambda canvas: canvas.reset_view(),
        lambda canvas: canvas.set_date_filter(None, None),
        lambda canvas: canvas.set_tracks(ARCHIVES[3]),
        lambda canvas: canvas.resize(900, 500),
    ],
    ids=["reset", "date filter", "new data", "resize"],
)
def test_new_view_right_after_zooming_is_final(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    replace_view: Callable[[MapCanvas], None],
) -> None:
    show_whole_world(canvas, monkeypatch, ARCHIVES[2])
    for _ in range(8):
        wheel_canvas(canvas, NEAR_LINE, 120)

    replace_view(canvas)
    rendered(canvas)

    # The edge is already checked for this view, so nothing is left to do.
    assert not canvas._gesture_timer.isActive()
    assert canvas._gesture_pixmap is None
    view = canvas.viewport
    canvas.settle_gesture()
    assert canvas.viewport == view


@pytest.mark.parametrize("tracks", ARCHIVES)
def test_resizing_shows_both_sides_of_the_line(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    tracks: tuple[ActivityTrack, ...],
) -> None:
    canvas.resize(1200, 500)
    show_whole_world(canvas, monkeypatch, tracks)
    # Wider than the world in the large window, but not in the small one.
    canvas.viewport = Viewport(ProjectedPoint(0.8, 0.5), 1_000.0, 1200, 500)

    canvas.resize(800, 500)

    assert blank_columns(rendered(canvas)) == []
    assert canvas.viewport.center.x % 1.0 == pytest.approx(0.8)


@pytest.mark.parametrize("longitudes", [(-175.0, -30.0), (30.0, 175.0)])
def test_fitted_view_shows_both_sides_of_the_line(
    canvas: MapCanvas,
    monkeypatch: pytest.MonkeyPatch,
    longitudes: tuple[float, float],
) -> None:
    cover_with_tiles(canvas, monkeypatch)
    # The first picture delivers the resize event, which checks the edge too.
    rendered(canvas)

    canvas.set_tracks(
        tuple(
            activity(str(value), value, value + 0.002, value + 0.004)
            for value in longitudes
        )
    )

    assert len(canvas.render_tracks) == 2
    assert not canvas.viewport_adjusted_by_user
    assert blank_columns(rendered(canvas)) == []
    assert_every_track_can_be_reached(canvas)


def test_dragging_to_the_line_shows_the_other_side_on_release(
    canvas: MapCanvas, monkeypatch: pytest.MonkeyPatch
) -> None:
    show_whole_world(canvas, monkeypatch, (BERLIN,))
    canvas.viewport = replace(WHOLE_WORLD, zoom=2_000.0)

    drag_canvas(canvas, QPointF(700.0, 250.0), QPointF(-200.0, 250.0))

    assert canvas.viewport.center.x % 1.0 == pytest.approx(0.95)
    assert blank_columns(rendered(canvas)) == []


def test_replay_after_zooming_in_paints_markers_on_both_sides_of_the_line(
    canvas: MapCanvas, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch
) -> None:
    west = replace(
        activity("w", 170.0, 170.002, 170.004, latitude=0.0),
        local_start_date=date(2024, 1, 1),
    )
    east = replace(
        activity("e", -170.0, -169.998, -169.996, latitude=0.0),
        local_start_date=date(2024, 2, 1),
    )
    show_whole_world(canvas, monkeypatch, (BERLIN, west, east))
    zoom_and_settle(canvas, qtbot, NEAR_LINE, 6)
    line = canvas.viewport.world_to_screen(ProjectedPoint(1.0, 0.0)).x
    offset = canvas.viewport.zoom * 10.0 / 360.0

    canvas.set_replay_cutoff(date(2024, 1, 15))
    first = track_columns(rendered(canvas))
    canvas.set_replay_cutoff(date(2024, 2, 15))
    both = track_columns(rendered(canvas))

    assert first[0] == both[0] == pytest.approx(line - offset, abs=5)
    assert first[-1] == pytest.approx(line - offset, abs=5)
    assert both[-1] == pytest.approx(line + offset, abs=5)


@pytest.mark.parametrize("tracks", ARCHIVES)
def test_press_after_zooming_in_does_not_change_the_picture(
    canvas: MapCanvas,
    qtbot: QtBot,
    monkeypatch: pytest.MonkeyPatch,
    tracks: tuple[ActivityTrack, ...],
) -> None:
    show_whole_world(canvas, monkeypatch, tracks)
    zoom_and_settle(canvas, qtbot, NEAR_LINE, 8)
    before = rendered(canvas)

    canvas.mousePressEvent(
        mouse_event(
            QMouseEvent.Type.MouseButtonPress,
            NEAR_LINE,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )

    assert rendered(canvas) == before


@pytest.mark.parametrize(
    ("longitudes", "neighbour", "column"),
    [
        ((179.99, 179.992, 179.994, 180.2, 180.4, 180.6, 180.8), -120.0, 96),
        ((180.006, 180.008, 180.01, 179.2, 179.4, 179.6, 179.8), 140.0, 704),
    ],
)
def test_marker_of_a_track_with_dropped_points_is_painted(
    canvas: MapCanvas, longitudes: tuple[float, ...], neighbour: float, column: int
) -> None:
    other = activity("b", neighbour, neighbour + STEP, neighbour + 2 * STEP)
    canvas.set_tracks((activity("a", *longitudes), other))

    columns = track_columns(rendered(canvas))

    assert canvas.visible_track_count == 2
    assert [value for value in columns if abs(value - column) <= 10]


@pytest.mark.parametrize(
    ("longitudes", "column"),
    [
        ((174.8, 174.802, 174.804, 200.0, 215.0, 230.0, 241.0), 691),
        ((190.0, 190.002, 190.004, 175.0, 160.0, 145.0, 130.0), 117),
    ],
)
def test_marker_is_painted_inside_a_view_of_the_whole_world(
    canvas: MapCanvas, longitudes: tuple[float, ...], column: int
) -> None:
    canvas.set_tracks((activity("a", *longitudes, latitude=0.0),))
    # The world covers the columns from 100 to 700.
    canvas.viewport = Viewport(ProjectedPoint(0.5, 0.5), 600.0, 800, 500)

    columns = track_columns(rendered(canvas))

    assert columns
    assert columns == pytest.approx([column] * len(columns), abs=5)


def with_dropped_points(longitude: float) -> ActivityTrack:
    """A short drawn part, and a marker pulled far away by points that are not."""
    line = (longitude, longitude + STEP, longitude + 2 * STEP)
    sparse = tuple(float(value) for value in range(10, 71, 10))
    return activity("a", *line, *sparse, latitude=0.0)


@pytest.mark.parametrize("longitude", [-110.0, -60.0])
def test_marker_apart_from_its_track_stays_after_zooming_in_and_out(
    canvas: MapCanvas, qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, longitude: float
) -> None:
    show_whole_world(canvas, monkeypatch, (with_dropped_points(longitude),))
    before = track_columns(rendered(canvas))
    assert before

    zoom_and_settle(canvas, qtbot, NEAR_LINE, 8)
    zoom_and_settle(canvas, qtbot, NEAR_LINE, -8)

    # The edge of the world now lies between the drawn part and the marker.
    track = canvas.render_tracks[0]
    assert track.bounds.max_x < canvas.viewport.world_left < track.marker.x
    after = track_columns(rendered(canvas))
    assert after == pytest.approx(before, abs=1)


@pytest.mark.parametrize("world_left", [0.0, 0.4])
def test_marker_is_painted_while_its_drawn_part_is_out_of_view(
    canvas: MapCanvas, world_left: float
) -> None:
    canvas.set_tracks((with_dropped_points(-110.0),))
    track = canvas.render_tracks[0]
    canvas.viewport = Viewport(track.marker, 4_000.0, 800, 500, world_left)

    columns = track_columns(rendered(canvas))

    assert canvas.visible_track_count == 1
    assert columns == pytest.approx([400] * len(columns), abs=4)
    assert columns


def test_marker_out_of_view_does_not_make_a_track_visible(canvas: MapCanvas) -> None:
    canvas.set_tracks((with_dropped_points(-110.0),))
    marker = canvas.render_tracks[0].marker
    at_marker = Viewport(marker, 8_000.0, 800, 500)

    assert visible_tracks(canvas.spatial_index, at_marker) == (0,)
    # Lines replace the markers from here on.
    lines = replace(at_marker, zoom=8_001.0)
    assert visible_tracks(canvas.spatial_index, lines) == ()
    for delta_x, delta_y in ((500.0, 0.0), (-500.0, 0.0), (0.0, 300.0), (0.0, -300.0)):
        beside = at_marker.pan(delta_x, delta_y)
        assert visible_tracks(canvas.spatial_index, beside) == ()


@pytest.mark.parametrize(
    ("world_left", "x", "shown"),
    [
        (0.0, 0.3, 0.3),
        (0.0, 1.25, 0.25),
        # Both ends of the shown world belong to it.
        (0.0, 0.0, 0.0),
        (0.0, 1.0, 1.0),
        (0.5, 0.5, 0.5),
        (0.5, 1.5, 1.5),
        (0.5, 0.25, 1.25),
        (0.5, 1.75, 0.75),
    ],
)
def test_point_has_one_place_in_the_shown_world(
    world_left: float, x: float, shown: float
) -> None:
    view = Viewport(ProjectedPoint(0.9, 0.5), 1_000.0, 800, 500, world_left)

    assert view.in_world(ProjectedPoint(x, 0.25)) == ProjectedPoint(shown, 0.25)


def test_new_batch_without_visible_tracks_keeps_the_view(canvas: MapCanvas) -> None:
    canvas.viewport_adjusted_by_user = True
    before = canvas.viewport

    canvas.append_prepared_tracks((), ())

    assert canvas.viewport == before


def test_background_is_cut_at_the_edges_of_the_moved_world(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("a", *CROSSING),))
    canvas.viewport = replace(canvas.viewport, zoom=400.0)
    canvas.set_tile_layer_enabled(True)
    canvas.set_tile_opacity(100)
    pixmap = QPixmap(8, 8)
    pixmap.fill(QColor(TILE_COLOR))
    for column in (0, 1):
        for row in (0, 1):
            canvas.tile_pixmaps[TileCoordinate(1, column, row)] = pixmap
            canvas.tile_refresh_attempted[TileCoordinate(1, column, row)] = None

    image = rendered(canvas)

    # The world is 400 pixels wide and centered on the line.
    covered = [
        column
        for column in range(800)
        if image.pixelColor(column, 200) == QColor(TILE_COLOR)
    ]
    assert covered[0] == pytest.approx(200, abs=1)
    assert covered[-1] == pytest.approx(599, abs=1)
    # Neither grid lines nor land reach the empty area beside the world.
    for row in range(0, 500, 5):
        colors = {image.pixelColor(column, row).rgba() for column in range(199)}
        assert len(colors) == 1


def test_cached_snapshot_keeps_the_crossing_geometry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("ACTIVITY_MAP_DISABLE_PREPARED_CACHE", raising=False)
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    polyline = [
        {"lat": point.latitude, "lon": point.longitude}
        for point in activity("a", *CROSSING).points
    ]
    (dataset / "a.json").write_text(
        json.dumps({"geoPolylineDTO": {"polyline": polyline}}), encoding="utf-8"
    )

    fresh = load_and_prepare_directory(dataset)
    cached = load_and_prepare_directory(dataset)

    assert cached == fresh
    assert cached.render_tracks[0].bounds.max_x == pytest.approx(world_x(180.01))
    stored = cached.report.tracks[0].bounds
    assert stored is not None
    assert stored.max_longitude == pytest.approx(180.01)
    assert len(list((tmp_path / "cache").glob("*.bin"))) == 1


def test_ordinary_view_is_not_shifted(canvas: MapCanvas) -> None:
    canvas.set_tracks((activity("a", 13.0, 13.002, 13.004, latitude=52.0),))

    assert canvas.viewport.world_left == 0.0
    center = project_point(TrackPoint(52.0, 13.002))
    assert canvas.viewport.center.x == pytest.approx(center.x)
    assert all(tile.source is tile for tile in visible_tiles(canvas.viewport))
