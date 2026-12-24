# Architecture

This document describes the project using C4-style views. The detailed map runtime is described in [data_flow.md](data_flow.md). It focuses on the software boundaries, runtime containers, and core components needed to export private Garmin activity data and visualize local tracks.

## Level 1: System Context

```mermaid
flowchart LR
  user[Personal user]
  garmin[Garmin Connect]
  app[Garmin Visualize All Activities]
  disk[(Local ignored data directory)]
  osm[OpenStreetMap tile server]

  user -->|starts export and enters password manually| app
  app -->|authenticated activity reads| garmin
  app -->|writes JSON exports| disk
  user -->|opens local export directory| app
  app -->|reads JSON tracks| disk
  app -->|downloads base-map tiles| osm
```

The system is a local desktop and command-line application. It authenticates only when exporting, stores activity JSON under ignored local paths, and visualizes existing local files. The map downloads OpenStreetMap base-map tiles for the visible area, but never sends track coordinates or activity data to the tile server.

## Level 2: Container View

```mermaid
flowchart TB
  cli[Exporter CLI container]
  gui[PyQt desktop GUI container]
  docs[Documentation build container]
  tests[Quality pipeline container]
  local[(Ignored local storage)]

  cli -->|activity summaries and details| local
  gui -->|recursive JSON reads| local
  docs -->|validates and bundles markdown| local_docs[(Ignored build/docs output)]
  tests --> cli
  tests --> gui
  tests --> docs
```

- Exporter CLI: `garmin_export`, responsible for Garmin login, paced and retried activity requests, resumable progress checkpoints, detail retrieval, and atomic JSON writing.
- PyQt desktop GUI: `activity_map`, responsible for loading exports, parsing GPS tracks, projecting coordinates, and rendering the interactive map.
- Documentation build: `scripts/build_docs.py`, responsible for validating required C4 sections and producing a local documentation bundle.
- Quality pipeline: `localPipeline.sh`, responsible for bootstrap, formatting, linting, type/dead-code/complexity/dependency analysis, architecture enforcement, docs and package builds, tests, line and branch coverage, and smoke runs. `.github/workflows/mutation.yml` adds the mutation score.

## Level 3: Component View

```mermaid
flowchart LR
  loader[activity_map.loader]
  models[activity_map.models]
  geo[activity_map.geo]
  render[activity_map.render]
  loading[activity_map.loading]
  prepared_cache[activity_map.prepared_cache]
  dates[activity_map.dates]
  filters[activity_map.filters]
  replay[activity_map.replay]
  lod[activity_map.lod]
  spatial[activity_map.spatial]
  qt_render[activity_map.qt_render]
  settings[activity_map.settings]
  tiles[activity_map.tiles]
  widgets[activity_map.widgets]
  app[activity_map.app]

  app --> widgets
  widgets --> settings
  widgets --> loading
  widgets --> loader
  widgets --> models
  widgets --> geo
  widgets --> render
  widgets --> lod
  widgets --> spatial
  widgets --> qt_render
  widgets --> tiles
  widgets --> dates
  widgets --> filters
  widgets --> replay
  loading --> loader
  loading --> prepared_cache
  loading --> render
  loading --> models
  prepared_cache --> loader
  prepared_cache --> render
  prepared_cache --> geo
  prepared_cache --> models
  loader --> dates
  loader --> geo
  loader --> models
  render --> geo
  render --> models
  qt_render --> render
  qt_render --> geo
  qt_render --> models
  spatial --> render
  spatial --> geo
  lod --> render
  filters --> render
  replay --> render
  tiles --> geo
  settings --> dates
  geo --> models
```

- `activity_map.loader` recursively reads Garmin JSON files, validates coordinates and timestamps, computes segment speed, and flags malformed, coordinate-free, or implausible geometry without changing source payloads. Copies of one activity in several export folders yield one track.
- `activity_map.geo` owns coordinate bounds, Web Mercator projection, viewport transforms, pan, zoom, and fit behavior. A viewport shows one world. Its left edge, `world_left`, is the antimeridian unless the tracks or the view cross it; then the edge moves to a part of the globe that is free of both.
- `activity_map.render` prepares projected marker geometry and multi-level simplified geometry so painting remains responsive. A track across the antimeridian is one continuous line whose projected x and bounds run beyond 1. Merged bounds take the narrower way around the globe.
- `activity_map.loading` coordinates cooperatively cancellable background loading and immutable prepared snapshots without blocking the GUI thread.
- `activity_map.dates` parses and formats the single `YYYY-MM-DD` date vocabulary shared by the loader, the UI, and the settings store.
- `activity_map.filters` reports the date span of a prepared set and selects the tracks inside an inclusive, optionally open-ended range.
- `activity_map.replay` maps replay progress onto a date span and reports which tracks have been reached, so the animation itself is pure and testable.
- `activity_map.lod` selects screen-space detail under an explicit visible-point budget.
- `activity_map.spatial` indexes projected track bounds, extends that index in place as new batches arrive, and returns only viewport-intersecting tracks, on either side of the antimeridian. At marker zoom, a track also counts when only its marker is in view.
- `activity_map.qt_render` lazily retains requested Qt path levels and provides world transforms for batched drawing and cached backdrop geometry.
- `activity_map.prepared_cache` stores versioned parsed-track and prepared-render snapshots under private local cache storage, keyed by source fingerprint, the parser tables, and the geometry parameters that produced them, with atomic replacement and removal of superseded entries.
- `activity_map.tiles` chooses visible OpenStreetMap raster tiles, reads local cached tiles, and downloads missing tiles with a stable request identity and a shared download pace that respects the provider's usage policy.
- `activity_map.settings` loads and atomically persists versioned user preferences with validation and safe fallback defaults, and keeps an unreadable file as a numbered backup.
- `activity_map.widgets` owns the PyQt window, controls, canvas drawing, and user interaction.
- `activity_map.app` provides `python -m activity_map` and the non-interactive smoke entry point.

## Level 4: Code View

The code-level design keeps private-data handling and UI rendering separated:

- Export credentials are accepted at runtime by `garmin_export.cli` and passwords are never read from files or environment variables.
- Raw Garmin payloads stay under ignored local directories such as `data/` or `exports/`.
- Downloaded map tiles stay under the private platform cache directory, `ACTIVITY_MAP_TILE_CACHE_DIR` when set, and never under the current working directory.
- Parser, projection, and render-cache logic use typed pure Python objects so they can be unit tested without private data.
- PyQt widgets consume already parsed models and render caches, keeping GUI smoke tests practical in offscreen mode.
- Tests use synthetic GPS fixtures only.

## Runtime Data Flow

```mermaid
sequenceDiagram
  participant U as Personal user
  participant E as Exporter CLI
  participant G as Garmin Connect
  participant D as Ignored local data
  participant M as PyQt map app

  U->>E: Start export and type password
  E->>G: Authenticate and request activities
  G-->>E: Activity summaries and detail payloads
  E->>D: Write JSON files and manifest
  U->>M: Open ignored export directory
  M->>D: Load JSON files
  M->>M: Parse, project, cache render data
  M-->>U: Interactive map with locally cached OSM tiles
```

## Operational Constraints

- Generated docs, package builds, test caches, Garmin exports, and GUI output remain ignored.
- Documentation must build with `python scripts/build_docs.py`, which validates this document and bundles it with the [README](../README.md) and the other documents.
- The full local pipeline must pass before each commit.
- The same pipeline runs on GitHub Actions through `.github/workflows/local-pipeline.yml`, offscreen and with tile downloads disabled.
- `.github/workflows/release.yml` publishes one tagged GitHub Release per push to `master` with a new version, but only after that same pipeline and the sharded mutation tests pass. A short first job checks that the version is consistent across `VERSION`, `pyproject.toml`, and the package, and skips publication if it is already released; the local pipeline checks the consistency too. The release notes start at the latest published release. Publication is resumable at every point, by rerunning either the failed jobs or all jobs: an existing tag is verified against the release commit and reused, a draft left by an interrupted attempt is deleted and built again, and a published release is left unchanged. The release is published only after all assets are uploaded to its draft, and it is marked as latest only if no newer version is published. After publication, a separate job, which can be rerun for an existing release, also commits the scores from the release assets to the `badges` branch, unless that branch already shows the same or a newer version. That branch holds only these generated files; it exists because shields.io cannot read release assets from github.com.
- Major automated operations require a clean committed checkpoint verified by `scripts/agentPreflight.sh`.
- Work packages remain isolated in reviewable commits with architecture and verification decisions recorded in commit history and documentation.
- Any new user-facing workflow should include synthetic tests or an offscreen smoke check where practical.
