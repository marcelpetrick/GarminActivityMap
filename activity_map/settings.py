from __future__ import annotations

import json
import os
import re
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from itertools import count
from pathlib import Path
from typing import Any

from .dates import is_valid_date_text

CURRENT_SETTINGS_VERSION = 1
DEFAULT_SETTINGS_PATH = Path.home() / ".config" / "GarminActivityMap" / "settings.json"


@dataclass
class AppSettings:
    version: int = CURRENT_SETTINGS_VERSION
    last_track_directory: str | None = None
    last_run_timestamp: str | None = None
    track_color: str = "#2ddcff"
    track_opacity: int = 72
    show_track_names: bool = False
    map_opacity: int = 82
    map_layer_enabled: bool = True
    date_filter_start: str | None = None
    date_filter_end: str | None = None
    preferences: dict[str, Any] = field(default_factory=dict)


class SettingsStore:
    def __init__(self, path: Path | None = None) -> None:
        configured_path = os.environ.get("ACTIVITY_MAP_SETTINGS_PATH")
        self.path = path or (
            Path(configured_path) if configured_path else DEFAULT_SETTINGS_PATH
        )
        self.last_error: str | None = None
        self._backup_needed = False

    def load(self) -> AppSettings:
        self.last_error = None
        self._backup_needed = False
        if not self.path.exists():
            return AppSettings()
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, RecursionError, ValueError) as exc:
            return self._reject_file(f"Could not load settings: {exc}")
        if not isinstance(payload, dict):
            return self._reject_file("Settings file must contain a JSON object")
        return settings_from_mapping(payload)

    def _reject_file(self, error: str) -> AppSettings:
        self.last_error = error
        self._backup_needed = True
        return AppSettings()

    def save(self, settings: AppSettings) -> None:
        temporary_path = self.path.with_name(f".{self.path.name}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path.write_text(
                json.dumps(
                    asdict(settings),
                    indent=2,
                    sort_keys=True,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
                # A lone surrogate from a non-UTF-8 path becomes its JSON escape.
                errors="backslashreplace",
            )
            self._back_up_unreadable_file()
            temporary_path.replace(self.path)
            self.last_error = None
        except OSError as exc:
            self.last_error = f"Could not save settings: {exc}"
        finally:
            with suppress(OSError):
                temporary_path.unlink(missing_ok=True)

    def _back_up_unreadable_file(self) -> None:
        """Move a rejected file aside under a name no earlier backup uses."""
        if self._backup_needed and self.path.exists():
            candidates = (
                self.path.with_name(f"{self.path.name}.unreadable-{number}")
                for number in count(1)
            )
            self.path.rename(next(path for path in candidates if not path.exists()))
        self._backup_needed = False


def settings_from_mapping(payload: dict[str, Any]) -> AppSettings:
    defaults = AppSettings()
    return AppSettings(
        version=CURRENT_SETTINGS_VERSION,
        last_track_directory=optional_string(
            payload.get("last_track_directory"),
            defaults.last_track_directory,
        ),
        last_run_timestamp=optional_string(
            payload.get("last_run_timestamp"),
            defaults.last_run_timestamp,
        ),
        track_color=color_string(payload.get("track_color"), defaults.track_color),
        track_opacity=percentage(payload.get("track_opacity"), defaults.track_opacity),
        show_track_names=boolean(
            payload.get("show_track_names"),
            defaults.show_track_names,
        ),
        map_opacity=percentage(payload.get("map_opacity"), defaults.map_opacity),
        map_layer_enabled=boolean(
            payload.get("map_layer_enabled"),
            defaults.map_layer_enabled,
        ),
        date_filter_start=date_string(payload.get("date_filter_start")),
        date_filter_end=date_string(payload.get("date_filter_end")),
        preferences=dictionary(payload.get("preferences")),
    )


def optional_string(value: Any, default: str | None) -> str | None:
    return value if value is None or isinstance(value, str) else default


def color_string(value: Any, default: str) -> str:
    if not isinstance(value, str):
        return default
    normalized = value.lower()
    return normalized if re.fullmatch(r"#[0-9a-f]{6}", normalized) else default


def date_string(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value if is_valid_date_text(value) and value.strip() else None


def percentage(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if 0 <= value <= 100 else default


def boolean(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def dictionary(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}
