from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from dca.errors import PolicyDenied
from dca.services.workspace import WorkspaceService
from dca.tools.codebase import CodebaseIndexer, CodebaseService, IndexStatus


def test_index_scans_project_metadata_and_ignored_paths(mini_repo: Path) -> None:
    service = CodebaseService(WorkspaceService(mini_repo))
    index = service.get_index()
    paths = {file.path for file in index.files}
    assert "src/app.py" in paths
    assert "src/util.py" in paths
    assert "tests/test_app.py" in paths
    assert "AGENTS.md" in paths
    assert "pyproject.toml" in paths
    assert "src/blob.bin" in paths
    assert ".env" not in paths
    assert "secrets.pem" not in paths
    assert ".git/ignored.txt" not in paths
    assert ".venv/ignored.txt" not in paths
    assert "node_modules/ignored.txt" not in paths
    assert "build/ignored.txt" not in paths
    assert "__pycache__/ignored.txt" not in paths
    assert index.instruction_files == ("AGENTS.md",)
    assert index.entrypoints == ("src/app.py",)
    assert "tests" in index.test_dirs
    assert "python" in index.project_types
    assert index.created_at
    assert index.updated_at >= index.created_at
    assert index.status is IndexStatus.COMPLETE
    assert index.limits["max_files"] > 0
    assert any(item.reason == "sensitive_name" for item in index.excluded_files)


def test_index_skips_symlink_escape(mini_repo: Path, outside: Path) -> None:
    link = mini_repo / "escape"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
            capture_output=True,
            text=True,
            check=False,
        )
        if completed.returncode != 0:
            pytest.skip("环境不允许创建符号链接或 junction")
    try:
        workspace = WorkspaceService(mini_repo)
        service = CodebaseService(workspace)
        index = service.get_index()
        assert not any(file.path.startswith("escape/") for file in index.files)
        with pytest.raises(PolicyDenied):
            workspace.resolve("escape/secret.txt")
        with pytest.raises(PolicyDenied):
            service.search_code("outside", under="escape")
    finally:
        try:
            link.rmdir()
        except OSError:
            link.unlink(missing_ok=True)


def test_unreadable_file_is_recorded_without_aborting(
    mini_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = CodebaseIndexer._stat

    def flaky_stat(self: CodebaseIndexer, path: Path):
        if path.name == "util.py":
            raise PermissionError("simulated unreadable file")
        return original(self, path)

    monkeypatch.setattr(CodebaseIndexer, "_stat", flaky_stat)
    index = CodebaseIndexer(WorkspaceService(mini_repo)).build()
    assert any(issue.path == "src/util.py" for issue in index.issues)
    assert index.status is IndexStatus.PARTIAL
    assert "src/app.py" in {file.path for file in index.files}


def test_index_limits_are_recorded(mini_repo: Path) -> None:
    index = CodebaseIndexer(
        WorkspaceService(mini_repo), max_files=2, max_total_bytes=100, max_file_bytes=5
    ).build()
    assert index.status is IndexStatus.TRUNCATED
    assert len(index.files) <= 2
    assert any(file.skipped_reason == "file_too_large" for file in index.files)
    assert index.limits == {"max_files": 2, "max_total_bytes": 100, "max_file_bytes": 5}
    assert index.warnings


def test_map_is_bounded_and_reports_staleness(mini_repo: Path) -> None:
    service = CodebaseService(WorkspaceService(mini_repo))
    first = service.map(max_files=3)
    assert first["files_returned"] == 3
    assert first["files_truncated"] is True
    assert first["stale"] is False
    app = mini_repo / "src" / "app.py"
    app.write_text(app.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
    after = service.map(max_files=3)
    assert after["stale"] is True
    assert "src/app.py" in after["stale_files"]
    assert after["index_id"] == first["index_id"]
    assert after["updated_at"] == first["updated_at"]
    refreshed = service.map(max_files=3, refresh=True)
    assert refreshed["stale"] is False
    assert refreshed["index_id"] != first["index_id"]
    assert refreshed["revision"] == first["revision"] + 1
