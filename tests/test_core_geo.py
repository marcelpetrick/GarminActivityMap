from __future__ import annotations

import math
from typing import Any

import pytest

import activity_map.geo as geo
from activity_map.geo import GeoBounds, ProjectedPoint, ScreenPoint, Viewport
from activity_map.models import TrackPoint

# Latitude whose Web Mercator y is exactly a quarter of the world.
QUARTER_LATITUDE = 66.51326044311186
LIMIT_LATITUDE = 85.0511287798066
RADIUS = 6_371_000.0
# At this zoom one kilometre on the equator is one pixel.
KILOMETER_ZOOM = 40_075.016686
VIEWPORT = Viewport(ProjectedPoint(0.5, 0.25), 1_000.0, 800, 600)


def approx(value: float) -> Any:
    """Let approximate values stand in for floats inside expected models."""
    return pytest.approx(value)


def approx_viewport(
    x: float, y: float, zoom: float, width: int, height: int
) -> Viewport:
    center = ProjectedPoint(approx(x), approx(y))
    return Viewport(center, approx(zoom), width, height)


def test_bounds_center() -> None:
    assert GeoBounds(10.0, 20.0, -30.0, 50.0).center == TrackPoint(15.0, 10.0)


def test_screen_and_world_coordinates_are_inverse() -> None:
    world = ProjectedPoint(0.75, 0.5)
    screen = ScreenPoint(650.0, 550.0)

    assert VIEWPORT.world_to_screen(world) == screen
    assert VIEWPORT.screen_to_world(screen) == world


@pytest.mark.parametrize(
    ("delta", "center"),
    [((100.0, -50.0), (0.4, 0.3)), ((900.0, 900.0), (0, 0)), ((-900, -900), (1, 1))],
)
def test_pan_moves_the_center_within_the_world(
    delta: tuple[float, float], center: tuple[float, float]
) -> None:
    assert VIEWPORT.pan(*delta) == approx_viewport(*center, 1_000.0, 800, 600)


def test_zoom_at_keeps_the_anchor() -> None:
    zoomed = VIEWPORT.zoom_at(2.0, ScreenPoint(600.0, 500.0))

    assert zoomed == approx_viewport(0.6, 0.35, 2_000.0, 800, 600)


def test_zoom_at_clamps_zoom_and_center() -> None:
    viewport = Viewport(ProjectedPoint(0.1, 0.9), 1_000.0, 800, 600)

    assert viewport.zoom_at(0.5, ScreenPoint(800.0, 0.0)) == approx_viewport(
        0.0, 1.0, 500.0, 800, 600
    )
    assert VIEWPORT.zoom_at(0.001, ScreenPoint(400.0, 300.0)).zoom == 128.0


@pytest.mark.parametrize(
    ("latitude", "longitude", "x", "y"),
    [
        (0.0, 0.0, 0.5, 0.5),
        (QUARTER_LATITUDE, 90.0, 0.75, 0.25),
        (-QUARTER_LATITUDE, -90.0, 0.25, 0.75),
        (LIMIT_LATITUDE, 180.0, 1.0, 0.0),
        (-LIMIT_LATITUDE, -180.0, 0.0, 1.0),
        (90.0, 270.0, 0.25, 0.0),
        (-90.0, 0.0, 0.5, 1.0),
    ],
)
def test_project_point(latitude: float, longitude: float, x: float, y: float) -> None:
    projected = geo.project_point(TrackPoint(latitude, longitude))

    assert (projected.x, projected.y) == pytest.approx((x, y), abs=1e-9)
    assert 0.0 <= projected.y <= 1.0


@pytest.mark.parametrize(
    ("y", "latitude"),
    [
        (0.25, QUARTER_LATITUDE),
        (0.75, -QUARTER_LATITUDE),
        (0.0, LIMIT_LATITUDE),
        (-1.0, LIMIT_LATITUDE),
        (2.0, -LIMIT_LATITUDE),
    ],
)
def test_latitude_from_projected_y(y: float, latitude: float) -> None:
    assert geo.latitude_from_projected_y(y) == pytest.approx(latitude, rel=1e-12)


def test_ground_distance_grows_with_latitude_up_to_the_projection_limit() -> None:
    half_equator = 20_037_508.343

    assert geo.pixels_for_ground_distance(half_equator, 0.0, 256.0) == pytest.approx(
        128.0
    )
    assert geo.pixels_for_ground_distance(half_equator, 60.0, 256.0) == pytest.approx(
        256.0
    )
    at_limit = geo.pixels_for_ground_distance(1.0, geo.WEB_MERCATOR_LAT_LIMIT, 256.0)
    assert geo.pixels_for_ground_distance(1.0, 90.0, 256.0) == at_limit
    assert geo.pixels_for_ground_distance(1.0, -90.0, 256.0) == at_limit


@pytest.mark.parametrize(
    ("latitude", "target", "maximum", "expected"),
    [
        (0.0, 2.2, 5.1, (2_000.0, 2.0)),
        (0.0, 4.5, 5.1, (5_000.0, 5.0)),
        # The closer five kilometres would be wider than allowed.
        (0.0, 4.5, 4.9, (2_000.0, 2.0)),
        (60.0, 2.2, 5.1, (1_000.0, 2.0)),
        # Nothing fits: the closest distance is cut to the maximum width.
        (0.0, 2.2, 1e-7, (2_000.0, 1e-7)),
        (0.0, 0.05, 0.06, (50.0, 0.05)),
    ],
)
def test_choose_scale_bar(
    latitude: float, target: float, maximum: float, expected: tuple[float, float]
) -> None:
    chosen = geo.choose_scale_bar(latitude, KILOMETER_ZOOM, target, maximum)

    assert chosen == pytest.approx(expected)


@pytest.mark.parametrize(
    ("latitude", "zoom", "label"),
    [
        (0.0, 900 * 0.76 * 400_750.16686, "20 m"),
        (0.0, geo.MAX_ZOOM, "0.5 cm"),
        (70.0, geo.MAX_ZOOM, "0.2 cm"),
    ],
)
def test_scale_bar_is_true_to_its_label_at_deep_zoom(
    latitude: float, zoom: float, label: str
) -> None:
    distance, width = geo.choose_scale_bar(latitude, zoom, 162.0, 324.0)

    assert geo.format_scale_distance(distance) == label
    assert width == geo.pixels_for_ground_distance(distance, latitude, zoom)


def test_scale_bar_may_use_the_whole_maximum_width() -> None:
    width = geo.pixels_for_ground_distance(5_000.0, 0.0, KILOMETER_ZOOM)

    assert geo.choose_scale_bar(0.0, KILOMETER_ZOOM, 9.0, width) == (5_000.0, width)


def test_nice_scale_distances() -> None:
    expected = [
        *(0.001, 0.002, 0.005),
        *(0.01, 0.02, 0.05),
        *(0.1, 0.2, 0.5),
        *(1.0, 2.0, 5.0),
        *(10.0, 20.0, 50.0),
        *(100.0, 200.0, 500.0),
        *(1e3, 2e3, 5e3),
        *(1e4, 2e4, 5e4),
        *(1e5, 2e5, 5e5),
        *(1e6, 2e6, 5e6),
        *(1e7, 2e7, 5e7),
        *(1e8, 2e8, 5e8),
        *(1e9, 2e9, 5e9),
        *(1e10, 2e10, 5e10),
    ]

    assert list(geo.nice_scale_distances_meters()) == pytest.approx(expected)


@pytest.mark.parametrize(
    ("meters", "text"),
    [
        (0.001, "0.1 cm"),
        (0.05, "5 cm"),
        (0.5, "50 cm"),
        (1.0, "1 m"),
        (50.0, "50 m"),
        (100.0, "0.1 km"),
        (9_500.0, "9.5 km"),
        (10_000.0, "10 km"),
        (10_400.0, "10 km"),
        (12_600_000.0, "12,600 km"),
    ],
)
def test_format_scale_distance(meters: float, text: str) -> None:
    assert geo.format_scale_distance(meters) == text


def test_scale_bar_widths_use_latitude_and_maximum() -> None:
    widths = geo.scale_bar_widths_for_distances(
        iter((1_000.0, 2_000.0)), 60.0, KILOMETER_ZOOM, 3.0
    )

    assert widths == (
        (1_000.0, approx(2.0)),
        (2_000.0, 3.0),
    )


@pytest.mark.parametrize(
    ("start", "end", "angle"),
    [
        ((0.0, 10.0), (0.0, 100.0), math.pi / 2),
        ((30.0, 20.0), (60.0, 20.0), math.pi / 6),
        ((-30.0, 20.0), (30.0, 20.0), math.pi / 3),
        # Across the pole.
        ((60.0, 0.0), (60.0, 180.0), math.pi / 3),
        ((60.0, -90.0), (30.0, 90.0), math.pi / 2),
        ((0.0, 0.0), (0.0, 180.0), math.pi),
        ((52.0, 13.0), (52.0, 13.0), 0.0),
    ],
)
def test_haversine_distance(
    start: tuple[float, float], end: tuple[float, float], angle: float
) -> None:
    distance = geo.haversine_distance_meters(TrackPoint(*start), TrackPoint(*end))

    assert distance == pytest.approx(RADIUS * angle, rel=1e-12)


def test_coordinate_bounds_accept_an_iterator() -> None:
    points = [TrackPoint(3.0, -5.0), TrackPoint(-1.0, 8.0), TrackPoint(2.0, 0.0)]

    assert geo.coordinate_bounds(iter(points)) == GeoBounds(-1.0, 3.0, -5.0, 8.0)


@pytest.mark.parametrize(
    ("width", "height", "zoom"), [(800, 500, 500), (300, 900, 300), (100, 900, 128)]
)
def test_world_view_fits_the_smaller_side(width: int, height: int, zoom: int) -> None:
    assert geo.fit_viewport(None, width, height) == Viewport(
        ProjectedPoint(0.5, 0.5), zoom, width, height
    )


@pytest.mark.parametrize(
    ("size", "padding", "zoom"),
    [
        ((1_000, 800), (), 800 * 0.76 / 0.25),
        ((1_000, 800), (0.1,), 800 * 0.8 / 0.25),
        ((800, 1_000), (0.1,), 800 * 0.8 / 0.25),
    ],
)
def test_fit_viewport_to_bounds(
    size: tuple[int, int], padding: tuple[float, ...], zoom: float
) -> None:
    bounds = GeoBounds(0.0, QUARTER_LATITUDE, 0.0, 90.0)

    fitted = geo.fit_viewport(bounds, *size, *padding)

    assert fitted == approx_viewport(0.625, 0.375, zoom, *size)


@pytest.mark.parametrize(
    ("world", "size", "padding", "expected"),
    [
        ((0.2, 0.4, 0.5, 0.6), (1_000, 1_000), (), (0.3, 0.55, 3_800.0)),
        ((0.2, 0.3, 0.4, 0.6), (1_000, 1_000), (0.1,), (0.25, 0.5, 4_000.0)),
        # A single position uses the smallest supported span.
        ((0.5, 0.5, 0.5, 0.5), (500, 1_000), (), (0.5, 0.5, 3.8e8)),
        ((0.5, 0.5, 0.5, 0.5), (1_000, 500), (), (0.5, 0.5, 3.8e8)),
        # Padding never consumes the last pixel.
        ((0.5, 0.501, 0.5, 0.5005), (900, 900), (0.5,), (0.5005, 0.50025, 1_000.0)),
        ((0.5, 0.5005, 0.5, 0.501), (900, 900), (0.5,), (0.50025, 0.5005, 1_000.0)),
        ((1.5, 1.7, -0.7, -0.5), (1_000, 1_000), (), (1.0, 0.0, 3_800.0)),
        ((0.0, 1.0, 0.0, 1.0), (100, 100), (), (0.5, 0.5, 128.0)),
    ],
)
def test_fit_projected_viewport(
    world: tuple[float, float, float, float],
    size: tuple[int, int],
    padding: tuple[float, ...],
    expected: tuple[float, float, float],
) -> None:
    fitted = geo.fit_projected_viewport(*world, *size, *padding)

    assert fitted == approx_viewport(*expected, *size)


@pytest.mark.parametrize(
    ("value", "expected"), [(1.0, 2.0), (2.0, 2.0), (3.0, 3.0), (5.0, 5.0), (6.0, 5.0)]
)
def test_clamp(value: float, expected: float) -> None:
    assert geo.clamp(value, 2.0, 5.0) == expected


def test_world_and_zoom_limits() -> None:
    assert [geo.clamp_world(value) for value in (-0.1, 0.4, 1.1)] == [0.0, 0.4, 1.0]
    assert [geo.clamp_zoom(value) for value in (127.0, 129.0, 2e12)] == [
        128.0,
        129.0,
        1e12,
    ]


@pytest.mark.parametrize(
    ("longitude", "expected"),
    [
        (0.0, 0.0),
        (179.0, 179.0),
        (180.0, 180.0),
        (-180.0, -180.0),
        (181.0, -179.0),
        (-181.0, 179.0),
        (540.0, 180.0),
        (-540.0, -180.0),
    ],
)
def test_normalize_longitude(longitude: float, expected: float) -> None:
    assert geo.normalize_longitude(longitude) == expected
