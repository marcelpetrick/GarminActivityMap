from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate

from .models import TrackPoint

WEB_MERCATOR_LAT_LIMIT = 85.05112878
MIN_ZOOM = 128.0
MAX_ZOOM = 1_000_000_000_000.0
EARTH_CIRCUMFERENCE_METERS = 40_075_016.686


@dataclass(frozen=True, slots=True)
class ProjectedPoint:
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class ScreenPoint:
    x: float
    y: float


@dataclass(frozen=True, slots=True)
class GeoBounds:
    """Geographic extent; across the antimeridian the east edge exceeds 180."""

    min_latitude: float
    max_latitude: float
    min_longitude: float
    max_longitude: float

    @property
    def center(self) -> TrackPoint:
        return TrackPoint(
            latitude=(self.min_latitude + self.max_latitude) / 2.0,
            longitude=(self.min_longitude + self.max_longitude) / 2.0,
        )


@dataclass(frozen=True, slots=True)
class Viewport:
    """A view of one world whose left edge lies at the projected x `world_left`.

    The edge is the antimeridian at 0 unless the tracks or the view cross it. Then
    it lies elsewhere on the globe and x keeps growing beyond 1.
    """

    center: ProjectedPoint
    zoom: float
    width: int
    height: int
    world_left: float = 0.0

    def world_to_screen(self, point: ProjectedPoint) -> ScreenPoint:
        return ScreenPoint(
            x=(point.x - self.center.x) * self.zoom + self.width / 2.0,
            y=(point.y - self.center.y) * self.zoom + self.height / 2.0,
        )

    def screen_to_world(self, point: ScreenPoint) -> ProjectedPoint:
        return ProjectedPoint(
            x=(point.x - self.width / 2.0) / self.zoom + self.center.x,
            y=(point.y - self.height / 2.0) / self.zoom + self.center.y,
        )

    def pan(self, delta_x: float, delta_y: float) -> Viewport:
        return replace(
            self,
            center=ProjectedPoint(
                x=self.clamp_x(self.center.x - delta_x / self.zoom),
                y=clamp_world(self.center.y - delta_y / self.zoom),
            ),
        )

    def zoom_at(self, factor: float, anchor: ScreenPoint) -> Viewport:
        new_zoom = clamp_zoom(self.zoom * factor)
        anchor_world = self.screen_to_world(anchor)
        new_center = ProjectedPoint(
            x=anchor_world.x - (anchor.x - self.width / 2.0) / new_zoom,
            y=anchor_world.y - (anchor.y - self.height / 2.0) / new_zoom,
        )
        return replace(
            self,
            center=ProjectedPoint(
                x=self.clamp_x(new_center.x),
                y=clamp_world(new_center.y),
            ),
            zoom=new_zoom,
        )

    def clamp_x(self, x: float) -> float:
        return clamp(x, self.world_left, self.world_left + 1.0)

    def with_world_left(self, world_left: float) -> Viewport:
        """Move the edge of the world and keep showing the same place."""
        turns = math.floor(self.center.x - world_left)
        return replace(self.shifted(turns), world_left=world_left)

    def shifted(self, worlds: int) -> Viewport:
        """Return the view that shows geometry whole worlds further east."""
        return replace(
            self,
            center=ProjectedPoint(self.center.x - worlds, self.center.y),
            world_left=self.world_left - worlds,
        )

    def in_world(self, point: ProjectedPoint) -> ProjectedPoint:
        """Return the place of a point in the shown world, both edges included."""
        if self.world_left <= point.x <= self.world_left + 1.0:
            return point
        worlds = math.floor(point.x - self.world_left)
        return ProjectedPoint(point.x - worlds, point.y)


def project_point(point: TrackPoint) -> ProjectedPoint:
    latitude = clamp(
        point.latitude,
        -WEB_MERCATOR_LAT_LIMIT,
        WEB_MERCATOR_LAT_LIMIT,
    )
    longitude = normalize_longitude(point.longitude)
    latitude_rad = math.radians(latitude)

    x = (longitude + 180.0) / 360.0
    y = (
        1.0 - math.log(math.tan(latitude_rad) + 1.0 / math.cos(latitude_rad)) / math.pi
    ) / 2.0
    return ProjectedPoint(x=clamp_world(x), y=clamp_world(y))


def latitude_from_projected_y(y: float) -> float:
    mercator = math.pi * (1.0 - 2.0 * clamp_world(y))
    return math.degrees(math.atan(math.sinh(mercator)))


def pixels_for_ground_distance(
    meters: float,
    latitude: float,
    zoom: float,
) -> float:
    latitude_rad = math.radians(
        clamp(latitude, -WEB_MERCATOR_LAT_LIMIT, WEB_MERCATOR_LAT_LIMIT)
    )
    meters_per_world = max(EARTH_CIRCUMFERENCE_METERS * math.cos(latitude_rad), 1.0)
    return meters / meters_per_world * zoom


def choose_scale_bar(
    latitude: float,
    zoom: float,
    target_width: float,
    max_width: float,
) -> tuple[float, float]:
    candidates = nice_scale_distances_meters()
    candidate_widths = tuple(
        (
            distance,
            pixels_for_ground_distance(distance, latitude, zoom),
        )
        for distance in candidates
    )
    fitting = [
        (distance, width) for distance, width in candidate_widths if width <= max_width
    ]
    if fitting:
        return min(fitting, key=lambda item: abs(item[1] - target_width))

    distance, width = min(
        candidate_widths,
        key=lambda item: abs(item[1] - target_width),
    )
    return distance, min(width, max_width)


def nice_scale_distances_meters() -> tuple[float, ...]:
    distances: list[float] = []
    # From one millimetre, which still fits the map at the maximum zoom.
    for exponent in range(-6, 8):
        multiplier = 10.0**exponent
        distances.extend(value * multiplier * 1_000.0 for value in (1.0, 2.0, 5.0))
    return tuple(distances)


def format_scale_distance(distance_meters: float) -> str:
    if distance_meters < 1.0:
        return f"{distance_meters * 100.0:g} cm"
    if distance_meters < 100.0:
        return f"{distance_meters:g} m"
    kilometers = distance_meters / 1_000.0
    if kilometers >= 10:
        return f"{kilometers:,.0f} km"
    return f"{kilometers:g} km"


def scale_bar_widths_for_distances(
    distances_meters: Iterable[float],
    latitude: float,
    zoom: float,
    max_width: float,
) -> tuple[tuple[float, float], ...]:
    return tuple(
        (
            distance,
            min(pixels_for_ground_distance(distance, latitude, zoom), max_width),
        )
        for distance in distances_meters
    )


def haversine_distance_meters(start: TrackPoint, end: TrackPoint) -> float:
    start_lat = math.radians(start.latitude)
    end_lat = math.radians(end.latitude)
    delta_lat = end_lat - start_lat
    delta_lon = math.radians(end.longitude - start.longitude)
    haversine = (
        math.sin(delta_lat / 2.0) ** 2
        + math.cos(start_lat) * math.cos(end_lat) * math.sin(delta_lon / 2.0) ** 2
    )
    # Rounding can lift nearly antipodal points just above one.
    haversine = min(haversine, 1.0)
    return (
        6_371_000.0 * 2.0 * math.atan2(math.sqrt(haversine), math.sqrt(1.0 - haversine))
    )


def coordinate_bounds(points: Iterable[TrackPoint]) -> GeoBounds | None:
    point_list = list(points)
    if not point_list:
        return None
    longitudes = continuous_longitudes(point_list)
    return GeoBounds(
        min_latitude=min(point.latitude for point in point_list),
        max_latitude=max(point.latitude for point in point_list),
        min_longitude=min(longitudes),
        max_longitude=max(longitudes),
    )


def continuous_longitudes(points: Sequence[TrackPoint]) -> list[float]:
    """Return longitudes that exceed 180 where that makes their range narrower."""
    longitudes = [point.longitude for point in points]
    spread = max(longitudes) - min(longitudes)
    if spread <= 180.0:
        return longitudes
    eastward = [value + 360.0 if value < 0.0 else value for value in longitudes]
    return eastward if max(eastward) - min(eastward) < spread else longitudes


def whole_world_shifts(spans: Sequence[tuple[float, float]]) -> tuple[int, ...]:
    """Return the shift of each x range that brings all of them closest together.

    The ranges lie on a circle. Their union starts behind the widest gap, and
    every range west of that start moves one world to the east. Nothing moves
    unless a range crosses the antimeridian or the union then fits into half of
    the world, so a worldwide archive keeps the familiar map.
    """
    ordered = sorted(spans)
    ends = [end for _start, end in ordered]
    furthest_from = list(accumulate(reversed(ends), max))[::-1]
    furthest_before = [-math.inf, *accumulate(ends[:-1], max)]
    widths = [
        max(unmoved, moved + 1.0) - start
        for (start, _end), unmoved, moved in zip(
            ordered, furthest_from, furthest_before, strict=True
        )
    ]
    narrowest = min(widths)
    crossing = max(ends) > 1.0
    # The tolerance keeps equally wide arrangements from depending on rounding.
    if narrowest > widths[0] - 1e-9 or not (crossing or narrowest <= 0.5):
        return (0,) * len(spans)
    union_start = ordered[widths.index(narrowest)][0]
    return tuple(int(start < union_start) for start, _end in spans)


def world_left_edge(min_x: float, max_x: float) -> float:
    """Return the left edge of the world that shows an x range in one piece."""
    if not min_x <= 1.0 < max_x:
        return 0.0
    # The far side of the globe, but never inside a range wider than the world.
    return min((min_x + max_x) / 2.0 - 0.5, min_x)


def range_contains_edge(edge: float, start: float, end: float) -> bool:
    """Report whether a world edge would cut an x range, in any world."""
    return edge + math.floor(start - edge) + 1.0 < end


def widest_gap_middle(spans: Iterable[tuple[float, float]]) -> float | None:
    """Return the x in the middle of the widest part of the globe without a range."""
    placed = sorted((start % 1.0, start % 1.0 + end - start) for start, end in spans)
    reached = max(end for _start, end in placed) - 1.0
    gaps = []
    for start, end in placed:
        gaps.append((start - reached, reached))
        reached = max(reached, end)
    width, gap_start = max(gaps)
    # Rounding can leave a tiny gap between ranges that touch.
    return (gap_start + width / 2.0) % 1.0 if width > 1e-9 else None


def fit_viewport(
    bounds: GeoBounds | None,
    width: int,
    height: int,
    padding_ratio: float = 0.12,
) -> Viewport:
    if bounds is None:
        return Viewport(
            center=ProjectedPoint(0.5, 0.5),
            zoom=max(MIN_ZOOM, min(width, height)),
            width=width,
            height=height,
        )

    corners = [
        project_point(TrackPoint(bounds.min_latitude, bounds.min_longitude)),
        project_point(TrackPoint(bounds.max_latitude, bounds.max_longitude)),
    ]
    if bounds.min_longitude <= 180.0 < bounds.max_longitude:
        corners[1] = ProjectedPoint(corners[1].x + 1.0, corners[1].y)
    min_x = min(point.x for point in corners)
    max_x = max(point.x for point in corners)
    min_y = min(point.y for point in corners)
    max_y = max(point.y for point in corners)
    return fit_projected_viewport(
        min_x,
        max_x,
        min_y,
        max_y,
        width,
        height,
        padding_ratio,
    )


def fit_projected_viewport(
    min_x: float,
    max_x: float,
    min_y: float,
    max_y: float,
    width: int,
    height: int,
    padding_ratio: float = 0.12,
) -> Viewport:
    span_x = max(max_x - min_x, 1e-6)
    span_y = max(max_y - min_y, 1e-6)
    padded_width = max(width * (1.0 - padding_ratio * 2.0), 1.0)
    padded_height = max(height * (1.0 - padding_ratio * 2.0), 1.0)

    zoom = clamp_zoom(min(padded_width / span_x, padded_height / span_y))
    center_x = (min_x + max_x) / 2.0
    half_view = width / zoom / 2.0
    if center_x < half_view < 0.25:
        # Show the map on the other side of a line that is this close.
        center_x += 1.0
        max_x = center_x + half_view
        min_x = center_x - half_view
    elif half_view < 0.25 and max_x <= 1.0:
        max_x = max(max_x, center_x + half_view)
    world_left = world_left_edge(min_x, max_x)
    return Viewport(
        center=ProjectedPoint(
            x=clamp(center_x, world_left, world_left + 1.0),
            y=clamp_world((min_y + max_y) / 2.0),
        ),
        zoom=zoom,
        width=width,
        height=height,
        world_left=world_left,
    )


def clamp(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, value))


def clamp_world(value: float) -> float:
    return clamp(value, 0.0, 1.0)


def clamp_zoom(value: float) -> float:
    return clamp(value, MIN_ZOOM, MAX_ZOOM)


def normalize_longitude(longitude: float) -> float:
    normalized = ((longitude + 180.0) % 360.0) - 180.0
    if normalized == -180.0 and longitude > 0:
        return 180.0
    return normalized
