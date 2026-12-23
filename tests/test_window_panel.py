"""Side panel structure, labels and reactions of the main window."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Event
from typing import Any, cast

import pytest
from PyQt6.QtCore import QDate, QMargins, QPoint, QSize, Qt
from PyQt6.QtGui import QCloseEvent, QColor
from PyQt6.QtWidgets import (
    QAbstractButton,
    QCalendarWidget,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFrame,
    QLabel,
    QLayout,
    QPushButton,
    QSlider,
    QWidget,
)
from pytestqt.qtbot import QtBot

import activity_map.widgets as widgets
from activity_map import __version__
from activity_map.loader import LoadCancelled
from activity_map.loading import PreparedLoad, load_and_prepare_directory
from activity_map.models import (
    ActivityTrack,
    LoadReport,
    LoadWarning,
    TrackPoint,
    TrackSegment,
)
from activity_map.render import prepare_tracks
from activity_map.settings import AppSettings, SettingsStore
from activity_map.widgets import MainWindow
from tests.gui_helpers import configure_gui_environment


@pytest.fixture(autouse=True)
def settings_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", str(tmp_path / "prepared"))
    return configure_gui_environment(monkeypatch, tmp_path)


@pytest.fixture
def window(qtbot: QtBot) -> MainWindow:
    window = MainWindow()
    qtbot.addWidget(window)
    return window


def saved(window: MainWindow) -> AppSettings:
    return window.settings_store.load()


def activity(name: str, day: int | None, invalid: bool = False) -> ActivityTrack:
    points = tuple(TrackPoint(0.0, step / 100.0) for step in range(3))
    messages = ("Segment 0-1: too fast",) if invalid else ()
    start = None if day is None else date(2026, 1, day)
    return ActivityTrack(
        name,
        name,
        Path(f"{name}.json"),
        points,
        segments=(TrackSegment(0, 1, 1.0, None, None, not invalid),),
        validation_messages=messages,
        local_start_date=start,
    )


def prepared(
    *tracks: ActivityTrack, warnings: int = 0, root: Path = Path("data")
) -> PreparedLoad:
    issues = tuple(LoadWarning(Path(f"{i}.json"), "bad") for i in range(warnings))
    report = LoadReport(root, len(tracks) + warnings, tracks, issues)
    return PreparedLoad(report, prepare_tracks(tracks))


def layout_of(widget: QWidget | None) -> QLayout:
    assert widget is not None
    layout = widget.layout()
    assert layout is not None
    return layout


def items(layout: QLayout) -> list[object]:
    """Describe a layout as widgets, spacer heights and labels."""
    described: list[object] = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        assert item is not None
        widget = item.widget()
        if widget is None:
            described.append(item.sizeHint().height())
        elif isinstance(widget, QLabel) and widget.objectName() != "legendLabel":
            described.append(f"{widget.objectName()}:{widget.text()}")
        else:
            described.append(widget)
    return described


def test_window_consists_of_the_panel_and_a_stretching_canvas(
    window: MainWindow,
) -> None:
    layout = layout_of(window.centralWidget())
    panel, canvas = items(layout)

    assert window.size() == QSize(1200, 760)
    assert layout.contentsMargins() == QMargins()
    assert isinstance(panel, QFrame)
    assert (panel.objectName(), panel.minimumWidth(), panel.maximumWidth()) == (
        "sidePanel",
        300,
        300,
    )
    assert canvas is window.canvas
    window.show()
    assert window.canvas.width() == window.width() - 300 - layout.spacing()
    assert window.styleSheet() == widgets.APP_STYLES


def test_panel_lists_every_section_in_order(window: MainWindow) -> None:
    panel = window.findChild(QFrame, "sidePanel")
    layout = layout_of(panel)
    contents = items(layout)
    legend, start_row, end_row = (contents[index] for index in (7, 16, 17))

    assert layout.contentsMargins() == QMargins(18, 18, 18, 18)
    assert layout.spacing() == 14
    assert contents == [
        "title:Activity Map",
        "subtitle:Local Garmin track explorer",
        10,
        window.choose_button,
        window.reset_button,
        12,
        "fieldLabel:Legend",
        legend,
        12,
        "fieldLabel:Track color",
        window.track_color_button,
        "fieldLabel:Track opacity",
        window.opacity_slider,
        window.track_names_checkbox,
        12,
        "fieldLabel:Date range (YYYY-MM-DD)",
        start_row,
        end_row,
        window.clear_dates_button,
        window.date_filter_label,
        12,
        "fieldLabel:Replay",
        window.replay_button,
        window.replay_label,
        "fieldLabel:Map opacity",
        window.map_opacity_slider,
        window.map_layer_checkbox,
        12,
        "fieldLabel:Load status",
        ":No directory loaded",
        ":",
        ":",
        0,
    ]
    assert layout.itemAt(layout.count() - 1) is not None


def test_rows_combine_a_stretching_and_a_fixed_part(window: MainWindow) -> None:
    window.show()
    for field, button in (
        (window.start_date_field, window.start_date_button),
        (window.end_date_field, window.end_date_button),
    ):
        layout = layout_of(field.parentWidget())
        assert items(layout) == [field, button]
        assert layout.contentsMargins() == QMargins()
        assert layout.spacing() == 6
        assert (button.width(), field.width()) == (56, 300 - 36 - 6 - 56)

    swatch = window.track_legend_swatch
    layout = layout_of(swatch.parentWidget())
    first, label = items(layout)
    assert first is swatch
    assert isinstance(label, QLabel)
    assert (label.text(), label.objectName()) == ("Activity track lines", "legendLabel")
    assert layout.contentsMargins() == QMargins()
    assert layout.spacing() == 8
    assert swatch.size() == QSize(14, 14)
    assert label.x() == 22


def test_controls_are_labelled(window: MainWindow) -> None:
    buttons: list[tuple[QAbstractButton, str]] = [
        (window.choose_button, "Open Directory"),
        (window.reset_button, "Reset View"),
        (window.track_color_button, "Track Color"),
        (window.track_names_checkbox, "Show track names"),
        (window.clear_dates_button, "Show all dates"),
        (window.replay_button, "Replay over time"),
        (window.map_layer_checkbox, "OpenStreetMap layer"),
        (window.start_date_button, "Pick"),
        (window.end_date_button, "Pick"),
    ]

    assert [button.text() for button, _ in buttons] == [text for _, text in buttons]
    assert window.windowTitle() == f"Garmin Activity Map {__version__}"
    assert window.start_date_button.toolTip() == (
        "Choose the earliest date from a calendar"
    )
    assert window.end_date_button.toolTip() == "Choose the latest date from a calendar"
    assert window.start_date_button.objectName() == "calendarButton"
    assert window.start_date_field.placeholderText() == "Earliest date: YYYY-MM-DD"
    assert window.end_date_field.placeholderText() == "Latest date: YYYY-MM-DD"
    assert window.end_date_field.isClearButtonEnabled() is True


def test_long_messages_wrap_inside_the_panel(window: MainWindow) -> None:
    for label in (
        window.warning_label,
        window.settings_label,
        window.replay_label,
        window.date_filter_label,
    ):
        assert label.wordWrap() is True
    assert window.replay_label.objectName() == "legendLabel"
    assert window.date_filter_label.objectName() == "legendLabel"
    assert window.replay_label.text() == ""


@pytest.mark.parametrize("name", ["track", "map"])
def test_opacity_sliders_cover_zero_to_one_hundred(
    window: MainWindow, name: str
) -> None:
    slider = window.findChild(QSlider, f"{name}OpacitySlider")

    assert slider is not None
    assert (slider.minimum(), slider.maximum()) == (0, 100)
    assert slider.minimumHeight() == 24
    assert slider.orientation() == Qt.Orientation.Horizontal


def test_saved_preferences_are_applied(
    qtbot: QtBot, monkeypatch: pytest.MonkeyPatch, settings_path: Path
) -> None:
    monkeypatch.delenv("ACTIVITY_MAP_DISABLE_TILES")
    store = SettingsStore(settings_path)
    store.save(
        AppSettings(
            track_color="#112233",
            track_opacity=31,
            map_opacity=62,
            map_layer_enabled=False,
            show_track_names=True,
            date_filter_start="2026-01-02",
            date_filter_end="2026-01-05",
        )
    )

    window = MainWindow(store)
    qtbot.addWidget(window)

    assert window.settings_store is store
    assert window.canvas.track_color.name() == "#112233"
    assert window.canvas.track_opacity == pytest.approx(0.31)
    assert window.canvas.tile_opacity == pytest.approx(0.62)
    assert window.canvas.tile_layer_enabled is False
    assert window.canvas.track_names_visible is True
    assert (window.opacity_slider.value(), window.map_opacity_slider.value()) == (
        31,
        62,
    )
    assert window.map_layer_checkbox.isChecked() is False
    assert window.track_names_checkbox.isChecked() is True
    assert window.start_date_field.text() == "2026-01-02"
    assert window.end_date_field.text() == "2026-01-05"
    assert window.date_filter_label.text() == (
        "0 of 0 tracks in range; tracks without a date are hidden."
    )


def test_last_run_is_saved_in_utc_without_fractions(window: MainWindow) -> None:
    timestamp = saved(window).last_run_timestamp

    assert timestamp is not None
    moment = datetime.fromisoformat(timestamp)
    assert timestamp.endswith("+00:00")
    assert moment.microsecond == 0
    assert abs((datetime.now(UTC) - moment).total_seconds()) < 120


def test_controls_change_and_save_the_preferences(window: MainWindow) -> None:
    window.opacity_slider.setValue(40)
    window.map_opacity_slider.setValue(25)
    window.map_layer_checkbox.setChecked(True)
    window.track_names_checkbox.setChecked(True)

    settings = saved(window)
    assert window.canvas.track_opacity == pytest.approx(0.4)
    assert window.canvas.tile_opacity == pytest.approx(0.25)
    assert window.canvas.tile_layer_enabled is True
    assert window.canvas.track_names_visible is True
    assert (settings.track_opacity, settings.map_opacity) == (40, 25)
    assert (settings.map_layer_enabled, settings.show_track_names) == (True, True)


@pytest.mark.parametrize("chosen", ["#336699", None])
def test_track_color_dialog(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, chosen: str | None
) -> None:
    before = window.canvas.track_color.name()
    calls: list[tuple[object, ...]] = []

    def get_color(*args: object) -> QColor:
        calls.append(args)
        return QColor(chosen) if chosen else QColor()

    monkeypatch.setattr(QColorDialog, "getColor", get_color)

    window.track_color_button.click()

    expected = chosen or before
    initial, parent, title = calls[0]
    assert cast(QColor, initial).name() == before
    assert (parent, title) == (window, "Choose track color")
    assert window.canvas.track_color.name() == expected
    assert saved(window).track_color == expected
    assert window.track_color_button.styleSheet() == (
        f"background: {expected}; color: #08111f; font-weight: 700;"
    )
    assert window.track_legend_swatch.styleSheet() == (
        f"background: {expected}; border-radius: 7px; border: 1px solid #d7e8ff;"
    )


@pytest.mark.parametrize("chosen", ["", "/exports"])
def test_directory_dialog(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, chosen: str
) -> None:
    calls: list[tuple[object, ...]] = []
    loaded: list[Path] = []

    def get_directory(*args: object) -> str:
        calls.append(args)
        return chosen

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", get_directory)
    monkeypatch.setattr(window, "load_path", loaded.append)

    window.choose_button.click()

    assert calls == [(window, "Open Garmin export directory", str(Path.cwd()))]
    assert loaded == ([Path(chosen)] if chosen else [])


def test_reset_button_fits_the_view_again(window: MainWindow) -> None:
    window._apply_load_result(0, prepared(activity("a", 1)))
    fitted = window.canvas.viewport
    window.canvas.viewport = fitted.pan(50.0, 50.0)

    window.reset_button.click()

    assert window.canvas.viewport == fitted


class RecordingExecutor:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.futures: list[Future[PreparedLoad]] = []
        self.shutdowns: list[dict[str, bool]] = []

    def submit(self, *call: Any) -> Future[PreparedLoad]:
        self.calls.append(call)
        self.futures.append(Future())
        return self.futures[-1]

    def shutdown(self, **options: bool) -> None:
        self.shutdowns.append(options)


@pytest.fixture
def executor(window: MainWindow) -> RecordingExecutor:
    window.load_executor.shutdown()
    executor = RecordingExecutor()
    cast(Any, window).load_executor = executor
    return executor


def test_background_load_goes_from_request_to_result(
    window: MainWindow, executor: RecordingExecutor, tmp_path: Path
) -> None:
    window._apply_load_result(0, prepared(activity("old", 1)))
    window.start_replay()

    window.load_path(tmp_path)

    function, path, loader_workers, preparation_workers, progress, cancelled = (
        executor.calls[0]
    )
    assert function is load_and_prepare_directory
    assert (path, loader_workers, preparation_workers) == (tmp_path, 1, 1)
    assert cancelled() is False
    assert window.report is None
    assert window.replay_timer.isActive() is False
    assert window.load_status_text == f"Loading {tmp_path}..."
    assert window.warning_label.text() == ""
    assert window.total_track_count == 1

    window.load_path(tmp_path)
    assert window.load_status_text == f"Still loading {tmp_path}..."
    assert len(executor.calls) == 1

    tracks = (activity("a", 1), activity("b", 2))
    first, complete = prepared(tracks[0]), prepared(*tracks, root=tmp_path)
    progress(first)
    assert window.load_status_text == "Loading... 1 tracks, 3 points"
    assert list(window.canvas.tracks) == [tracks[0]]

    progress(PreparedLoad(complete.report, complete.render_tracks[1:]))
    assert window.load_status_text == "Loading... 2 tracks, 6 points"
    assert window.canvas.tracks == tracks
    assert window.canvas.render_tracks == complete.render_tracks
    installed = window.canvas.retained_track_paths

    executor.futures[0].set_result(complete)
    assert window.load_status_text == "2 tracks, 6 points, 2 files scanned"
    assert window.warning_label.text() == "No warnings"
    assert window.report is complete.report
    assert window.canvas.retained_track_paths is installed
    assert window.date_filter_label.text() == "All 2 tracks shown."
    assert saved(window).last_track_directory == str(tmp_path)

    window.load_path(tmp_path)
    assert len(executor.calls) == 2


def test_result_replaces_an_incomplete_installation(window: MainWindow) -> None:
    complete = prepared(activity("a", 1), activity("b", 2))
    window._apply_load_progress(0, prepared(activity("a", 1)))

    window._apply_load_result(0, complete)

    assert window.canvas.tracks == complete.report.tracks
    assert window.canvas.render_tracks == complete.render_tracks


def test_newer_request_cancels_and_ignores_the_older_one(
    window: MainWindow, executor: RecordingExecutor, tmp_path: Path
) -> None:
    window.load_path(tmp_path / "a")
    window.load_path(tmp_path / "b")
    old, new = executor.calls

    assert old[5]() is True
    assert new[5]() is False
    old[4](prepared(activity("old", 1)))
    executor.futures[0].set_result(prepared(activity("old", 1)))
    assert window.total_track_count == 0
    assert window.load_status_text == f"Loading {tmp_path / 'b'}..."

    window._apply_load_failure(1, "old failure")
    assert window.warning_label.text() == ""


@pytest.mark.parametrize(
    ("error", "status", "message"),
    [
        (ValueError("broken"), "Load failed", "broken"),
        (LoadCancelled(), "Loading data...", ""),
    ],
)
def test_failed_and_cancelled_loads(
    window: MainWindow,
    executor: RecordingExecutor,
    error: Exception,
    status: str,
    message: str,
) -> None:
    window.load_path(Path("data"))

    executor.futures[0].set_exception(error)

    assert window.load_status_text == status
    assert window.warning_label.text() == message
    window.load_path(Path("data"))
    assert len(executor.calls) == 2


@pytest.mark.parametrize(
    ("warnings", "invalid", "message"),
    [
        (2, True, "2 files skipped or incomplete; 1 track validation issues"),
        (1, False, "1 files skipped or incomplete; 0 track validation issues"),
        (0, True, "1 track validation issues"),
    ],
)
def test_load_problems_are_summarized(
    window: MainWindow, warnings: int, invalid: bool, message: str
) -> None:
    window._apply_load_result(
        0, prepared(activity("a", 1, invalid=invalid), warnings=warnings)
    )

    assert window.warning_label.text() == message
    assert (window.warning_label.toolTip() == "") is (warnings == 0)


def report_with(*warnings: tuple[str, str]) -> LoadReport:
    issues = tuple(LoadWarning(Path("data", name), text) for name, text in warnings)
    return LoadReport(Path("data"), len(issues), (), issues)


def test_files_without_gps_are_counted_and_listed_after_errors() -> None:
    indoor = "No track points found"
    report = report_with(("a.json", indoor), ("<b>.json", "x < y"), ("c.json", indoor))

    assert widgets.load_problem_summary(report) == (
        "1 files skipped or incomplete; 2 files without GPS data; "
        "0 track validation issues"
    )
    assert widgets.load_problem_details(report) == (
        "<p>&lt;b&gt;.json: x &lt; y<br>"
        "a.json: No track points found<br>c.json: No track points found</p>"
    )
    assert widgets.load_problem_summary(report_with(("a.json", indoor))) == (
        "1 files without GPS data; 0 track validation issues"
    )


@pytest.mark.parametrize(
    ("count", "ending"),
    [(15, "14.json: bad</p>"), (16, "14.json: bad<br>... and 1 more</p>")],
)
def test_listed_load_problems_are_bounded(count: int, ending: str) -> None:
    details = widgets.load_problem_details(
        report_with(*((f"{index}.json", "bad") for index in range(count)))
    )

    assert details.count(": bad") == 15
    assert details.endswith(ending)


def test_new_load_clears_the_listed_problems(
    window: MainWindow, executor: RecordingExecutor, tmp_path: Path
) -> None:
    window._apply_load_result(0, prepared(warnings=1))
    assert window.warning_label.toolTip() == "<p>0.json: bad</p>"

    window.load_path(tmp_path)

    assert len(executor.calls) == 1
    assert window.warning_label.toolTip() == ""


def test_synchronous_load_cancels_a_running_one(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    running = Event()
    window._load_cancel_event = running
    monkeypatch.setattr(
        widgets,
        "load_and_prepare_directory",
        lambda path: prepared(activity("a", 1), root=path),
    )

    window.load_path_sync(tmp_path)

    assert running.is_set()
    assert window.total_track_count == 1
    assert saved(window).last_track_directory == str(tmp_path)


def test_last_directory_is_loaded_only_when_it_exists(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    loaded: list[Path] = []
    monkeypatch.setattr(window, "load_path", loaded.append)

    for directory in (None, str(tmp_path / "missing"), str(tmp_path)):
        window.settings.last_track_directory = directory
        window.load_last_directory()

    assert loaded == [tmp_path]


@pytest.mark.parametrize(
    ("start", "end", "message", "marked"),
    [
        ("", "", "All 3 tracks shown.", (False, False)),
        (
            " 2026-01-02 ",
            "",
            "1 of 3 tracks in range; tracks without a date are hidden.",
            (False, False),
        ),
        (
            "2026-01-05",
            "2026-01-01",
            "The earliest date is after the latest date, so no track matches.",
            (False, False),
        ),
        (
            "x",
            "2026-01-01",
            "Ignoring the earliest date: use YYYY-MM-DD.",
            (True, False),
        ),
        ("", "y", "Ignoring the latest date: use YYYY-MM-DD.", (False, True)),
        (
            "x",
            "y",
            "Ignoring the earliest and latest date: use YYYY-MM-DD.",
            (True, True),
        ),
    ],
)
def test_date_fields_filter_or_explain(
    window: MainWindow, start: str, end: str, message: str, marked: tuple[bool, bool]
) -> None:
    tracks = (activity("a", 1), activity("b", 2), activity("c", None))
    window._apply_load_result(0, prepared(*tracks))
    window.start_date_field.setText(start)
    window.end_date_field.setText(end)

    window.start_date_field.editingFinished.emit()

    red = "border: 1px solid #ff6b6b;"
    styles = (window.start_date_field.styleSheet(), window.end_date_field.styleSheet())
    assert window.date_filter_label.text() == message
    assert styles == tuple(red if invalid else "" for invalid in marked)
    if not any(marked):
        assert saved(window).date_filter_start == (start.strip() or None)
        assert saved(window).date_filter_end == (end or None)


def test_single_day_range_is_valid_and_can_be_cleared(window: MainWindow) -> None:
    window._apply_load_result(0, prepared(activity("a", 1), activity("b", 2)))
    window.start_date_field.setText("2026-01-02")
    window.end_date_field.setText("2026-01-02")
    window.end_date_field.editingFinished.emit()
    assert window.date_filter_label.text().startswith("1 of 2 tracks in range;")

    window.clear_dates_button.click()

    assert window.start_date_field.text() == window.end_date_field.text() == ""
    assert window.date_filter_label.text() == "All 2 tracks shown."
    assert saved(window).date_filter_end is None


@pytest.mark.parametrize("name", ["start", "end"])
def test_calendar_popup_edits_its_own_field(window: MainWindow, name: str) -> None:
    window.show()
    field = getattr(window, f"{name}_date_field")
    button: QPushButton = getattr(window, f"{name}_date_button")
    field.setText("2026-03-04")

    button.click()

    dialog, calendar = window._active_calendar, window._active_calendar_widget
    assert isinstance(dialog, QDialog)
    assert isinstance(calendar, QCalendarWidget)
    assert dialog.isVisible()
    assert dialog.parent() is window
    assert dialog.windowType() == Qt.WindowType.Popup
    # Below the field; the platform may add the width of a window frame.
    offset = dialog.pos() - field.mapToGlobal(QPoint(0, field.height()))
    assert 0 <= offset.x() <= 8 and 0 <= offset.y() <= 8
    assert layout_of(dialog).contentsMargins() == QMargins()
    assert items(layout_of(dialog)) == [calendar]
    assert calendar.isGridVisible() is True
    assert calendar.selectedDate() == QDate(2026, 3, 4)

    calendar.clicked.emit(QDate(2026, 5, 6))

    assert field.text() == "2026-05-06"
    assert dialog.isVisible() is False
    assert window._active_calendar is None
    assert window._active_calendar_widget is None
    assert getattr(saved(window), f"date_filter_{name}") == "2026-05-06"


def test_calendar_of_an_empty_field_starts_today(window: MainWindow) -> None:
    before = QDate.currentDate()
    window.open_calendar(window.start_date_field)

    calendar = window._active_calendar_widget
    assert calendar is not None
    assert before <= calendar.selectedDate() <= QDate.currentDate()


def test_replay_runs_through_the_date_span(
    window: MainWindow, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(widgets, "REPLAY_DURATION_MILLISECONDS", 100)
    monkeypatch.setattr(widgets, "REPLAY_TICK_MILLISECONDS", 50)
    window._apply_load_result(0, prepared(activity("a", 1), activity("b", 11)))
    assert window.replay_timer.interval() == 50

    window.replay_button.click()

    assert window.replay_button.text() == "Stop replay"
    assert window.replay_timer.isActive() is True
    assert window.replay_label.text() == "Replaying 2026-01-01 to 2026-01-11: 0%"
    assert window.canvas.replay_indexes == frozenset()

    window.replay_timer.timeout.emit()
    assert window.replay_label.text() == (
        "Replaying 2026-01-01 to 2026-01-11: 2026-01-05 (50%)"
    )
    assert window.canvas.replay_indexes == frozenset({0})

    window.replay_timer.timeout.emit()
    assert window.replay_label.text() == (
        "Replaying 2026-01-01 to 2026-01-11: 2026-01-11 (100%)"
    )
    assert window.replay_button.text() == "Replay over time"
    assert window.replay_timer.isActive() is False
    assert window.canvas.replay_active is False

    window.replay_button.click()
    assert window.replay_label.text() == "Replaying 2026-01-01 to 2026-01-11: 0%"
    window.replay_button.click()
    assert window.replay_timer.isActive() is False
    # Without a running replay there is no span to show.
    window.apply_replay_progress(0.5)
    assert window.canvas.replay_active is False


def test_replay_needs_a_dated_track(window: MainWindow) -> None:
    window._apply_load_result(0, prepared(activity("a", None)))

    window.replay_button.click()

    assert window.replay_label.text() == "No dated tracks to replay."
    assert window.replay_timer.isActive() is False


def test_replay_during_a_load_follows_the_new_tracks(
    window: MainWindow, executor: RecordingExecutor, tmp_path: Path
) -> None:
    window._apply_load_result(0, prepared(activity("old", 1)))
    window.load_path(tmp_path)
    progress = executor.calls[0][4]
    complete = prepared(activity("a", 5), activity("b", 11), root=tmp_path)

    window.start_replay()
    progress(prepared(activity("a", 5)))
    assert window.replay_timer.isActive() is False
    assert window.replay_button.text() == "Replay over time"

    window.start_replay()
    progress(PreparedLoad(complete.report, complete.render_tracks[1:]))
    executor.futures[0].set_result(complete)
    assert window.replay_timer.isActive() is True
    window.apply_replay_progress(1.0)
    assert window.replay_label.text() == (
        "Replaying 2026-01-05 to 2026-01-11: 2026-01-11 (100%)"
    )
    assert window.canvas.replay_indexes == frozenset({0, 1})


def test_replay_stops_when_a_batch_leaves_no_matching_track(
    window: MainWindow,
) -> None:
    complete = prepared(activity("a", 5), activity("b", 11))
    window._apply_load_progress(0, prepared(activity("a", 5)))
    window.start_replay()
    window.start_date_field.setText("2027-01-01")
    window.apply_date_filter()

    window._apply_load_progress(
        0, PreparedLoad(complete.report, complete.render_tracks[1:])
    )

    assert window.replay_timer.isActive() is False
    assert window.replay_button.text() == "Replay over time"
    assert window.canvas.replay_active is False

    window.clear_date_filter()
    window.replay_button.click()
    assert window.replay_label.text() == "Replaying 2026-01-05 to 2026-01-11: 0%"


def test_batches_do_not_start_a_replay(window: MainWindow) -> None:
    complete = prepared(activity("a", 5), activity("b", 11))
    window._apply_load_progress(0, prepared(activity("a", 5)))
    window._apply_load_progress(
        0, PreparedLoad(complete.report, complete.render_tracks[1:])
    )

    window.apply_replay_progress(0.5)

    assert window.canvas.replay_active is False


def test_result_without_progress_stops_the_replay(window: MainWindow) -> None:
    window._apply_load_result(0, prepared(activity("old", 1)))
    window.start_replay()

    window._apply_load_result(0, prepared(activity("a", 5), activity("b", 11)))

    assert window.replay_timer.isActive() is False
    assert window.canvas.replay_active is False


@pytest.mark.parametrize(
    ("cutoff", "progress", "suffix"),
    [
        (None, 0.4, "0%"),
        (date(2026, 1, 5), 0.419, "2026-01-05 (41%)"),
        (date(2026, 1, 5), -1.0, "2026-01-05 (0%)"),
        (date(2026, 1, 5), 1.5, "2026-01-05 (100%)"),
    ],
)
def test_replay_status(cutoff: date | None, progress: float, suffix: str) -> None:
    text = widgets.replay_status(date(2026, 1, 1), date(2026, 2, 3), cutoff, progress)

    assert text == f"Replaying 2026-01-01 to 2026-02-03: {suffix}"


def test_settings_problems_are_shown(window: MainWindow) -> None:
    assert window.settings_label.text() == ""

    window._settings_load_error = "could not read"
    window.save_settings()
    assert window.settings_label.text() == "could not read"

    def fail(_settings: AppSettings) -> None:
        window.settings_store.last_error = "could not save"

    cast(Any, window.settings_store).save = fail
    window.save_settings()
    assert window.settings_label.text() == "could not save"


@pytest.mark.parametrize("event", [None, QCloseEvent()])
def test_closing_stops_all_background_work(
    window: MainWindow,
    executor: RecordingExecutor,
    monkeypatch: pytest.MonkeyPatch,
    event: QCloseEvent | None,
) -> None:
    stopped: list[Callable[[], None]] = []
    monkeypatch.setattr(window.canvas, "shutdown_tiles", lambda: stopped.append(print))
    window._apply_load_result(0, prepared(activity("a", 1), activity("b", 2)))
    window.start_replay()
    window.load_path(Path("data"))
    window.replay_timer.start()

    window.closeEvent(event)

    assert window.replay_timer.isActive() is False
    assert executor.calls[0][5]() is True
    assert executor.shutdowns == [{"wait": False, "cancel_futures": True}]
    assert len(stopped) == 1
    executor.futures[0].set_result(prepared(activity("late", 1)))
    assert window.total_track_count == 2


def test_only_one_directory_is_loaded_at_a_time(window: MainWindow) -> None:
    assert window.load_executor._max_workers == 1
