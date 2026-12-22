from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from activity_map.models import (
    ActivityTrack,
    LoadReport,
    LoadWarning,
    TrackBounds,
    TrackPoint,
    TrackSegment,
)

SOURCE = Path("a.json")
EARLY = datetime(2026, 6, 22, 8, tzinfo=UTC)
LATE = datetime(2026, 6, 22, 9, tzinfo=UTC)


def test_optional_fields_default_to_unknown() -> None:
    point = TrackPoint(1.0, 2.0)
    segment = TrackSegment(0, 1, 5.0, None, None, True)
    track = ActivityTrack("1", "A", SOURCE, (point,))

    assert (point.timestamp, point.altitude_meters) == (None, None)
    assert segment.reason is None
    assert (track.segments, track.validation_messages) == ((), ())
    assert track.total_distance_meters == 0.0
    assert (track.duration_seconds, track.bounds) == (None, None)
    assert track.local_start_date is None
    assert LoadWarning(SOURCE, "bad").retryable is False


def test_bounds_extent() -> None:
    bounds = TrackBounds(-1.0, 3.0, -10.0, 5.0)

    assert bounds.width == 15.0
    assert bounds.height == 4.0


def test_start_is_the_first_known_timestamp() -> None:
    untimed = TrackPoint(1.0, 2.0)
    points = (untimed, TrackPoint(1.0, 2.0, EARLY), TrackPoint(1.0, 2.0, LATE))

    assert ActivityTrack("1", "A", SOURCE, points).start_timestamp == EARLY
    assert ActivityTrack("1", "A", SOURCE, (untimed,)).start_timestamp is None


def test_report_totals() -> None:
    point = TrackPoint(1.0, 2.0)
    tracks = (
        ActivityTrack("1", "A", SOURCE, (point,), validation_messages=("x", "y")),
        ActivityTrack("2", "B", SOURCE, (point, point), validation_messages=("z",)),
    )
    report = LoadReport(Path("root"), 9, tracks, (LoadWarning(SOURCE, "bad"),))

    assert report.point_count == 3
    assert report.validation_issue_count == 3
    assert report.files_skipped == 1
