from __future__ import annotations

import os
from collections import OrderedDict
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime
from html import escape
from pathlib import Path
from threading import Event

from PyQt6.QtCore import (
    QDate,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QCloseEvent,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QResizeEvent,
    QTransform,
    QWheelEvent,
)
from PyQt6.QtWidgets import (
    QCalendarWidget,
    QCheckBox,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .dates import format_date, parse_date_text
from .filters import track_date_span, tracks_in_range
from .geo import (
    ProjectedPoint,
    ScreenPoint,
    Viewport,
    choose_scale_bar,
    fit_projected_viewport,
    fit_viewport,
    format_scale_distance,
    latitude_from_projected_y,
    project_point,
)
from .loader import LoadCancelled
from .loading import PreparedLoad, load_and_prepare_directory
from .lod import select_lod
from .models import ActivityTrack, LoadReport, LoadWarning, TrackPoint
from .qt_render import (
    BackdropPaths,
    RetainedTrackPaths,
    prepare_backdrop_paths,
    prepare_retained_paths,
    snap_to_device,
    viewport_transform,
)
from .render import (
    MARKER_MAX_ZOOM,
    RenderTrack,
    combined_projected_bounds,
    geometry_for_zoom,
    prepare_tracks,
    track_label_anchor,
)
from .replay import (
    REPLAY_DURATION_MILLISECONDS,
    REPLAY_TICK_MILLISECONDS,
    revealed_cutoff,
    tracks_until,
)
from .settings import SettingsStore
from .spatial import (
    TrackSpatialIndex,
    visible_tracks,
    world_left_for_view,
    world_shift,
)
from .tiles import (
    OSM_ATTRIBUTION,
    TileCache,
    TileCoordinate,
    tile_bounds,
    visible_tiles,
)

BACKGROUND = QColor("#08111f")
PANEL = QColor("#101827")
GRID = QColor(55, 85, 120, 90)
GRID_MAJOR = QColor(78, 125, 170, 135)
LAND = QColor(22, 45, 59, 180)
TRACK = QColor(45, 220, 255, 150)
TEXT = "#e8f1ff"
MUTED = "#8da2bd"
GESTURE_SETTLE_MILLISECONDS = 60
TILE_WORKERS = 2
MAX_MEMORY_TILE_PIXMAPS = 256
MAX_TILE_STATE_ENTRIES = 1_024
MAX_LISTED_LOAD_PROBLEMS = 15
# The loader's message for a readable file without coordinates.
NO_TRACK_POINTS_MESSAGE = "No track points found"


class TileSignals(QObject):
    loaded = pyqtSignal(object, bytes)


class LoadSignals(QObject):
    progressed = pyqtSignal(int, object)
    completed = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)


class MapCanvas(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(720, 420)
        self.setMouseTracking(True)
        self.tracks: tuple[ActivityTrack, ...] = ()
        self.render_tracks: tuple[RenderTrack, ...] = ()
        self.retained_track_paths: tuple[RetainedTrackPaths, ...] = ()
        self.backdrop_paths: BackdropPaths = prepare_backdrop_paths()
        self.spatial_index = TrackSpatialIndex.build(())
        self.last_visible_track_count = 0
        self.last_path_draw_calls = 0
        self.last_selected_point_count = 0
        self.last_lod_tolerance = 0.0
        self.viewport = fit_viewport(None, 960, 540)
        self.viewport_adjusted_by_user = False
        self.date_filter_start: date | None = None
        self.date_filter_end: date | None = None
        self.filtered_indexes: frozenset[int] | None = None
        self.replay_active = False
        self.replay_cutoff: date | None = None
        self.replay_indexes: frozenset[int] = frozenset()
        self.track_color = QColor(TRACK)
        self.track_opacity = 0.72
        self.track_names_visible = False
        self.tile_opacity = 0.82
        self.tile_layer_enabled = os.environ.get("ACTIVITY_MAP_DISABLE_TILES") != "1"
        self.tile_cache = TileCache()
        self.tile_pixmaps: OrderedDict[TileCoordinate, QPixmap] = OrderedDict()
        self.pending_tiles: set[TileCoordinate] = set()
        self.unusable_tiles: OrderedDict[TileCoordinate, None] = OrderedDict()
        self.tile_refresh_attempted: OrderedDict[TileCoordinate, None] = OrderedDict()
        self.tile_executor = ThreadPoolExecutor(max_workers=TILE_WORKERS)
        self.tile_signals = TileSignals()
        self.tile_signals.loaded.connect(self._store_tile)
        self._last_drag_pos: QPoint | None = None
        self._gesture_pixmap: QPixmap | None = None
        self._gesture_viewport: Viewport | None = None
        self._gesture_timer = QTimer(self)
        self._gesture_timer.setSingleShot(True)
        self._gesture_timer.timeout.connect(self.settle_gesture)

    @property
    def total_track_count(self) -> int:
        return len(self.render_tracks)

    @property
    def filtered_track_count(self) -> int:
        if self.filtered_indexes is None:
            return len(self.render_tracks)
        return len(self.filtered_indexes)

    @property
    def visible_track_count(self) -> int:
        return self.last_visible_track_count

    @property
    def selected_point_count(self) -> int:
        return self.last_selected_point_count

    @property
    def path_draw_call_count(self) -> int:
        return self.last_path_draw_calls

    def set_tracks(self, tracks: tuple[ActivityTrack, ...]) -> None:
        self.set_prepared_tracks(tracks, prepare_tracks(tracks))

    def set_prepared_tracks(
        self,
        tracks: tuple[ActivityTrack, ...],
        render_tracks: tuple[RenderTrack, ...],
    ) -> None:
        self.finish_gesture()
        self.tracks = tracks
        self.render_tracks = render_tracks
        self.retained_track_paths = prepare_retained_paths(self.render_tracks)
        self.spatial_index = TrackSpatialIndex.build(self.render_tracks)
        self.refresh_date_filter()
        self.clear_replay()
        self.reset_view()

    def append_prepared_tracks(
        self,
        tracks: tuple[ActivityTrack, ...],
        render_tracks: tuple[RenderTrack, ...],
    ) -> None:
        self.tracks += tracks
        self.render_tracks += render_tracks
        self.retained_track_paths += prepare_retained_paths(render_tracks)
        self.spatial_index.extend(render_tracks)
        self.refresh_date_filter()
        if self.viewport_adjusted_by_user:
            self.move_world_edge()
            self.update()
        else:
            self.reset_view()

    def set_date_filter(self, start: date | None, end: date | None) -> None:
        self.date_filter_start = start
        self.date_filter_end = end
        self.refresh_date_filter()
        self.reset_view()

    def refresh_date_filter(self) -> None:
        if self.date_filter_start is None and self.date_filter_end is None:
            self.filtered_indexes = None
            return
        self.filtered_indexes = tracks_in_range(
            self.render_tracks,
            self.date_filter_start,
            self.date_filter_end,
        )

    def set_replay_cutoff(self, cutoff: date | None) -> None:
        self.replay_active = True
        self.replay_cutoff = cutoff
        self.replay_indexes = tracks_until(
            self.render_tracks,
            cutoff,
            self.filtered_indexes,
        )
        self.finish_gesture()

    def clear_replay(self) -> None:
        self.replay_active = False
        self.replay_cutoff = None
        self.replay_indexes = frozenset()
        self.update()

    def filtered_render_tracks(self) -> tuple[RenderTrack, ...]:
        if self.filtered_indexes is None:
            return self.render_tracks
        return tuple(
            self.render_tracks[index] for index in sorted(self.filtered_indexes)
        )

    def selected_indexes(self, visible_indexes: tuple[int, ...]) -> tuple[int, ...]:
        if self.replay_active:
            return tuple(
                index for index in visible_indexes if index in self.replay_indexes
            )
        if self.filtered_indexes is None:
            return visible_indexes
        return tuple(
            index for index in visible_indexes if index in self.filtered_indexes
        )

    def reset_view(self) -> None:
        self.viewport_adjusted_by_user = False
        bounds = combined_projected_bounds(self.filtered_render_tracks())
        if bounds is None:
            self.viewport = fit_viewport(
                None, max(self.width(), 1), max(self.height(), 1)
            )
        else:
            self.viewport = fit_projected_viewport(
                bounds.min_x,
                bounds.max_x,
                bounds.min_y,
                bounds.max_y,
                max(self.width(), 1),
                max(self.height(), 1),
            )
        self.settle_gesture()

    def move_world_edge(self) -> None:
        """Keep tracks in one piece without moving or cutting the view."""
        world_left = world_left_for_view(self.viewport, self.filtered_render_tracks())
        if world_left != self.viewport.world_left:
            self.finish_gesture()
            self.viewport = self.viewport.with_world_left(world_left)

    def set_track_opacity(self, value: int) -> None:
        self.finish_gesture()
        self.track_opacity = value / 100.0
        self.update()

    def set_track_color(self, color: QColor) -> None:
        if not color.isValid():
            return
        self.finish_gesture()
        self.track_color = QColor(color)
        self.update()

    def set_track_names_visible(self, visible: bool) -> None:
        self.finish_gesture()
        self.track_names_visible = visible
        self.update()

    def set_tile_layer_enabled(self, enabled: bool) -> None:
        self.finish_gesture()
        self.tile_layer_enabled = enabled
        self.update()

    def set_tile_opacity(self, value: int) -> None:
        self.finish_gesture()
        self.tile_opacity = value / 100.0
        self.update()

    def resizeEvent(self, event: QResizeEvent | None) -> None:
        self.viewport = replace(
            self.viewport,
            width=max(self.width(), 1),
            height=max(self.height(), 1),
        )
        self.settle_gesture()
        super().resizeEvent(event)

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            # A view of the whole world may have kept an edge that cuts a track.
            self.move_world_edge()
            self.begin_gesture()
            self._last_drag_pos = event.position().toPoint()

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if self._last_drag_pos is None:
            return
        current = event.position().toPoint()
        delta = current - self._last_drag_pos
        self._last_drag_pos = current
        self.viewport = self.viewport.pan(delta.x(), delta.y())
        self.viewport_adjusted_by_user = True
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._last_drag_pos = None
            self.settle_gesture()

    def mouseDoubleClickEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.reset_view()

    def wheelEvent(self, event: QWheelEvent | None) -> None:
        if event is None:
            return
        if event.angleDelta().y() == 0:
            event.ignore()
            return
        self.begin_gesture()
        factor = 1.18 if event.angleDelta().y() > 0 else 1 / 1.18
        position = event.position()
        self.viewport = self.viewport.zoom_at(
            factor,
            ScreenPoint(position.x(), position.y()),
        )
        self.viewport_adjusted_by_user = True
        self._gesture_timer.start(GESTURE_SETTLE_MILLISECONDS)
        self.update()

    def paintEvent(self, event: object) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        gradient = QLinearGradient(0.0, 0.0, 0.0, float(max(self.height(), 1)))
        gradient.setColorAt(0.0, QColor("#08111f"))
        gradient.setColorAt(1.0, QColor("#0d1f2c"))
        painter.fillRect(self.rect(), gradient)
        if self._draw_gesture_cache(painter):
            return
        self._draw_backdrop(painter)
        self._draw_tiles(painter)
        visible_indexes = self.selected_indexes(
            visible_tracks(self.spatial_index, self.viewport)
            if self.render_tracks
            else ()
        )
        self.last_visible_track_count = len(visible_indexes)
        self._draw_tracks(painter, visible_indexes)
        self._draw_track_names(painter, visible_indexes)
        self._draw_scale_bar(painter)
        self._draw_attribution(painter)

    def render_to_pixmap(self) -> QPixmap:
        pixmap = QPixmap(self.size())
        pixmap.fill(BACKGROUND)
        self.render(pixmap)
        return pixmap

    def begin_gesture(self) -> None:
        if self._gesture_pixmap is not None:
            return
        # Rendering delivers pending resize events, which end a running gesture.
        pixmap = self.render_to_pixmap()
        self._gesture_viewport = self.viewport
        self._gesture_pixmap = pixmap

    def finish_gesture(self) -> None:
        """Drop the cached picture; a pending check of the world edge remains."""
        self._gesture_pixmap = None
        self._gesture_viewport = None
        self.update()

    def settle_gesture(self) -> None:
        """Paint the reached view, with a world edge that does not cut it."""
        self._gesture_timer.stop()
        self.move_world_edge()
        self.finish_gesture()

    def _draw_gesture_cache(self, painter: QPainter) -> bool:
        if self._gesture_pixmap is None or self._gesture_viewport is None:
            return False
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setWorldTransform(
            gesture_transform(self._gesture_viewport, self.viewport)
        )
        painter.drawPixmap(0, 0, self._gesture_pixmap)
        painter.restore()
        return True

    def _world_views(self) -> tuple[Viewport, ...]:
        """Return one view for each side of the antimeridian in the shown world."""
        if self.viewport.world_left <= 0.0:
            return (self.viewport,)
        return self.viewport, self.viewport.shifted(1)

    def _clip_to_world(self, painter: QPainter) -> None:
        """Cut layers that are painted for both sides at the edges of the world."""
        world_left = self.viewport.world_left
        if world_left <= 0.0:
            return
        edge = self.viewport.world_to_screen(ProjectedPoint(world_left, 0.0)).x
        left = max(edge, 0.0)
        right = min(edge + self.viewport.zoom, float(self.width()))
        painter.setClipRect(QRectF(left, 0.0, right - left, float(self.height())))

    def _draw_backdrop(self, painter: QPainter) -> None:
        for view in self._world_views():
            self._draw_backdrop_side(painter, view)

    def _draw_backdrop_side(self, painter: QPainter, view: Viewport) -> None:
        painter.save()
        self._clip_to_world(painter)
        painter.setWorldTransform(viewport_transform(view))
        grid_pen = QPen(GRID, 1)
        grid_pen.setCosmetic(True)
        painter.setPen(grid_pen)
        painter.drawPath(self.backdrop_paths.grid)
        equator_pen = QPen(GRID_MAJOR, 1)
        equator_pen.setCosmetic(True)
        painter.setPen(equator_pen)
        painter.drawPath(self.backdrop_paths.equator)
        painter.restore()

        painter.save()
        self._clip_to_world(painter)
        painter.setBrush(LAND)
        painter.setPen(Qt.PenStyle.NoPen)
        for rect in rough_land_rects():
            top_left = view.world_to_screen(project_point(TrackPoint(rect[1], rect[0])))
            bottom_right = view.world_to_screen(
                project_point(TrackPoint(rect[3], rect[2]))
            )
            painter.drawRoundedRect(
                QRectF(
                    QPointF(top_left.x, top_left.y),
                    QPointF(bottom_right.x, bottom_right.y),
                ).normalized(),
                8,
                8,
            )
        painter.restore()

    def _draw_tiles(self, painter: QPainter) -> None:
        if not self.tile_layer_enabled:
            return
        painter.save()
        self._clip_to_world(painter)
        painter.setOpacity(self.tile_opacity)
        to_device = painter.deviceTransform()
        for position in visible_tiles(self.viewport):
            coordinate = position.source
            pixmap = self._tile_pixmap(coordinate)
            if pixmap is None:
                self._request_tile(coordinate)
                continue
            if (
                coordinate not in self.tile_refresh_attempted
                and not self.tile_cache.is_cached_tile_fresh(coordinate)
            ):
                self._remember_tile_state(self.tile_refresh_attempted, coordinate)
                self._request_tile(coordinate)
            bounds = tile_bounds(position)
            top_left = self.viewport.world_to_screen(bounds.top_left)
            bottom_right = self.viewport.world_to_screen(bounds.bottom_right)
            painter.drawPixmap(
                QRectF(
                    snap_to_device(top_left, to_device),
                    snap_to_device(bottom_right, to_device),
                ),
                pixmap,
                QRectF(pixmap.rect()),
            )
        painter.restore()

    def _tile_pixmap(self, coordinate: TileCoordinate) -> QPixmap | None:
        pixmap = self.tile_pixmaps.get(coordinate)
        if pixmap is not None:
            self.tile_pixmaps.move_to_end(coordinate)
            return pixmap
        cached = self.tile_cache.load_cached_tile(coordinate)
        if cached is None:
            return None
        loaded = QPixmap()
        if not loaded.loadFromData(cached):
            self.tile_cache.discard_tile(coordinate)
            return None
        self._remember_tile(coordinate, loaded)
        return loaded

    def _remember_tile(self, coordinate: TileCoordinate, pixmap: QPixmap) -> None:
        self.tile_pixmaps[coordinate] = pixmap
        self.tile_pixmaps.move_to_end(coordinate)
        while len(self.tile_pixmaps) > MAX_MEMORY_TILE_PIXMAPS:
            self.tile_pixmaps.popitem(last=False)

    def _remember_tile_state(
        self,
        entries: OrderedDict[TileCoordinate, None],
        coordinate: TileCoordinate,
    ) -> None:
        entries[coordinate] = None
        entries.move_to_end(coordinate)
        while len(entries) > MAX_TILE_STATE_ENTRIES:
            entries.popitem(last=False)

    def _request_tile(self, coordinate: TileCoordinate) -> None:
        if coordinate in self.pending_tiles or coordinate in self.unusable_tiles:
            return
        self.pending_tiles.add(coordinate)
        future = self.tile_executor.submit(self.tile_cache.fetch_tile, coordinate)
        future.add_done_callback(self._tile_result_callback(coordinate))

    def _tile_result_callback(
        self,
        coordinate: TileCoordinate,
    ) -> Callable[[Future[bytes | None]], None]:
        def callback(future: Future[bytes | None]) -> None:
            self._emit_tile_result(coordinate, future)

        return callback

    def _emit_tile_result(
        self,
        coordinate: TileCoordinate,
        future: Future[bytes | None],
    ) -> None:
        try:
            data = future.result()
        except Exception:
            # Any failure must release the tile so a later repaint can retry.
            data = None
        if data is not None:
            self.tile_signals.loaded.emit(coordinate, data)
        else:
            self.pending_tiles.discard(coordinate)

    def _store_tile(self, coordinate: TileCoordinate, data: bytes) -> None:
        pixmap = QPixmap()
        if pixmap.loadFromData(data):
            self._remember_tile(coordinate, pixmap)
        else:
            self._remember_tile_state(self.unusable_tiles, coordinate)
            self.tile_cache.discard_tile(coordinate)
        self.pending_tiles.discard(coordinate)
        self.update()

    def _draw_attribution(self, painter: QPainter) -> None:
        if not self.tile_layer_enabled:
            return
        painter.save()
        painter.setFont(QFont("Sans Serif", 8))
        painter.setPen(QColor(20, 28, 38, 210))
        painter.drawText(
            self.rect().adjusted(0, 0, -8, -8),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
            OSM_ATTRIBUTION,
        )
        painter.restore()

    def _placed_tracks(
        self,
        visible_indexes: tuple[int, ...],
    ) -> Iterator[tuple[Viewport, tuple[int, ...]]]:
        """Group tracks by the view that shows them on their side of the line."""
        views = self._world_views()
        if len(views) == 1:
            yield self.viewport, visible_indexes
            return
        for worlds, view in enumerate(views):
            yield (
                view,
                tuple(
                    index
                    for index in visible_indexes
                    if world_shift(self.render_tracks[index], self.viewport) == worlds
                ),
            )

    def _draw_tracks(
        self,
        painter: QPainter,
        visible_indexes: tuple[int, ...],
    ) -> None:
        if not self.render_tracks or self.track_opacity <= 0:
            return
        painter.save()
        color = QColor(self.track_color)
        color.setAlpha(int(210 * self.track_opacity))
        pen = QPen(color, 2.2, Qt.PenStyle.SolidLine)
        pen.setCosmetic(True)
        painter.setPen(pen)
        self.last_path_draw_calls = 0
        if self.viewport.zoom > MARKER_MAX_ZOOM:
            selection = select_lod(
                self.render_tracks,
                visible_indexes,
                self.viewport.zoom,
            )
            self.last_selected_point_count = selection.point_count
            self.last_lod_tolerance = selection.tolerance_world
            for view, indexes in self._placed_tracks(visible_indexes):
                painter.setWorldTransform(viewport_transform(view))
                for index in indexes:
                    paths = self.retained_track_paths[index]
                    painter.drawPath(paths.path_for(selection.level_index))
                    self.last_path_draw_calls += 1
        else:
            self.last_selected_point_count = len(visible_indexes)
            self.last_lod_tolerance = 0.0
            painter.setBrush(color)
            painter.setPen(Qt.PenStyle.NoPen)
            view = self.viewport
            for index in visible_indexes:
                geometry = geometry_for_zoom(self.render_tracks[index], view.zoom)
                for marker in geometry.markers:
                    # The marker can lie in another world than the drawn part.
                    screen = view.world_to_screen(view.in_world(marker))
                    painter.drawEllipse(QPointF(screen.x, screen.y), 3.0, 3.0)
        painter.restore()

    def _draw_track_names(
        self,
        painter: QPainter,
        visible_indexes: tuple[int, ...],
    ) -> None:
        if not self.track_names_visible or not self.render_tracks:
            return
        painter.save()
        label_font = QFont("Sans Serif", 8)
        painter.setFont(label_font)
        metrics = QFontMetrics(label_font)
        for index in visible_indexes:
            track = self.render_tracks[index]
            anchor = track_label_anchor(track)
            if anchor is None:
                continue
            view = self.viewport.shifted(world_shift(track, self.viewport))
            screen = view.world_to_screen(anchor)
            text_rect = QRectF(screen.x + 4.0, screen.y - 18.0, 180.0, 16.0)
            label = metrics.elidedText(
                track.name,
                Qt.TextElideMode.ElideRight,
                int(text_rect.width()),
            )
            painter.setPen(QPen(QColor(8, 17, 31, 230), 3))
            painter.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
            painter.setPen(QColor("#f7fbff"))
            painter.drawText(
                text_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                label,
            )
        painter.restore()

    def _draw_scale_bar(self, painter: QPainter) -> None:
        latitude = latitude_from_projected_y(self.viewport.center.y)
        distance, width = choose_scale_bar(
            latitude,
            self.viewport.zoom,
            target_width=max(self.width() * 0.18, 100.0),
            max_width=self.width() * 0.36,
        )

        margin = 18.0
        bottom = self.height() - margin - 8.0
        right = self.width() - margin
        draw_width = max(width, 28.0)
        left = right - draw_width
        label = format_scale_distance(distance)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setFont(QFont("Sans Serif", 9))
        painter.setPen(QPen(QColor(8, 17, 31, 220), 5))
        painter.drawLine(QPointF(left, bottom), QPointF(right, bottom))
        painter.drawLine(QPointF(left, bottom - 8), QPointF(left, bottom + 1))
        painter.drawLine(QPointF(right, bottom - 8), QPointF(right, bottom + 1))

        painter.setPen(QPen(QColor("#e8f1ff"), 2))
        painter.drawLine(QPointF(left, bottom), QPointF(right, bottom))
        painter.drawLine(QPointF(left, bottom - 8), QPointF(left, bottom + 1))
        painter.drawLine(QPointF(right, bottom - 8), QPointF(right, bottom + 1))
        painter.drawText(
            QRectF(left, bottom - 25.0, draw_width, 16.0),
            Qt.AlignmentFlag.AlignCenter,
            label,
        )
        painter.restore()

    def shutdown_tiles(self) -> None:
        self.tile_executor.shutdown(wait=False, cancel_futures=True)


class MainWindow(QMainWindow):
    def __init__(self, settings_store: SettingsStore | None = None) -> None:
        super().__init__()
        self.setWindowTitle(f"Garmin Activity Map {__version__}")
        self.resize(1200, 760)
        self.report: LoadReport | None = None
        self.load_executor = ThreadPoolExecutor(max_workers=1)
        self.load_signals = LoadSignals()
        self.load_signals.progressed.connect(self._apply_load_progress)
        self.load_signals.completed.connect(self._apply_load_result)
        self.load_signals.failed.connect(self._apply_load_failure)
        self._load_generation = 0
        self._installed_generation: int | None = None
        self._active_load_path: Path | None = None
        self._active_load_future: Future[PreparedLoad] | None = None
        self._load_cancel_event: Event | None = None
        self.settings_store = settings_store or SettingsStore()
        self.settings = self.settings_store.load()
        self._settings_load_error = self.settings_store.last_error
        self.settings.last_run_timestamp = (
            datetime.now(UTC).replace(microsecond=0).isoformat()
        )

        self.canvas = MapCanvas()
        self.apply_canvas_settings()
        self.status_label = QLabel("No directory loaded")
        self.warning_label = QLabel("")
        self.warning_label.setWordWrap(True)
        self.settings_label = QLabel("")
        self.settings_label.setWordWrap(True)

        self.choose_button = QPushButton("Open Directory")
        connect_click(self.choose_button, self.choose_directory)
        self.reset_button = QPushButton("Reset View")
        connect_click(self.reset_button, self.canvas.reset_view)

        self.opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.opacity_slider.setObjectName("trackOpacitySlider")
        self.opacity_slider.setRange(0, 100)
        self.opacity_slider.setMinimumHeight(24)
        self.opacity_slider.setValue(self.settings.track_opacity)
        self.opacity_slider.valueChanged.connect(self.set_track_opacity)

        self.track_names_checkbox = QCheckBox("Show track names")
        self.track_names_checkbox.setChecked(self.settings.show_track_names)
        self.track_names_checkbox.toggled.connect(self.set_track_names_visible)

        self.start_date_field, self.start_date_button = date_input_row("Earliest date")
        self.end_date_field, self.end_date_button = date_input_row("Latest date")
        self.start_date_field.setText(self.settings.date_filter_start or "")
        self.end_date_field.setText(self.settings.date_filter_end or "")
        self.start_date_field.editingFinished.connect(self.apply_date_filter)
        self.end_date_field.editingFinished.connect(self.apply_date_filter)
        connect_click(self.start_date_button, self.pick_start_date)
        connect_click(self.end_date_button, self.pick_end_date)
        self.replay_button = QPushButton("Replay over time")
        connect_click(self.replay_button, self.toggle_replay)
        self.replay_label = QLabel("")
        self.replay_label.setObjectName("legendLabel")
        self.replay_label.setWordWrap(True)
        self.replay_timer = QTimer(self)
        self.replay_timer.setInterval(REPLAY_TICK_MILLISECONDS)
        self.replay_timer.timeout.connect(self.advance_replay)
        self._replay_span: tuple[date, date] | None = None
        self._replay_elapsed_milliseconds = 0

        self.clear_dates_button = QPushButton("Show all dates")
        connect_click(self.clear_dates_button, self.clear_date_filter)
        self.date_filter_label = QLabel("")
        self.date_filter_label.setObjectName("legendLabel")
        self.date_filter_label.setWordWrap(True)
        self._active_calendar: QDialog | None = None
        self._active_calendar_widget: QCalendarWidget | None = None

        self.track_color_button = QPushButton("Track Color")
        connect_click(self.track_color_button, self.choose_track_color)
        self.update_track_color_button()

        self.map_opacity_slider = QSlider(Qt.Orientation.Horizontal)
        self.map_opacity_slider.setObjectName("mapOpacitySlider")
        self.map_opacity_slider.setRange(0, 100)
        self.map_opacity_slider.setMinimumHeight(24)
        self.map_opacity_slider.setValue(self.settings.map_opacity)
        self.map_opacity_slider.valueChanged.connect(self.set_map_opacity)

        self.map_layer_checkbox = QCheckBox("OpenStreetMap layer")
        self.map_layer_checkbox.setChecked(self.canvas.tile_layer_enabled)
        self.map_layer_checkbox.toggled.connect(self.set_map_layer_enabled)

        side_panel = QFrame()
        side_panel.setObjectName("sidePanel")
        side_panel.setFixedWidth(300)
        side_layout = QVBoxLayout(side_panel)
        side_layout.setContentsMargins(18, 18, 18, 18)
        side_layout.setSpacing(14)
        side_layout.addWidget(title_label("Activity Map"))
        side_layout.addWidget(subtitle_label("Local Garmin track explorer"))
        side_layout.addSpacing(10)
        side_layout.addWidget(self.choose_button)
        side_layout.addWidget(self.reset_button)
        side_layout.addSpacing(12)
        side_layout.addWidget(field_label("Legend"))
        legend, self.track_legend_swatch = legend_row(
            self.canvas.track_color,
            "Activity track lines",
        )
        side_layout.addWidget(legend)
        side_layout.addSpacing(12)
        side_layout.addWidget(field_label("Track color"))
        side_layout.addWidget(self.track_color_button)
        side_layout.addWidget(field_label("Track opacity"))
        side_layout.addWidget(self.opacity_slider)
        side_layout.addWidget(self.track_names_checkbox)
        side_layout.addSpacing(12)
        side_layout.addWidget(field_label("Date range (YYYY-MM-DD)"))
        side_layout.addWidget(
            date_field_row(self.start_date_field, self.start_date_button)
        )
        side_layout.addWidget(date_field_row(self.end_date_field, self.end_date_button))
        side_layout.addWidget(self.clear_dates_button)
        side_layout.addWidget(self.date_filter_label)
        side_layout.addSpacing(12)
        side_layout.addWidget(field_label("Replay"))
        side_layout.addWidget(self.replay_button)
        side_layout.addWidget(self.replay_label)
        side_layout.addWidget(field_label("Map opacity"))
        side_layout.addWidget(self.map_opacity_slider)
        side_layout.addWidget(self.map_layer_checkbox)
        side_layout.addSpacing(12)
        side_layout.addWidget(field_label("Load status"))
        side_layout.addWidget(self.status_label)
        side_layout.addWidget(self.warning_label)
        side_layout.addWidget(self.settings_label)
        side_layout.addStretch(1)

        root = QWidget()
        layout = QHBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(side_panel)
        layout.addWidget(self.canvas, 1)
        self.setCentralWidget(root)
        self.setStyleSheet(APP_STYLES)
        self.apply_date_filter()
        self.save_settings()

    @property
    def total_track_count(self) -> int:
        return self.canvas.total_track_count

    @property
    def visible_track_count(self) -> int:
        return self.canvas.visible_track_count

    @property
    def load_status_text(self) -> str:
        return self.status_label.text()

    def choose_directory(self) -> None:
        directory = QFileDialog.getExistingDirectory(
            self,
            "Open Garmin export directory",
            str(Path.cwd()),
        )
        if directory:
            self.load_path(Path(directory))

    def choose_track_color(self) -> None:
        color = QColorDialog.getColor(
            self.canvas.track_color,
            self,
            "Choose track color",
        )
        if color.isValid():
            self.canvas.set_track_color(color)
            self.update_track_color_button()
            self.settings.track_color = color.name()
            self.save_settings()

    def update_track_color_button(self) -> None:
        color = self.canvas.track_color.name()
        self.track_color_button.setStyleSheet(
            f"background: {color}; color: #08111f; font-weight: 700;"
        )
        if hasattr(self, "track_legend_swatch"):
            update_legend_swatch(self.track_legend_swatch, self.canvas.track_color)

    def load_path(self, path: Path) -> None:
        resolved_path = path.resolve()
        if (
            self._active_load_path == resolved_path
            and self._active_load_future is not None
            and not self._active_load_future.done()
        ):
            self.status_label.setText(f"Still loading {path}...")
            return
        if self._load_cancel_event is not None:
            self._load_cancel_event.set()
        self._load_generation += 1
        generation = self._load_generation
        cancel_event = Event()
        self._load_cancel_event = cancel_event
        self._active_load_path = resolved_path
        self.report = None
        self.stop_replay()
        self.status_label.setText(f"Loading {path}...")
        self.show_load_problems("")
        future = self.load_executor.submit(
            load_and_prepare_directory,
            path,
            1,
            1,
            lambda result: self.load_signals.progressed.emit(generation, result),
            cancel_event.is_set,
        )
        self._active_load_future = future
        future.add_done_callback(self._load_result_callback(generation))

    def load_path_sync(self, path: Path) -> None:
        if self._load_cancel_event is not None:
            self._load_cancel_event.set()
        self._load_cancel_event = None
        self._load_generation += 1
        result = load_and_prepare_directory(path)
        self._apply_load_result(self._load_generation, result)

    def _load_result_callback(
        self,
        generation: int,
    ) -> Callable[[Future[PreparedLoad]], None]:
        def callback(future: Future[PreparedLoad]) -> None:
            try:
                result = future.result()
            except LoadCancelled:
                return
            except Exception as exc:
                self.load_signals.failed.emit(generation, str(exc))
                return
            self.load_signals.completed.emit(generation, result)

        return callback

    def _apply_load_result(self, generation: int, result: PreparedLoad) -> None:
        if generation != self._load_generation:
            return
        self.report = result.report
        self._active_load_path = None
        self._active_load_future = None
        self._load_cancel_event = None
        if self._installed_generation != generation or len(
            self.canvas.render_tracks
        ) != len(result.render_tracks):
            self._install_tracks(generation, result)
        self.status_label.setText(
            f"{len(self.report.tracks)} tracks, "
            f"{self.report.point_count} points, "
            f"{self.report.files_read} files scanned"
        )
        self.show_load_problems(
            load_problem_summary(self.report), load_problem_details(self.report)
        )
        self.settings.last_track_directory = str(self.report.root.resolve())
        self.update_date_filter_label()
        self.save_settings()

    def show_load_problems(self, summary: str, details: str = "") -> None:
        self.warning_label.setText(summary)
        self.warning_label.setToolTip(details)

    def _install_tracks(self, generation: int, result: PreparedLoad) -> None:
        # A running replay still animates the dates of the replaced tracks.
        self.stop_replay()
        self._installed_generation = generation
        self.canvas.set_prepared_tracks(result.report.tracks, result.render_tracks)

    def _apply_load_progress(self, generation: int, result: PreparedLoad) -> None:
        if generation != self._load_generation:
            return
        if self._installed_generation != generation:
            self._install_tracks(generation, result)
        else:
            previous_count = len(self.canvas.tracks)
            new_tracks = result.report.tracks[previous_count:]
            self.canvas.append_prepared_tracks(new_tracks, result.render_tracks)
            if self.replay_timer.isActive():
                self._replay_span = track_date_span(
                    self.canvas.filtered_render_tracks()
                )
                if self._replay_span is None:
                    self.stop_replay()
        self.status_label.setText(
            f"Loading... {len(result.report.tracks)} tracks, "
            f"{result.report.point_count} points"
        )

    def _apply_load_failure(self, generation: int, message: str) -> None:
        if generation != self._load_generation:
            return
        self.status_label.setText("Load failed")
        self.show_load_problems(message)
        self._active_load_path = None
        self._active_load_future = None
        self._load_cancel_event = None

    def load_last_directory(self) -> None:
        if self.settings.last_track_directory is None:
            return
        path = Path(self.settings.last_track_directory)
        if path.exists():
            self.load_path(path)

    def apply_canvas_settings(self) -> None:
        self.canvas.set_track_color(QColor(self.settings.track_color))
        self.canvas.set_track_opacity(self.settings.track_opacity)
        self.canvas.set_track_names_visible(self.settings.show_track_names)
        self.canvas.set_tile_opacity(self.settings.map_opacity)
        self.canvas.set_tile_layer_enabled(
            self.canvas.tile_layer_enabled and self.settings.map_layer_enabled
        )

    def set_track_opacity(self, value: int) -> None:
        self.canvas.set_track_opacity(value)
        self.settings.track_opacity = value
        self.save_settings()

    def set_track_names_visible(self, visible: bool) -> None:
        self.canvas.set_track_names_visible(visible)
        self.settings.show_track_names = visible
        self.save_settings()

    def set_map_opacity(self, value: int) -> None:
        self.canvas.set_tile_opacity(value)
        self.settings.map_opacity = value
        self.save_settings()

    def set_map_layer_enabled(self, enabled: bool) -> None:
        self.canvas.set_tile_layer_enabled(enabled)
        self.settings.map_layer_enabled = enabled
        self.save_settings()

    def apply_date_filter(self) -> None:
        start_text = self.start_date_field.text().strip()
        end_text = self.end_date_field.text().strip()
        start = parse_date_text(start_text)
        end = parse_date_text(end_text)
        invalid = [
            label
            for label, text, value in (
                ("earliest", start_text, start),
                ("latest", end_text, end),
            )
            if text and value is None
        ]
        mark_date_field(self.start_date_field, bool(start_text) and start is None)
        mark_date_field(self.end_date_field, bool(end_text) and end is None)
        if invalid:
            self.date_filter_label.setText(
                f"Ignoring the {' and '.join(invalid)} date: use YYYY-MM-DD."
            )
            return
        self.canvas.set_date_filter(start, end)
        self.settings.date_filter_start = (
            format_date(start) if start is not None else None
        )
        self.settings.date_filter_end = format_date(end) if end is not None else None
        self.save_settings()
        self.update_date_filter_label()
        if start is not None and end is not None and start > end:
            self.date_filter_label.setText(
                "The earliest date is after the latest date, so no track matches."
            )

    def update_date_filter_label(self) -> None:
        total = self.canvas.total_track_count
        selected = self.canvas.filtered_track_count
        if self.canvas.filtered_indexes is None:
            self.date_filter_label.setText(f"All {total} tracks shown.")
            return
        self.date_filter_label.setText(
            f"{selected} of {total} tracks in range; tracks without a date are hidden."
        )

    def clear_date_filter(self) -> None:
        self.start_date_field.clear()
        self.end_date_field.clear()
        self.apply_date_filter()

    def pick_start_date(self) -> None:
        self.open_calendar(self.start_date_field)

    def pick_end_date(self) -> None:
        self.open_calendar(self.end_date_field)

    def open_calendar(self, field: QLineEdit) -> None:
        dialog = QDialog(self, Qt.WindowType.Popup)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(0, 0, 0, 0)
        calendar = QCalendarWidget(dialog)
        calendar.setGridVisible(True)
        selected = parse_date_text(field.text())
        if selected is not None:
            calendar.setSelectedDate(QDate(selected.year, selected.month, selected.day))
        calendar.clicked.connect(
            lambda chosen: self.accept_calendar_date(field, chosen)
        )
        layout.addWidget(calendar)
        dialog.move(field.mapToGlobal(QPoint(0, field.height())))
        dialog.show()
        self._active_calendar = dialog
        self._active_calendar_widget = calendar

    def accept_calendar_date(self, field: QLineEdit, chosen: QDate) -> None:
        field.setText(chosen.toString("yyyy-MM-dd"))
        if self._active_calendar is not None:
            self._active_calendar.close()
        self._active_calendar = None
        self._active_calendar_widget = None
        self.apply_date_filter()

    def toggle_replay(self) -> None:
        if self.replay_timer.isActive():
            self.stop_replay()
        else:
            self.start_replay()

    def start_replay(self) -> None:
        span = track_date_span(self.canvas.filtered_render_tracks())
        if span is None:
            self.replay_label.setText("No dated tracks to replay.")
            return
        self._replay_span = span
        self._replay_elapsed_milliseconds = 0
        self.replay_button.setText("Stop replay")
        self.apply_replay_progress(0.0)
        self.replay_timer.start()

    def advance_replay(self) -> None:
        self._replay_elapsed_milliseconds += REPLAY_TICK_MILLISECONDS
        progress = self._replay_elapsed_milliseconds / REPLAY_DURATION_MILLISECONDS
        self.apply_replay_progress(min(progress, 1.0))
        if progress >= 1.0:
            self.stop_replay()

    def apply_replay_progress(self, progress: float) -> None:
        if self._replay_span is None:
            return
        start, end = self._replay_span
        cutoff = revealed_cutoff(start, end, progress)
        self.canvas.set_replay_cutoff(cutoff)
        self.replay_label.setText(replay_status(start, end, cutoff, progress))

    def stop_replay(self) -> None:
        self.replay_timer.stop()
        self._replay_span = None
        self._replay_elapsed_milliseconds = 0
        self.replay_button.setText("Replay over time")
        self.canvas.clear_replay()

    def save_settings(self) -> None:
        self.settings_store.save(self.settings)
        self.settings_label.setText(
            self.settings_store.last_error or self._settings_load_error or ""
        )

    def closeEvent(self, event: QCloseEvent | None) -> None:
        self.replay_timer.stop()
        self._load_generation += 1
        if self._load_cancel_event is not None:
            self._load_cancel_event.set()
        self.load_executor.shutdown(wait=False, cancel_futures=True)
        self.canvas.shutdown_tiles()
        if event is not None:
            super().closeEvent(event)


def connect_click(button: QPushButton, action: Callable[[], None]) -> None:
    """Run an action on click without the checked flag that Qt adds."""
    button.clicked.connect(lambda _checked: action())


def gesture_transform(source: Viewport, target: Viewport) -> QTransform:
    scale = target.zoom / source.zoom
    return QTransform(
        scale,
        0.0,
        0.0,
        scale,
        (source.center.x - target.center.x) * target.zoom
        + target.width / 2.0
        - source.width / 2.0 * scale,
        (source.center.y - target.center.y) * target.zoom
        + target.height / 2.0
        - source.height / 2.0 * scale,
    )


def rough_land_rects() -> tuple[tuple[float, float, float, float], ...]:
    return (
        (-168, 15, -52, 72),
        (-82, -56, -34, 13),
        (-10, 35, 40, 70),
        (-20, -35, 52, 35),
        (35, 5, 150, 72),
        (110, -45, 155, -10),
    )


def is_without_gps(warning: LoadWarning) -> bool:
    return warning.message == NO_TRACK_POINTS_MESSAGE


def load_problem_summary(report: LoadReport) -> str:
    without_gps = sum(map(is_without_gps, report.warnings))
    failed = len(report.warnings) - without_gps
    parts = []
    if failed:
        parts.append(f"{failed} files skipped or incomplete")
    if without_gps:
        parts.append(f"{without_gps} files without GPS data")
    if parts or report.validation_issue_count:
        parts.append(f"{report.validation_issue_count} track validation issues")
    return "; ".join(parts) or "No warnings"


def load_problem_details(report: LoadReport) -> str:
    """List the first affected files as rich text, real errors before missing GPS."""
    if not report.warnings:
        return ""
    lines = [
        f"{warning.source_file.name}: {warning.message}"
        for warning in sorted(report.warnings, key=is_without_gps)
    ]
    hidden = len(lines) - MAX_LISTED_LOAD_PROBLEMS
    if hidden > 0:
        lines[MAX_LISTED_LOAD_PROBLEMS:] = [f"... and {hidden} more"]
    return f"<p>{'<br>'.join(map(escape, lines))}</p>"


def replay_status(
    start: date,
    end: date,
    cutoff: date | None,
    progress: float,
) -> str:
    percentage = int(min(max(progress, 0.0), 1.0) * 100)
    if cutoff is None:
        return f"Replaying {format_date(start)} to {format_date(end)}: 0%"
    return (
        f"Replaying {format_date(start)} to {format_date(end)}: "
        f"{format_date(cutoff)} ({percentage}%)"
    )


def date_input_row(placeholder: str) -> tuple[QLineEdit, QPushButton]:
    field = QLineEdit()
    field.setPlaceholderText(f"{placeholder}: YYYY-MM-DD")
    field.setClearButtonEnabled(True)
    button = QPushButton("Pick")
    button.setObjectName("calendarButton")
    button.setFixedWidth(56)
    button.setToolTip(f"Choose the {placeholder.lower()} from a calendar")
    return field, button


def date_field_row(field: QLineEdit, button: QPushButton) -> QWidget:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.addWidget(field, 1)
    layout.addWidget(button)
    return row


def mark_date_field(field: QLineEdit, invalid: bool) -> None:
    field.setStyleSheet("border: 1px solid #ff6b6b;" if invalid else "")


def title_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("title")
    return label


def subtitle_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("subtitle")
    return label


def field_label(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("fieldLabel")
    return label


def legend_row(color: QColor, text: str) -> tuple[QWidget, QFrame]:
    row = QWidget()
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(8)

    swatch = QFrame()
    swatch.setFixedSize(14, 14)
    update_legend_swatch(swatch, color)

    label = QLabel(text)
    label.setObjectName("legendLabel")
    layout.addWidget(swatch)
    layout.addWidget(label, 1)
    return row, swatch


def update_legend_swatch(swatch: QFrame, color: QColor) -> None:
    swatch.setStyleSheet(
        f"background: {color.name()}; border-radius: 7px; border: 1px solid #d7e8ff;"
    )


APP_STYLES = f"""
QMainWindow {{
    background: {BACKGROUND.name()};
}}
QFrame#sidePanel {{
    background: {PANEL.name()};
    border-right: 1px solid #26364c;
}}
QLabel {{
    color: {TEXT};
    font-size: 13px;
}}
QLabel#title {{
    font-size: 24px;
    font-weight: 700;
}}
QLabel#subtitle {{
    color: {MUTED};
    font-size: 13px;
}}
QLabel#fieldLabel {{
    color: {MUTED};
    font-size: 12px;
    font-weight: 700;
    text-transform: uppercase;
}}
QLabel#legendLabel {{
    color: {MUTED};
    font-size: 12px;
}}
QPushButton {{
    background: #1d9bd1;
    border: 0;
    border-radius: 6px;
    color: white;
    font-weight: 700;
    min-height: 34px;
    padding: 6px 10px;
}}
QPushButton:hover {{
    background: #27afe9;
}}
QSlider::groove:horizontal {{
    background: #26364c;
    height: 6px;
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: #ffc342;
    width: 16px;
    margin: -4px 0;
    border-radius: 8px;
}}
QLineEdit {{
    background: #16203050;
    border: 1px solid #26364c;
    border-radius: 6px;
    color: {TEXT};
    min-height: 26px;
    padding: 2px 8px;
}}
QPushButton#calendarButton {{
    background: #26364c;
    min-height: 28px;
}}
QPushButton#calendarButton:hover {{
    background: #33496a;
}}
QCheckBox {{
    color: {TEXT};
    font-size: 13px;
    spacing: 8px;
}}
QCheckBox::indicator {{
    width: 16px;
    height: 16px;
}}
"""
