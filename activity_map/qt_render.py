from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache

from PyQt6.QtCore import QPointF
from PyQt6.QtGui import QPainterPath, QTransform

from .geo import ProjectedPoint, ScreenPoint, Viewport, project_point
from .models import TrackPoint
from .render import RenderTrack


@dataclass(slots=True)
class RetainedTrackPaths:
    track: RenderTrack
    _levels: list[QPainterPath | None] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._levels = [None] * len(self.track.levels)

    def path_for(self, level_index: int) -> QPainterPath:
        path = self._levels[level_index]
        if path is None:
            path = polyline_path(self.track.levels[level_index].segments)
            self._levels[level_index] = path
        return path

    @property
    def level_count(self) -> int:
        return len(self._levels)

    @property
    def cached_level_count(self) -> int:
        return sum(path is not None for path in self._levels)

    @property
    def simplified(self) -> QPainterPath:
        return self.path_for(1)

    @property
    def detailed(self) -> QPainterPath:
        return self.path_for(-1)


@dataclass(frozen=True, slots=True)
class BackdropPaths:
    grid: QPainterPath
    equator: QPainterPath


def prepare_retained_paths(
    tracks: tuple[RenderTrack, ...],
) -> tuple[RetainedTrackPaths, ...]:
    return tuple(RetainedTrackPaths(track) for track in tracks)


def polyline_path(
    segments: tuple[tuple[ProjectedPoint, ...], ...],
) -> QPainterPath:
    path = QPainterPath()
    for segment in segments:
        if len(segment) < 2:
            continue
        path.moveTo(segment[0].x, segment[0].y)
        for point in segment[1:]:
            path.lineTo(point.x, point.y)
    return path


def viewport_transform(viewport: Viewport) -> QTransform:
    return QTransform(
        viewport.zoom,
        0.0,
        0.0,
        viewport.zoom,
        viewport.width / 2.0 - viewport.center.x * viewport.zoom,
        viewport.height / 2.0 - viewport.center.y * viewport.zoom,
    )


def snap_to_device(point: ScreenPoint, to_device: QTransform) -> QPointF:
    """Move a point to the nearest corner of a physical pixel.

    Neighbours that share a fractional edge can leave a line of pixels between
    them unpainted, because the painter rounds each of them on its own.
    The transform may scale and move, but not rotate.
    """
    scale_x, scale_y = to_device.m11(), to_device.m22()
    left, top = to_device.dx(), to_device.dy()
    return QPointF(
        (math.floor(point.x * scale_x + left + 0.5) - left) / scale_x,
        (math.floor(point.y * scale_y + top + 0.5) - top) / scale_y,
    )


@lru_cache(maxsize=1)
def prepare_backdrop_paths() -> BackdropPaths:
    grid_segments: list[tuple[ProjectedPoint, ...]] = []
    for longitude in range(-180, 181, 30):
        grid_segments.append(
            tuple(
                project_point(TrackPoint(latitude, longitude))
                for latitude in range(-75, 76, 5)
            )
        )
    for latitude in (-60, -30, 30, 60):
        grid_segments.append(
            tuple(
                project_point(TrackPoint(latitude, longitude))
                for longitude in range(-180, 181, 5)
            )
        )
    equator = tuple(
        project_point(TrackPoint(0.0, longitude)) for longitude in range(-180, 181, 5)
    )
    return BackdropPaths(
        grid=polyline_path(tuple(grid_segments)),
        equator=polyline_path((equator,)),
    )
