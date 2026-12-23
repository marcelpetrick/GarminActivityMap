"""Value parsing, segment validation and activity metadata of the loader."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import activity_map.loader as loader
from activity_map.models import ActivityTrack, TrackBounds, TrackPoint, TrackSegment

START = datetime(2026, 6, 22, 12, tzinfo=UTC)
# One thousandth of a degree along the equator on the loader's sphere.
STEP_METERS = 6_371_000.0 * math.pi / 180_000.0


def approx(value: float) -> Any:
    """Let approximate values stand in for floats inside expected models."""
    return pytest.approx(value)


def equator_point(step: int, seconds: float | None) -> TrackPoint:
    timestamp = None if seconds is None else START + timedelta(seconds=seconds)
    return TrackPoint(0.0, step / 1_000.0, timestamp)


@pytest.mark.parametrize(
    ("value", "axis", "expected"),
    [
        (90, "latitude", 90.0),
        (-90, "latitude", -90.0),
        (90.001, "latitude", None),
        (-90.001, "latitude", None),
        (180, "longitude", 180.0),
        (-180, "longitude", -180.0),
        (180.001, "longitude", None),
        ("13.4", "longitude", 13.4),
        (999_999, "longitude", None),
        (-999_999, "longitude", None),
        (1_000_000, "longitude", 1_000_000 * 180 / 2**31),
        (-1_000_000, "latitude", -1_000_000 * 180 / 2**31),
        (2**30, "latitude", 90.0),
        (-(2**30), "latitude", -90.0),
        (2**30 + 2**20, "latitude", None),
        (2**30 + 2**20, "longitude", 90.087890625),
        (2**31, "longitude", 180.0),
        (2**31 + 2**20, "longitude", None),
        (10**400, "latitude", None),
        ("inf", "latitude", None),
        ("north", "latitude", None),
        ([], "latitude", None),
    ],
)
def test_normalize_coordinate(value: Any, axis: str, expected: float | None) -> None:
    assert loader.normalize_coordinate(value, axis) == expected


def test_make_point_checks_each_axis_and_parses_the_extras() -> None:
    assert loader.make_point("1", 100) == TrackPoint(1.0, 100.0, None, None)
    assert loader.make_point(1, 2, 0, "7.5") == TrackPoint(
        1.0, 2.0, datetime(1970, 1, 1, tzinfo=UTC), 7.5
    )
    assert loader.make_point(100, 1) is None
    assert loader.make_point(1, 200) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, 0.0),
        ("-42.5", -42.5),
        (None, None),
        (True, None),
        (False, None),
        ("high", None),
        ([], None),
        (10**400, None),
        ("inf", None),
        ("nan", None),
    ],
)
def test_parse_optional_float(value: Any, expected: float | None) -> None:
    assert loader.parse_optional_float(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "1970-01-01T00:00:00+00:00"),
        (1.5, "1970-01-01T00:00:01.500000+00:00"),
        (10_000_000_000, "2286-11-20T17:46:40+00:00"),
        (10_000_000_001, "1970-04-26T17:46:40.001000+00:00"),
        (-10_000_001_000, "1969-09-07T06:13:19+00:00"),
        ("2026-06-22T12:00:00Z", "2026-06-22T12:00:00+00:00"),
        ("  2026-06-22 12:00:00 ", "2026-06-22T12:00:00+00:00"),
        ("2026-06-22T12:00:00+02:00", "2026-06-22T12:00:00+02:00"),
        (datetime(2026, 6, 22), "2026-06-22T00:00:00+00:00"),
        (
            datetime.fromisoformat("2026-06-22T12:00:00+02:00"),
            "2026-06-22T12:00:00+02:00",
        ),
    ],
)
def test_parse_timestamp(value: Any, expected: str) -> None:
    parsed = loader.parse_timestamp(value)

    assert parsed is not None
    assert parsed.isoformat() == expected


@pytest.mark.parametrize(
    "value",
    [None, True, False, "", "  ", "noon", [], {}, 1e300, math.nan, math.inf, 10**400],
)
def test_unusable_timestamps_are_ignored(value: Any) -> None:
    assert loader.parse_timestamp(value) is None


def test_segments_describe_distance_duration_and_speed() -> None:
    points = [equator_point(0, 0), equator_point(1, 10), equator_point(3, 10.5)]

    segments, messages = loader.validate_segments(points, 1_000.0)

    speeds = (STEP_METERS / 10 * 3.6, STEP_METERS * 2 / 0.5 * 3.6)
    assert segments == (
        TrackSegment(0, 1, approx(STEP_METERS), 10.0, approx(speeds[0]), True),
        TrackSegment(
            1,
            2,
            approx(STEP_METERS * 2),
            0.5,
            approx(speeds[1]),
            False,
            "implied speed 1601.2 km/h exceeds 1000 km/h",
        ),
    )
    assert messages == ("Segment 1-2: implied speed 1601.2 km/h exceeds 1000 km/h",)


def test_speed_equal_to_the_limit_is_valid() -> None:
    points = [equator_point(0, 0), equator_point(1, 10)]
    speed = loader.validate_segments(points)[0][0].speed_kmh
    assert speed is not None

    assert loader.validate_segments(points, speed)[0][0].valid is True
    below = math.nextafter(speed, 0.0)
    assert loader.validate_segments(points, below)[0][0].valid is False


@pytest.mark.parametrize(("seconds", "valid"), [(1.3, False), (1.4, True)])
def test_default_speed_limit_is_300_kmh(seconds: float, valid: bool) -> None:
    segments, _ = loader.validate_segments(
        [equator_point(0, 0), equator_point(1, seconds)]
    )

    assert segments[0].valid is valid


@pytest.mark.parametrize("seconds", [0, -5])
def test_time_must_advance(seconds: int) -> None:
    segments, messages = loader.validate_segments(
        [equator_point(0, 0), equator_point(1, seconds)]
    )

    reason = "timestamps are duplicated or out of order"
    assert segments == (
        TrackSegment(0, 1, approx(STEP_METERS), float(seconds), None, False, reason),
    )
    assert messages == (f"Segment 0-1: {reason}",)


def test_untimed_segments_stay_valid_and_are_counted() -> None:
    points = [
        equator_point(0, None),
        equator_point(1, 0),
        equator_point(2, None),
        equator_point(3, None),
    ]

    segments, messages = loader.validate_segments(points)

    assert segments == tuple(
        TrackSegment(i, i + 1, approx(STEP_METERS), None, None, True) for i in range(3)
    )
    assert messages == (
        "3 segment(s) could not be speed-checked because timestamps are missing",
    )


@pytest.mark.parametrize("points", [[], [equator_point(0, 0)]])
def test_short_tracks_have_no_segments(points: list[TrackPoint]) -> None:
    assert loader.validate_segments(points) == ((), ())


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        ([], None),
        ([5], None),
        ([5, None], None),
        ([5, 5], 0.0),
        ([5, 7], 2.0),
        ([None, 5, 6, 12, None], 7.0),
        ([7, 5], None),
    ],
)
def test_track_duration(seconds: list[float | None], expected: float | None) -> None:
    points = [equator_point(index, value) for index, value in enumerate(seconds)]

    assert loader.track_duration_seconds(points) == expected


def test_track_bounds_cover_all_points() -> None:
    points = [TrackPoint(3.0, -5.0), TrackPoint(-1.0, 8.0), TrackPoint(2.0, 0.0)]

    assert loader.track_bounds(points) == TrackBounds(-1.0, 3.0, -5.0, 8.0)


@pytest.mark.parametrize(
    ("descriptors", "expected"),
    [
        ([{"key": "wanted", "metricsIndex": 0}], 0),
        ([{"metricKey": "wanted", "index": 3}], 3),
        ([{"key": "wanted", "metricsIndex": 2, "index": 3}], 2),
        ([{"key": "other", "metricKey": "wanted", "metricsIndex": 2}], None),
        (["text", {"key": "other", "index": 1}, {"key": "wanted", "index": 4}], 4),
        ([{"key": "wanted", "index": 1}, {"key": "wanted", "index": 2}], 1),
        ([{"key": "wanted", "index": -1}, {"key": "wanted", "index": 2}], 2),
        ([{"key": "wanted", "index": True}], None),
        ([{"key": "wanted", "index": "1"}], None),
        ([{"key": "wanted"}], None),
        ([{"key": ["wanted"], "index": 1}], None),
        ([], None),
    ],
)
def test_find_metric_index(descriptors: list[Any], expected: int | None) -> None:
    assert loader.find_metric_index(descriptors, frozenset({"wanted"})) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"activityId": 5, "activity_id": 6, "id": 7}, "5"),
        ({"activity_id": 6, "id": 7}, "6"),
        ({"activityId": 0, "id": 7}, "7"),
        ({"summary": {"activityId": 8}}, "8"),
        ({"summary": {"activityId": ""}}, None),
    ],
)
def test_find_activity_id(payload: dict[str, Any], expected: str | None) -> None:
    assert loader.find_activity_id(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"activityId": 5, "activity_id": 6, "id": 7}, "5"),
        ({"activity_id": "6", "id": 7}, "6"),
        ({"activityId": 0, "id": 7}, "7"),
        ({"summary": {"activityId": 8}, "activity": {"activityId": 9}}, "8"),
        ({"summary": "text", "activity": {"activityId": 9}}, "9"),
        # Ids of other objects do not identify the activity.
        ({"summary": {"device": {"id": 5}}, "owner": {"id": 6}}, None),
        ({"activityId": True, "activity_id": {"a": 1}, "id": ""}, None),
        ({}, None),
    ],
)
def test_find_export_id(payload: dict[str, Any], expected: str | None) -> None:
    assert loader.find_export_id(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"activityName": "A", "name": "B", "activityTitle": "C"}, "A"),
        ({"name": "B", "activityTitle": "C"}, "B"),
        ({"activityName": "", "activityTitle": "C"}, "C"),
        ({"summary": {"activityName": 8}}, "8"),
        ({"summary": {"name": None}}, None),
    ],
)
def test_find_activity_name(payload: dict[str, Any], expected: str | None) -> None:
    assert loader.find_activity_name(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "startTimeLocal": "2026-01-01T00:30:00",
                "summary": {"startTimeLocal": "2026-01-02"},
            },
            date(2026, 1, 1),
        ),
        (
            {"summary": "text", "activity": {"startTimeLocal": "2026-01-03T10:00"}},
            date(2026, 1, 3),
        ),
        (
            {
                "startTimeLocal": 5,
                "activity": {"summaryDTO": {"startTimeLocal": "2026-01-04T10:00"}},
            },
            date(2026, 1, 4),
        ),
        ({"startTimeLocal": "yesterday"}, None),
        ({"details": {"startTimeLocal": "2026-01-01"}}, None),
        ({}, None),
    ],
)
def test_find_local_start_date(payload: dict[str, Any], expected: date | None) -> None:
    assert loader.find_local_start_date(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"activityType": "running", "activity_type": "hiking"}, "running"),
        ({"activity_type": "hiking"}, "hiking"),
        ({"activityType": {"typeKey": "a", "key": "b", "typeIdKey": "c"}}, "a"),
        ({"activityType": {"typeKey": "", "key": "b", "typeIdKey": "c"}}, "b"),
        ({"activityType": {"key": 5, "typeIdKey": "c"}}, "c"),
        ({"summary": {"activityType": "s"}, "activity": {"activityType": "a"}}, "s"),
        ({"activityType": {"other": "x"}, "activity": {"activityType": "a"}}, "a"),
        ({"activityType": 5, "summary": "text"}, None),
        ({"details": {"activityType": "running"}}, None),
    ],
)
def test_find_activity_type(payload: dict[str, Any], expected: str | None) -> None:
    assert loader.find_activity_type(payload) == expected


@pytest.mark.parametrize(
    ("activity_type", "limit"),
    [
        ("lap_swimming", 25.0),
        ("TRAIL_RUNNING", 50.0),
        ("walking", 50.0),
        ("hiking", 50.0),
        ("indoor_cycling", 160.0),
        ("mountain_biking", 160.0),
        ("backcountry_skiing", 200.0),
        ("snowboarding", 200.0),
        ("sailing", 300.0),
        ("", 300.0),
        (None, 300.0),
    ],
)
def test_activity_speed_limit(activity_type: str | None, limit: float) -> None:
    assert loader.activity_speed_limit(activity_type) == limit


def timed_payload(**extra: Any) -> dict[str, Any]:
    times = ("12:00:00", "12:00:10", "12:00:10", "12:00:20")
    return {
        "polyline": [
            {"lat": 0, "lon": index / 1_000, "time": f"2026-06-22T{time}Z"}
            for index, time in enumerate(times)
        ],
        **extra,
    }


def test_activity_file_becomes_a_complete_track(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "77.json"
    text = json.dumps(
        timed_payload(
            activityId=5, activityName="Tour", startTimeLocal="2026-06-23T00:00:00"
        )
    )
    encodings: list[dict[str, Any]] = []

    def read_text(_path: Path, **options: Any) -> str:
        encodings.append(options)
        return text

    monkeypatch.setattr(Path, "read_text", read_text)
    track = loader.load_activity_file(path)

    points = tuple(
        equator_point(index, seconds) for index, seconds in enumerate((0, 10, 10, 20))
    )
    segments, messages = loader.validate_segments(points)
    assert messages == ("Segment 1-2: timestamps are duplicated or out of order",)
    # The invalid middle segment does not count towards the distance.
    assert track == ActivityTrack(
        activity_id="5",
        name="Tour",
        source_file=path,
        points=points,
        segments=segments,
        validation_messages=messages,
        total_distance_meters=approx(STEP_METERS * 2),
        duration_seconds=20.0,
        bounds=TrackBounds(0.0, 0.0, 0.0, 0.003),
        local_start_date=date(2026, 6, 23),
        export_id="5",
    )
    assert encodings == [{"encoding": "utf-8"}]


@pytest.mark.parametrize(
    ("limit", "activity_type", "valid"),
    [
        (None, "running", True),
        (None, "swimming", False),
        (45.0, "swimming", True),
        (30.0, "running", False),
        (0.0, "running", False),
    ],
)
def test_explicit_speed_limit_overrides_the_activity_type(
    tmp_path: Path, limit: float | None, activity_type: str, valid: bool
) -> None:
    path = tmp_path / "77.json"
    path.write_text(
        json.dumps(timed_payload(activityType=activity_type)), encoding="utf-8"
    )

    track, warning = loader.load_activity_result(path, limit)

    assert warning is None
    assert track is not None
    assert (track.activity_id, track.name) == ("77", "77")
    assert track.segments[0].valid is valid


def test_activity_file_without_points_is_no_track(tmp_path: Path) -> None:
    path = tmp_path / "empty.json"
    path.write_text('{"activityId": 1}', encoding="utf-8")

    assert loader.load_activity_file(path) is None
