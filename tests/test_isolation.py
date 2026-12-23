"""Prove that conftest.py keeps tests off the network and the user's files."""

import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import curl_cffi
import pytest
from curl_cffi import requests as cffi_requests

from tests.conftest import network_attempts, refuse_internet

TESTS = Path(__file__).resolve().parent

LATE_LOOKUP = """
import socket
import pytest

@pytest.fixture(scope="class")
def late_lookup():
    yield
    # Runs after the check of the last test in the class, like a leftover thread.
    with pytest.raises(OSError):
        socket.getaddrinfo("127.0.0.1", 9)

class TestFirst:
    def test_first(self, late_lookup):
        pass
"""


def run_session(
    directory: Path, source: str, **environment: str
) -> subprocess.CompletedProcess[str]:
    """Run the given tests in their own session with a copy of conftest.py."""
    shutil.copy(TESTS / "conftest.py", directory)
    (directory / "test_inner.py").write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        cwd=directory,
        env={
            **os.environ,
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTHONPATH": str(TESTS.parent),
            **environment,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@contextmanager
def refused(attempt: str) -> Iterator[None]:
    """Expect exactly one refused attempt and keep it from failing this test."""
    with pytest.raises(OSError, match="Tests must not open network connections"):
        yield
    assert network_attempts == [attempt]
    network_attempts.clear()


def test_garmin_settings_of_the_user_are_hidden(tmp_path: Path) -> None:
    result = run_session(
        tmp_path,
        "import os\n"
        "def test_hidden():\n"
        "    assert not [name for name in os.environ if name.startswith('GARMIN')]\n",
        GARMINTOKENS=str(tmp_path / "tokens"),
        GARMIN_TOKENSTORE=str(tmp_path / "tokens"),
        GARMIN_EMAIL="user@example.invalid",
    )
    assert result.returncode == 0, result.stdout


def test_env_file_in_the_start_directory_is_not_read(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("GARMIN_EMAIL=user@example.invalid\n")
    result = run_session(
        tmp_path,
        "import os\n"
        "from garmin_export import cli, year_range\n"
        "def test_not_read():\n"
        "    cli.parse_args([])\n"
        "    year_range.parse_args([])\n"
        "    assert 'GARMIN_EMAIL' not in os.environ\n",
    )
    assert result.returncode == 0, result.stdout


def test_loaded_garmin_values_do_not_outlive_their_test(tmp_path: Path) -> None:
    result = run_session(
        tmp_path,
        "import os\n"
        "import pytest\n"
        "from garmin_export.cli import load_local_env\n"
        "@pytest.fixture(scope='module', autouse=True)\n"
        "def after_the_test():\n"
        "    yield\n"
        "    assert 'GARMIN_EMAIL' not in os.environ\n"
        "def test_load(tmp_path):\n"
        "    path = tmp_path / 'local.env'\n"
        "    path.write_text('GARMIN_EMAIL=user@example.invalid')\n"
        "    load_local_env(path)\n"
        "    assert os.environ['GARMIN_EMAIL'] == 'user@example.invalid'\n",
    )
    assert result.returncode == 0, result.stdout


def test_network_attempt_between_tests_fails_the_next_test(tmp_path: Path) -> None:
    result = run_session(tmp_path, LATE_LOOKUP + "\ndef test_second():\n    pass\n")
    assert result.returncode == 1, result.stdout
    assert "ERROR test_inner.py::test_second" in result.stdout
    assert "Network access in or before this test" in result.stdout


def test_network_attempt_after_the_last_test_fails_the_run(tmp_path: Path) -> None:
    result = run_session(tmp_path, LATE_LOOKUP)
    assert "1 passed" in result.stdout
    assert result.returncode == 1
    assert "Network access after the tests: [\"lookup of '127.0.0.1'\"]" in (
        result.stderr
    )


def test_network_stays_blocked_until_the_process_exits(tmp_path: Path) -> None:
    result = run_session(
        tmp_path,
        "import atexit, socket\n"
        "def look_up():\n"
        "    try:\n"
        "        socket.getaddrinfo('127.0.0.1', 9)\n"
        "    except OSError as error:\n"
        "        print('at exit:', error)\n"
        "def test_register():\n"
        "    atexit.register(look_up)\n",
    )
    assert result.returncode == 0, result.stdout
    assert "at exit: Tests must not open network connections" in result.stdout


@pytest.mark.parametrize("method", ["connect", "connect_ex"])
@pytest.mark.parametrize(
    "family,address",
    [(socket.AF_INET, ("127.0.0.1", 9)), (socket.AF_INET6, ("::1", 9))],
)
def test_direct_internet_connections_are_refused(
    method: str, family: socket.AddressFamily, address: tuple[str, int]
) -> None:
    with socket.socket(family) as client, refused(f"connection to {address!r}"):
        getattr(client, method)(address)


def test_local_sockets_still_connect() -> None:
    # A stand-in socket, because some sandboxes forbid real AF_UNIX sockets.
    local: Any = SimpleNamespace(family=socket.AF_UNIX)
    connect = refuse_internet(lambda client, address: (client, address))
    assert connect(local, "/synthetic.sock") == (local, "/synthetic.sock")


def test_streamed_curl_transfers_are_refused() -> None:
    with cffi_requests.Session() as session, refused("curl transfer"):
        session.get("http://127.0.0.1:9", stream=True)


def test_async_curl_transfers_are_refused() -> None:
    unused: Any = None
    with refused("curl transfer"):
        curl_cffi.AsyncCurl.add_handle(unused, unused)
