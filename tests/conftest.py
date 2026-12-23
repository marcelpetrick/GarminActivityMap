"""Keep every test away from the network and from the user's own files."""

from __future__ import annotations

import socket
from collections.abc import Iterator
from pathlib import Path

import curl_cffi
import pytest

network_attempts: list[str] = []


def refuse_lookup(host: object, *_args: object, **_kwargs: object) -> object:
    network_attempts.append(f"lookup of {host!r}")
    raise OSError("Tests must not open network connections")


def refuse_transfer(*_args: object, **_kwargs: object) -> object:
    network_attempts.append("curl transfer")
    raise OSError("Tests must not open network connections")


@pytest.fixture(scope="session", autouse=True)
def blocked_network() -> Iterator[None]:
    # Every Python connection starts with a lookup; the exporter also uses curl.
    # The block lasts all session, because download threads can outlive a test.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", refuse_lookup)
        patch.setattr(curl_cffi.Curl, "perform", refuse_transfer)
        yield


@pytest.fixture(autouse=True)
def isolated_test(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[None]:
    """Redirect user locations and fail a test that tried to use the network."""
    home: Path = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / "cache"))
    monkeypatch.setenv("ACTIVITY_MAP_SETTINGS_PATH", str(home / "settings.json"))
    monkeypatch.delenv("ACTIVITY_MAP_TILE_CACHE_DIR", raising=False)
    monkeypatch.delenv("ACTIVITY_MAP_PREPARED_CACHE_DIR", raising=False)
    network_attempts.clear()
    yield
    # Background threads swallow the error, so the attempt itself is reported.
    assert not network_attempts, f"Network access in a test: {network_attempts}"
