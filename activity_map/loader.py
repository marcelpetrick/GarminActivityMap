from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from itertools import chain, islice
from pathlib import Path
from typing import Any

from .dates import parse_date_text
from .geo import continuous_longitudes, haversine_distance_meters
from .models import (
    ActivityTrack,
    LoadReport,
    LoadWarning,
    TrackBounds,
    TrackPoint,
    TrackSegment,
)

COORDINATE_KEY_PAIRS = (
    ("lat", "lon"),
    ("lat", "lng"),
    ("latitude", "longitude"),
    ("positionLat", "positionLong"),
    ("positionLat", "positionLon"),
    ("positionLatitude", "positionLongitude"),
    ("startLatitude", "startLongitude"),
    ("endLatitude", "endLongitude"),
)
LATITUDE_METRIC_KEYS = frozenset({"directLatitude", "enhancedLatitude", "latitude"})
LONGITUDE_METRIC_KEYS = frozenset({"directLongitude", "enhancedLongitude", "longitude"})
SEMICIRCLE_FACTOR = 180.0 / 2**31
MIN_SEMICIRCLE_ABS = 1_000_000.0
TIMESTAMP_KEYS = (
    "timestamp",
    "time",
    "startTimeGMT",
    "startTimeLocal",
    "calendarEventInfo",
)
TIMESTAMP_METRIC_KEYS = frozenset({"directTimestamp", "timestamp", "activityTimestamp"})
ALTITUDE_KEYS = ("altitude", "elevation", "altitudeMeters", "enhancedAltitude")
ALTITUDE_METRIC_KEYS = frozenset(
    {"directElevation", "enhancedElevation", "altitude", "elevation"}
)
DEFAULT_MAX_SEGMENT_SPEED_KMH = 300.0
ACTIVITY_SPEED_LIMITS_KMH = (
    (("swimming",), 25.0),
    (("running", "walking", "hiking"), 50.0),
    (("cycling", "biking"), 160.0),
    (("skiing", "snowboarding"), 200.0),
)
DEFAULT_PROGRESS_BATCH_SIZE = 50
ACTIVITY_CONTROL_FILENAMES = frozenset({"manifest.json", "export-state.json"})
LOCAL_START_KEY = "startTimeLocal"
ACTIVITY_ID_KEYS = ("activityId", "activity_id", "id")
CancellationCheck = Callable[[], bool]
LoadResult = tuple[ActivityTrack | None, LoadWarning | None]


def parser_signature() -> dict[str, object]:
    """Describe every table that decides how a file becomes a track."""
    return {
        "coordinate_key_pairs": COORDINATE_KEY_PAIRS,
        "latitude_metric_keys": sorted(LATITUDE_METRIC_KEYS),
        "longitude_metric_keys": sorted(LONGITUDE_METRIC_KEYS),
        "timestamp_keys": TIMESTAMP_KEYS,
        "timestamp_metric_keys": sorted(TIMESTAMP_METRIC_KEYS),
        "altitude_keys": ALTITUDE_KEYS,
        "altitude_metric_keys": sorted(ALTITUDE_METRIC_KEYS),
        "local_start_key": LOCAL_START_KEY,
        "control_filenames": sorted(ACTIVITY_CONTROL_FILENAMES),
        "max_segment_speed_kmh": DEFAULT_MAX_SEGMENT_SPEED_KMH,
        "activity_speed_limits_kmh": ACTIVITY_SPEED_LIMITS_KMH,
    }


class LoadCancelled(RuntimeError):
    """Raised when an activity-directory load is superseded or stopped."""


def load_directory(
    root: Path,
    max_speed_kmh: float | None = None,
    cancelled: CancellationCheck | None = None,
) -> LoadReport:
    return load_directory_with_workers(
        root, max_speed_kmh, workers=1, cancelled=cancelled
    )


def load_directory_parallel(
    root: Path,
    max_speed_kmh: float | None = None,
    workers: int = 4,
    progress: Callable[[LoadReport, tuple[ActivityTrack, ...]], None] | None = None,
    progress_batch_size: int = DEFAULT_PROGRESS_BATCH_SIZE,
    cancelled: CancellationCheck | None = None,
) -> LoadReport:
    return load_directory_with_workers(
        root,
        max_speed_kmh,
        workers=max(workers, 1),
        progress=progress,
        progress_batch_size=max(progress_batch_size, 1),
        cancelled=cancelled,
    )


def load_directory_with_workers(
    root: Path,
    max_speed_kmh: float | None,
    workers: int,
    progress: Callable[[LoadReport, tuple[ActivityTrack, ...]], None] | None = None,
    progress_batch_size: int = DEFAULT_PROGRESS_BATCH_SIZE,
    cancelled: CancellationCheck | None = None,
) -> LoadReport:
    warnings: list[LoadWarning] = []
    tracks: list[ActivityTrack] = []

    raise_if_cancelled(cancelled)
    if not root.exists():
        return LoadReport(
            root=root,
            files_read=0,
            tracks=(),
            warnings=(LoadWarning(root, "Directory does not exist"),),
        )

    copies = group_copies(activity_files(root))
    files = tuple(chain.from_iterable(copies.values()))
    raise_if_cancelled(cancelled)
    if workers == 1:
        results: Iterator[LoadResult] = (
            load_activity_result(file_path, max_speed_kmh) for file_path in files
        )
        consume_load_results(
            root,
            len(files),
            unique_results(copies, results),
            tracks,
            warnings,
            progress,
            progress_batch_size,
            cancelled,
        )
    else:
        executor = ThreadPoolExecutor(max_workers=workers)
        try:
            results = executor.map(
                load_activity_result_from_work,
                ((file_path, max_speed_kmh) for file_path in files),
            )
            consume_load_results(
                root,
                len(files),
                unique_results(copies, results),
                tracks,
                warnings,
                progress,
                progress_batch_size,
                cancelled,
            )
        except LoadCancelled:
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        except BaseException:
            executor.shutdown(cancel_futures=True)
            raise
        else:
            executor.shutdown()

    return LoadReport(
        root=root,
        files_read=len(files),
        tracks=tuple(tracks),
        warnings=tuple(warnings),
    )


def group_copies(files: Iterable[Path]) -> dict[str, list[Path]]:
    """Bring files with the same name together, in the order of their first one."""
    copies: dict[str, list[Path]] = {}
    for file_path in files:
        copies.setdefault(file_path.stem, []).append(file_path)
    return copies


def unique_results(
    copies: Mapping[str, Sequence[Path]],
    results: Iterator[LoadResult],
) -> Iterator[LoadResult]:
    """Drop repeated activities from results that follow the order of the copies.

    The exporter names a file after its activity, so only such files wait for
    their copies and the one with the most points wins. Published tracks are
    never replaced: for any other file name the first copy wins.
    """
    published: set[str] = set()
    for stem, files in copies.items():
        best: ActivityTrack | None = None
        for track, warning in islice(results, len(files)):
            if track is None or track.export_id is None:
                yield track, warning
            elif track.export_id == stem:
                if best is None or len(track.points) > len(best.points):
                    best = track
            elif track.export_id not in published:
                published.add(track.export_id)
                yield track, None
        if best is not None and stem not in published:
            published.add(stem)
            yield best, None


def consume_load_results(
    root: Path,
    files_read: int,
    results: Iterable[LoadResult],
    tracks: list[ActivityTrack],
    warnings: list[LoadWarning],
    progress: Callable[[LoadReport, tuple[ActivityTrack, ...]], None] | None,
    progress_batch_size: int,
    cancelled: CancellationCheck | None,
) -> None:
    batch: list[ActivityTrack] = []
    raise_if_cancelled(cancelled)
    for track, warning in results:
        if warning is not None:
            warnings.append(warning)
        elif track is not None:
            tracks.append(track)
            batch.append(track)
        if progress is not None and len(batch) >= progress_batch_size:
            progress(
                LoadReport(root, files_read, tuple(tracks), tuple(warnings)),
                tuple(batch),
            )
            batch.clear()
        raise_if_cancelled(cancelled)
    if progress is not None and batch:
        progress(
            LoadReport(root, files_read, tuple(tracks), tuple(warnings)),
            tuple(batch),
        )


def raise_if_cancelled(cancelled: CancellationCheck | None) -> None:
    if cancelled is not None and cancelled():
        raise LoadCancelled("Activity load was cancelled")


def activity_files(root: Path) -> tuple[Path, ...]:
    return tuple(
        file_path
        for file_path in sorted(root.rglob("*.json"))
        if file_path.name not in ACTIVITY_CONTROL_FILENAMES
    )


def load_activity_result_from_work(
    work: tuple[Path, float | None],
) -> LoadResult:
    return load_activity_result(*work)


def load_activity_result(
    file_path: Path,
    max_speed_kmh: float | None,
) -> LoadResult:
    try:
        track = load_activity_file(file_path, max_speed_kmh=max_speed_kmh)
    except OSError as exc:
        return None, LoadWarning(file_path, str(exc), retryable=True)
    except Exception as exc:
        # One unexpected payload must never abort the remaining archive.
        return None, LoadWarning(file_path, str(exc) or type(exc).__name__)
    if track is None:
        return None, LoadWarning(file_path, "No track points found")
    return track, None


def load_activity_file(
    file_path: Path,
    max_speed_kmh: float | None = None,
) -> ActivityTrack | None:
    payload = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("Activity file must contain a JSON object")

    points = tuple(extract_track_points(payload))
    if not points:
        return None

    speed_limit = (
        max_speed_kmh
        if max_speed_kmh is not None
        else activity_speed_limit(find_activity_type(payload))
    )
    segments, validation_messages = validate_segments(points, speed_limit)
    return ActivityTrack(
        activity_id=find_activity_id(payload) or file_path.stem,
        name=find_activity_name(payload) or file_path.stem,
        source_file=file_path,
        points=points,
        segments=segments,
        validation_messages=validation_messages,
        total_distance_meters=sum(
            segment.distance_meters for segment in segments if segment.valid
        ),
        duration_seconds=track_duration_seconds(points),
        bounds=track_bounds(points),
        local_start_date=find_local_start_date(payload),
        export_id=find_export_id(payload),
    )


def extract_track_points(payload: Mapping[str, Any]) -> list[TrackPoint]:
    metric_sources: list[list[TrackPoint]] = []
    polyline_sources: list[list[TrackPoint]] = []

    for container in walk_track_containers(payload):
        polyline = container.get("polyline")
        if isinstance(polyline, Sequence) and not isinstance(polyline, str | bytes):
            points = [point for point in parse_point_sequence(polyline) if point]
            if points:
                polyline_sources.append(deduplicate_adjacent(points))

        points = extract_metric_points(container)
        if points:
            metric_sources.append(deduplicate_adjacent(points))

    points = select_track_source(metric_sources, polyline_sources)
    if not points:
        points = extract_coordinate_dicts(payload)

    return deduplicate_adjacent(points)


def extract_metric_points(container: Mapping[str, Any]) -> list[TrackPoint]:
    descriptors = container.get("metricDescriptors")
    rows = container.get("activityDetailMetrics")
    if not isinstance(descriptors, Sequence) or not isinstance(rows, Sequence):
        return []

    latitude_index = find_metric_index(descriptors, LATITUDE_METRIC_KEYS)
    longitude_index = find_metric_index(descriptors, LONGITUDE_METRIC_KEYS)
    timestamp_index = find_metric_index(descriptors, TIMESTAMP_METRIC_KEYS)
    altitude_index = find_metric_index(descriptors, ALTITUDE_METRIC_KEYS)
    if latitude_index is None or longitude_index is None:
        return []

    points: list[TrackPoint] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        metrics = row.get("metrics")
        if not isinstance(metrics, Sequence):
            continue
        points.extend(
            parse_metric_row(
                metrics,
                latitude_index,
                longitude_index,
                timestamp_index,
                altitude_index,
            )
        )
    return points


def select_track_source(
    metric_sources: Sequence[list[TrackPoint]],
    polyline_sources: Sequence[list[TrackPoint]],
) -> list[TrackPoint]:
    usable_metrics = [source for source in metric_sources if len(source) >= 2]
    candidates = usable_metrics or list(polyline_sources) or list(metric_sources)
    return max(candidates, key=len, default=[])


def extract_coordinate_dicts(payload: Mapping[str, Any]) -> list[TrackPoint]:
    points: list[TrackPoint] = []
    for item in walk_mappings(payload):
        points.extend(parse_coordinate_mappings(item))
    return points


def parse_point_sequence(values: Sequence[Any]) -> Iterator[TrackPoint | None]:
    for item in values:
        if (
            isinstance(item, dict)
            and "lat" in item
            and "lon" in item
            and item.keys().isdisjoint(TIMESTAMP_KEYS)
            and item.keys().isdisjoint(ALTITUDE_KEYS)
        ):
            yield make_point(item["lat"], item["lon"])
        elif isinstance(item, Mapping):
            yield from parse_coordinate_mappings(item)
        elif (
            isinstance(item, Sequence)
            and not isinstance(item, str | bytes)
            and len(item) >= 2
        ):
            yield make_point(item[0], item[1])


def parse_metric_row(
    metrics: Sequence[Any],
    latitude_index: int,
    longitude_index: int,
    timestamp_index: int | None = None,
    altitude_index: int | None = None,
) -> list[TrackPoint]:
    if latitude_index >= len(metrics) or longitude_index >= len(metrics):
        return []
    timestamp = (
        metrics[timestamp_index]
        if timestamp_index is not None and timestamp_index < len(metrics)
        else None
    )
    altitude = (
        metrics[altitude_index]
        if altitude_index is not None and altitude_index < len(metrics)
        else None
    )
    point = make_point(
        metrics[latitude_index],
        metrics[longitude_index],
        timestamp,
        altitude,
    )
    return [] if point is None else [point]


def parse_coordinate_mappings(item: Mapping[str, Any]) -> list[TrackPoint]:
    timestamp = first_value_for_keys(item, TIMESTAMP_KEYS)
    altitude = first_value_for_keys(item, ALTITUDE_KEYS)
    points: list[TrackPoint] = []
    for latitude_key, longitude_key in COORDINATE_KEY_PAIRS:
        if latitude_key not in item or longitude_key not in item:
            continue
        is_endpoint = latitude_key.startswith(("start", "end"))
        point = make_point(
            item[latitude_key],
            item[longitude_key],
            None if is_endpoint else timestamp,
            None if is_endpoint else altitude,
        )
        if point is not None:
            points.append(point)
    return deduplicate_adjacent(points)


def make_point(
    latitude_value: Any,
    longitude_value: Any,
    timestamp_value: Any = None,
    altitude_value: Any = None,
) -> TrackPoint | None:
    latitude = normalize_coordinate(latitude_value, "latitude")
    longitude = normalize_coordinate(longitude_value, "longitude")
    if latitude is None or longitude is None:
        return None
    return TrackPoint(
        latitude=latitude,
        longitude=longitude,
        timestamp=parse_timestamp(timestamp_value),
        altitude_meters=parse_optional_float(altitude_value),
    )


def parse_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except OverflowError, TypeError, ValueError:
        return None
    return parsed if math.isfinite(parsed) else None


def parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, int | float):
        try:
            seconds = float(value)
            if abs(seconds) > 10_000_000_000:
                seconds /= 1_000.0
            return datetime.fromtimestamp(seconds, tz=UTC)
        except OverflowError, OSError, ValueError:
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def validate_segments(
    points: Sequence[TrackPoint],
    max_speed_kmh: float = DEFAULT_MAX_SEGMENT_SPEED_KMH,
) -> tuple[tuple[TrackSegment, ...], tuple[str, ...]]:
    segments: list[TrackSegment] = []
    messages: list[str] = []
    missing_timestamps = 0
    for index, (start, end) in enumerate(zip(points, points[1:], strict=False)):
        distance = haversine_distance_meters(start, end)
        duration: float | None = None
        speed: float | None = None
        valid = True
        reason: str | None = None
        if start.timestamp is None or end.timestamp is None:
            missing_timestamps += 1
        else:
            duration = (end.timestamp - start.timestamp).total_seconds()
            if duration <= 0:
                valid = False
                reason = "timestamps are duplicated or out of order"
            else:
                speed = distance / duration * 3.6
                if speed > max_speed_kmh:
                    valid = False
                    reason = (
                        f"implied speed {speed:.1f} km/h exceeds {max_speed_kmh:g} km/h"
                    )
        if reason is not None:
            messages.append(f"Segment {index}-{index + 1}: {reason}")
        segments.append(
            TrackSegment(
                start_index=index,
                end_index=index + 1,
                distance_meters=distance,
                duration_seconds=duration,
                speed_kmh=speed,
                valid=valid,
                reason=reason,
            )
        )
    if missing_timestamps:
        messages.append(
            f"{missing_timestamps} segment(s) could not be speed-checked "
            "because timestamps are missing"
        )
    return tuple(segments), tuple(messages)


def track_duration_seconds(points: Sequence[TrackPoint]) -> float | None:
    timestamps = [point.timestamp for point in points if point.timestamp is not None]
    if len(timestamps) < 2:
        return None
    duration = (timestamps[-1] - timestamps[0]).total_seconds()
    return duration if duration >= 0 else None


def track_bounds(points: Sequence[TrackPoint]) -> TrackBounds | None:
    if not points:
        return None
    longitudes = continuous_longitudes(points)
    return TrackBounds(
        min_latitude=min(point.latitude for point in points),
        max_latitude=max(point.latitude for point in points),
        min_longitude=min(longitudes),
        max_longitude=max(longitudes),
    )


def normalize_coordinate(value: Any, axis: str) -> float | None:
    try:
        coordinate = float(value)
    except OverflowError, TypeError, ValueError:
        return None

    if not math.isfinite(coordinate):
        return None

    limit = 90.0 if axis == "latitude" else 180.0
    if abs(coordinate) <= limit:
        return coordinate

    semicircle_coordinate = coordinate * SEMICIRCLE_FACTOR
    if abs(coordinate) >= MIN_SEMICIRCLE_ABS and abs(semicircle_coordinate) <= limit:
        return semicircle_coordinate

    return None


def find_metric_index(
    descriptors: Sequence[Any], accepted_keys: frozenset[str]
) -> int | None:
    for descriptor in descriptors:
        if not isinstance(descriptor, Mapping):
            continue
        key = descriptor.get("key") or descriptor.get("metricKey")
        index = descriptor.get("metricsIndex")
        if index is None:
            index = descriptor.get("index")
        if (
            isinstance(key, str)
            and key in accepted_keys
            and isinstance(index, int)
            and not isinstance(index, bool)
            and index >= 0
        ):
            return index
    return None


def find_activity_id(payload: Mapping[str, Any]) -> str | None:
    for container in walk_mappings(payload):
        for key in ACTIVITY_ID_KEYS:
            value = container.get(key)
            if value:
                return str(value)
    return None


def find_export_id(payload: Mapping[str, Any]) -> str | None:
    """Return the id of the activity itself, never one of a nested object."""
    for container in (payload, payload.get("summary"), payload.get("activity")):
        if not isinstance(container, Mapping):
            continue
        for key in ACTIVITY_ID_KEYS:
            value = container.get(key)
            if value and isinstance(value, str | int) and not isinstance(value, bool):
                return str(value)
    return None


def find_activity_name(payload: Mapping[str, Any]) -> str | None:
    for container in walk_mappings(payload):
        for key in ("activityName", "name", "activityTitle"):
            value = container.get(key)
            if value:
                return str(value)
    return None


def find_local_start_date(payload: Mapping[str, Any]) -> date | None:
    """Return the calendar day on which the activity started for the athlete."""
    activity = payload.get("activity")
    containers = (
        payload,
        payload.get("summary"),
        activity,
        activity.get("summaryDTO") if isinstance(activity, Mapping) else None,
    )
    for container in containers:
        if not isinstance(container, Mapping):
            continue
        value = container.get(LOCAL_START_KEY)
        if isinstance(value, str):
            parsed = parse_date_text(value[:10])
            if parsed is not None:
                return parsed
    return None


def find_activity_type(payload: Mapping[str, Any]) -> str | None:
    nested_containers = tuple(
        value
        for key in ("summary", "activity")
        if isinstance((value := payload.get(key)), Mapping)
    )
    for container in (payload, *nested_containers):
        value = container.get("activityType") or container.get("activity_type")
        if isinstance(value, str) and value:
            return value
        if isinstance(value, Mapping):
            for key in ("typeKey", "key", "typeIdKey"):
                nested = value.get(key)
                if isinstance(nested, str) and nested:
                    return nested
    return None


def activity_speed_limit(activity_type: str | None) -> float:
    normalized = (activity_type or "").lower()
    for markers, limit in ACTIVITY_SPEED_LIMITS_KMH:
        if any(marker in normalized for marker in markers):
            return limit
    return DEFAULT_MAX_SEGMENT_SPEED_KMH


def first_value_for_keys(item: Mapping[str, Any], keys: Iterable[str]) -> Any | None:
    for key in keys:
        if key in item:
            return item[key]
    return None


def walk_mappings(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from walk_mappings(child)
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes):
        for child in value:
            yield from walk_mappings(child)


def walk_track_containers(value: Any) -> Iterator[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield value
        for key, child in value.items():
            if key in {"polyline", "metricDescriptors", "activityDetailMetrics"}:
                continue
            yield from walk_track_containers(child)
    elif isinstance(value, Sequence) and not isinstance(value, str | bytes):
        for child in value:
            yield from walk_track_containers(child)


def deduplicate_adjacent(points: Iterable[TrackPoint]) -> list[TrackPoint]:
    deduplicated: list[TrackPoint] = []
    for point in points:
        if deduplicated and deduplicated[-1] == point:
            continue
        deduplicated.append(point)
    return deduplicated
