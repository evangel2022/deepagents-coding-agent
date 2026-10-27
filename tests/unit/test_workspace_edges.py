from __future__ import annotations

from pathlib import Path

import pytest

from dca.errors import PolicyDenied, WorkspaceError
from dca.services.workspace import WorkspaceService


def test_invalid_workspace_roots(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceError, match="不存在"):
        WorkspaceService(tmp_path / "missing")
    file_path = tmp_path / "file.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="不是目录"):
        WorkspaceService(file_path)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("", "empty_path"),
        ("a\x00b", "nul_byte"),
        ("\\\\?\\UNC\\server\\share\\x", "unc_path"),
        ("\\\\.\\pipe\\x", "unc_path"),
        ("\\\\server\\share\\x", "unc_path"),
        ("//server/share/x", "unc_path"),
        ("\\rooted", "rooted_path"),
    ],
)
def test_resolve_rejects_unsafe_forms(workspace: Path, raw: str, reason: str) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(PolicyDenied) as exc:
        service.resolve(raw)
    assert exc.value.reason == reason


def test_read_argument_validation(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    resolved = service.resolve("hello.txt")
    with pytest.raises(WorkspaceError, match="offset"):
        service.read_text(resolved, offset=0)
    with pytest.raises(WorkspaceError, match="limit"):
        service.read_text(resolved, limit=0)
    with pytest.raises(WorkspaceError, match="max_bytes"):
        service.read_text(resolved, max_bytes=0)
    with pytest.raises(WorkspaceError, match="不存在"):
        service.read_text(service.resolve("missing.txt"))
    with pytest.raises(WorkspaceError, match="目录"):
        service.read_text(service.resolve("src"))


def test_read_offset_and_encoding_lossy(workspace: Path) -> None:
    (workspace / "latin1.txt").write_bytes(b"caf\xe9\n")
    service = WorkspaceService(workspace)
    result = service.read_text(service.resolve("latin1.txt"))
    assert result.encoding_lossy is True
    page = service.read_text(service.resolve("hello.txt"), offset=2, limit=1)
    assert page.lines_returned == 1
    assert "world" in page.content


def test_write_parent_missing_and_create_dirs(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="父目录不存在"):
        service.write_text(service.resolve("new/a.txt"), mode="create", new_string="x")
    created = service.write_text(
        service.resolve("new/a.txt"), mode="create", new_string="x", create_dirs=True
    )
    assert created.created is True
    assert (workspace / "new" / "a.txt").read_text(encoding="utf-8") == "x"


def test_write_replace_all(workspace: Path) -> None:
    (workspace / "multi.txt").write_text("a a\n", encoding="utf-8")
    service = WorkspaceService(workspace)
    result = service.write_text(
        service.resolve("multi.txt"),
        mode="replace",
        old_string="a",
        new_string="b",
        replace_all=True,
    )
    assert (workspace / "multi.txt").read_text(encoding="utf-8") == "b b\n"
    assert result.added_lines == 1


def test_write_rejects_binary_and_directory(workspace: Path) -> None:
    (workspace / "bin.dat").write_bytes(b"\x00\x01")
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="二进制"):
        service.write_text(service.resolve("bin.dat"), mode="overwrite", new_string="x")
    with pytest.raises(WorkspaceError, match="目录"):
        service.write_text(service.resolve("src"), mode="overwrite", new_string="x")


def test_search_edge_cases(workspace: Path) -> None:
    (workspace / "src" / "b.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="mode"):
        service.search(service.resolve("."), mode="bogus")
    with pytest.raises(WorkspaceError, match="不存在"):
        service.search(service.resolve("missing"), mode="list")
    with pytest.raises(WorkspaceError, match="不是目录"):
        service.search(service.resolve("hello.txt"), mode="list")
    with pytest.raises(WorkspaceError, match="不能为空"):
        service.search(service.resolve("."), mode="glob")
    with pytest.raises(WorkspaceError, match="不能为空"):
        service.search(service.resolve("."), mode="grep")

    included = service.search(
        service.resolve("."), mode="glob", pattern="*.py", include="a.py", max_results=20
    )
    assert [item["path"] for item in included["matches"]] == ["src/a.py"]

    context = service.search(
        service.resolve("."),
        mode="grep",
        pattern="def main",
        context_lines=1,
        max_results=20,
    )
    assert context["matches"][0]["after"]

    limited = service.search(service.resolve("."), mode="glob", pattern="*.py", max_results=1)
    assert limited["truncated"] is True
