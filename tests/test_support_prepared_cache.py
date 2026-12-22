from __future__ import annotations

import hashlib
import marshal
import os
import tempfile
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import activity_map.prepared_cache as prepared_cache
from activity_map.geo import ProjectedPoint
from activity_map.models import LoadReport, LoadWarning
from activity_map.prepared_cache import (
    CACHE_DIRECTORY_ENVIRONMENT,
    CACHE_DISABLED_ENVIRONMENT,
    CACHE_SCHEMA_VERSION,
    PreparedGeometryCache,
    dataset_identity,
    default_cache_directory,
    encode_snapshot,
    geometry_signature,
)
from activity_map.render import (
    SIMPLIFICATION_TOLERANCE,
    ProjectedBounds,
    RenderLevel,
    RenderTrack,
)

FINGERPRINT = (("one.json", 10, 20),)
LINE = ((ProjectedPoint(0.25, 0.5), ProjectedPoint(0.5, 0.75)),)
RENDER_TRACK = RenderTrack(
    activity_id="1",
    name="One",
    segments=LINE,
    simplified_segments=LINE,
    marker=ProjectedPoint(0.375, 0.625),
    label_anchor=None,
    bounds=ProjectedBounds(0.25, 0.5, 0.5, 0.75),
    levels=(RenderLevel(SIMPLIFICATION_TOLERANCE, LINE, 2),),
)


@pytest.fixture(autouse=True)
def enabled_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CACHE_DISABLED_ENVIRONMENT, raising=False)


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    path = tmp_path / "dataset"
    path.mkdir()
    return path


@pytest.fixture
def cache(tmp_path: Path) -> PreparedGeometryCache:
    return PreparedGeometryCache(tmp_path / "nested" / "cache")


def report_for(dataset: Path) -> LoadReport:
    warning = LoadWarning(dataset / "bad.json", "No track points found")
    return LoadReport(root=dataset, files_read=2, tracks=(), warnings=(warning,))


def store_bytes(cache: PreparedGeometryCache, dataset: Path, content: bytes) -> None:
    cache.root.mkdir(parents=True)
    cache.cache_path(dataset).write_bytes(content)


def store_payload(cache: PreparedGeometryCache, dataset: Path, payload: Any) -> None:
    store_bytes(cache, dataset, zlib.compress(marshal.dumps(payload)))


def valid_payload(dataset: Path) -> dict[str, Any]:
    return encode_snapshot(dataset, FINGERPRINT, report_for(dataset), (RENDER_TRACK,))


def names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def test_root_is_expanded_and_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(CACHE_DIRECTORY_ENVIRONMENT, str(tmp_path / "configured"))

    assert PreparedGeometryCache(Path("~/a/../b")).root == tmp_path / "b"
    assert PreparedGeometryCache().root == tmp_path / "configured"


@pytest.mark.parametrize(
    ("configured", "cache_home", "expected"),
    [
        ("/configured", "/xdg", "/configured"),
        ("", "/xdg", "/xdg/GarminActivityMap/prepared"),
        (None, "/xdg", "/xdg/GarminActivityMap/prepared"),
        (None, "", "/home/synthetic/.cache/GarminActivityMap/prepared"),
        (None, None, "/home/synthetic/.cache/GarminActivityMap/prepared"),
    ],
)
def test_default_cache_directory(
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    cache_home: str | None,
    expected: str,
) -> None:
    monkeypatch.setenv("HOME", "/home/synthetic")
    for name, value in (
        ("ACTIVITY_MAP_PREPARED_CACHE_DIR", configured),
        ("XDG_CACHE_HOME", cache_home),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)

    assert default_cache_directory() == Path(expected)


@pytest.mark.parametrize(("value", "enabled"), [("1", False), ("0", True), ("", True)])
def test_only_the_value_one_disables_the_cache(
    cache: PreparedGeometryCache,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    enabled: bool,
) -> None:
    monkeypatch.setenv("ACTIVITY_MAP_DISABLE_PREPARED_CACHE", value)

    assert cache.enabled is enabled


def test_fingerprint_lists_activity_files_outside_the_cache(dataset: Path) -> None:
    (dataset / "sub").mkdir()
    (dataset / "cache").mkdir()
    for name, size, modified in (
        ("sub/b.json", 3, 2_000_000_001),
        ("a.json", 5, 1_000_000_007),
        ("cache/old.json", 1, 1_000_000_000),
    ):
        path = dataset / name
        path.write_bytes(b"x" * size)
        os.utime(path, ns=(0, modified))

    fingerprint = PreparedGeometryCache(dataset / "cache").fingerprint(dataset)

    assert fingerprint == (
        ("a.json", 5, 1_000_000_007),
        ("sub/b.json", 3, 2_000_000_001),
    )


def test_dataset_identity_hashes_the_resolved_path() -> None:
    expected = hashlib.sha256(b"/synthetic/dataset").hexdigest()

    assert dataset_identity(Path("/synthetic/other/../dataset")) == expected


def test_geometry_signature_covers_every_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = SimpleNamespace(implementation=SimpleNamespace(cache_tag="tag"))
    for name, value in (
        ("CACHE_SCHEMA_VERSION", 1),
        ("LOD_TOLERANCES", (0.5, 0.25)),
        ("SIMPLIFICATION_TOLERANCE", 0.25),
        ("MAX_CONTINUOUS_SEGMENT_METERS", 2.0),
        ("MIN_RENDERED_TRACK_POINTS", 3),
        ("MAX_CONTINUOUS_WORLD_STEP", 4.0),
        ("sys", runtime),
        ("parser_signature", lambda: {"b": 1, "a": 2}),
    ):
        monkeypatch.setattr(prepared_cache, name, value)
    encoded = (
        b'{"lod_tolerances":[0.5,0.25],"max_continuous_segment_meters":2.0,'
        b'"max_continuous_world_step":4.0,"min_rendered_track_points":3,'
        b'"parser":{"a":2,"b":1},"python_cache_tag":"tag","schema":1,'
        b'"simplification_tolerance":0.25}'
    )

    assert geometry_signature() == hashlib.sha256(encoded).hexdigest()[:16]


def test_cache_path_combines_dataset_and_parameters(
    cache: PreparedGeometryCache, dataset: Path
) -> None:
    expected = f"{dataset_identity(dataset)}-{geometry_signature()}.bin"

    assert cache.cache_path(dataset) == cache.root / expected


def test_saved_snapshot_is_loaded_again(
    cache: PreparedGeometryCache, dataset: Path
) -> None:
    report = report_for(dataset)

    cache.save(dataset, FINGERPRINT, report, (RENDER_TRACK,))

    assert cache.load(dataset, FINGERPRINT) == (report, (RENDER_TRACK,))
    assert cache.load(dataset, (("one.json", 10, 21),)) is None


def test_disabled_cache_neither_saves_nor_loads(
    cache: PreparedGeometryCache, dataset: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CACHE_DISABLED_ENVIRONMENT, "1")
    cache.save(dataset, FINGERPRINT, report_for(dataset), ())
    assert not cache.root.exists()

    store_payload(cache, dataset, valid_payload(dataset))
    assert cache.load(dataset, FINGERPRINT) is None
    monkeypatch.delenv(CACHE_DISABLED_ENVIRONMENT)
    assert cache.load(dataset, FINGERPRINT) is not None


@pytest.mark.parametrize(
    "changes",
    [
        {"schema": CACHE_SCHEMA_VERSION - 1},
        {"parameters": "other"},
        {"fingerprint": [["two.json", 10, 20]]},
        {"fingerprint": [["one.json"]]},
        {"fingerprint": None},
        {"files_read": float("inf")},
        {"files_read": "many"},
        {"warnings": [["bad.json"]]},
        {"tracks": [{}]},
        {"render_tracks": ["text"]},
    ],
)
def test_unusable_snapshot_fields_are_a_cache_miss(
    cache: PreparedGeometryCache, dataset: Path, changes: dict[str, Any]
) -> None:
    store_payload(cache, dataset, {**valid_payload(dataset), **changes})

    assert cache.load(dataset, FINGERPRINT) is None


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not compressed",
        zlib.compress(b""),
        zlib.compress(marshal.dumps([1, 2])),
        zlib.compress(marshal.dumps([1, 2])[:-2]),
    ],
)
def test_unreadable_snapshot_bytes_are_a_cache_miss(
    cache: PreparedGeometryCache, dataset: Path, content: bytes
) -> None:
    store_bytes(cache, dataset, content)

    assert cache.load(dataset, FINGERPRINT) is None


def test_missing_snapshot_is_a_cache_miss(
    cache: PreparedGeometryCache, dataset: Path
) -> None:
    assert cache.load(dataset, FINGERPRINT) is None


def test_snapshot_is_written_privately_and_atomically(
    cache: PreparedGeometryCache, dataset: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    options: list[dict[str, Any]] = []
    synced_sizes: list[int] = []
    create = tempfile.NamedTemporaryFile

    def recording_create(**kwargs: Any) -> Any:
        options.append(kwargs)
        return create(**kwargs)

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", recording_create)
    monkeypatch.setattr(
        os, "fsync", lambda handle: synced_sizes.append(os.fstat(handle).st_size)
    )

    cache.save(dataset, FINGERPRINT, report_for(dataset), (RENDER_TRACK,))

    snapshot = cache.cache_path(dataset)
    content = snapshot.read_bytes()
    assert options == [
        {
            "mode": "wb",
            "dir": cache.root,
            "prefix": f".{snapshot.name}.",
            "delete": False,
        }
    ]
    assert synced_sizes == [len(content)]
    assert marshal.loads(zlib.decompress(content)) == valid_payload(dataset)
    assert content[:2] == b"\x78\x01", "header of the fastest compression level"
    assert snapshot.stat().st_mode & 0o777 == 0o600
    assert cache.root.stat().st_mode & 0o777 == 0o700
    assert names(cache.root) == [snapshot.name]


def test_failed_replace_leaves_the_previous_snapshot(
    cache: PreparedGeometryCache, dataset: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_bytes(cache, dataset, b"previous")

    def busy(_self: Path, _target: Path) -> Path:
        raise OSError("busy")

    monkeypatch.setattr(Path, "replace", busy)

    with pytest.raises(OSError, match="^busy$"):
        cache.save(dataset, FINGERPRINT, report_for(dataset), ())

    assert names(cache.root) == [cache.cache_path(dataset).name]
    assert cache.cache_path(dataset).read_bytes() == b"previous"


def test_failure_to_create_the_temporary_file_is_reported(
    cache: PreparedGeometryCache, dataset: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(**_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", full)

    with pytest.raises(OSError, match="^disk full$"):
        cache.save(dataset, FINGERPRINT, report_for(dataset), ())


def test_saving_discards_only_outdated_snapshots_of_the_dataset(
    cache: PreparedGeometryCache, dataset: Path
) -> None:
    identity = dataset_identity(dataset)
    kept = {f"{identity}-old.txt", "other-old.bin", "other-old.json"}
    cache.root.mkdir(parents=True)
    for name in {*kept, f"{identity}-old.bin", f"{identity}-old.json"}:
        (cache.root / name).write_bytes(b"old")

    cache.save(dataset, FINGERPRINT, report_for(dataset), ())

    assert set(names(cache.root)) == {*kept, cache.cache_path(dataset).name}


def test_outdated_snapshot_may_vanish_during_cleanup(
    cache: PreparedGeometryCache, dataset: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache.root.mkdir(parents=True)
    (cache.root / f"{dataset_identity(dataset)}-old.bin").write_bytes(b"old")
    unlink = Path.unlink

    def lose_race(self: Path, missing_ok: bool = False) -> None:
        unlink(self)
        unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", lose_race)

    cache.discard_outdated_snapshots(dataset)

    assert names(cache.root) == []
