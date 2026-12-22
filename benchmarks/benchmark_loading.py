from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import statistics
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("ACTIVITY_MAP_DISABLE_TILES", "1")

from PyQt6.QtWidgets import QApplication

from activity_map.loader import load_directory_parallel
from activity_map.loading import load_and_prepare_directory
from activity_map.render import prepare_tracks_parallel
from activity_map.widgets import MapCanvas

MAX_PREPARED_CACHE_COLD_RATIO = 2.75


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark loading 1,000 synthetic tracks through first display."
    )
    parser.add_argument("--tracks", type=positive_int, default=1_000)
    parser.add_argument("--points-per-track", type=positive_int, default=300)
    parser.add_argument("--samples", type=positive_int, default=3)
    parser.add_argument("--loader-workers", type=positive_int, default=1)
    parser.add_argument("--prepare-workers", type=positive_int, default=1)
    parser.add_argument(
        "--use-prepared-cache",
        action="store_true",
        help="Include the versioned prepared-geometry cache in repeated samples.",
    )
    parser.add_argument("--width", type=positive_int, default=1_200)
    parser.add_argument("--height", type=positive_int, default=760)
    parser.add_argument(
        "--max-load-to-display-ms",
        type=float,
        help="Exit non-zero when the best CPU time per stage sums above this limit.",
    )
    parser.add_argument(
        "--require-prepared-cache-benefit",
        action="store_true",
        help=(
            "Require a warm prepared load to beat cold load plus preparation and "
            "bound the first cached load relative to that baseline."
        ),
    )
    return parser.parse_args(argv)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def write_dataset(root: Path, tracks: int, points_per_track: int) -> None:
    for track_index in range(tracks):
        points = [
            {
                "lat": 52.5 + point_index * 0.000002,
                "lon": 13.4 + point_index * 0.0000025,
            }
            for point_index in range(points_per_track)
        ]
        (root / f"{track_index:06d}.json").write_text(
            json.dumps(
                {
                    "summary": {
                        "activityId": track_index,
                        "activityName": f"Synthetic {track_index}",
                    },
                    "details": {"geoPolylineDTO": {"polyline": points}},
                }
            ),
            encoding="utf-8",
        )


@dataclass(frozen=True, slots=True)
class Timing:
    """Wall-clock median for reporting, best CPU time for reproducible gates.

    CPU time excludes waiting for a processor that other programs keep busy.
    """

    median_ms: float
    best_cpu_ms: float


def measure(operation: Callable[[], object], samples: int) -> Timing:
    timings = []
    cpu_timings = []
    for _ in range(samples):
        started = time.perf_counter()
        cpu_started = cpu_seconds()
        operation()
        cpu_timings.append((cpu_seconds() - cpu_started) * 1_000.0)
        timings.append((time.perf_counter() - started) * 1_000.0)
    return Timing(statistics.median(timings), min(cpu_timings))


def cpu_seconds() -> float:
    """Return CPU time of this process and its finished worker processes."""
    times = os.times()
    return times.user + times.system + times.children_user + times.children_system


def load_without_snapshot(root: Path, cache_directory: Path) -> None:
    shutil.rmtree(cache_directory, ignore_errors=True)
    load_and_prepare_directory(root)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if args.use_prepared_cache:
        os.environ.pop("ACTIVITY_MAP_DISABLE_PREPARED_CACHE", None)
    else:
        os.environ["ACTIVITY_MAP_DISABLE_PREPARED_CACHE"] = "1"
    application = QApplication.instance() or QApplication([])
    canvas = MapCanvas()
    canvas.resize(args.width, args.height)
    with tempfile.TemporaryDirectory(prefix="activity-map-benchmark-") as directory:
        root = Path(directory)
        if args.use_prepared_cache:
            os.environ["ACTIVITY_MAP_PREPARED_CACHE_DIR"] = str(root / "prepared-cache")
        dataset_write = measure(
            lambda: write_dataset(root, args.tracks, args.points_per_track),
            1,
        )

        reports = []
        load = measure(
            lambda: reports.append(
                load_directory_parallel(root, workers=args.loader_workers)
            ),
            args.samples,
        )
        report = reports[-1]

        prepared_results = []
        prepare = measure(
            lambda: prepared_results.append(
                prepare_tracks_parallel(
                    report.tracks,
                    workers=args.prepare_workers,
                )
            ),
            args.samples,
        )
        prepared = prepared_results[-1]

        set_tracks = measure(
            lambda: canvas.set_prepared_tracks(report.tracks, prepared),
            args.samples,
        )
        first_display = measure(canvas.render_to_pixmap, args.samples)
        prepared_cache_size_bytes = None
        cold_cached: Timing | None = None
        cached: Timing | None = None
        if args.use_prepared_cache:
            cold_cached = measure(
                lambda: load_without_snapshot(root, root / "prepared-cache"),
                args.samples,
            )
            prepared_cache_size_bytes = sum(
                path.stat().st_size for path in (root / "prepared-cache").glob("*.bin")
            )
            cached = measure(
                lambda: load_and_prepare_directory(root),
                args.samples,
            )

    stages = (load, prepare, set_tracks, first_display)
    load_to_display_ms = sum(stage.median_ms for stage in stages)
    load_to_display_cpu_ms = sum(stage.best_cpu_ms for stage in stages)
    print("# Activity load-to-display benchmark")
    print()
    print(f"- Platform: {platform.platform()}")
    print(f"- Python: {platform.python_version()}")
    print(f"- Tracks: {args.tracks:,}")
    print(f"- Points per track: {args.points_per_track:,}")
    print(f"- Total source points: {args.tracks * args.points_per_track:,}")
    print(f"- Samples: {args.samples}")
    print(f"- Loader workers: {args.loader_workers}")
    print(f"- Preparation workers: {args.prepare_workers}")
    print(f"- Prepared cache: {'enabled' if args.use_prepared_cache else 'disabled'}")
    if prepared_cache_size_bytes is not None:
        print(f"- Prepared snapshot size: {prepared_cache_size_bytes / 2**20:.2f} MiB")
    print(f"- Canvas: {args.width} × {args.height}")
    print()
    print("| Operation | Median |")
    print("|---|---:|")
    print(
        "| Synthetic dataset generation (excluded) | "
        f"{dataset_write.median_ms:.2f} ms |"
    )
    print(f"| File loading and validation | {load.median_ms:.2f} ms |")
    print(f"| Render preparation | {prepare.median_ms:.2f} ms |")
    print(f"| Canvas indexing and retained paths | {set_tracks.median_ms:.2f} ms |")
    print(f"| First offscreen display | {first_display.median_ms:.2f} ms |")
    if cold_cached is not None:
        print(
            f"| First cached load (including write) | {cold_cached.median_ms:.2f} ms |"
        )
    if cached is not None:
        print(f"| Repeat cached prepared snapshot | {cached.median_ms:.2f} ms |")
    print(f"| **Load to first display** | **{load_to_display_ms:.2f} ms** |")
    print(
        "| **Load to first display, best CPU time** | "
        f"{load_to_display_cpu_ms:.2f} ms |"
    )

    canvas.shutdown_tiles()
    del application
    limit = args.max_load_to_display_ms
    if limit is not None and load_to_display_cpu_ms > limit:
        print()
        print(
            f"FAIL: {load_to_display_cpu_ms:.2f} ms exceeds "
            f"{limit:.2f} ms CPU load-to-display limit"
        )
        return 1
    if args.require_prepared_cache_benefit:
        failure = prepared_cache_failure(
            load.best_cpu_ms + prepare.best_cpu_ms, cold_cached, cached
        )
        if failure is not None:
            print(f"FAIL: {failure}")
            return 1
    return 0


def prepared_cache_failure(
    cold_prepare_ms: float,
    cold_cached: Timing | None,
    cached: Timing | None,
) -> str | None:
    if cold_cached is None or cached is None:
        return "--require-prepared-cache-benefit needs --use-prepared-cache"
    if cached.best_cpu_ms >= cold_prepare_ms:
        return (
            f"{cached.best_cpu_ms:.2f} ms cached load does not beat "
            f"{cold_prepare_ms:.2f} ms cold load plus preparation"
        )
    if cold_cached.best_cpu_ms > cold_prepare_ms * MAX_PREPARED_CACHE_COLD_RATIO:
        return (
            f"{cold_cached.best_cpu_ms:.2f} ms first cached load exceeds "
            f"{MAX_PREPARED_CACHE_COLD_RATIO:g} times the "
            f"{cold_prepare_ms:.2f} ms cold baseline"
        )
    return None


if __name__ == "__main__":
    raise SystemExit(main())
