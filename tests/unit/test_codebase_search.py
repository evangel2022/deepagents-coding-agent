from __future__ import annotations

from pathlib import Path

import pytest

from dca.errors import PolicyDenied, WorkspaceError
from dca.services.workspace import WorkspaceService
from dca.tools.codebase import CodebaseService, CodeSearch


def _service(workspace: Path) -> CodebaseService:
    return CodebaseService(WorkspaceService(workspace))


def test_name_text_and_regex_search_have_accurate_locations(mini_repo: Path) -> None:
    service = _service(mini_repo)
    result = service.search_code("build_widget", max_results=20)
    app_hits = [hit for hit in result.hits if hit.path == "src/app.py"]
    assert any(hit.line == 8 and hit.match == "build_widget" for hit in app_hits)
    assert any(hit.line == 15 for hit in app_hits)
    assert all(hit.source == f"{hit.path}:{hit.line}" for hit in result.hits)
    assert all(hit.mode == "text" for hit in result.hits)

    names = service.search_code("util.py", mode="name", max_results=10)
    assert any(hit.path == "src/util.py" and hit.mode == "name" for hit in names.hits)

    regex = service.search_code(r"def\s+(build_widget|main)", mode="regex", max_results=10)
    assert {(hit.path, hit.line) for hit in regex.hits} >= {
        ("src/app.py", 8),
        ("src/app.py", 12),
    }


def test_search_filters_and_limits(mini_repo: Path) -> None:
    service = _service(mini_repo)
    result = service.search_code(
        "build_widget",
        under="tests",
        include="*.py",
        language="python",
        kind="test",
        max_results=1,
    )
    assert len(result.hits) <= 1
    assert result.hits[0].path == "tests/test_app.py"
    assert result.files_scanned == 1
    assert result.limits["max_results"] == 1

    too_many = service.search_code("def ", max_results=1)
    assert too_many.truncated is True


def test_search_rejects_invalid_inputs_and_escape(mini_repo: Path, outside: Path) -> None:
    service = _service(mini_repo)
    with pytest.raises(WorkspaceError):
        service.search_code("[", mode="regex")
    with pytest.raises(WorkspaceError):
        service.search_code("")
    with pytest.raises(PolicyDenied):
        service.search_code("secret", under="../outside")
    with pytest.raises(PolicyDenied):
        service.search_code("secret", under=str(outside))


def test_search_marks_files_changed_after_index(mini_repo: Path) -> None:
    service = _service(mini_repo)
    before = service.search_code("build_widget", max_results=5)
    assert all(not hit.stale for hit in before.hits)
    app = mini_repo / "src" / "app.py"
    app.write_text(
        app.read_text(encoding="utf-8").replace(
            'return {"name": name, "limit": DEFAULT_LIMIT}',
            'return {"name": name, "limit": DEFAULT_LIMIT + 1}',
        ),
        encoding="utf-8",
    )
    after = service.search_code("build_widget", max_results=5)
    app_hits = [hit for hit in after.hits if hit.path == "src/app.py"]
    assert app_hits
    assert all(hit.stale for hit in app_hits)
    assert all(hit.index_state == "stale" for hit in app_hits)
    assert "src/app.py" in after.stale_files


def test_search_skips_sensitive_and_binary_content(mini_repo: Path) -> None:
    service = _service(mini_repo)
    secret = service.search_code("super-secret", max_results=10)
    assert secret.hits == ()
    binary = service.search_code("blob", max_results=10)
    assert all(hit.path != "src/blob.bin" for hit in binary.hits)


def test_file_slice_has_source_and_bounds(mini_repo: Path) -> None:
    service = _service(mini_repo)
    result = service.read_slice("src/app.py", start_line=5, end_line=9)
    assert result["source"] == "src/app.py:5-9"
    assert result["start_line"] == 5
    assert result["end_line"] == 9
    assert "class WidgetService" in result["content"]
    assert result["untrusted_content"] is True
    with pytest.raises(WorkspaceError):
        service.read_slice("src/app.py", start_line=10, end_line=5)


def test_name_mode_does_not_read_whole_file(mini_repo: Path) -> None:
    service = _service(mini_repo)
    result = CodeSearch(service.get_index(), service.workspace).search(
        "app.py", mode="name", max_results=5
    )
    assert result.hits
    assert result.bytes_scanned == 0
