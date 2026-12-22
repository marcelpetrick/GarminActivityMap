# Activity Map Speed Improvement Plan — 2026-06-23

## Executive Summary

The multi-second desktop stutter is caused primarily by synchronous detailed
track painting, not by OpenStreetMap tile loading. With 1,000 synthetic tracks
and 300 points per track, broad and simplified rendering stay near a 16.7 ms
60-FPS budget, while full-geometry rendering takes hundreds of milliseconds per
frame. Larger real exports can cross into seconds because work scales with all
selected points, even when most tracks are outside the viewport.

The highest-value fix is to stop rebuilding and submitting full geometry from
Python on every interaction frame. The target architecture should:

1. load and prepare data away from the GUI thread;
2. index tracks spatially and cull non-visible geometry;
3. prebuild retained vector geometry at several pixel-error levels;
4. use one batched path draw per color/layer instead of one `drawLine` call per
   edge;
5. render a cached map image during active gestures and refine after input
   settles;
6. move to a GPU-backed scene only if the optimized Qt raster path cannot meet
   the frame budget.

## Reproducible Benchmark

Run the synthetic benchmark without private Garmin data:

```bash
source .venv/bin/activate
python benchmarks/benchmark_map_render.py \
  --tracks 1000 \
  --points-per-track 300 \
  --frames 12
```

The baseline below was captured with the 2026-06-23 version of the script, which
measured:

- render preparation;
- `MapCanvas.set_tracks`, including render preparation and viewport fitting;
- marker-tier frames;
- simplified-tier frames;
- full-geometry frames;
- repeated deep-zoom pans;
- repeated deep-zoom wheel zooms.

The current script times `set_prepared_tracks` with already prepared tracks,
replaces the full-geometry frames with adaptive level of detail, and adds two
cached-gesture scenarios, so its rows do not map one to one to that baseline.

It intentionally disables network tiles and uses offscreen Qt. This isolates
CPU-side track rendering. Run it on the target desktop with the normal display
backend as a second data point. Record CPU, Python, Qt, resolution, track count,
point count, median, p95, and maximum frame time.

Tilt is not benchmarked because the application has no tilt state or
perspective renderer. Tilt should be treated as a future renderer requirement,
not as a current interaction case.

## Baseline Evidence

Baseline captured on 2026-06-23:

- CPU: Intel Core i9-12900H;
- operating mode: Linux, offscreen Qt;
- Python: 3.14.5;
- PyQt/Qt: 6.11.0;
- canvas: 1200 × 760;
- dataset: 1,000 tracks × 300 points = 300,000 source points;
- tiles: disabled;
- labels: disabled.

Observed initial run:

| Scenario | Result |
|---|---:|
| `prepare_tracks` | about 529 ms |
| Broad zoom, marker geometry | about 12 ms median |
| Intermediate zoom, simplified geometry | about 12 ms median |
| Deep zoom, full geometry | about 449 ms median |

The cProfile sample for one detailed frame reported approximately:

| Operation | Calls | Cumulative/own time |
|---|---:|---:|
| `Viewport.world_to_screen` | 300,780 | 210 ms cumulative |
| `draw_polyline` | 1,018 | 383 ms cumulative |
| `QPainter.drawLine` | 299,756 | 172 ms own time |

These figures are environment-specific, but the call counts establish the
scaling problem. A 60-FPS frame has 16.7 ms; a 30-FPS frame has 33.3 ms. The
measured detailed path exceeds those budgets by roughly one order of magnitude.

## Findings by Priority

### P0 — Detailed Paint Traverses and Draws Too Much

`MapCanvas._draw_tracks` visits every track, transforms every selected point,
and draws every edge. There is no viewport culling and no clipping before
Python work. Qt clipping prevents off-screen pixels from being committed, but
it does not avoid Python transforms and draw-call submission.

Expected impact: dominant. This is where most interactive time is wasted.

### P0 — Excessive Python-to-Qt Draw Calls

`draw_polyline` calls `QPainter.drawLine` once per edge. Crossing the Python/C++
boundary hundreds of thousands of times per frame is expensive. Qt provides
batched primitives such as `QPainterPath`, `QPolygonF`, and
`QPainter.drawPolyline`.

Expected impact: dominant. Batching should reduce both Python loop overhead and
Qt call overhead.

### P0 — Full Geometry Is Selected by a Fixed Zoom Threshold

At `SIMPLIFIED_MAX_ZOOM + 1`, all tracks switch to full detail regardless of
screen-space error, density, visibility, or track length. This creates a sharp
performance cliff.

Expected impact: high. Geometry level should be selected from pixel error and
the frame budget, with multiple levels of detail rather than one simplified
copy.

### P1 — Loading and Preparation Block the GUI

Directory walking, file reads, JSON decoding, recursive extraction, validation,
projection, simplification, and viewport fitting all run synchronously in
`MainWindow.load_path`/`MapCanvas.set_tracks`. A 2,000-track import can freeze
the whole window before the first frame.

Expected impact: high for startup and reload responsiveness; lower for pan/zoom
frame time.

### P1 — Duplicate Full-Dataset Work

- Loading computes haversine distance for every adjacent point.
- Render preparation computes haversine distance again for large-jump
  splitting.
- Tracks already store bounds, but `reset_view` flattens all source points and
  recalculates global coordinate bounds.
- Marker calculation sums latitude and longitude in separate passes.
- Labels recalculate anchors by flattening detailed geometry on every frame.

Expected impact: medium. These costs are avoidable and matter during load or
when labels are enabled.

### P1 — No Spatial Index or Visibility Set

The model has geographic bounds per track, but rendering does not use them.
There is no R-tree, quadtree, grid, or even linear bounding-box rejection
against the current viewport.

Expected impact: high at deep zoom, where the visible region normally contains
only a small fraction of the archive.

### P2 — Widget Layer Has Too Many Responsibilities

`activity_map.widgets` combines controller behavior, data loading, tile
asynchrony, render selection, and low-level drawing. The pure rendering code
only selects geometry; it does not produce a testable render plan.

Expected impact: architectural. Separating a render planner makes culling,
level-of-detail selection, frame metrics, and parallel preparation testable
without a widget.

### P2 — Antialiasing and Decorative Layers Are Always Repainted

The gradient, synthetic backdrop, tiles, tracks, scale, and attribution are
redrawn for each frame. The backdrop repeatedly projects fixed latitude and
longitude samples. Antialiasing is enabled globally even when dense geometry
cannot visibly benefit.

Expected impact: low to medium after the track bottleneck is fixed.

## Target Architecture

```mermaid
flowchart LR
  UI[GUI thread: interaction and composition]
  LC[Load coordinator]
  WP[Worker pool]
  PARSE[Parallel file parse and validation]
  PREP[Projection and multi-LOD preparation]
  IDX[Immutable spatial index]
  SNAP[(Render snapshot)]
  PLAN[Viewport render planner]
  CACHE[Gesture frame cache]
  BATCH[Retained QPainterPath/QPolygonF batches]
  QT[Qt paint engine]

  UI --> LC
  LC --> WP
  WP --> PARSE --> PREP --> IDX --> SNAP
  SNAP -->|queued immutable swap| UI
  UI --> PLAN
  IDX --> PLAN
  PLAN --> BATCH
  UI --> CACHE
  CACHE -->|during gesture| QT
  BATCH -->|settled/refined frame| QT
```

The GUI thread should mutate only viewport/input state and compose already
prepared render data. Worker threads should never touch `QWidget` or `QPixmap`.
They may safely produce Python numeric arrays, bounds, indexes, and immutable
commands. `QImage` can be used with care off-thread, but the first implementation
should keep final Qt object creation and painting on the GUI thread.

## Parallelization Strategy

Parallelization can help before painting, but it cannot compensate for
submitting hundreds of thousands of individual draw calls.

Safe work to parallelize:

- independent JSON file reads and parsing;
- per-track timestamp/distance validation;
- per-track projection;
- per-track multi-level simplification;
- per-track bounds and label anchors;
- spatial-index construction;
- optional generation of numeric vertex buffers.

Recommended execution model:

1. A `LoadCoordinator` starts a bounded worker pool.
2. Each worker returns an immutable prepared-track result or warning.
3. The coordinator reports progress through queued Qt signals.
4. Results are ordered deterministically by source path/activity id.
5. A final immutable render snapshot is swapped onto the GUI thread.
6. Cancellation uses a generation token so stale directory loads cannot
   overwrite newer selections.

Python threads may be limited by the GIL for JSON traversal and pure-Python
geometry. Benchmark both:

- a small `ThreadPoolExecutor` for I/O-heavy file loading;
- a `ProcessPoolExecutor` for projection/simplification if serialization cost
  is lower than compute savings.

Do not send the complete object graph back and forth repeatedly. Use one task
per file or chunk, return compact prepared arrays, and keep the pool bounded.

## Implementation Plan

### Phase 0 — Establish Performance Gates

- Keep `benchmarks/benchmark_map_render.py` as the reproducible macrobenchmark.
- Add lightweight instrumentation around load, preparation, render planning,
  and paint.
- Record point counts, selected LOD points, visible tracks, draw calls, and
  frame time.
- Define target budgets on the reference desktop:
  - pan/zoom median below 16.7 ms where practical;
  - p95 below 33.3 ms;
  - no single interaction frame above 100 ms;
  - first usable frame within 250 ms, with loading continuing in background.
- Keep timing assertions out of ordinary CI until a stable dedicated runner is
  available; compare benchmark artifacts instead.

Exit criterion: repeatable baseline and per-frame counters explain regressions.

### Phase 1 — Batch Existing Geometry

- Replace per-edge `drawLine` calls with retained `QPainterPath` or
  `QPolygonF` objects.
- Build paths once per track/LOD, or merge all same-style tracks into a small
  number of layer paths.
- Set the pen once per layer rather than once per track.
- Cache label anchors during preparation.
- Cache the static synthetic backdrop.

Expected result: large reduction in Python and Qt call overhead without changing
visual output.

Exit criterion: detailed benchmark draw calls fall from `O(edges)` to
`O(visible batches)` and frame time improves materially.

### Phase 2 — Cull Before Transform and Paint

- Add projected bounds to each prepared track and segment.
- Convert the viewport to projected world bounds.
- Reject off-screen tracks before selecting or transforming geometry.
- Add a simple uniform grid first; adopt an R-tree only if measurements justify
  the dependency and complexity.
- Clip long segments to an expanded viewport to avoid processing distant
  vertices.

Expected result: deep-zoom work becomes proportional to visible geometry, not
the entire archive.

Exit criterion: panning a local area with 2,000+ loaded tracks visits only the
visible candidates and remains within the p95 budget.

### Phase 3 — Replace Fixed LOD With Screen-Space LOD

- Precompute several simplification levels per segment.
- Store tolerances in projected-world units or use a hierarchy that can select
  a pixel-error target at runtime.
- Choose LOD from `tolerance_pixels / viewport.zoom`.
- Add a frame-budget guard that selects a coarser LOD when visible vertex count
  exceeds a configured ceiling.
- Cross-fade or use hysteresis around LOD changes to avoid popping.

Expected result: no performance cliff immediately above a global zoom
threshold; detail increases gradually and only where visible.

Exit criterion: zoom sequences show bounded vertex counts and smooth frame
times.

### Phase 4 — Make Load/Preparation Asynchronous

- Move directory loading and render preparation behind a coordinator.
- Stream progress and warnings to the side panel.
- Keep the previous snapshot visible while a new directory loads.
- Publish partial batches if useful, but avoid repainting for every file;
  throttle UI updates to roughly 10 Hz.
- Reuse prepared geometry from a versioned disk cache keyed by source file
  identity, modification time, size, parser version, and render settings.

Expected result: the UI remains responsive during 1,000–2,000-track loading and
repeat startup becomes mostly cache reads.

Exit criterion: user input and window repaint continue during loading; stale
tasks cancel cleanly.

### Phase 5 — Gesture-Aware Rendering

- On mouse press/wheel bursts, immediately transform a cached composite image
  for visual continuity.
- Schedule one refined vector frame after a short idle interval, for example
  40–80 ms.
- Coalesce wheel events and discard render plans for obsolete viewport
  generations.
- Consider temporarily reducing antialiasing or LOD during active gestures.

Expected result: perceived interaction remains fluid even when a final
high-quality frame needs longer.

Exit criterion: drag and zoom feedback stays under one display frame while the
refined frame arrives asynchronously or after input settles.

### Phase 6 — Evaluate GPU Rendering and Tilt

Only after Phases 1–5 are measured:

- prototype `QOpenGLWidget`, Qt Quick scene graph, or another retained GPU
  layer;
- upload projected vertices once and apply pan/zoom in a transform matrix;
- keep multiple LOD/index buffers and spatially selected batches;
- implement tilt as a camera matrix with GPU clipping.

GPU rendering is justified if visible detailed geometry still cannot meet the
frame budget after batching, culling, and LOD. A GPU rewrite before those data
structures exist would move complexity without fixing overdraw and selection.

Exit criterion: a prototype demonstrates a substantial measured improvement
and preserves offscreen/testability requirements.

## Recommended First Work Package

Implement Phases 1 and 2 together as a contained renderer refactor:

1. introduce `PreparedSegment`/`PreparedTrack` bounds and cached label anchor;
2. introduce a pure `RenderPlanner` that returns visible geometry and counters;
3. build batched `QPainterPath` objects per LOD;
4. paint one or a few batches per layer;
5. add benchmark output for visible tracks, selected vertices, and draw calls;
6. add regression tests for culling and LOD selection;
7. rerun the 1,000-track benchmark and compare median/p95.

This work addresses the measured hot path directly and creates the seam needed
for later parallel loading or a GPU backend.

## Implementation Results

### Phase 1 — Retained Paths and Transform-Based Painting

Implemented in version `0.0.34`:

- retained `QPainterPath` objects for simplified and detailed geometry;
- one Qt path submission per track instead of one `drawLine` per edge;
- one viewport `QTransform` applied by Qt instead of Python screen-coordinate
  conversion for every point;
- cosmetic pens so line width remains constant under the world transform;
- cached label anchors.

Synthetic benchmark result for 1,000 tracks × 300 points on the baseline
machine:

| Scenario | Before | After | Improvement |
|---|---:|---:|---:|
| Intermediate geometry | about 12 ms | about 4 ms | about 3× |
| Detailed geometry | about 485 ms | about 66 ms | about 7.3× |
| Detailed pan | about 488 ms | about 65 ms | about 7.5× |
| Detailed wheel zoom | about 485 ms | about 67 ms | about 7.2× |

`MapCanvas.set_tracks` increased from about 566 ms to about 733 ms because the
retained paths are constructed once at load time. This is an explicit
compute/memory trade: more preparation and retained geometry remove repeated
per-frame Python work. The remaining detailed-frame cost is still above the
33.3 ms 30-FPS budget, so viewport culling and spatial selection remain
necessary.

### Phase 2 — Viewport Culling and Spatial Index

Implemented in version `0.0.35`:

- projected bounds cached for each prepared track;
- a uniform-grid spatial index built once with the render snapshot;
- viewport queries expanded by a small paint margin;
- the same visible candidate set used for track paths and labels;
- benchmark counters for visible tracks and submitted path calls.

Synthetic benchmark result for 1,000 tracks × 300 points:

| Scenario | Phase 1 | Phase 2 | Visible paths |
|---|---:|---:|---:|
| Detailed geometry | about 66 ms | about 17 ms | 156 / 1,000 |
| Detailed pan | about 65 ms | about 18 ms | about 180 / 1,000 |
| Detailed wheel zoom | about 67 ms | about 20 ms | about 140 / 1,000 |

Deep-zoom interaction now runs at roughly 50–59 median FPS in the synthetic
scenario. Broad and intermediate views legitimately intersect all tracks and
continue to cost about 4–7 ms. The next optimization should address datasets
where many dense tracks overlap in the same visible region by selecting
screen-space LOD from an explicit vertex budget.

### Phase 3 — Screen-Space Multi-Level LOD

Implemented in version `0.0.36`:

- four simplified geometry levels plus full geometry retained per track;
- LOD selected from projected tolerance multiplied by current zoom;
- a 100,000-point visible-frame budget that progressively selects coarser
  geometry when dense tracks overlap;
- benchmark reporting for selected points and world-space LOD tolerance;
- an overlap layout that keeps all 1,000 tracks inside the viewport.

Distributed benchmark result:

| Scenario | Phase 2 | Phase 3 | Selected points |
|---|---:|---:|---:|
| Detailed geometry | about 17 ms | about 5 ms | 312 |
| Detailed pan | about 18 ms | about 6 ms | 360 |
| Detailed wheel zoom | about 20 ms | about 6 ms | 280 |

Dense-overlap result with all 1,000 tracks visible:

| Scenario | Fixed full geometry | Adaptive LOD |
|---|---:|---:|
| Detailed geometry | about 85.5 ms | about 4.4 ms |
| Detailed pan | comparable full-geometry cost | about 4.6 ms |
| Detailed wheel zoom | comparable full-geometry cost | about 4.8 ms |

Preparation rises to roughly 0.9–1.0 seconds because several retained levels
are built. This deliberately spends memory and one-time compute to keep
interaction below one display frame. Parallel/asynchronous preparation is the
next work package so this increased load cost no longer freezes the GUI.

### Phase 4 — Asynchronous Loading and Measured Parallelism

Implemented in version `0.0.37`:

- directory loading and pure render preparation submitted to a background
  executor;
- immutable prepared results returned through queued Qt signals;
- generation tokens prevent stale loads from replacing newer selections;
- retained Qt path creation remains on the GUI thread;
- bounded threaded file loading and process-based preparation remain available
  for explicit benchmarking;
- a reproducible synthetic loading benchmark was added.

Run:

```bash
python benchmarks/benchmark_loading.py \
  --tracks 1000 \
  --points-per-track 300
```

Measured results:

| Dataset | Sequential load | 4 loader threads | Sequential preparation | 4 preparation processes |
|---|---:|---:|---:|---:|
| 1,000 × 300 | about 2.12 s | about 2.15 s | about 0.91 s | about 1.94 s |
| 2,000 × 300 | about 3.90 s | about 3.89 s | about 1.70 s | about 4.29 s |

The measurements do not justify enabling multi-worker throughput by default on
this machine. JSON traversal remains partly GIL-bound, local SSD reads are not
latency-bound enough to benefit from four threads, and serializing the
multi-level object graph dominates process preparation. The production default
therefore uses one background worker: wall-clock load time is similar, but the
window remains interactive and can continue repainting. Parallel modes stay
available for other storage/CPU environments and future compact-array models.

### Phase 5 — Gesture-Aware Raster Cache

Implemented in version `0.0.38`:

- a full-quality frame captured at the start of a drag or wheel burst;
- affine raster transformation of that snapshot during active input;
- wheel events coalesced with a 60 ms single-shot refinement timer;
- immediate high-quality redraw on drag release;
- cache invalidation when data, size, color, opacity, names, or map-layer state
  changes.

Measured 1,000-track results:

| Scenario | Refined vector frame | Cached gesture frame |
|---|---:|---:|
| Distributed pan | about 5.1 ms | about 0.5 ms |
| Distributed zoom | about 5.4 ms | about 2.0 ms |
| Dense-overlap pan | about 4.8 ms | about 0.5 ms |
| Dense-overlap zoom | about 4.3 ms | about 2.1 ms |

The cache is not required to rescue an over-budget renderer anymore; retained
paths, culling, and adaptive LOD already do that. Its value is stable immediate
feedback during rapid input and avoiding redundant refined frames for wheel
events that arrive faster than the display can present them.

### Phase 6 (unplanned) — Remove Residual Full-Dataset Work

Implemented in version `0.0.39`:

- render segmentation reuses distances and validity already computed by the
  loader instead of repeating haversine calculations;
- marker coordinates are accumulated in one pass;
- global map fitting combines prepared projected bounds instead of flattening
  every source point;
- synthetic grid geometry is retained as two world-space `QPainterPath`
  objects and transformed by Qt.

Measured effects:

| Operation | Before | After |
|---|---:|---:|
| Validated render preparation, 1,000 × 300 | about 0.91 s | about 0.65 s |
| GUI snapshot installation | about 111 ms | about 73 ms |
| Intermediate refined frame | about 5.3 ms | about 2.2 ms |
| Detailed refined frame | about 5.0 ms | about 2.3 ms |
| Detailed refined pan | about 5.1 ms | about 2.6 ms |

The remaining full-quality raster frame is comfortably below the 16.7 ms
60-FPS budget on the reference system. At this point, further renderer
replacement should be justified by new requirements such as perspective tilt,
not by the original pan/zoom stutter.

## Final Benchmark and Architecture Decision

Final measurements on the reference machine:

| Dataset and scenario | Before | Final |
|---|---:|---:|
| 1,000 distributed tracks, deep frame | about 497 ms | about 2.2 ms |
| 1,000 distributed tracks, pan | about 497 ms | about 2.9 ms |
| 1,000 distributed tracks, wheel zoom | about 498 ms | about 2.5 ms |
| 1,000 overlapping tracks, deep frame | about 85.5 ms after culling alone | about 2.0 ms |
| 2,000 distributed tracks, deep frame | not previously practical | about 3.1 ms |
| 2,000 distributed tracks, pan | not previously practical | about 3.4 ms |

The "Before" figures in this document come from separate benchmark runs, so the
deep-frame baseline varies between about 449 ms and 498 ms.

The original 1,000-track deep-frame case improved by roughly 225×. The final
2,000-track interaction remains well below a 16.7 ms 60-FPS frame budget.

### Memory Trade-Off

For 1,000 tracks × 300 points, process peak-RSS deltas were approximately:

| Retained data | Additional memory |
|---|---:|
| Prepared projected and multi-LOD geometry | 36 MB |
| Qt retained paths and indexes | 12 MB |
| Total beyond the already-loaded source model | 49 MB (rows are rounded) |

Memory should scale approximately with source and retained vertex count. Around
100 MB of additional retained geometry for 2,000 similar tracks is acceptable
for the target desktop workload. This is the intended compute-versus-memory
trade: source points, projected LODs, and Qt paths stay resident so interaction
does not reconstruct them.

If memory becomes constrained, the first reduction should be to discard
intermediate Python point tuples after their `QPainterPath` equivalents and
point counts are built. Do not discard retained paths or reintroduce per-frame
projection.

### GPU and Tilt Decision

A GPU rewrite is not justified for current 2D pan and zoom:

- refined 2,000-track frames are about 3 ms;
- cached gesture frames are below about 2 ms;
- the current renderer remains simple, deterministic, and offscreen-testable;
- a GPU backend would add context lifecycle, driver, text, tile, and CI
  complexity without solving a remaining frame-budget problem.

True perspective tilt is a different requirement. The current viewport and
tile model are affine and two-dimensional. If tilt is approved, implement it
as a separate renderer work package:

1. define a camera with bearing, pitch, altitude, and projection matrices;
2. retain/upload projected vertices in GPU buffers;
3. reuse the existing spatial index and LOD planner before upload/draw;
4. render tiles and tracks in a `QOpenGLWidget` or Qt Quick scene graph;
5. keep labels and controls in the existing widget layer;
6. add tilt-specific visual and frame-time benchmarks.

The trigger for that project is the tilt feature itself or a future measured
regression beyond the current frame budgets, not speculative optimization.

## End-to-End Loading Regression and Correction

Version `0.0.41` corrects a workflow regression introduced by asynchronous
loading:

- the optimized renderer waited for the complete archive before publishing any
  tracks, leaving an empty but responsive map for about 34 seconds on the local
  2,167-file archive;
- selecting the same directory again invalidated the first generation and
  queued a duplicate load, potentially doubling the empty interval;
- synthetic benchmarks did not expose this because they measured completed
  in-memory snapshots rather than time to first visible real track.

The loader now publishes prepared batches of 50 tracks through queued signals.
On the local archive, the first 50 tracks become visible in about 0.75 seconds,
while all 1,783 renderable tracks complete in about 30 seconds. Duplicate
requests for the active directory reuse the current job instead of invalidating
or queueing it.

The relevant end-to-end acceptance metrics are now:

- time to first visible tracks;
- final loaded/rendered counts;
- duplicate reload behavior;
- final frame time after the full archive is installed.

## Risks and Guardrails

- `QPixmap` and widgets must stay on the GUI thread.
- A single enormous `QPainterPath` may have expensive rebuild/copy behavior;
  benchmark per-layer versus spatial-tile batches.
- Process-pool startup and serialization can make small loads slower; enable it
  only above a measured threshold.
- Simplification must preserve segment breaks and must not reconnect invalid
  GPS jumps.
- Spatial culling must handle viewport boundaries and normalized world limits.
- Disk caches must be versioned and remain under ignored local storage because
  prepared geometry is still sensitive location data.
- Performance tests must use synthetic routes only.

-----

## Benchmark `before`

```bash
python benchmarks/benchmark_map_render.py \
    --tracks 1000 \
    --points-per-track 300 \
    --frames 12
```

Output:

```text
# Activity map rendering benchmark

- Platform: Linux-7.0.10-1-MANJARO-x86_64-with-glibc2.43
- Python: 3.14.5
- Tracks: 1,000
- Points per track: 300
- Total source points: 300,000
- Canvas: 1200 × 760
- Samples per scenario: 12
- `prepare_tracks`: 550.32 ms
- `MapCanvas.set_tracks`: 565.41 ms

| Scenario | Median | p95 | Maximum | Median FPS |
|---|---:|---:|---:|---:|
| broad zoom (markers) | 12.48 ms | 12.89 ms | 12.89 ms | 80.1 |
| intermediate zoom (simplified) | 12.94 ms | 13.25 ms | 13.25 ms | 77.3 |
| deep zoom (full geometry) | 497.48 ms | 503.67 ms | 503.67 ms | 2.0 |
| deep-zoom pan | 497.22 ms | 509.58 ms | 509.58 ms | 2.0 |
| deep-zoom wheel zoom | 498.13 ms | 508.29 ms | 508.29 ms | 2.0 |
```
