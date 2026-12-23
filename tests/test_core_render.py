from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Self

import pytest

import activity_map.render as render
from activity_map.geo import ProjectedPoint, haversine_distance_meters, project_point
from activity_map.models import ActivityTrack, TrackPoint, TrackSegment
from activity_map.render import (
    ProjectedBounds,
    RenderGeometry,
    RenderLevel,
    RenderTrack,
)

Work = tuple[tuple[ActivityTrack, ...], float]


def line(*points: tuple[float, float]) -> tuple[ProjectedPoint, ...]:
    return tuple(ProjectedPoint(x, y) for x, y in points)


def make_track(
    *positions: tuple[float, float], name: str = "a", **extra: Any
) -> ActivityTrack:
    points = tuple(TrackPoint(*position) for position in positions)
    return ActivityTrack(name, f"Name {name}", Path("a.json"), points, **extra)


def equator_track(name: str, *longitudes: float) -> ActivityTrack:
    return make_track(*((0.0, value) for value in longitudes), name=name)


def make_segment(index: int, meters: float, valid: bool = True) -> TrackSegment:
    return TrackSegment(index, index + 1, meters, None, None, valid)


def segment_lengths(track: ActivityTrack, limit: float) -> list[int]:
    return [len(part) for part in render.split_projected_segments(track, limit)]


@pytest.mark.parametrize(
    ("other", "expected"),
    [
        ((0.4, 0.6, 0.4, 0.6), True),
        # Touching edges count as visible.
        ((0.0, 0.2, 0.0, 0.9), True),
        ((0.8, 0.9, 0.0, 0.9), True),
        ((0.0, 0.9, 0.0, 0.3), True),
        ((0.0, 0.9, 0.7, 0.9), True),
        ((0.0, 0.19, 0.0, 0.9), False),
        ((0.81, 0.9, 0.0, 0.9), False),
        ((0.0, 0.9, 0.0, 0.29), False),
        ((0.0, 0.9, 0.71, 0.9), False),
    ],
)
def test_bounds_intersection(
    other: tuple[float, float, float, float], expected: bool
) -> None:
    bounds = ProjectedBounds(0.2, 0.8, 0.3, 0.7)

    assert bounds.intersects(ProjectedBounds(*other)) is expected
    assert ProjectedBounds(*other).intersects(bounds) is expected


def test_prepared_track_is_complete() -> None:
    track = make_track(
        (0.0, 0.0), (0.0, 0.01), (0.0, 0.02), local_start_date=date(2026, 6, 22)
    )
    start, middle, end = (project_point(point) for point in track.points)

    prepared = render.prepare_track(track, 5_000.0)

    assert prepared == RenderTrack(
        activity_id="a",
        name="Name a",
        segments=((start, middle, end),),
        simplified_segments=((start, end),),
        marker=middle,
        label_anchor=start,
        bounds=ProjectedBounds(start.x, end.x, start.y, start.y),
        levels=(
            RenderLevel(0.00008, ((start, end),), 2),
            RenderLevel(0.00002, ((start, end),), 2),
            RenderLevel(0.000005, ((start, end),), 2),
            RenderLevel(0.000001, ((start, end),), 2),
            RenderLevel(0.0, ((start, middle, end),), 3),
        ),
        start_date=date(2026, 6, 22),
    )
    assert render.track_label_anchor(prepared) == start


def test_track_without_connected_points_is_only_a_marker() -> None:
    prepared = render.prepare_track(equator_track("a", 0.0, 10.0, 20.0), 5_000.0)

    marker = project_point(TrackPoint(0.0, 10.0))
    assert prepared.segments == ()
    assert prepared.simplified_segments == ()
    assert prepared.marker == marker
    assert prepared.label_anchor is None
    assert prepared.bounds == ProjectedBounds(marker.x, marker.x, marker.y, marker.y)


def test_simplified_segments_use_the_medium_tolerance() -> None:
    # Bends of 3e-5 and 1e-5 of the world: only the first survives 2e-5.
    track = make_track(
        (0.0, 0.0), (0.0108, 0.01), (0.0, 0.02), (0.0036, 0.03), (0, 0.04)
    )

    prepared = render.prepare_track(track, 5_000.0)

    simplified = {level.tolerance_world: level.segments for level in prepared.levels}
    assert prepared.simplified_segments == simplified[0.00002]
    assert simplified[0.00008] != simplified[0.00002] != simplified[0.000005]


def test_tracks_need_three_points() -> None:
    short = equator_track("short", 0.0, 0.01)
    long = equator_track("long", 0.0, 0.01, 0.02)

    assert [track.activity_id for track in render.prepare_tracks((short, long))] == [
        "long"
    ]


@pytest.mark.parametrize(
    ("limit", "expected"),
    [
        ({}, [2]),
        ({"max_segment_distance_meters": 10_000.0}, [3]),
        ({"max_segment_distance_meters": 1_000.0}, []),
    ],
)
def test_segment_distance_limit_defaults_to_five_kilometers(
    limit: dict[str, Any], expected: list[int]
) -> None:
    # Steps of about 4.4 and 5.6 kilometres.
    tracks = (equator_track("a", 0.0, 0.04, 0.09),)

    for prepared in (
        render.prepare_tracks(tracks, **limit),
        render.prepare_tracks_parallel(tracks, **limit),
    ):
        assert [len(segment) for segment in prepared[0].segments] == expected


class RecordingPool:
    """In-process stand-in for the process pool."""

    created: list[RecordingPool]

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers
        self.chunks: list[Work] = []
        self.created.append(self)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_error: object) -> None:
        return None

    def map(
        self,
        function: Callable[[Work], tuple[RenderTrack, ...]],
        chunks: Iterable[Work],
    ) -> Iterator[tuple[RenderTrack, ...]]:
        self.chunks.extend(chunks)
        return map(function, self.chunks)


@pytest.fixture
def pools(monkeypatch: pytest.MonkeyPatch) -> list[RecordingPool]:
    RecordingPool.created = []
    monkeypatch.setattr(render, "ProcessPoolExecutor", RecordingPool)
    return RecordingPool.created


@pytest.mark.parametrize(
    ("workers", "cpus", "chunk_sizes"),
    [
        (3, 1, [4, 4, 2]),
        (2, 1, [5, 5]),
        (6, 1, [2, 2, 2, 2, 2]),
        (99, 1, [1] * 10),
        (None, 2, [5, 5]),
        (None, 4, [3, 3, 3, 1]),
        (None, 8, [3, 3, 3, 1]),
        (0, 2, [5, 5]),
        (None, 1, []),
        (None, None, []),
        (1, 8, []),
        (-2, 8, []),
    ],
)
def test_parallel_preparation_splits_tracks_into_ordered_chunks(
    monkeypatch: pytest.MonkeyPatch,
    pools: list[RecordingPool],
    workers: int | None,
    cpus: int | None,
    chunk_sizes: list[int],
) -> None:
    monkeypatch.setattr("os.cpu_count", lambda: cpus)
    tracks = tuple(equator_track(str(i), 0.0, 0.01, 0.02 + i / 1e4) for i in range(10))
    short = equator_track("short", 0.0, 0.01)

    prepared = render.prepare_tracks_parallel((short, *tracks), 1_500.0, workers)

    assert prepared == render.prepare_tracks(tracks, 1_500.0)
    chunks = [chunk for pool in pools for chunk in pool.chunks]
    assert [len(chunk) for chunk, _ in chunks] == chunk_sizes
    assert {limit for _, limit in chunks} <= {1_500.0}
    if chunks:
        assert tuple(track for chunk, _ in chunks for track in chunk) == tracks


@pytest.mark.parametrize(
    ("workers", "cpus", "pool_size"), [(3, 1, 3), (99, 1, 10), (None, 8, 4)]
)
def test_pool_size_is_limited_by_tracks_and_processors(
    monkeypatch: pytest.MonkeyPatch,
    pools: list[RecordingPool],
    workers: int | None,
    cpus: int,
    pool_size: int,
) -> None:
    monkeypatch.setattr("os.cpu_count", lambda: cpus)
    tracks = tuple(equator_track(str(i), 0.0, 0.01, 0.02) for i in range(10))

    render.prepare_tracks_parallel(tracks, workers=workers)

    assert [pool.max_workers for pool in pools] == [pool_size]


def test_nothing_to_prepare_starts_no_pool(pools: list[RecordingPool]) -> None:
    assert render.prepare_tracks_parallel((equator_track("a", 0.0),), workers=4) == ()
    assert pools == []


@pytest.mark.parametrize(
    ("longitudes", "expected"),
    [
        ((1.0, 2.0, 6.0), 3.0),
        ((-90.0, 90.0, 90.0), 30.0),
        # A spread above 180 degrees crosses the antimeridian.
        ((-91.0, 90.0, 91.0), 150.0),
        ((-170.0, 0.0, 170.0), 120.0),
    ],
)
def test_mean_position(longitudes: tuple[float, ...], expected: float) -> None:
    points = tuple(
        TrackPoint(latitude, longitude)
        for latitude, longitude in zip((10.0, 20.0, 60.0), longitudes, strict=True)
    )

    assert render.mean_position(points) == TrackPoint(30.0, expected)


def test_start_date_prefers_the_local_day() -> None:
    timed = (TrackPoint(0.0, 0.0, datetime(2026, 6, 21, 23, tzinfo=UTC)),)
    source = Path("a.json")
    local = ActivityTrack("a", "A", source, timed, local_start_date=date(2026, 6, 22))

    assert render.activity_start_date(local) == date(2026, 6, 22)
    utc = ActivityTrack("a", "A", source, timed)
    assert render.activity_start_date(utc) == date(2026, 6, 21)
    assert render.activity_start_date(make_track((0.0, 0.0))) is None


@pytest.mark.parametrize(
    ("zoom", "kind"),
    [
        (8_000.0, "marker"),
        (8_000.5, "simplified"),
        (120_000.0, "simplified"),
        (120_000.5, "detailed"),
    ],
)
def test_geometry_for_zoom(zoom: float, kind: str) -> None:
    track = render.prepare_track(equator_track("a", 0.0, 0.01, 0.02), 5_000.0)

    assert (
        render.geometry_for_zoom(track, zoom)
        == {
            "marker": RenderGeometry((), (track.marker,)),
            "simplified": RenderGeometry(track.simplified_segments, ()),
            "detailed": RenderGeometry(track.segments, ()),
        }[kind]
    )


PEAKS = ((0, 0), (1, 2), (2, 10), (3, 2), (4, 0))


@pytest.mark.parametrize(
    ("points", "tolerance", "retained"),
    [
        ((), 0.0, []),
        (((0, 0), (1, 0)), 9.0, [0, 1]),
        (((0, 0), (1, 0), (2, 0)), 0.0, [0, 2]),
        (((0, 0), (0, 0), (0, 0)), 0.0, [0, 2]),
        # A deviation equal to the tolerance is dropped.
        (((0, 0), (1, 0.25), (2, 0)), 0.25, [0, 2]),
        (((0, 0), (1, 0.25), (2, 0)), 0.2499, [0, 1, 2]),
        # Both sides of the peak are 0.588 away from their chord.
        (PEAKS, 0.5, [0, 1, 2, 3, 4]),
        (PEAKS, 0.6, [0, 2, 4]),
        # The first of two equally distant points is kept.
        (((0, 0), (1, 1), (2, 1), (3, 0)), 0.8, [0, 1, 3]),
        # The turning point lies on the line through both ends, but beyond them.
        (((0, 0), (5, 0), (10, 0), (5, 0), (1, 0)), 0.5, [0, 2, 4]),
        (((1, 0), (5, 0), (10, 0), (5, 0), (0, 0)), 0.5, [0, 2, 4]),
    ],
)
def test_simplify_polyline(
    points: tuple[tuple[float, float], ...], tolerance: float, retained: list[int]
) -> None:
    polyline = line(*points)

    simplified = render.simplify_polyline(polyline, tolerance)

    assert simplified == tuple(polyline[index] for index in retained)


@pytest.mark.parametrize(
    ("point", "start", "end", "expected"),
    [
        ((1, 7), (1, 2), (5, 5), 4.0),
        ((5, 3), (2, 1), (2, 5), 3.0),
        ((3, 7), (1, 2), (5, 2), 5.0),
        # Beyond an end it is the distance to that end.
        ((-2, 6), (1, 2), (5, 2), 5.0),
        ((8, 6), (1, 2), (5, 2), 5.0),
        # Without a direction it is the distance to the position itself.
        ((4, 5), (1, 1), (1, 1), 5.0),
    ],
)
def test_furthest_point_is_measured_to_the_segment(
    point: tuple[float, float],
    start: tuple[float, float],
    end: tuple[float, float],
    expected: float,
) -> None:
    points = line((9, 9), start, start, point, end, (9, 9))

    index, distance = render.furthest_point(points, 1, 4)

    assert index == 3
    assert distance == pytest.approx(expected)


def test_points_on_the_segment_have_no_furthest_point() -> None:
    points = line((1, 2), (3, 2), (5, 2))

    assert render.furthest_point(points, 0, 2) == (0, 0.0)


def test_out_and_back_track_keeps_its_extent_in_every_level() -> None:
    # Ten kilometres out and back, ending ten metres from the start.
    out = [index * 0.001 for index in range(90)]
    track = equator_track("a", *out, *reversed(out[1:]), 0.0001)
    turn = project_point(TrackPoint(0.0, out[-1]))

    levels = render.prepare_track(track, 5_000.0).levels

    assert len(levels) == 5
    for level in levels:
        assert turn in level.segments[0]


@pytest.mark.parametrize(
    ("segments", "expected"),
    [
        ((make_segment(0, 9.0), make_segment(1, 9.0), make_segment(2, 9.0)), [4]),
        ((make_segment(0, 9.0), make_segment(1, 10.0), make_segment(2, 9.0)), [4]),
        ((make_segment(0, 9.0), make_segment(1, 10.1), make_segment(2, 9.0)), [2, 2]),
        ((make_segment(0, 9.0), make_segment(1, 9, False), make_segment(2, 9)), [2, 2]),
        # Isolated points on either side of a gap draw nothing.
        ((make_segment(0, 99.0), make_segment(1, 9.0), make_segment(2, 99.0)), [2]),
        ((make_segment(0, 99.0), make_segment(1, 99.0), make_segment(2, 9.0)), [2]),
    ],
)
def test_split_uses_validated_segments(
    segments: tuple[TrackSegment, ...], expected: list[int]
) -> None:
    track = make_track((0, 0), (0, 1), (0, 2), (0, 3), segments=segments)

    assert segment_lengths(track, 10.0) == expected


def test_split_ignores_segments_that_do_not_match_the_points() -> None:
    track = make_track(
        (0, 0), (0, 0.001), (0, 0.002), segments=(make_segment(0, 9.0, False),)
    )

    assert segment_lengths(track, 5_000.0) == [3]


def test_split_measures_unvalidated_steps() -> None:
    track = equator_track("a", 0.0, 0.01, 0.03, 0.04)
    longest = haversine_distance_meters(track.points[1], track.points[2])

    assert segment_lengths(track, longest) == [4]
    assert segment_lengths(track, math.nextafter(longest, 0.0)) == [2, 2]


@pytest.mark.parametrize(
    ("longitude", "columns"),
    [
        (90.0, (91.0, 90.0, 270.0, 271.0)),
        # Wider than half the world: the short way leads across the antimeridian.
        (91.0, (451.0, 450.0, 271.0, 272.0)),
    ],
)
def test_split_takes_the_short_way_around_the_world(
    longitude: float, columns: tuple[float, ...]
) -> None:
    track = equator_track("a", -89.0, -90.0, longitude, longitude + 1.0)

    segments = render.split_projected_segments(track, math.inf)

    assert [[point.x for point in segment] for segment in segments] == [
        pytest.approx([column / 360.0 for column in columns])
    ]


def test_projected_bounds_cover_every_segment() -> None:
    segments = (line((0.4, 0.5), (0.2, 0.9)), (), line((0.7, 0.1), (0.5, 0.5)))

    assert render.projected_bounds(segments) == ProjectedBounds(0.2, 0.7, 0.1, 0.9)
    assert render.projected_bounds(()) is None
    assert render.projected_bounds(((), ())) is None


def test_levels_drop_bends_below_their_tolerance() -> None:
    bends = (1e-4, 3e-5, 1e-5, 2e-6, 5e-7)
    segments = tuple(line((0, 0), (0.5, bend), (1, 0)) for bend in bends)
    straight = line((0, 0), (1, 0))

    levels = render.prepare_levels(segments)

    assert levels == tuple(
        RenderLevel(
            tolerance,
            (*segments[:kept], *(straight for _ in segments[kept:])),
            10 + kept,
        )
        for tolerance, kept in (
            (0.00008, 1),
            (0.00002, 2),
            (0.000005, 3),
            (0.000001, 4),
            (0.0, 5),
        )
    )


def test_combined_bounds_cover_all_tracks() -> None:
    west = render.prepare_track(make_track((0, 1), (0.01, 1), (0.02, 1.01)), 5_000.0)
    east = render.prepare_track(make_track((5, 3), (5.01, 3), (5.02, 3.01)), 5_000.0)

    for tracks in ((west, east), (east, west)):
        assert render.combined_projected_bounds(tracks) == ProjectedBounds(
            west.bounds.min_x, east.bounds.max_x, east.bounds.min_y, west.bounds.max_y
        )
