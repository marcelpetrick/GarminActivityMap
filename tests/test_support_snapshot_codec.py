from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

import activity_map.prepared_cache as prepared_cache
from activity_map.geo import ProjectedPoint
from activity_map.models import (
    ActivityTrack,
    LoadReport,
    LoadWarning,
    TrackBounds,
    TrackPoint,
    TrackSegment,
)
from activity_map.prepared_cache import (
    CACHE_SCHEMA_VERSION,
    decode_render_track,
    decode_snapshot,
    decode_warning,
    encode_snapshot,
    require_dict,
    require_list,
)
from activity_map.render import (
    SIMPLIFICATION_TOLERANCE,
    ProjectedBounds,
    RenderLevel,
    RenderTrack,
)

DATASET = Path("/synthetic/dataset")
FINGERPRINT = (("one.json", 10, 20), ("sub/two.json", 30, 40))

FULL_TRACK = ActivityTrack(
    activity_id="a1",
    name="Morning",
    source_file=DATASET / "sub" / "two.json",
    points=(
        TrackPoint(1.5, 2.5, datetime(2026, 6, 2, 7, 30, tzinfo=UTC), 12.5),
        TrackPoint(3.5, 4.5),
    ),
    segments=(
        TrackSegment(0, 1, 10.5, 2.5, 15.25, True),
        TrackSegment(1, 2, 20.5, None, None, False, "gap"),
    ),
    validation_messages=("first", "second"),
    total_distance_meters=31.5,
    duration_seconds=99.5,
    bounds=TrackBounds(1.5, 3.5, 2.5, 4.5),
    local_start_date=date(2026, 6, 3),
    export_id="e1",
)
ENCODED_FULL_TRACK = {
    "id": "a1",
    "name": "Morning",
    "source": "sub/two.json",
    "points": [
        [1.5, 2.5, "2026-06-02T07:30:00+00:00", 12.5],
        [3.5, 4.5, None, None],
    ],
    "segments": [
        [0, 1, 10.5, 2.5, 15.25, True, None],
        [1, 2, 20.5, None, None, False, "gap"],
    ],
    "validation": ["first", "second"],
    "distance": 31.5,
    "duration": 99.5,
    "bounds": [1.5, 3.5, 2.5, 4.5],
    "local_start": "2026-06-03",
    "export_id": "e1",
}
BARE_TRACK = ActivityTrack("b2", "Bare", Path("/elsewhere/three.json"), ())
ENCODED_BARE_TRACK = {
    "id": "b2",
    "name": "Bare",
    "source": "/elsewhere/three.json",
    "points": [],
    "segments": [],
    "validation": [],
    "distance": 0.0,
    "duration": None,
    "bounds": None,
    "local_start": None,
    "export_id": None,
}

COARSE = ((ProjectedPoint(0.1, 0.2), ProjectedPoint(0.3, 0.4)),)
SIMPLIFIED = ((ProjectedPoint(0.11, 0.21), ProjectedPoint(0.31, 0.41)),)
DETAILED = (
    (ProjectedPoint(0.12, 0.22), ProjectedPoint(0.32, 0.42)),
    (ProjectedPoint(0.52, 0.62), ProjectedPoint(0.72, 0.82)),
)
FULL_RENDER_TRACK = RenderTrack(
    activity_id="a1",
    name="Morning",
    segments=DETAILED,
    simplified_segments=SIMPLIFIED,
    marker=ProjectedPoint(0.5, 0.6),
    label_anchor=ProjectedPoint(0.7, 0.8),
    bounds=ProjectedBounds(0.1, 0.72, 0.2, 0.82),
    levels=(
        RenderLevel(0.5, COARSE, 5),
        RenderLevel(SIMPLIFICATION_TOLERANCE, SIMPLIFIED, 6),
        RenderLevel(0.0, DETAILED, 7),
    ),
    start_date=date(2026, 6, 3),
)
ENCODED_FULL_RENDER_TRACK = {
    "id": "a1",
    "name": "Morning",
    "marker": [0.5, 0.6],
    "anchor": [0.7, 0.8],
    "start": "2026-06-03",
    "bounds": [0.1, 0.72, 0.2, 0.82],
    "levels": [
        [0.5, [[[0.1, 0.2], [0.3, 0.4]]], 5],
        [SIMPLIFICATION_TOLERANCE, [[[0.11, 0.21], [0.31, 0.41]]], 6],
        [0.0, [[[0.12, 0.22], [0.32, 0.42]], [[0.52, 0.62], [0.72, 0.82]]], 7],
    ],
}
BARE_RENDER_TRACK = RenderTrack(
    activity_id="b2",
    name="Bare",
    segments=(),
    simplified_segments=(),
    marker=ProjectedPoint(0.25, 0.75),
    label_anchor=None,
    bounds=ProjectedBounds(0.25, 0.25, 0.75, 0.75),
    levels=(RenderLevel(SIMPLIFICATION_TOLERANCE, (), 0),),
)
ENCODED_BARE_RENDER_TRACK = {
    "id": "b2",
    "name": "Bare",
    "marker": [0.25, 0.75],
    "anchor": None,
    "start": None,
    "bounds": [0.25, 0.25, 0.75, 0.75],
    "levels": [[SIMPLIFICATION_TOLERANCE, [], 0]],
}

REPORT = LoadReport(
    root=DATASET,
    files_read=4,
    tracks=(FULL_TRACK, BARE_TRACK),
    warnings=(
        LoadWarning(DATASET / "bad.json", "broken"),
        LoadWarning(Path("/elsewhere/worse.json"), "very broken"),
    ),
)
RENDER_TRACKS = (FULL_RENDER_TRACK, BARE_RENDER_TRACK)
ENCODED: dict[str, Any] = {
    "schema": CACHE_SCHEMA_VERSION,
    "parameters": "signature",
    "fingerprint": [["one.json", 10, 20], ["sub/two.json", 30, 40]],
    "files_read": 4,
    "warnings": [["bad.json", "broken"], ["/elsewhere/worse.json", "very broken"]],
    "tracks": [ENCODED_FULL_TRACK, ENCODED_BARE_TRACK],
    "render_tracks": [ENCODED_FULL_RENDER_TRACK, ENCODED_BARE_RENDER_TRACK],
}


def test_snapshot_is_encoded_as_plain_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(prepared_cache, "geometry_signature", lambda: "signature")

    assert encode_snapshot(DATASET, FINGERPRINT, REPORT, RENDER_TRACKS) == ENCODED


def test_snapshot_is_decoded_completely() -> None:
    assert decode_snapshot(DATASET, ENCODED) == (REPORT, RENDER_TRACKS)


def test_decoded_numbers_keep_their_declared_types() -> None:
    encoded = copy.deepcopy(ENCODED_FULL_RENDER_TRACK)
    encoded["marker"] = [1, 0]

    marker = decode_render_track(encoded).marker

    assert [type(marker.x), type(marker.y)] == [float, float]


@pytest.mark.parametrize("value", [[], ["a"], ["a", "b", "c"]])
def test_warning_needs_exactly_a_source_and_a_message(value: list[str]) -> None:
    with pytest.raises(ValueError) as error:
        decode_warning(DATASET, value)

    assert str(error.value) == "warning must contain a source and message"


@pytest.mark.parametrize(
    ("check", "accepted", "rejected", "message"),
    [
        (require_dict, {"a": 1}, [1], "expected object"),
        (require_list, [1], {"a": 1}, "expected array"),
        (require_list, [], (1,), "expected array"),
    ],
)
def test_container_checks_name_the_expected_type(
    check: Callable[[Any], Any], accepted: object, rejected: object, message: str
) -> None:
    assert check(accepted) is accepted
    with pytest.raises(TypeError) as error:
        check(rejected)

    assert str(error.value) == message
