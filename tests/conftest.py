"""Keep every test away from the network and from the user's own files."""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import curl_cffi
import pytest
from curl_cffi.requests import streams

network_attempts: list[str] = []


def refuse(attempt: str) -> OSError:
    network_attempts.append(attempt)
    return OSError("Tests must not open network connections")


def refuse_lookup(host: object, *_args: object, **_kwargs: object) -> object:
    raise refuse(f"lookup of {host!r}")


def refuse_transfer(*_args: object, **_kwargs: object) -> object:
    raise refuse("curl transfer")


def refuse_internet(connect: Callable[[Any, Any], Any]) -> Callable[[Any, Any], Any]:
    """Refuse internet addresses only; multiprocessing needs its local sockets."""

    def guarded(self: Any, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise refuse(f"connection to {address!r}")
        return connect(self, address)

    return guarded


# Name lookups, socket connections, and curl's plain, streamed and async transfers.
# Never undone, because download threads can outlive the tests that started them.
_block = pytest.MonkeyPatch()
_block.setattr(socket, "getaddrinfo", refuse_lookup)
_block.setattr(socket.socket, "connect", refuse_internet(socket.socket.connect))
_block.setattr(socket.socket, "connect_ex", refuse_internet(socket.socket.connect_ex))
_block.setattr(curl_cffi.Curl, "perform", refuse_transfer)
_block.setattr(streams._StreamBody, "start", refuse_transfer)
_block.setattr(curl_cffi.AsyncCurl, "add_handle", refuse_transfer)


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
    for name in ("GARMINTOKENS", "GARMIN_TOKENSTORE", "GARMIN_EMAIL"):
        # Deleting an unset variable records nothing, so set it first. The undo
        # then also removes a value that the exporter loaded during the test.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    # The exporter reads .env from the working directory.
    monkeypatch.chdir(home)
    yield
    # Background threads swallow the error, so the attempt itself is reported.
    # One made between two tests is reported by the later test.
    attempts = network_attempts.copy()
    del network_attempts[: len(attempts)]
    assert not attempts, f"Network access in or before this test: {attempts}"


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Fail the run for attempts made after the last test was checked."""
    if network_attempts:
        print(f"\nNetwork access after the tests: {network_attempts}", file=sys.stderr)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
