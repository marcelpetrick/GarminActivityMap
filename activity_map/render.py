from __future__ import annotations

import math
import os
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from datetime import date

from .geo import (
    ProjectedPoint,
    clamp,
    continuous_longitudes,
    haversine_distance_meters,
    project_point,
    whole_world_shifts,
)
from .models import ActivityTrack, TrackPoint


@dataclass(frozen=True, slots=True)
class ProjectedBounds:
    """Projected extent; across the antimeridian `max_x` exceeds 1."""

    min_x: float
    max_x: float
    min_y: float
    max_y: float

    def intersects(self, other: ProjectedBounds) -> bool:
        return not (
            self.max_x < other.min_x
            or self.min_x > other.max_x
            or self.max_y < other.min_y
            or self.min_y > other.max_y
        )


@dataclass(frozen=True, slots=True)
class RenderLevel:
    tolerance_world: float
    segments: tuple[tuple[ProjectedPoint, ...], ...]
    point_count: int


@dataclass(frozen=True, slots=True)
class RenderTrack:
    activity_id: str
    name: str
    segments: tuple[tuple[ProjectedPoint, ...], ...]
    simplified_segments: tuple[tuple[ProjectedPoint, ...], ...]
    marker: ProjectedPoint
    label_anchor: ProjectedPoint | None
    bounds: ProjectedBounds
    levels: tuple[RenderLevel, ...]
    start_date: date | None = None


MAX_CONTINUOUS_SEGMENT_METERS = 5_000.0
# A larger horizontal step is the short way around the antimeridian.
MAX_CONTINUOUS_WORLD_STEP = 0.5
MIN_RENDERED_TRACK_POINTS = 3
MARKER_MAX_ZOOM = 8_000.0
SIMPLIFIED_MAX_ZOOM = 120_000.0
SIMPLIFICATION_TOLERANCE = 0.00002
LOD_TOLERANCES = (0.00008, SIMPLIFICATION_TOLERANCE, 0.000005, 0.000001)


@dataclass(frozen=True, slots=True)
class RenderGeometry:
    polylines: tuple[tuple[ProjectedPoint, ...], ...]
    markers: tuple[ProjectedPoint, ...] = ()


def prepare_tracks(
    tracks: tuple[ActivityTrack, ...],
    max_segment_distance_meters: float = MAX_CONTINUOUS_SEGMENT_METERS,
) -> tuple[RenderTrack, ...]:
    return tuple(
        prepare_track(track, max_segment_distance_meters)
        for track in tracks
        if len(track.points) >= MIN_RENDERED_TRACK_POINTS
    )


def prepare_tracks_parallel(
    tracks: tuple[ActivityTrack, ...],
    max_segment_distance_meters: float = MAX_CONTINUOUS_SEGMENT_METERS,
    workers: int | None = None,
) -> tuple[RenderTrack, ...]:
    eligible = tuple(
        track for track in tracks if len(track.points) >= MIN_RENDERED_TRACK_POINTS
    )
    if not eligible:
        return ()
    worker_count = workers or min(max(os.cpu_count() or 1, 1), 4)
    worker_count = min(max(worker_count, 1), len(eligible))
    if worker_count == 1:
        return prepare_tracks(eligible, max_segment_distance_meters)
    chunk_size = math.ceil(len(eligible) / worker_count)
    chunks = tuple(
        (eligible[start : start + chunk_size], max_segment_distance_meters)
        for start in range(0, len(eligible), chunk_size)
    )
    with ProcessPoolExecutor(max_workers=worker_count) as executor:
        prepared_chunks = executor.map(prepare_track_chunk, chunks)
        return tuple(track for chunk in prepared_chunks for track in chunk)


def prepare_track_chunk(
    work: tuple[tuple[ActivityTrack, ...], float],
) -> tuple[RenderTrack, ...]:
    tracks, max_segment_distance_meters = work
    return tuple(prepare_track(track, max_segment_distance_meters) for track in tracks)


def prepare_track(
    track: ActivityTrack,
    max_segment_distance_meters: float,
) -> RenderTrack:
    segments = split_projected_segments(track, max_segment_distance_meters)
    levels = prepare_levels(segments)
    simplified = next(
        level.segments
        for level in levels
        if level.tolerance_world == SIMPLIFICATION_TOLERANCE
    )
    marker = project_point(mean_position(track.points))
    bounds = projected_bounds(segments)
    if bounds is None:
        bounds = ProjectedBounds(marker.x, marker.x, marker.y, marker.y)
        label_anchor = None
    else:
        label_anchor = ProjectedPoint(bounds.min_x, bounds.max_y)
        if not bounds.min_x <= marker.x <= bounds.max_x:
            # Dropped points can pull the mean across the antimeridian.
            worlds = round((bounds.min_x + bounds.max_x) / 2.0 - marker.x)
            if worlds:
                # Beside the drawn part it could lie beyond the edge of the map.
                x = clamp(marker.x + worlds, bounds.min_x, bounds.max_x)
                marker = ProjectedPoint(x, marker.y)
    return RenderTrack(
        activity_id=track.activity_id,
        name=track.name,
        segments=segments,
        simplified_segments=simplified,
        marker=marker,
        label_anchor=label_anchor,
        bounds=bounds,
        levels=levels,
        start_date=activity_start_date(track),
    )


def mean_position(points: tuple[TrackPoint, ...]) -> TrackPoint:
    # Average across the antimeridian instead of around the globe.
    longitudes = continuous_longitudes(points)
    return TrackPoint(
        latitude=sum(point.latitude for point in points) / len(points),
        longitude=sum(longitudes) / len(points),
    )


def activity_start_date(track: ActivityTrack) -> date | None:
    if track.local_start_date is not None:
        return track.local_start_date
    timestamp = track.start_timestamp
    return None if timestamp is None else timestamp.date()


def geometry_for_zoom(track: RenderTrack, zoom: float) -> RenderGeometry:
    if zoom <= MARKER_MAX_ZOOM:
        return RenderGeometry(polylines=(), markers=(track.marker,))
    if zoom <= SIMPLIFIED_MAX_ZOOM:
        return RenderGeometry(polylines=track.simplified_segments)
    return RenderGeometry(polylines=track.segments)


def simplify_polyline(
    points: tuple[ProjectedPoint, ...],
    tolerance: float,
) -> tuple[ProjectedPoint, ...]:
    if len(points) <= 2:
        return points
    retained_indexes = {0, len(points) - 1}
    pending = [(0, len(points) - 1)]
    while pending:
        start_index, end_index = pending.pop()
        furthest_index, furthest_distance = furthest_point(
            points, start_index, end_index
        )
        if furthest_distance <= tolerance:
            continue
        retained_indexes.add(furthest_index)
        pending.append((start_index, furthest_index))
        pending.append((furthest_index, end_index))
    return tuple(points[index] for index in sorted(retained_indexes))


def furthest_point(
    points: tuple[ProjectedPoint, ...],
    start_index: int,
    end_index: int,
) -> tuple[int, float]:
    """Find the point between two others that is furthest from their segment.

    The distance is measured to the segment and not to the infinite line, so
    the turning point of an out-and-back track counts.
    """
    start_x, start_y = points[start_index].x, points[start_index].y
    delta_x = points[end_index].x - start_x
    delta_y = points[end_index].y - start_y
    length_squared = delta_x * delta_x + delta_y * delta_y
    furthest_index = start_index
    furthest_squared = 0.0
    # Inlined arithmetic: this loop dominates the preparation time.
    for index in range(start_index + 1, end_index):
        point = points[index]
        offset_x = point.x - start_x
        offset_y = point.y - start_y
        projection = offset_x * delta_x + offset_y * delta_y
        if projection >= length_squared:
            offset_x -= delta_x
            offset_y -= delta_y
        elif projection > 0.0:
            ratio = projection / length_squared
            offset_x -= ratio * delta_x
            offset_y -= ratio * delta_y
        distance_squared = offset_x * offset_x + offset_y * offset_y
        if distance_squared > furthest_squared:
            furthest_index = index
            furthest_squared = distance_squared
    return furthest_index, math.sqrt(furthest_squared)


def split_projected_segments(
    track: ActivityTrack,
    max_segment_distance_meters: float,
) -> tuple[tuple[ProjectedPoint, ...], ...]:
    segments: list[tuple[ProjectedPoint, ...]] = []
    current: list[ProjectedPoint] = []
    previous = None
    previous_x = 0.0
    # Whole worlds between the projected points and the continuous line.
    worlds = 0

    validated_segments = len(track.segments) == max(len(track.points) - 1, 0)
    break_end_indexes = (
        {
            segment.end_index
            for segment in track.segments
            if not segment.valid
            or segment.distance_meters > max_segment_distance_meters
        }
        if validated_segments
        else set()
    )
    for index, point in enumerate(track.points):
        projected = project_point(point)
        if previous is not None and (
            index in break_end_indexes
            or (
                not validated_segments
                and haversine_distance_meters(previous, point)
                > max_segment_distance_meters
            )
        ):
            if len(current) >= 2:
                segments.append(tuple(current))
            current = []
            worlds = 0
        elif current and abs(projected.x - previous_x) > MAX_CONTINUOUS_WORLD_STEP:
            worlds += 1 if projected.x < previous_x else -1

        previous_x = projected.x
        if worlds:
            projected = ProjectedPoint(projected.x + worlds, projected.y)
        current.append(projected)
        previous = point

    if len(current) >= 2:
        segments.append(tuple(current))
    return place_segments(tuple(segments))


def place_segments(
    segments: tuple[tuple[ProjectedPoint, ...], ...],
) -> tuple[tuple[ProjectedPoint, ...], ...]:
    """Move segments by whole worlds until they lie closest together.

    The result starts inside the world and runs beyond its right edge when the
    track crosses the antimeridian.
    """
    bounds = projected_bounds(segments)
    if bounds is None or not may_cross_antimeridian(bounds):
        return segments
    in_world = tuple(
        shift_segment(segment, worlds_to_start(segment)) for segment in segments
    )
    shifts = whole_world_shifts(
        [
            (min(point.x for point in segment), max(point.x for point in segment))
            for segment in in_world
        ]
    )
    return tuple(
        shift_segment(segment, shift)
        for segment, shift in zip(in_world, shifts, strict=True)
    )


def worlds_to_start(segment: tuple[ProjectedPoint, ...]) -> int:
    """Return the shift that lets a segment start inside the world."""
    if all(0.0 <= point.x <= 1.0 for point in segment):
        return 0
    return -math.floor(min(point.x for point in segment))


def shift_segment(
    segment: tuple[ProjectedPoint, ...],
    worlds: int,
) -> tuple[ProjectedPoint, ...]:
    if worlds == 0:
        return segment
    return tuple(ProjectedPoint(point.x + worlds, point.y) for point in segment)


def may_cross_antimeridian(bounds: ProjectedBounds) -> bool:
    """Report whether parts of an extent could lie closer across the line."""
    return (
        bounds.min_x < 0.0
        or bounds.max_x > 1.0
        or bounds.max_x - bounds.min_x > MAX_CONTINUOUS_WORLD_STEP
    )


def track_label_anchor(track: RenderTrack) -> ProjectedPoint | None:
    return track.label_anchor


def projected_bounds(
    segments: tuple[tuple[ProjectedPoint, ...], ...],
) -> ProjectedBounds | None:
    points = (point for segment in segments for point in segment)
    first = next(points, None)
    if first is None:
        return None
    min_x = max_x = first.x
    min_y = max_y = first.y
    for point in points:
        min_x = min(min_x, point.x)
        max_x = max(max_x, point.x)
        min_y = min(min_y, point.y)
        max_y = max(max_y, point.y)
    return ProjectedBounds(
        min_x=min_x,
        max_x=max_x,
        min_y=min_y,
        max_y=max_y,
    )


def prepare_levels(
    segments: tuple[tuple[ProjectedPoint, ...], ...],
) -> tuple[RenderLevel, ...]:
    finest_tolerance = min(LOD_TOLERANCES)
    finest_segments = tuple(
        simplify_polyline(segment, finest_tolerance) for segment in segments
    )
    levels: list[RenderLevel] = []
    for tolerance in LOD_TOLERANCES:
        level_segments = (
            finest_segments
            if tolerance == finest_tolerance
            else tuple(
                simplify_polyline(segment, tolerance) for segment in finest_segments
            )
        )
        levels.append(
            RenderLevel(
                tolerance_world=tolerance,
                segments=level_segments,
                point_count=sum(len(segment) for segment in level_segments),
            )
        )
    levels.append(
        RenderLevel(
            tolerance_world=0.0,
            segments=segments,
            point_count=sum(len(segment) for segment in segments),
        )
    )
    return tuple(levels)


def combined_projected_bounds(
    tracks: tuple[RenderTrack, ...],
) -> ProjectedBounds | None:
    if not tracks:
        return None
    bounds = ProjectedBounds(
        min_x=min(track.bounds.min_x for track in tracks),
        max_x=max(track.bounds.max_x for track in tracks),
        min_y=min(track.bounds.min_y for track in tracks),
        max_y=max(track.bounds.max_y for track in tracks),
    )
    if not may_cross_antimeridian(bounds):
        return bounds
    spans = [(track.bounds.min_x, track.bounds.max_x) for track in tracks]
    placed = tuple(zip(spans, whole_world_shifts(spans), strict=True))
    return replace(
        bounds,
        min_x=min(start + shift for (start, _end), shift in placed),
        max_x=max(end + shift for (_start, end), shift in placed),
    )
