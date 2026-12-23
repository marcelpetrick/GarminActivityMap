"""Directory loading: ordering, warnings, progress, cancellation and threading."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest

import activity_map.loader as loader
from activity_map.loader import LoadCancelled
from activity_map.models import ActivityTrack, LoadReport, LoadWarning, TrackPoint

LoadResult = tuple[ActivityTrack | None, LoadWarning | None]
ROOT = Path("root")


def make_track(name: str) -> ActivityTrack:
    return ActivityTrack(name, name, Path(f"{name}.json"), (TrackPoint(1.0, 2.0),))


def write_activity(path: Path) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"polyline": [[1.0, 2.0]]}), encoding="utf-8")


class CancelOnCall:
    """Cancellation check that turns true on the given call."""

    def __init__(self, cancel_on: int) -> None:
        self.cancel_on = cancel_on
        self.calls = 0

    def __call__(self) -> bool:
        self.calls += 1
        return self.calls >= self.cancel_on


class RecordingExecutor:
    """Synchronous stand-in for the thread pool."""

    created: list[RecordingExecutor]

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers
        self.shutdowns: list[dict[str, bool]] = []
        self.created.append(self)

    def map[Item, Result](
        self, function: Callable[[Item], Result], items: Iterable[Item]
    ) -> Iterator[Result]:
        return map(function, items)

    def shutdown(self, **options: bool) -> None:
        self.shutdowns.append(options)


@pytest.fixture
def executors(monkeypatch: pytest.MonkeyPatch) -> list[RecordingExecutor]:
    RecordingExecutor.created = []
    monkeypatch.setattr(loader, "ThreadPoolExecutor", RecordingExecutor)
    return RecordingExecutor.created


@pytest.fixture
def delegated(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    calls: list[tuple[Any, ...]] = []

    def record(*args: Any, **kwargs: Any) -> LoadReport:
        calls.append((args, kwargs))
        return LoadReport(ROOT, 7, (), ())

    monkeypatch.setattr(loader, "load_directory_with_workers", record)
    return calls


def test_parser_signature_lists_every_table() -> None:
    assert loader.parser_signature() == {
        "coordinate_key_pairs": (
            ("lat", "lon"),
            ("lat", "lng"),
            ("latitude", "longitude"),
            ("positionLat", "positionLong"),
            ("positionLat", "positionLon"),
            ("positionLatitude", "positionLongitude"),
            ("startLatitude", "startLongitude"),
            ("endLatitude", "endLongitude"),
        ),
        "latitude_metric_keys": ["directLatitude", "enhancedLatitude", "latitude"],
        "longitude_metric_keys": ["directLongitude", "enhancedLongitude", "longitude"],
        "timestamp_keys": (
            "timestamp",
            "time",
            "startTimeGMT",
            "startTimeLocal",
            "calendarEventInfo",
        ),
        "timestamp_metric_keys": ["activityTimestamp", "directTimestamp", "timestamp"],
        "altitude_keys": (
            "altitude",
            "elevation",
            "altitudeMeters",
            "enhancedAltitude",
        ),
        "altitude_metric_keys": [
            "altitude",
            "directElevation",
            "elevation",
            "enhancedElevation",
        ],
        "local_start_key": "startTimeLocal",
        "control_filenames": ["export-state.json", "manifest.json"],
        "max_segment_speed_kmh": 300.0,
        "activity_speed_limits_kmh": (
            (("swimming",), 25.0),
            (("running", "walking", "hiking"), 50.0),
            (("cycling", "biking"), 160.0),
            (("skiing", "snowboarding"), 200.0),
        ),
    }


def test_load_directory_uses_one_worker(delegated: list[tuple[Any, ...]]) -> None:
    check = CancelOnCall(99)

    assert loader.load_directory(ROOT, 12.0, check).files_read == 7
    loader.load_directory(ROOT)

    assert delegated == [
        ((ROOT, 12.0), {"workers": 1, "cancelled": check}),
        ((ROOT, None), {"workers": 1, "cancelled": None}),
    ]


def test_parallel_load_defaults(delegated: list[tuple[Any, ...]]) -> None:
    assert loader.load_directory_parallel(ROOT).files_read == 7

    assert delegated == [
        (
            (ROOT, None),
            {
                "workers": 4,
                "progress": None,
                "progress_batch_size": 50,
                "cancelled": None,
            },
        )
    ]


@pytest.mark.parametrize(("given", "used"), [(-3, 1), (0, 1), (1, 1), (2, 2), (9, 9)])
def test_parallel_load_clamps_workers_and_batch_size(
    delegated: list[tuple[Any, ...]], given: int, used: int
) -> None:
    check = CancelOnCall(99)

    def progress(_report: LoadReport, _batch: tuple[ActivityTrack, ...]) -> None:
        return None

    loader.load_directory_parallel(ROOT, 12.0, given, progress, given, check)

    assert delegated == [
        (
            (ROOT, 12.0),
            {
                "workers": used,
                "progress": progress,
                "progress_batch_size": used,
                "cancelled": check,
            },
        )
    ]


def test_missing_directory_is_a_single_warning(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    assert loader.load_directory(missing) == LoadReport(
        root=missing,
        files_read=0,
        tracks=(),
        warnings=(LoadWarning(missing, "Directory does not exist"),),
    )


def test_activity_files_are_sorted_recursive_and_without_control_files(
    tmp_path: Path,
) -> None:
    names = ("c.json", "a.json", "b/x.json", "manifest.json", "b/export-state.json")
    for name in (*names, "notes.txt"):
        write_activity(tmp_path / name)

    assert loader.activity_files(tmp_path) == (
        tmp_path / "a.json",
        tmp_path / "b" / "x.json",
        tmp_path / "c.json",
    )


@pytest.mark.parametrize("workers", [1, 3])
def test_report_keeps_file_order_for_tracks_and_warnings(
    tmp_path: Path, workers: int
) -> None:
    for name in ("d.json", "b.json"):
        write_activity(tmp_path / name)
    for name in ("c.json", "a.json"):
        (tmp_path / name).write_text("[]", encoding="utf-8")

    report = loader.load_directory_with_workers(tmp_path, None, workers)

    message = "Activity file must contain a JSON object"
    assert report.root == tmp_path
    assert report.files_read == 4
    assert [track.activity_id for track in report.tracks] == ["b", "d"]
    assert report.warnings == (
        LoadWarning(tmp_path / "a.json", message),
        LoadWarning(tmp_path / "c.json", message),
    )


@pytest.mark.parametrize("workers", [1, 3])
def test_speed_limit_progress_and_batch_size_reach_the_workers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executors: list[RecordingExecutor],
    workers: int,
) -> None:
    for name in ("a.json", "b.json", "c.json"):
        write_activity(tmp_path / name)
    seen: list[tuple[Path, float | None]] = []
    batches: list[tuple[LoadReport, tuple[str, ...]]] = []

    def load(file_path: Path, max_speed_kmh: float | None) -> LoadResult:
        seen.append((file_path, max_speed_kmh))
        return make_track(file_path.stem), None

    monkeypatch.setattr(loader, "load_activity_result", load)
    loader.load_directory_with_workers(
        tmp_path,
        42.0,
        workers,
        lambda report, batch: batches.append((report, tuple(t.name for t in batch))),
        2,
    )

    a, b, c = (make_track(name) for name in "abc")
    assert seen == [(tmp_path / f"{name}.json", 42.0) for name in "abc"]
    assert batches == [
        (LoadReport(tmp_path, 3, (a, b), ()), ("a", "b")),
        (LoadReport(tmp_path, 3, (a, b, c), ()), ("c",)),
    ]
    assert [executor.max_workers for executor in executors] == (
        [] if workers == 1 else [workers]
    )


def test_default_progress_batch_holds_fifty_tracks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = tuple(tmp_path / f"{index}.json" for index in range(51))
    monkeypatch.setattr(loader, "activity_files", lambda _root: files)
    monkeypatch.setattr(
        loader,
        "load_activity_result",
        lambda path, _speed: (make_track(path.stem), None),
    )
    sizes: list[int] = []

    loader.load_directory_with_workers(
        tmp_path, None, 1, lambda _report, batch: sizes.append(len(batch))
    )

    assert sizes == [50, 1]


def test_finished_pool_is_shut_down_normally(
    tmp_path: Path, executors: list[RecordingExecutor]
) -> None:
    write_activity(tmp_path / "a.json")

    loader.load_directory_with_workers(tmp_path, None, 2)

    assert [executor.shutdowns for executor in executors] == [[{}]]


def test_cancelled_pool_does_not_wait_for_running_files(
    tmp_path: Path, executors: list[RecordingExecutor]
) -> None:
    write_activity(tmp_path / "a.json")

    with pytest.raises(LoadCancelled):
        loader.load_directory_with_workers(tmp_path, None, 2, cancelled=CancelOnCall(4))

    assert executors[0].shutdowns == [{"wait": False, "cancel_futures": True}]


@pytest.mark.parametrize("error", [ValueError, KeyboardInterrupt])
def test_failing_progress_callback_cancels_queued_files(
    tmp_path: Path,
    executors: list[RecordingExecutor],
    error: type[BaseException],
) -> None:
    write_activity(tmp_path / "a.json")

    def fail(_report: LoadReport, _batch: tuple[ActivityTrack, ...]) -> None:
        raise error

    with pytest.raises(error):
        loader.load_directory_with_workers(tmp_path, None, 2, fail)

    assert executors[0].shutdowns == [{"cancel_futures": True}]


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize(
    ("cancel_on", "files_loaded"), [(1, 0), (2, 0), (3, 0), (4, 1), (5, 2)]
)
def test_cancellation_is_checked_before_and_after_every_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    executors: list[RecordingExecutor],
    workers: int,
    cancel_on: int,
    files_loaded: int,
) -> None:
    for name in ("a.json", "b.json"):
        write_activity(tmp_path / name)
    loaded: list[Path] = []

    def load(file_path: Path, _max_speed_kmh: float | None) -> LoadResult:
        loaded.append(file_path)
        return make_track(file_path.stem), None

    monkeypatch.setattr(loader, "load_activity_result", load)
    check = CancelOnCall(cancel_on)

    with pytest.raises(LoadCancelled) as caught:
        loader.load_directory_with_workers(tmp_path, None, workers, cancelled=check)

    assert str(caught.value) == "Activity load was cancelled"
    assert check.calls == cancel_on
    assert len(loaded) == files_loaded
    # The pool only exists once both checks before it have passed.
    assert len(executors) == int(workers == 2 and cancel_on > 2)


def test_uncancelled_load_completes(tmp_path: Path) -> None:
    write_activity(tmp_path / "a.json")
    check = CancelOnCall(5)

    assert loader.load_directory(tmp_path, cancelled=check).point_count == 1
    assert check.calls == 4


def test_cancellation_wins_over_a_missing_directory(tmp_path: Path) -> None:
    with pytest.raises(LoadCancelled):
        loader.load_directory(tmp_path / "missing", cancelled=CancelOnCall(1))


def test_progress_reports_cumulative_state_and_only_new_tracks() -> None:
    a, b, c = (make_track(name) for name in "abc")
    warning = LoadWarning(Path("bad.json"), "bad")
    results: list[LoadResult] = [
        (a, None),
        (None, warning),
        (None, None),
        (b, None),
        (c, None),
    ]
    tracks: list[ActivityTrack] = []
    warnings: list[LoadWarning] = []
    calls: list[tuple[LoadReport, tuple[ActivityTrack, ...]]] = []

    loader.consume_load_results(
        ROOT,
        5,
        results,
        tracks,
        warnings,
        lambda report, batch: calls.append((report, batch)),
        2,
        None,
    )

    assert tracks == [a, b, c]
    assert warnings == [warning]
    assert calls == [
        (LoadReport(ROOT, 5, (a, b), (warning,)), (a, b)),
        (LoadReport(ROOT, 5, (a, b, c), (warning,)), (c,)),
    ]


def test_exactly_full_batch_has_no_trailing_progress() -> None:
    batches: list[tuple[ActivityTrack, ...]] = []
    a, b = make_track("a"), make_track("b")

    loader.consume_load_results(
        ROOT,
        2,
        [(a, None), (b, None)],
        [],
        [],
        lambda _report, batch: batches.append(batch),
        1,
        None,
    )

    assert batches == [(a,), (b,)]


def write_copy(path: Path, points: int, **extra: Any) -> None:
    path.parent.mkdir(exist_ok=True)
    polyline = [[1.0, index / 1_000] for index in range(points)]
    path.write_text(json.dumps({"polyline": polyline, **extra}), encoding="utf-8")


def loaded_sources(report: LoadReport) -> list[tuple[str, int]]:
    return [
        (track.source_file.relative_to(report.root).as_posix(), len(track.points))
        for track in report.tracks
    ]


@pytest.mark.parametrize("workers", [1, 3])
@pytest.mark.parametrize("batch_size", [1, 2, 50])
def test_copies_in_other_folders_are_loaded_once(
    tmp_path: Path, workers: int, batch_size: int
) -> None:
    # Activity 1 has its details in the last folder, activity 2 in the first.
    for folder, first, second in (("a", 2, 5), ("b", 3, 4), ("c", 6, 5)):
        write_copy(tmp_path / folder / "1.json", first, summary={"activityId": 1})
        write_copy(tmp_path / folder / "2.json", second, summary={"activityId": 2})
    write_copy(tmp_path / "c" / "3.json", 2, summary={"activityId": 3})
    published: list[ActivityTrack] = []
    totals: list[int] = []

    def progress(report: LoadReport, batch: tuple[ActivityTrack, ...]) -> None:
        published.extend(batch)
        totals.append(report.files_read)
        # The window only appends, so earlier tracks must stay in place.
        assert report.tracks == tuple(published)

    report = loader.load_directory_with_workers(
        tmp_path, None, workers, progress, batch_size
    )

    assert loaded_sources(report) == [("c/1.json", 6), ("a/2.json", 5), ("c/3.json", 2)]
    assert report.tracks == tuple(published)
    assert set(totals) == {7}
    assert report.files_read == 7
    assert report.warnings == ()
    assert loader.load_directory(tmp_path) == report


def test_first_copy_wins_under_different_file_names(tmp_path: Path) -> None:
    write_copy(tmp_path / "5.json", 2, activityId=5)
    write_copy(tmp_path / "a.json", 3, activityId=5)
    write_copy(tmp_path / "b.json", 3, activityId=9)
    write_copy(tmp_path / "x" / "b.json", 4, activityId=9)
    write_copy(tmp_path / "x" / "9.json", 5, activityId=9)

    report = loader.load_directory(tmp_path)

    assert loaded_sources(report) == [("5.json", 2), ("b.json", 3)]
    assert report.files_read == 5


def test_files_without_an_activity_id_are_never_merged(tmp_path: Path) -> None:
    write_copy(tmp_path / "a" / "1.json", 2, activityId=1)
    write_copy(tmp_path / "b" / "1.json", 2)
    write_copy(tmp_path / "c" / "1.json", 2)
    write_copy(tmp_path / "d.json", 2, owner={"id": 7})
    write_copy(tmp_path / "e.json", 2, owner={"id": 7})

    report = loader.load_directory(tmp_path)

    assert loaded_sources(report) == [
        ("b/1.json", 2),
        ("c/1.json", 2),
        ("a/1.json", 2),
        ("d.json", 2),
        ("e.json", 2),
    ]


def test_unreadable_copy_is_reported_beside_the_loaded_one(tmp_path: Path) -> None:
    write_copy(tmp_path / "a" / "1.json", 0, activityId=1)
    write_copy(tmp_path / "b" / "1.json", 2, activityId=1)

    report = loader.load_directory(tmp_path)

    assert loaded_sources(report) == [("b/1.json", 2)]
    assert report.warnings == (
        LoadWarning(tmp_path / "a" / "1.json", "No track points found"),
    )


def test_vanished_file_is_a_retryable_warning(tmp_path: Path) -> None:
    path = tmp_path / "gone.json"

    assert loader.load_activity_result(path, None) == (
        None,
        LoadWarning(
            path, f"[Errno 2] No such file or directory: '{path}'", retryable=True
        ),
    )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("[]", "Activity file must contain a JSON object"),
        ("{}", "No track points found"),
        ("", "Expecting value: line 1 column 1 (char 0)"),
    ],
)
def test_unusable_file_is_a_permanent_warning(
    tmp_path: Path, content: str, message: str
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(content, encoding="utf-8")

    assert loader.load_activity_result_from_work((path, None)) == (
        None,
        LoadWarning(path, message, retryable=False),
    )
