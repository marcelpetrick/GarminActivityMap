from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import activity_map.loading as loading
from activity_map.geo import ProjectedPoint
from activity_map.loader import LoadCancelled
from activity_map.loading import PreparedLoad, load_and_prepare_directory
from activity_map.models import ActivityTrack, LoadReport, LoadWarning, TrackPoint
from activity_map.prepared_cache import CachedPreparedLoad, DatasetFingerprint
from activity_map.render import ProjectedBounds, RenderTrack

ORIGINAL: DatasetFingerprint = (("one.json", 1, 1),)
CHANGED: DatasetFingerprint = (("one.json", 1, 2),)


def make_track(name: str) -> ActivityTrack:
    return ActivityTrack(name, name, Path(f"{name}.json"), (TrackPoint(1.0, 2.0),))


def make_render_track(name: str) -> RenderTrack:
    return RenderTrack(
        activity_id=name,
        name=name,
        segments=(),
        simplified_segments=(),
        marker=ProjectedPoint(0.5, 0.5),
        label_anchor=None,
        bounds=ProjectedBounds(0.5, 0.5, 0.5, 0.5),
        levels=(),
    )


TRACKS = (make_track("a"), make_track("b"), make_track("c"))
RENDER_TRACKS = tuple(make_render_track(name) for name in "abc")
REPORT = LoadReport(Path("root"), 3, TRACKS, ())
PARTIAL_REPORT = LoadReport(Path("root"), 3, TRACKS[:2], ())


class Pipeline:
    """Stands in for the cache, the loader and the preparation, in call order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.fingerprints: list[DatasetFingerprint | OSError] = [ORIGINAL] * 3
        self.cached: CachedPreparedLoad | None = None
        self.save_error: Exception | None = None
        self.report = REPORT
        self.cache_loads: list[tuple[object, ...]] = []
        self.saves: list[tuple[object, ...]] = []
        self.reads: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self.preparations: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fingerprint(self, _path: Path) -> DatasetFingerprint:
        self.events.append("fingerprint")
        value = self.fingerprints.pop(0)
        if isinstance(value, OSError):
            raise value
        return value

    def load(self, *args: object) -> CachedPreparedLoad | None:
        self.events.append("load")
        self.cache_loads.append(args)
        return self.cached

    def save(self, *args: object) -> None:
        self.events.append("save")
        self.saves.append(args)
        if self.save_error is not None:
            raise self.save_error

    def read(self, *args: Any, **kwargs: Any) -> LoadReport:
        self.events.append("read")
        self.reads.append((args, kwargs))
        if kwargs["progress"] is not None:
            kwargs["progress"](PARTIAL_REPORT, TRACKS[:2])
            kwargs["progress"](self.report, TRACKS[2:])
        return self.report

    def prepare(self, *args: Any, **kwargs: Any) -> tuple[RenderTrack, ...]:
        self.events.append("prepare")
        self.preparations.append((args, kwargs))
        return tuple(make_render_track(track.name) for track in args[0])

    def publish(self, _update: PreparedLoad) -> None:
        self.events.append("publish")


@pytest.fixture
def pipeline(monkeypatch: pytest.MonkeyPatch) -> Pipeline:
    fake = Pipeline()
    monkeypatch.setattr(loading, "PreparedGeometryCache", lambda: fake)
    monkeypatch.setattr(loading, "load_directory_parallel", fake.read)
    monkeypatch.setattr(loading, "prepare_tracks_parallel", fake.prepare)
    return fake


def cancel_on_call(number: int) -> Callable[[], bool]:
    remaining = iter([False] * (number - 1) + [True])
    return lambda: next(remaining)


def test_cache_miss_reads_prepares_and_saves(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    result = load_and_prepare_directory(tmp_path)

    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert pipeline.events == [
        "fingerprint",
        "load",
        "read",
        "prepare",
        "fingerprint",
        "save",
    ]
    assert pipeline.cache_loads == [(tmp_path, ORIGINAL)]
    assert pipeline.reads == [
        ((tmp_path,), {"workers": 1, "progress": None, "cancelled": None})
    ]
    assert pipeline.preparations == [((TRACKS,), {"workers": 1})]
    assert pipeline.saves == [(tmp_path, ORIGINAL, REPORT, RENDER_TRACKS)]


def test_worker_counts_and_cancellation_are_forwarded(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    def never() -> bool:
        return False

    load_and_prepare_directory(
        tmp_path, loader_workers=3, preparation_workers=2, cancelled=never
    )

    assert pipeline.reads == [
        ((tmp_path,), {"workers": 3, "progress": None, "cancelled": never})
    ]
    assert pipeline.preparations == [((TRACKS,), {"workers": 2})]


def test_progress_publishes_each_prepared_batch(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    updates: list[PreparedLoad] = []

    result = load_and_prepare_directory(
        tmp_path, preparation_workers=2, progress=updates.append
    )

    assert updates == [
        PreparedLoad(PARTIAL_REPORT, RENDER_TRACKS[:2]),
        PreparedLoad(REPORT, RENDER_TRACKS[2:]),
    ]
    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert pipeline.preparations == [
        ((TRACKS[:2],), {"workers": 2}),
        ((TRACKS[2:],), {"workers": 2}),
    ]
    assert pipeline.saves == [(tmp_path, ORIGINAL, REPORT, RENDER_TRACKS)]


@pytest.mark.parametrize("with_progress", [False, True])
def test_cache_hit_skips_the_loader(
    pipeline: Pipeline, tmp_path: Path, with_progress: bool
) -> None:
    pipeline.cached = (REPORT, RENDER_TRACKS)
    updates: list[PreparedLoad] = []

    result = load_and_prepare_directory(
        tmp_path, progress=updates.append if with_progress else None
    )

    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert updates == ([result] if with_progress else [])
    assert pipeline.events == ["fingerprint", "load", "fingerprint"]


def test_cache_hit_is_dropped_when_the_dataset_changed_meanwhile(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    pipeline.cached = (PARTIAL_REPORT, ())
    pipeline.fingerprints = [ORIGINAL, CHANGED, CHANGED]

    result = load_and_prepare_directory(tmp_path)

    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert pipeline.saves == []


@pytest.mark.parametrize(
    ("fingerprints", "events"),
    [
        ([ORIGINAL, CHANGED], ["fingerprint", "load", "read", "prepare"]),
        ([ORIGINAL, OSError("gone")], ["fingerprint", "load", "read", "prepare"]),
        ([OSError("gone"), ORIGINAL], ["fingerprint", "read", "prepare"]),
    ],
)
def test_result_is_not_saved_without_a_stable_fingerprint(
    pipeline: Pipeline,
    tmp_path: Path,
    fingerprints: list[DatasetFingerprint | OSError],
    events: list[str],
) -> None:
    pipeline.fingerprints = fingerprints

    result = load_and_prepare_directory(tmp_path)

    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert pipeline.events[: len(events)] == events
    assert pipeline.saves == []


def test_missing_directory_bypasses_the_cache(
    pipeline: Pipeline, tmp_path: Path
) -> None:
    load_and_prepare_directory(tmp_path / "missing")

    assert pipeline.events == ["read", "prepare"]


@pytest.mark.parametrize(("retryable", "saves"), [(True, 0), (False, 1)])
def test_only_retryable_warnings_prevent_saving(
    pipeline: Pipeline, tmp_path: Path, retryable: bool, saves: int
) -> None:
    warnings = (
        LoadWarning(Path("bad.json"), "broken"),
        LoadWarning(Path("locked.json"), "denied", retryable=retryable),
    )
    pipeline.report = LoadReport(Path("root"), 5, TRACKS, warnings)

    result = load_and_prepare_directory(tmp_path)

    assert result.report is pipeline.report
    assert len(pipeline.saves) == saves


@pytest.mark.parametrize("error", [OSError("a"), TypeError("b"), ValueError("c")])
def test_expected_save_failures_do_not_lose_the_result(
    pipeline: Pipeline, tmp_path: Path, error: Exception
) -> None:
    pipeline.save_error = error

    result = load_and_prepare_directory(tmp_path)

    assert result == PreparedLoad(REPORT, RENDER_TRACKS)
    assert pipeline.events[-1] == "save"


def test_unexpected_save_failure_is_raised(pipeline: Pipeline, tmp_path: Path) -> None:
    pipeline.save_error = RuntimeError("defect")

    with pytest.raises(RuntimeError, match="^defect$"):
        load_and_prepare_directory(tmp_path)


SILENT_EVENTS = ["fingerprint", "load", "read", "prepare", "fingerprint", "save"]
PUBLISHED_EVENTS = [
    *["fingerprint", "load", "read"],
    *["prepare", "publish", "prepare", "publish"],
    *["fingerprint", "save"],
]


@pytest.mark.parametrize(
    ("with_progress", "call", "completed"),
    [
        *[(False, call, call - 1) for call in range(1, 7)],
        *[(True, 1, 0), (True, 2, 1), (True, 3, 2)],
        *[(True, 4, 3), (True, 5, 4), (True, 6, 5), (True, 7, 6)],
        *[(True, 8, 7), (True, 9, 7), (True, 10, 8)],
    ],
)
def test_cancellation_is_noticed_between_all_steps(
    pipeline: Pipeline,
    tmp_path: Path,
    with_progress: bool,
    call: int,
    completed: int,
) -> None:
    """The check turns true on one call; only the steps before it may have run."""
    with pytest.raises(LoadCancelled):
        load_and_prepare_directory(
            tmp_path,
            progress=pipeline.publish if with_progress else None,
            cancelled=cancel_on_call(call),
        )

    events = PUBLISHED_EVENTS if with_progress else SILENT_EVENTS
    assert pipeline.events == events[:completed]
