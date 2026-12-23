from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import activity_map.tiles as tiles
from activity_map.tiles import (
    DOWNLOAD_BURST,
    MAX_DISK_CACHE_BYTES,
    MAX_DISK_CACHE_TILES,
    MIN_CACHE_SECONDS,
    MIN_DOWNLOAD_INTERVAL_SECONDS,
    OSM_TILE_URL,
    OSM_USER_AGENT,
    TileCache,
    TileCoordinate,
    default_tile_cache_directory,
)

TILE = TileCoordinate(zoom=3, x=4, y=5)


class RecordingTileCache(TileCache):
    """Answers downloads from memory and keeps the order of its steps."""

    result = b"tile"

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.steps: list[object] = []

    def _pace_download(self) -> None:
        self.steps.append("pace")

    def _download_tile(self, coordinate: TileCoordinate) -> bytes:
        self.steps.append(coordinate)
        return self.result


def column(x: int) -> TileCoordinate:
    return TileCoordinate(zoom=5, x=x, y=0)


def store(cache: TileCache, x: int, size: int, modified: int | None = None) -> Path:
    """Store a tile; an older column is always the older tile."""
    path = cache.tile_path(column(x))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    timestamp = 1_000 + x if modified is None else modified
    os.utime(path, (timestamp, timestamp))
    cache.prune_cache(path)
    return path


def stored_columns(cache: TileCache) -> list[int]:
    return sorted(int(path.parent.name) for path in cache.root.rglob("*.png"))


def names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def test_cache_defaults(tmp_path: Path) -> None:
    cache = TileCache(tmp_path)

    assert (cache.root, cache.url_template, cache.user_agent) == (
        tmp_path,
        OSM_TILE_URL,
        OSM_USER_AGENT,
    )
    assert cache.minimum_cache_seconds == MIN_CACHE_SECONDS
    assert cache.minimum_download_interval_seconds == MIN_DOWNLOAD_INTERVAL_SECONDS
    assert cache.download_burst == DOWNLOAD_BURST
    assert cache.maximum_cache_bytes == MAX_DISK_CACHE_BYTES
    assert cache.maximum_cache_tiles == MAX_DISK_CACHE_TILES


@pytest.mark.parametrize(
    ("value", "burst", "limit"), [(-1, 1, 0), (0, 1, 0), (1, 1, 1), (2, 2, 2)]
)
def test_cache_limits_are_clamped(
    tmp_path: Path, value: int, burst: int, limit: int
) -> None:
    cache = TileCache(
        tmp_path,
        download_burst=value,
        maximum_cache_bytes=value,
        maximum_cache_tiles=value,
    )

    assert cache.download_burst == burst
    assert cache.maximum_cache_bytes == limit
    assert cache.maximum_cache_tiles == limit


def test_cache_root_expands_the_home_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", "/home/synthetic")

    cache = TileCache(Path("~/tiles"))

    assert cache.tile_path(TILE) == Path("/home/synthetic/tiles/3/4/5.png")


@pytest.mark.parametrize("cache_home", ["", "/xdg"])
def test_empty_environment_values_count_as_unset(
    monkeypatch: pytest.MonkeyPatch, cache_home: str
) -> None:
    monkeypatch.setenv("HOME", "/home/synthetic")
    monkeypatch.setenv("ACTIVITY_MAP_TILE_CACHE_DIR", "")
    monkeypatch.setenv("XDG_CACHE_HOME", cache_home)

    root = Path(cache_home or "/home/synthetic/.cache")

    assert default_tile_cache_directory() == root / "GarminActivityMap/map_tiles/osm"


def test_load_cached_tile(tmp_path: Path) -> None:
    cache = TileCache(tmp_path)
    assert cache.load_cached_tile(column(1)) is None

    store(cache, x=1, size=3)

    assert cache.load_cached_tile(column(1)) == b"xxx"


@pytest.mark.parametrize(("limit", "fresh"), [(100, False), (101, True)])
def test_tile_expires_when_it_reaches_the_minimum_age(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: int, fresh: bool
) -> None:
    cache = TileCache(tmp_path, minimum_cache_seconds=limit)
    store(cache, x=1, size=1, modified=900)
    monkeypatch.setattr(tiles, "time", SimpleNamespace(time=lambda: 1_000.0))

    assert cache.is_cached_tile_fresh(column(1)) is fresh


def test_fetched_tile_is_paced_stored_and_then_reused(tmp_path: Path) -> None:
    cache = RecordingTileCache(tmp_path)

    assert cache.fetch_tile(TILE) == b"tile"
    assert cache.fetch_tile(TILE) == b"tile"

    assert cache.steps == ["pace", TILE]
    assert cache.tile_path(TILE).read_bytes() == b"tile"


def test_empty_download_keeps_the_stale_tile(tmp_path: Path) -> None:
    cache = RecordingTileCache(tmp_path)
    cache.result = b""
    assert cache.fetch_tile(column(1)) is None
    assert stored_columns(cache) == []

    path = store(cache, x=1, size=3)

    assert cache.fetch_tile(column(1)) == b"xxx"
    assert path.read_bytes() == b"xxx"
    assert cache.steps == ["pace", column(1)] * 2


def test_tile_is_written_through_a_synced_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    cache = RecordingTileCache(tmp_path)

    cache.fetch_tile(TILE)

    directory = tmp_path / "3" / "4"
    assert options == [{"dir": directory, "prefix": ".5.png.", "delete": False}]
    assert synced_sizes == [4]
    assert names(directory) == ["5.png"]


def test_failed_replace_returns_the_tile_without_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def busy(_self: Path, _target: Path) -> Path:
        raise OSError("busy")

    monkeypatch.setattr(Path, "replace", busy)
    cache = RecordingTileCache(tmp_path)

    assert cache.fetch_tile(TILE) == b"tile"
    assert names(tmp_path / "3" / "4") == []


def test_failure_to_create_the_temporary_file_returns_the_tile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(**_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", full)

    assert RecordingTileCache(tmp_path).fetch_tile(TILE) == b"tile"


def test_discarding_the_last_tile_removes_empty_directories(tmp_path: Path) -> None:
    root = tmp_path / "tiles"
    cache = TileCache(root)
    store(cache, x=1, size=1)
    store(cache, x=2, size=1)

    cache.discard_tile(column(1))
    assert names(root / "5") == ["2"]

    cache.discard_tile(column(2))
    assert names(root) == []


def test_tiles_are_kept_up_to_exactly_the_byte_limit(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_bytes=10)
    store(cache, x=1, size=4)
    store(cache, x=2, size=6)
    assert stored_columns(cache) == [1, 2]

    store(cache, x=3, size=1)
    assert stored_columns(cache) == [2, 3]
    assert not (tmp_path / "5" / "1").exists()

    store(cache, x=4, size=3)
    assert stored_columns(cache) == [2, 3, 4]
    store(cache, x=5, size=1)
    assert stored_columns(cache) == [3, 4, 5]


def test_tiles_are_kept_up_to_exactly_the_tile_limit(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_tiles=2)
    for x in (1, 2):
        store(cache, x=x, size=1)
    assert stored_columns(cache) == [1, 2]

    store(cache, x=3, size=1)
    assert stored_columns(cache) == [2, 3]


def test_eviction_order_is_age_then_path(tmp_path: Path) -> None:
    writer = TileCache(tmp_path)
    for x, modified in ((1, 300), (2, 200), (4, 100), (3, 100)):
        store(writer, x=x, size=1, modified=modified)

    remaining = []
    for limit in (3, 2, 1, 0):
        TileCache(tmp_path, maximum_cache_tiles=limit).prune_cache()
        remaining.append(stored_columns(writer))

    assert remaining == [[1, 2, 4], [1, 2], [1], []]


def test_discarded_tile_frees_its_bytes(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_bytes=10)
    store(cache, x=1, size=4)
    store(cache, x=2, size=3)

    cache.discard_tile(column(1))
    cache.discard_tile(column(1))
    store(cache, x=3, size=7)
    assert stored_columns(cache) == [2, 3]

    store(cache, x=4, size=1)
    assert stored_columns(cache) == [3, 4]


def test_undeletable_tile_is_absent_until_it_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = RecordingTileCache(tmp_path)
    cache.maximum_cache_bytes = 10
    path = store(cache, x=1, size=6)

    def denied(_self: Path, **_kwargs: object) -> None:
        raise PermissionError("read-only")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", denied)
        cache.discard_tile(column(1))

    assert path.exists()
    assert cache.load_cached_tile(column(1)) is None
    # The file still takes up its bytes.
    store(cache, x=2, size=4)
    assert stored_columns(cache) == [1, 2]

    assert cache.fetch_tile(column(1)) == b"tile"
    assert cache.load_cached_tile(column(1)) == b"tile"


def test_replaced_tile_counts_only_its_new_size(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_bytes=10)
    store(cache, x=1, size=8)
    store(cache, x=1, size=3)
    store(cache, x=2, size=7)
    assert stored_columns(cache) == [1, 2]

    store(cache, x=2, size=8)
    assert stored_columns(cache) == [2]


def test_externally_removed_tile_frees_its_bytes(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_bytes=10)
    removed = store(cache, x=1, size=4)
    store(cache, x=2, size=3)

    removed.unlink()
    cache.prune_cache(removed)
    cache.prune_cache(removed)
    store(cache, x=1, size=7)
    assert stored_columns(cache) == [1, 2]

    store(cache, x=3, size=1)
    assert stored_columns(cache) == [2, 3]


def test_vanished_tile_is_skipped_during_eviction(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_tiles=2)
    vanished = store(cache, x=1, size=1)
    store(cache, x=2, size=1)
    vanished.unlink()

    store(cache, x=3, size=1)

    assert stored_columns(cache) == [2, 3]


def test_eviction_skips_an_entry_that_cannot_be_removed(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_tiles=3)
    blocker = tmp_path / "5" / "1" / "0.png"
    blocker.mkdir(parents=True)
    os.utime(blocker, (1, 1))

    remaining = []
    for x in range(2, 7):
        store(cache, x=x, size=1)
        remaining.append(stored_columns(cache))

    # The blocker keeps its place, so only the oldest other tile has to go.
    assert remaining == [[1, 2], [1, 2, 3], [1, 3, 4], [1, 4, 5], [1, 5, 6]]
    assert blocker.is_dir()


def test_eviction_ends_when_only_undeletable_entries_remain(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_tiles=1)
    for x in (1, 2):
        blocker = tmp_path / "5" / str(x) / "0.png"
        blocker.mkdir(parents=True)
        os.utime(blocker, (x, x))

    store(cache, x=3, size=1)

    assert stored_columns(cache) == [1, 2]


def test_undeletable_tile_still_counts_and_is_evicted_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = TileCache(tmp_path, maximum_cache_bytes=10)
    locked = store(cache, x=1, size=4)
    store(cache, x=2, size=3)
    store(cache, x=3, size=3)
    unlink = Path.unlink

    def deny_locked(self: Path, missing_ok: bool = False) -> None:
        if self == locked:
            raise PermissionError("in use")
        unlink(self, missing_ok=missing_ok)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", deny_locked)
        store(cache, x=4, size=2)
        assert stored_columns(cache) == [1, 3, 4]
        assert cache.load_cached_tile(column(1)) == b"xxxx"

    store(cache, x=5, size=2)
    assert stored_columns(cache) == [3, 4, 5]


def test_known_tiles_are_not_rescanned_for_every_download(tmp_path: Path) -> None:
    cache = TileCache(tmp_path, maximum_cache_tiles=2)
    store(cache, x=1, size=1)
    store(TileCache(tmp_path), x=2, size=1)

    cache._store_tile(cache.tile_path(column(3)), b"x")
    assert stored_columns(cache) == [1, 2, 3]

    cache.prune_cache()
    assert stored_columns(cache) == [2, 3]


def test_scan_skips_unreadable_tiles_and_other_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = TileCache(tmp_path)
    present = [store(writer, x=x, size=1) for x in (1, 2)]
    other = tmp_path / "note.txt"
    other.write_bytes(b"x" * 100)
    rglob = Path.rglob

    def with_vanished_tile(self: Path, pattern: str) -> Iterator[Path]:
        yield tmp_path / "5" / "0" / "0.png"
        yield from rglob(self, pattern)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "rglob", with_vanished_tile)
        TileCache(tmp_path, maximum_cache_bytes=1).prune_cache()

    assert [path.exists() for path in present] == [False, True]
    assert other.exists()


def test_nothing_is_evicted_before_the_first_scan(tmp_path: Path) -> None:
    store(TileCache(tmp_path), x=1, size=1)
    cache = TileCache(tmp_path, maximum_cache_tiles=0)

    cache._evict_oldest_tiles()

    assert stored_columns(cache) == [1]
