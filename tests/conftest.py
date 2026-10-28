"""Test fixtures.

Every test uses a temporary workspace.  Tests never touch the real user
workspace or E:\\codex-research.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
from pathlib import Path

import pytest

_TEST_TEMP_ROOT = Path(__file__).parent / ".tmp_parent"

if sys.platform == "win32":
    # The DSH Windows sandbox creates directories requested with mode 0o700
    # with a DACL that the same sandboxed process cannot read back.  pytest's
    # tmp_path_factory always asks for 0o700.  Windows does not use POSIX
    # permission bits, so using the default mode here is safe and lets the
    # temporary test tree inherit the workspace ACL.
    _ORIGINAL_MKDIR = pathlib.Path.mkdir

    def _mkdir_without_posix_mode(
        self: pathlib.Path,
        mode: int = 0o777,
        parents: bool = False,
        exist_ok: bool = False,
    ) -> None:
        del mode
        _ORIGINAL_MKDIR(self, mode=0o777, parents=parents, exist_ok=exist_ok)

    pathlib.Path.mkdir = _mkdir_without_posix_mode  # type: ignore[method-assign]


def pytest_configure(config: pytest.Config) -> None:
    """Keep pytest's temporary tree inside the workspace.

    This avoids the user temp directory, which may be read-only or carry a
    sandbox ACL that pytest cannot use.  A user-supplied PYTEST_DEBUG_TEMPROOT
    still wins.
    """

    del config
    _TEST_TEMP_ROOT.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(_TEST_TEMP_ROOT))


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("hello\nworld\n", encoding="utf-8")
    (ws / "src").mkdir()
    (ws / "src" / "a.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    return ws


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    directory = tmp_path / "outside"
    directory.mkdir()
    (directory / "secret.txt").write_text("outside secret\n", encoding="utf-8")
    return directory


@pytest.fixture
def mini_repo(tmp_path: Path) -> Path:
    """A copied mini repository with excluded/sensitive/binary artifacts.

    The source fixture is read-only test data; every test mutates its own
    temporary copy.  Excluded and sensitive paths are created here so the
    fixture remains small and is not accidentally committed as real secrets.
    """

    source = Path(__file__).parent / "fixtures" / "mini_repo"
    target = tmp_path / "mini_repo"
    shutil.copytree(source, target)
    for relative in (".git", ".venv", "node_modules", "build", "__pycache__"):
        directory = target / relative
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "ignored.txt").write_text("must not be indexed\n", encoding="utf-8")
    (target / ".env").write_text("API_KEY=super-secret\n", encoding="utf-8")
    (target / "secrets.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (target / "src" / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
    return target
