from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from activity_map.settings import (
    DEFAULT_SETTINGS_PATH,
    AppSettings,
    SettingsStore,
    boolean,
    color_string,
    date_string,
    dictionary,
    optional_string,
    percentage,
    settings_from_mapping,
)

CUSTOM: dict[str, Any] = {
    "version": 1,
    "last_track_directory": "/tracks/Zürich",
    "last_run_timestamp": "2026-06-02T07:30:00",
    "track_color": "#a1b2c3",
    "track_opacity": 11,
    "show_track_names": True,
    "map_opacity": 22,
    "map_layer_enabled": False,
    "date_filter_start": "2026-01-02",
    "date_filter_end": "2026-03-04",
    "preferences": {"future": 1},
}
CUSTOM_TEXT = """{
  "date_filter_end": "2026-03-04",
  "date_filter_start": "2026-01-02",
  "last_run_timestamp": "2026-06-02T07:30:00",
  "last_track_directory": "/tracks/Zürich",
  "map_layer_enabled": false,
  "map_opacity": 22,
  "preferences": {
    "future": 1
  },
  "show_track_names": true,
  "track_color": "#a1b2c3",
  "track_opacity": 11,
  "version": 1
}
"""


@pytest.fixture
def store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json")


def test_default_settings() -> None:
    assert asdict(AppSettings()) == {
        "version": 1,
        "last_track_directory": None,
        "last_run_timestamp": None,
        "track_color": "#2ddcff",
        "track_opacity": 72,
        "show_track_names": False,
        "map_opacity": 82,
        "map_layer_enabled": True,
        "date_filter_start": None,
        "date_filter_end": None,
        "preferences": {},
    }


def test_settings_path_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACTIVITY_MAP_SETTINGS_PATH", "/configured/settings.json")
    assert SettingsStore(Path("/given.json")).path == Path("/given.json")
    assert SettingsStore().path == Path("/configured/settings.json")

    monkeypatch.setenv("ACTIVITY_MAP_SETTINGS_PATH", "")
    assert SettingsStore().path == DEFAULT_SETTINGS_PATH
    monkeypatch.delenv("ACTIVITY_MAP_SETTINGS_PATH")
    assert SettingsStore().path == DEFAULT_SETTINGS_PATH
    assert SettingsStore().last_error is None


def test_settings_file_is_sorted_readable_utf8(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "new" / "nested" / "settings.json")

    store.save(AppSettings())
    store.save(AppSettings(**CUSTOM))

    assert store.last_error is None
    assert store.path.read_bytes() == CUSTOM_TEXT.encode("utf-8")
    assert [path.name for path in store.path.parent.iterdir()] == ["settings.json"]
    assert store.load() == AppSettings(**CUSTOM)


def test_settings_encoding_does_not_depend_on_the_locale(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    encodings: list[str | None] = []
    read_text, write_text = Path.read_text, Path.write_text

    def recording_read(self: Path, encoding: str | None = None) -> str:
        encodings.append(encoding)
        return read_text(self, encoding=encoding)

    def recording_write(
        self: Path, data: str, encoding: str | None = None, errors: str | None = None
    ) -> int:
        encodings.append(encoding)
        return write_text(self, data, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "read_text", recording_read)
    monkeypatch.setattr(Path, "write_text", recording_write)

    store.save(AppSettings())
    store.load()

    assert encodings == ["utf-8", "utf-8"]


@pytest.mark.parametrize(
    "error", [OSError("denied"), RecursionError("too deep"), ValueError("no text")]
)
def test_load_failure_is_reported_and_cleared_by_the_next_load(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    store.save(AppSettings(**CUSTOM))

    def fail(_self: Path, **_kwargs: object) -> str:
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_text", fail)
        assert store.load() == AppSettings()
    assert store.last_error == f"Could not load settings: {error}"

    assert store.load() == AppSettings(**CUSTOM)
    assert store.last_error is None
    store.save(AppSettings())
    assert backups(store) == {}


def test_load_without_a_file_clears_the_previous_error(store: SettingsStore) -> None:
    store.last_error = "old"

    assert store.load() == AppSettings()
    assert store.last_error is None


def test_failed_replace_keeps_the_old_file_and_no_leftovers(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save(AppSettings(**CUSTOM))
    replaced: list[tuple[str, Path]] = []

    def fail(self: Path, target: Path) -> Path:
        replaced.append((self.name, target))
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "replace", fail)
        store.save(AppSettings())

    assert store.last_error == "Could not save settings: disk full"
    assert replaced == [(".settings.json.tmp", store.path)]
    assert store.path.read_text(encoding="utf-8") == CUSTOM_TEXT
    assert [path.name for path in store.path.parent.iterdir()] == ["settings.json"]

    store.save(AppSettings())
    assert store.last_error is None


def test_failed_cleanup_does_not_fail_the_save(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(_self: Path, **_kwargs: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "unlink", fail)

    store.save(AppSettings(**CUSTOM))

    assert store.last_error is None
    assert store.load() == AppSettings(**CUSTOM)


def test_lone_surrogates_survive_a_save(store: SettingsStore) -> None:
    settings = AppSettings(
        last_track_directory="/tracks/Zürich/T\udcfcr", preferences={"name": "\ud83d"}
    )

    store.save(settings)

    assert store.last_error is None
    assert store.load() == settings
    assert "/tracks/Zürich/T\\udcfcr" in store.path.read_text(encoding="utf-8")


def backups(store: SettingsStore) -> dict[str, bytes]:
    return {
        path.name: path.read_bytes()
        for path in store.path.parent.iterdir()
        if path != store.path
    }


def test_every_unreadable_file_is_kept_as_its_own_backup(store: SettingsStore) -> None:
    for content in (b'{"track_opacity": 11,}', b"[]", b"\xff"):
        store.path.write_bytes(content)
        for _start in range(2):
            store.save(store.load())
            store.save(AppSettings(**CUSTOM))

    assert backups(store) == {
        "settings.json.unreadable-1": b'{"track_opacity": 11,}',
        "settings.json.unreadable-2": b"[]",
        "settings.json.unreadable-3": b"\xff",
    }
    assert store.load() == AppSettings(**CUSTOM)


def test_unreadable_file_is_not_replaced_without_a_backup(
    store: SettingsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.path.write_bytes(b"{broken")
    store.load()

    def fail(_self: Path, _target: Path) -> Path:
        raise OSError("denied")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "rename", fail)
        store.save(AppSettings())

    assert store.last_error == "Could not save settings: denied"
    assert store.path.read_bytes() == b"{broken"
    assert backups(store) == {}

    store.save(AppSettings())
    assert store.last_error is None
    assert backups(store) == {"settings.json.unreadable-1": b"{broken"}


def test_unreadable_file_that_vanished_needs_no_backup(store: SettingsStore) -> None:
    store.path.write_bytes(b"{broken")
    store.load()
    store.path.unlink()

    store.save(AppSettings())

    assert store.last_error is None
    assert backups(store) == {}


def test_every_known_setting_is_restored() -> None:
    assert settings_from_mapping({**CUSTOM, "version": 99}) == AppSettings(**CUSTOM)
    assert settings_from_mapping({}) == AppSettings()


def test_invalid_settings_use_their_own_default() -> None:
    assert settings_from_mapping(dict.fromkeys(CUSTOM, 1.5)) == AppSettings()


@pytest.mark.parametrize(
    ("value", "expected"), [(None, None), ("", ""), ("text", "text"), (5, "default")]
)
def test_optional_string(value: object, expected: str | None) -> None:
    assert optional_string(value, "default") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("#09afAF", "#09afaf"),
        ("#12345", "default"),
        ("#12345g", "default"),
        ("123456", "default"),
        (123456, "default"),
        (None, "default"),
    ],
)
def test_color_string(value: object, expected: str) -> None:
    assert color_string(value, "default") == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-06-02", "2026-06-02"),
        (" 2026-06-02 ", " 2026-06-02 "),
        ("2026-06-31", None),
        ("", None),
        ("  ", None),
        (20260602, None),
    ],
)
def test_date_string(value: object, expected: str | None) -> None:
    assert date_string(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        *[(-1, 50), (0, 0), (1, 1), (99, 99), (100, 100), (101, 50)],
        *[(True, 50), (False, 50), (5.0, 50), ("5", 50), (None, 50)],
    ],
)
def test_percentage(value: object, expected: int) -> None:
    result = percentage(value, 50)

    assert (type(result), result) == (int, expected)


@pytest.mark.parametrize("default", [True, False])
def test_boolean_accepts_only_booleans(default: bool) -> None:
    assert boolean(True, default) is True
    assert boolean(False, default) is False
    assert boolean(1, default) is default
    assert boolean(None, default) is default


def test_dictionary_returns_an_independent_copy() -> None:
    source = {"a": 1}

    copied = dictionary(source)

    assert copied == source
    assert copied is not source
    assert dictionary([("a", 1)]) == {}
