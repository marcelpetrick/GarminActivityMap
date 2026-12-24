from __future__ import annotations

import math
from dataclasses import dataclass

from .geo import (
    ScreenPoint,
    Viewport,
    range_contains_edge,
    widest_gap_middle,
    world_left_edge,
)
from .render import (
    MARKER_MAX_ZOOM,
    ProjectedBounds,
    RenderTrack,
    combined_projected_bounds,
)

DEFAULT_GRID_SIZE = 256
# Part of the world on each side of a view that its edge avoids if possible.
VIEW_SURROUNDINGS = 0.25


@dataclass(slots=True)
class TrackSpatialIndex:
    tracks: tuple[RenderTrack, ...]
    cells: dict[tuple[int, int], list[int]]
    grid_size: int = DEFAULT_GRID_SIZE

    @classmethod
    def build(
        cls,
        tracks: tuple[RenderTrack, ...],
        grid_size: int = DEFAULT_GRID_SIZE,
    ) -> TrackSpatialIndex:
        index = cls(tracks=(), cells={}, grid_size=grid_size)
        index.extend(tracks)
        return index

    def extend(self, tracks: tuple[RenderTrack, ...]) -> None:
        for track_index, track in enumerate(tracks, start=len(self.tracks)):
            min_x, max_x, min_y, max_y = bounds_cells(track.bounds, self.grid_size)
            for x in range(min_x, max_x + 1):
                for y in range(min_y, max_y + 1):
                    self.cells.setdefault((x, y), []).append(track_index)
        self.tracks += tracks

    def query(self, bounds: ProjectedBounds) -> tuple[int, ...]:
        min_x, max_x, min_y, max_y = bounds_cells(bounds, self.grid_size)
        candidates: set[int] = set()
        for x in range(min_x, max_x + 1):
            for y in range(min_y, max_y + 1):
                candidates.update(self.cells.get((x, y), ()))
        return tuple(
            index
            for index in sorted(candidates)
            if self.tracks[index].bounds.intersects(bounds)
        )


def visible_tracks(index: TrackSpatialIndex, viewport: Viewport) -> tuple[int, ...]:
    """Return the tracks in view, each at its one place in the shown world."""
    if viewport.world_left <= 0.0:
        visible = index.query(viewport_bounds(viewport))
    else:
        visible = tuple(
            sorted(
                track_index
                for worlds in (0, 1)
                for track_index in index.query(
                    viewport_bounds(viewport.shifted(worlds))
                )
                if world_shift(index.tracks[track_index], viewport) == worlds
            )
        )
    if viewport.zoom > MARKER_MAX_ZOOM:
        return visible
    # Dropped points can pull a marker far away from the drawn part of its track.
    return tuple(sorted({*visible, *tracks_with_marker_in_view(index, viewport)}))


def tracks_with_marker_in_view(
    index: TrackSpatialIndex, viewport: Viewport
) -> tuple[int, ...]:
    view = viewport_bounds(viewport)
    markers = (viewport.in_world(track.marker) for track in index.tracks)
    return tuple(
        track_index
        for track_index, marker in enumerate(markers)
        if view.min_x <= marker.x <= view.max_x and view.min_y <= marker.y <= view.max_y
    )


def world_shift(track: RenderTrack, viewport: Viewport) -> int:
    """Return how many worlds east of its own geometry a track is shown."""
    return int(track.bounds.min_x < viewport.world_left)


def world_left_for_view(viewport: Viewport, tracks: tuple[RenderTrack, ...]) -> float:
    """Return a world edge that cuts neither the shown map nor, if possible, a track.

    The edge that suits the tracks is preferred, then the widest free part of the
    globe. The present edge stays if there is none.
    """
    left, right = viewport.world_left, viewport.world_left + 1.0
    bounds = combined_projected_bounds(tracks)
    preferred = left if bounds is None else world_left_edge(bounds.min_x, bounds.max_x)
    view = viewport_bounds(viewport)
    spans = [(track.bounds.min_x, track.bounds.max_x) for track in tracks]
    for shown in (
        # A view beyond a present edge counts in full, its surroundings do not.
        (
            min(view.min_x, max(viewport.center.x - VIEW_SURROUNDINGS, left)),
            max(view.max_x, min(viewport.center.x + VIEW_SURROUNDINGS, right)),
        ),
        (view.min_x, view.max_x),
        # Without room for all of the view, at least the map in it is not cut.
        (max(view.min_x, left), min(view.max_x, right)),
    ):
        occupied = [shown, *spans]
        if not any(range_contains_edge(preferred, *span) for span in occupied):
            return preferred
        middle = widest_gap_middle(occupied)
        if middle is not None:
            return middle
    return viewport.world_left


def viewport_bounds(viewport: Viewport, margin_pixels: float = 4.0) -> ProjectedBounds:
    top_left = viewport.screen_to_world(ScreenPoint(-margin_pixels, -margin_pixels))
    bottom_right = viewport.screen_to_world(
        ScreenPoint(
            viewport.width + margin_pixels,
            viewport.height + margin_pixels,
        )
    )
    return ProjectedBounds(
        min_x=min(top_left.x, bottom_right.x),
        max_x=max(top_left.x, bottom_right.x),
        min_y=min(top_left.y, bottom_right.y),
        max_y=max(top_left.y, bottom_right.y),
    )


def bounds_cells(
    bounds: ProjectedBounds,
    grid_size: int,
) -> tuple[int, int, int, int]:
    return (
        cell_coordinate(bounds.min_x, grid_size),
        cell_coordinate(bounds.max_x, grid_size),
        cell_coordinate(bounds.min_y, grid_size),
        cell_coordinate(bounds.max_y, grid_size),
    )


def cell_coordinate(value: float, grid_size: int) -> int:
    return max(0, min(grid_size - 1, math.floor(value * grid_size)))
