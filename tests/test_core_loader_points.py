"""Extraction of track points from the supported payload layouts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

import activity_map.loader as loader
from activity_map.models import TrackPoint

NOON = datetime(2026, 6, 22, 12, tzinfo=UTC)
NOON_TEXT = "2026-06-22T12:00:00Z"
LATITUDE = {"key": "directLatitude", "metricsIndex": 0}
LONGITUDE = {"key": "directLongitude", "metricsIndex": 1}
A = TrackPoint(1.0, 2.0)
B = TrackPoint(3.0, 4.0)
C = TrackPoint(5.0, 6.0)


def metrics(*rows: Any, descriptors: Any = (LATITUDE, LONGITUDE)) -> dict[str, Any]:
    return {
        "metricDescriptors": list(descriptors),
        "activityDetailMetrics": [{"metrics": row} for row in rows],
    }


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, []),
        ({"polyline": [[1, 2], [3, 4]]}, [A, B]),
        ({"polyline": [["x", 2], [1, 2], [None, 4], [3, 4]]}, [A, B]),
        ({"polyline": [[1, 2], [1, 2], [3, 4], [1, 2]]}, [A, B, A]),
        ({"polyline": "text", "lat": 1, "lon": 2}, [A]),
        ({"polyline": [["x", 2]], "lat": 1, "lon": 2}, [A]),
        ({"polyline": None, "samples": [{"lat": 1, "lng": 2}]}, [A]),
        (metrics([1, 2], [1, 2], [3, 4]), [A, B]),
        (metrics([1, 2]), [A]),
        ({"samples": [{"lat": 1, "lon": 2}, {"lat": 1, "lon": 2}]}, [A]),
    ],
)
def test_extract_track_points(
    payload: dict[str, Any], expected: list[TrackPoint]
) -> None:
    assert loader.extract_track_points(payload) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        # Two metric points already beat a longer polyline ...
        ({"polyline": [[1, 2], [3, 4], [5, 6]], **metrics([5, 6], [1, 2])}, [C, A]),
        # ... but a single one, or two identical ones, do not.
        ({"polyline": [[1, 2]], **metrics([5, 6])}, [A]),
        ({"polyline": [[1, 2]], **metrics([5, 6], [5, 6])}, [A]),
        ({"a": {"polyline": [[1, 2]]}, "b": {"polyline": [[5, 6], [3, 4]]}}, [C, B]),
        (
            {"a": metrics([1, 2], [3, 4]), "b": metrics([5, 6], [3, 4], [1, 2])},
            [C, B, A],
        ),
    ],
)
def test_best_source_is_selected(
    payload: dict[str, Any], expected: list[TrackPoint]
) -> None:
    assert loader.extract_track_points(payload) == expected


def test_select_track_source_without_sources_is_empty() -> None:
    assert loader.select_track_source([], []) == []
    assert loader.select_track_source([[A], []], []) == [A]


@pytest.mark.parametrize(
    "payload",
    [
        {"metricDescriptors": [LATITUDE, LONGITUDE]},
        {"activityDetailMetrics": [{"metrics": [1, 2]}]},
        metrics([1, 2], descriptors=[LATITUDE]),
        metrics([1, 2], descriptors=[LONGITUDE]),
    ],
)
def test_incomplete_metric_tables_have_no_points(payload: dict[str, Any]) -> None:
    assert loader.extract_metric_points(payload) == []


def test_malformed_metric_rows_are_skipped_individually() -> None:
    payload = metrics(None, [1, 2], 5, ["x", 2], [3], [3, 4])
    payload["activityDetailMetrics"].insert(0, "row")

    assert loader.extract_metric_points(payload) == [A, B]


def test_metric_columns_supply_time_and_altitude() -> None:
    payload = metrics(
        [40.5, 2, NOON_TEXT, 1],
        descriptors=[
            {"key": "directElevation", "metricsIndex": 0},
            {"key": "directLongitude", "metricsIndex": 1},
            {"key": "directTimestamp", "metricsIndex": 2},
            {"key": "directLatitude", "metricsIndex": 3},
        ],
    )

    assert loader.extract_metric_points(payload) == [TrackPoint(1.0, 2.0, NOON, 40.5)]


@pytest.mark.parametrize(
    ("indexes", "expected"),
    [
        ((0, 1), [A]),
        ((0, 1, None, None), [A]),
        ((0, 1, 2, 3), [TrackPoint(1.0, 2.0, NOON, 40.5)]),
        ((0, 1, 4, 3), [TrackPoint(1.0, 2.0, None, 40.5)]),
        ((0, 1, 2, 4), [TrackPoint(1.0, 2.0, NOON, None)]),
        ((3, 0), [TrackPoint(40.5, 1.0)]),
        ((0, 3), [TrackPoint(1.0, 40.5)]),
        ((4, 1), []),
        ((0, 4), []),
        ((2, 1), []),
    ],
)
def test_metric_row_indexes(
    indexes: tuple[int, ...], expected: list[TrackPoint]
) -> None:
    assert loader.parse_metric_row([1, 2, NOON_TEXT, 40.5], *indexes) == expected


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"lat": 1, "lon": 2}, [A]),
        ({"lat": "x", "lon": 2}, [None]),
        ({"lat": 1, "lng": 2}, [A]),
        ({"latitude": 1, "longitude": 2, "lon": 9}, [A]),
        ({"lat": 1, "lon": 2, "time": NOON_TEXT}, [TrackPoint(1.0, 2.0, NOON)]),
        ({"lat": 1, "lon": 2, "elevation": 7}, [TrackPoint(1.0, 2.0, None, 7.0)]),
        ({"unrelated": 1}, []),
        ([1, 2], [A]),
        ((1, 2, 3), [A]),
        ([1], []),
        ("12", []),
        (b"12", []),
        (12, []),
        (None, []),
    ],
)
def test_point_sequence_items(item: Any, expected: list[TrackPoint | None]) -> None:
    assert list(loader.parse_point_sequence([item, [3, 4]])) == [*expected, B]


@pytest.mark.parametrize(
    ("latitude_key", "longitude_key"),
    [
        ("lat", "lon"),
        ("lat", "lng"),
        ("latitude", "longitude"),
        ("positionLat", "positionLong"),
        ("positionLat", "positionLon"),
        ("positionLatitude", "positionLongitude"),
    ],
)
def test_sample_coordinates_carry_time_and_altitude(
    latitude_key: str, longitude_key: str
) -> None:
    item = {latitude_key: 1, longitude_key: 2, "time": NOON_TEXT, "altitude": 7}

    assert loader.parse_coordinate_mappings(item) == [TrackPoint(1.0, 2.0, NOON, 7.0)]
    assert loader.parse_coordinate_mappings({latitude_key: 1}) == []
    assert loader.parse_coordinate_mappings({longitude_key: 2}) == []


def test_endpoints_ignore_the_time_and_altitude_of_the_summary() -> None:
    item = {
        "startLatitude": 1,
        "startLongitude": 2,
        "endLatitude": 3,
        "endLongitude": 4,
        "startTimeGMT": NOON_TEXT,
        "elevation": 7,
    }

    assert loader.parse_coordinate_mappings(item) == [A, B]


@pytest.mark.parametrize(
    ("second", "expected"), [((1, 2), [A]), ((3, 4), [A, B]), (("x", 4), [A])]
)
def test_several_coordinate_pairs_in_one_mapping(
    second: tuple[Any, Any], expected: list[TrackPoint]
) -> None:
    item = {"lat": 1, "lon": 2, "latitude": second[0], "longitude": second[1]}

    assert loader.parse_coordinate_mappings(item) == expected


def test_invalid_pair_does_not_hide_a_later_pair() -> None:
    item = {"lat": "x", "lon": 2, "endLatitude": 3, "endLongitude": 4}

    assert loader.parse_coordinate_mappings(item) == [B]


def test_coordinate_dicts_are_collected_at_every_depth() -> None:
    payload = {"lat": 1, "lon": 2, "x": [{"lat": 3, "lon": 4}, {"y": {"lat": 5}}]}

    assert loader.extract_coordinate_dicts(payload) == [A, B]


def test_first_value_follows_key_order_and_keeps_falsy_values() -> None:
    item = {"b": 0, "a": 1}

    assert loader.first_value_for_keys(item, ("x", "b", "a")) == 0
    assert loader.first_value_for_keys(item, ("a", "b")) == 1
    assert loader.first_value_for_keys(item, ("x",)) is None


def test_walk_mappings_visits_parents_before_children() -> None:
    leaf = {"leaf": 1}
    branch = {"items": ["text", b"raw", 3, (leaf,)]}

    assert list(loader.walk_mappings([branch, None, leaf])) == [branch, leaf, leaf]
    assert list(loader.walk_mappings("text")) == []


def test_track_containers_do_not_descend_into_point_data() -> None:
    hidden = {"hidden": 1}
    leaf = {"leaf": 1}
    root = {
        "polyline": [hidden],
        "metricDescriptors": [hidden],
        "activityDetailMetrics": [hidden],
        "text": "text",
        "raw": b"raw",
        "items": ["text", (leaf,)],
    }

    assert list(loader.walk_track_containers([root, leaf])) == [root, leaf, leaf]


def test_only_adjacent_duplicates_are_dropped() -> None:
    timed = TrackPoint(1.0, 2.0, NOON)

    assert loader.deduplicate_adjacent([A, A, A, timed, B, B, A]) == [A, timed, B, A]
    assert loader.deduplicate_adjacent([]) == []
