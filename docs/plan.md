# PyQt Activity Map Plan

This plan records how the application was built. Decisions that changed later are
marked at the affected item; the [README](../README.md) describes the current state.

## Goal

Build a local PyQt desktop application that loads ignored Garmin JSON exports from a selected directory, extracts GPS tracks, and renders them on an interactive world map. The user must be able to pan, zoom, and visually inspect activity tracks without exposing private activity data to the repository.

## Safety Principles

- Never commit exported Garmin files, route payloads, generated caches, screenshots with real tracks, credentials, tokens, or local config. The recordings under `media/` are the one exception, described in the [guidelines](AGENTS.md#privacy-rules).
- Use synthetic activity fixtures for tests.
- Treat all real coordinates as private.
- Handle malformed, empty, or partial export files by skipping them and surfacing a readable summary.
- Keep the app offline-first; no map tile downloads are required for the first runnable version. Later changed: item 9 added the OpenStreetMap layer.

## Architecture

- `garmin_export`: existing Garmin download/export package.
- `activity_map`: new GUI and map-processing package.
- `activity_map.loader`: read activity JSON files, extract track points, collect load warnings.
- `activity_map.geo`: coordinate validation, bounds, Web Mercator projection, viewport transforms.
- `activity_map.widgets`: PyQt widgets for directory selection, map canvas, status summary, and controls.
- `python -m activity_map`: runnable GUI entry point.

The GUI renders tracks only; no heat aggregation or density overlay remains.

## UI Direction

- Build a modern PyQt interface that feels like a polished desktop analysis tool, not a script wrapper.
- Use a restrained dark map workspace with high-contrast track rendering.
- Keep controls obvious and close to the task: directory picker, reload, reset view, track opacity, track names, and activity count summary.
- Use a left-side control rail for filters and load status, with the map as the dominant full-window surface.
- Use clear visual hierarchy: compact title/status area, large interactive map, subtle grid/coastline context, and small badges for loaded files, tracks, points, and warnings.
- Provide responsive feedback while loading large directories: progress text, disabled reload while busy, and a clear skipped-file warning area.
- Make pan and zoom feel direct: drag to pan, wheel to zoom around cursor, double-click or toolbar action to reset view.
- Use anti-aliased track rendering and alpha blending so dense areas remain readable without hiding individual tracks.
- Avoid real map tile downloads for the first version (superseded by item 9); draw an offline world backdrop and projection grid so private tracks are never sent to a remote map provider.
- Keep all colors, spacing, and visual constants centralized so the UI can be refined without touching parsing or map math.

## Work Items

1. Planning and quality gates [done]
   - Add this plan.
   - Update repository guidance for GUI work, privacy, tests, and per-step commits.
   - Add coverage enforcement to the local pipeline.
   - Run `./localPipeline.sh` and commit after it passes.

2. Data model and parser [done]
   - Add typed models for `TrackPoint`, `ActivityTrack`, and `LoadReport`.
   - Parse exported JSON structures from `summary`, `activity`, and `details`.
   - Support likely Garmin detail shapes such as `geoPolylineDTO.polyline`, `activityDetailMetrics`, and coordinate-like metric records.
   - Skip invalid coordinates and report skipped files.
   - Unit test valid files, empty files, malformed JSON, missing tracks, and mixed valid/invalid points.

3. Map math and track geometry [done]
   - Implement coordinate bounds, world wrapping rules, Web Mercator projection, viewport transforms, and zoom scaling.
   - Unit test projection edge cases, bounds, and pan/zoom transforms.

4. Minimal runnable PyQt app [done]
   - Add exact pinned PyQt dependency after checking the latest stable release.
   - Add `python -m activity_map`.
   - Implement directory picker, file load summary, interactive map canvas, pan, wheel zoom, and reset view.
   - Render a simple offline world background and tracks.
   - Add GUI smoke tests that instantiate widgets in offscreen mode.

5. Modern UI polish [done]
   - Implement the dark analysis workspace, left control rail, compact toolbar, and status badges.
   - Not built: the toolbar, the badges, and a reload button. The left rail holds the buttons and the status text.
   - Add opacity controls that update rendering without reloading files.
   - Add loading and warning states that stay readable on small and large windows.
   - Add visual regression smoke checks that render the map widget offscreen and verify it is non-empty.
   - Profile rendering with synthetic large-track fixtures and keep interaction responsive.

6. Pipeline hardening [done]
   - Extend `localPipeline.sh` to include GUI smoke tests and coverage for `activity_map`.
   - Keep linting and static analysis strict for both packages.
   - Ensure the run smoke check exercises both `python -m garmin_export --help` and a non-interactive app import/entrypoint check.

7. Documentation [done]
   - Update the [README](../README.md) with GUI run instructions, privacy notes, supported Garmin export shapes, and troubleshooting.
   - Document expected local directory structure under ignored `data/`.
   - Maintain C4-style architecture views and validate them in the local pipeline.

8. Manual verification [done]
   - Run the app against the local private export directory.
   - Verify pan, zoom, track rendering, malformed-file handling, and no tracked private files.
   - Do not commit screenshots or generated map outputs from private data.
   - Verified with the ignored local export directory using count-only parser output and an offscreen GUI smoke load.

9. OpenStreetMap base layer [done]
   - Add OpenStreetMap tile rendering below tracks.
   - Add an in-app legend explaining track colors.
   - Load newly visible map tiles after pan and zoom.
   - Cache downloaded tiles under ignored local storage for faster repeat loads.
   - Add a base-layer opacity control so the map can sit quietly under the activity data.
   - Keep tests and pipeline deterministic by disabling live tile downloads during automated checks.
   - Document the map layer, cache location, and offline fallback.

10. Deep map zoom [done]
    - Raise the internal viewport zoom ceiling so users can inspect tracks at much higher detail.
    - Keep provider tile requests capped to the supported tile zoom and scale cached tiles beyond that point.
    - Add regression tests for deep viewport zoom and tile-request capping.

11. UI version display [done]
    - Show the application version after the app name in the window title.
    - Keep the map tile request identity aligned with the application version.
    - Add a GUI regression test for the title text.

12. Garmin export throttling [done]
    - Add configurable delay and jitter before detailed Garmin activity calls.
    - Skip existing activity files by default so interrupted exports can resume safely.
    - Pace every Garmin request and retry 403, 429, 5xx, timeout, and network
      failures with bounded exponential backoff instead of hammering the service.
    - Later changed: HTTP 401/403 now stop the run immediately; see the
      [README](../README.md#export).
    - Document a cautious 2026 export command.

13. Track rendering clarity [done]
    - Render all activity tracks with one consistent color.
    - Avoid false straight lines caused by two-point summary-only tracks.
    - Split rendered tracks when adjacent GPS points jump an unrealistic distance.
    - Add a bottom-right distance scale for 1 km, 2 km, and 5 km.
    - Cover track segmentation and scale math with tests.

14. Track color and scale controls [done]
    - Add a left-panel color picker for the shared activity track color.
    - Replace the multi-row distance scale with one bottom-right scale bar.
    - Snap scale labels to 1/2/5-style kilometer distances.
    - Cover scale selection and track color updates with tests.

15. Remove heatmap overlay [done]
    - Remove heatmap computation from the app load path.
    - Remove heatmap rendering, legend text, and heat intensity UI controls.
    - Keep the app focused on Garmin activity tracks only.
    - Update tests and documentation so no heatmap behavior is advertised as part of the GUI.

16. Optional track name labels [done]
    - Add a checkbox that toggles Garmin activity names on the map.
    - Draw each visible name in a tiny but readable font near the lower-left of its rendered track.
    - Keep labels off by default so dense maps stay clean.
    - Test the toggle state and label placement logic with synthetic activity names.

17. Interactive rendering performance [done]
    - Retain `QPainterPath` geometry per level of detail and materialize each
      level lazily on first paint.
    - Cull to the viewport through a uniform-grid spatial index that is extended
      in place while batches arrive.
    - Select level of detail from screen-space error under an explicit visible
      vertex budget instead of a fixed zoom threshold.
    - Transform a cached raster during active gestures and refine after input
      settles.
    - Record measurements per phase in [speed_improvements20260623.md](speed_improvements20260623.md).

18. Asynchronous loading and prepared caching [done]
    - Load and prepare tracks on a background executor and publish batches so
      tracks appear before the archive finishes.
    - Keep the previously loaded archive visible until the new selection
      produces data, and stop refitting the map once the user pans or zooms.
    - Reuse parsed tracks and prepared geometry from a versioned local cache
      keyed by source fingerprint and geometry parameters.

19. Export observability and gap filling [done]
    - Report an export plan, the detected activity date range, progress, and a
      completion summary without requiring `--verbose`.
    - Download only activities missing on disk, and complete summary-only files
      when details are requested.
    - Default the year range to the current calendar year back through 2017 so
      the running year is always covered.

20. Project hygiene [done]
    - Ship the GPLv3 text and declare the license in package metadata.
    - Require Python 3.12, matching what the Garmin client supports.
    - Run `./localPipeline.sh` in GitHub Actions on 3.12 and 3.14 and show the
      status badge in the [README](../README.md).
    - Later superseded: the project standardised on Python 3.14 only (314ff72).
    - Keep map tiles in the platform cache directory, write them atomically, and
      pace downloads to respect the OpenStreetMap usage policy.

21. Date filtering and replay [done]
    - Record an activity start date on prepared tracks and persist it in the cache.
    - Filter the map by an inclusive, optionally open-ended date range entered as
      text in `YYYY-MM-DD` or picked from a calendar.
    - Replay the archive chronologically, mapping the whole span onto ten seconds.

22. Release automation and project reporting [done]
    - Publish every version from GitHub Actions with a git tag, release notes,
      and verified artifacts, gated by the full local pipeline.
    - Later changed: each push to `master` publishes only its newest version, and
      the mutation score must pass as well.
    - Report the size and shape of the project in the [README](../README.md) from a script.

## Done Criteria

- `./localPipeline.sh` passes from a clean local environment.
- Unit tests and coverage are enforced in the pipeline.
- The GUI runs with `python -m activity_map`.
- The app can load a directory of Garmin JSON files and render tracks.
- The map can render cached OpenStreetMap tiles as a base layer with tracks painted on top.
- Private Garmin data remains ignored and unstaged, apart from the published recordings under `media/`.
- Each implementation step lands as a separate conventional commit with a patch version bump.
