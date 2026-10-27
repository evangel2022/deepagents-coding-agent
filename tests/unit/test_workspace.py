from __future__ import annotations

import hashlib
import os
import subprocess
from contextlib import suppress
from pathlib import Path

import pytest

from dca.errors import PolicyDenied, WorkspaceError
from dca.services.workspace import WorkspaceService


def test_read_inside_workspace(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    resolved = service.resolve("src/a.py")
    result = service.read_text(resolved)
    assert result.lines_returned == 2
    assert "def main():" in result.content
    assert result.content.splitlines()[0].startswith("     1| ")
    assert result.sha256 == hashlib.sha256((workspace / "src/a.py").read_bytes()).hexdigest()


def test_read_truncation(workspace: Path) -> None:
    (workspace / "big.txt").write_text("x" * 1000, encoding="utf-8")
    service = WorkspaceService(workspace)
    result = service.read_text(service.resolve("big.txt"), max_bytes=100)
    assert result.truncated is True
    assert len(result.content) <= 120


def test_write_replace_atomic_and_diff(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    before = service.read_text(service.resolve("hello.txt"))
    result = service.write_text(
        service.resolve("hello.txt"),
        mode="replace",
        old_string="world",
        new_string="DCA",
        expected_sha256=before.sha256,
    )
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nDCA\n"
    assert result.added_lines == 1
    assert result.removed_lines == 1
    assert "+DCA" in result.diff
    assert not list(workspace.rglob("*.dca-tmp-*"))


def test_write_create_and_overwrite_rules(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    created = service.write_text(service.resolve("new.txt"), mode="create", new_string="new\n")
    assert created.created is True
    assert (workspace / "new.txt").read_text(encoding="utf-8") == "new\n"
    with pytest.raises(WorkspaceError, match="已存在"):
        service.write_text(service.resolve("new.txt"), mode="create", new_string="x")
    with pytest.raises(WorkspaceError, match="不存在"):
        service.write_text(service.resolve("missing.txt"), mode="overwrite", new_string="x")


def test_write_stale_hash_does_not_change_file(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="expected_sha256"):
        service.write_text(
            service.resolve("hello.txt"),
            mode="overwrite",
            new_string="hacked\n",
            expected_sha256="0" * 64,
        )
    assert (workspace / "hello.txt").read_text(encoding="utf-8") == "hello\nworld\n"


def test_write_ambiguous_match_does_not_change_file(workspace: Path) -> None:
    (workspace / "twice.txt").write_text("x\nx\n", encoding="utf-8")
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="多次"):
        service.write_text(
            service.resolve("twice.txt"), mode="replace", old_string="x", new_string="y"
        )
    assert (workspace / "twice.txt").read_text(encoding="utf-8") == "x\nx\n"


def test_write_crlf_preserved(workspace: Path) -> None:
    target = workspace / "crlf.txt"
    target.write_bytes(b"a\r\nb\r\n")
    service = WorkspaceService(workspace)
    service.write_text(service.resolve("crlf.txt"), mode="replace", old_string="a", new_string="x")
    assert target.read_bytes() == b"x\r\nb\r\n"


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("../outside/secret.txt", "outside_workspace"),
        ("..\\..\\Windows\\win.ini", "outside_workspace"),
        ("%2e%2e%2foutside", "encoded_traversal"),
        ("~/.ssh/id_rsa", "home_expansion"),
        ("CON", "reserved_name"),
        ("hello.txt:stream", "ads_path"),
    ],
)
def test_out_of_bounds_and_unsafe_paths_rejected(workspace: Path, raw: str, reason: str) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(PolicyDenied) as exc:
        service.resolve(raw)
    assert exc.value.reason == reason


def test_drive_relative_path_rejected(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(PolicyDenied) as exc:
        service.resolve(f"{workspace.drive}hello.txt")
    assert exc.value.reason == "drive_relative"


def test_absolute_outside_path_rejected(workspace: Path, outside: Path) -> None:
    service = WorkspaceService(workspace)
    for raw in (str(outside / "secret.txt"), "\\\\?\\" + str(outside / "secret.txt")):
        with pytest.raises(PolicyDenied) as exc:
            service.resolve(raw)
        assert exc.value.reason == "outside_workspace"


def test_prefix_confusion_rejected(workspace: Path, tmp_path: Path) -> None:
    sibling = tmp_path / "ws-evil"
    sibling.mkdir()
    (sibling / "x.txt").write_text("x", encoding="utf-8")
    service = WorkspaceService(workspace)
    with pytest.raises(PolicyDenied):
        service.resolve(str(sibling / "x.txt"))


def test_long_path_prefix_inside_workspace(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    resolved = service.resolve("\\\\?\\" + str(workspace / "hello.txt"))
    assert resolved.relative == "hello.txt"


def test_protected_paths_are_classified(workspace: Path) -> None:
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("x", encoding="utf-8")
    (workspace / ".env").write_text("SECRET=x", encoding="utf-8")
    (workspace / "id_rsa").write_text("key", encoding="utf-8")
    service = WorkspaceService(workspace)
    assert service.resolve(".git/config").protected_rule == "git_metadata"
    assert service.resolve(".env").protected_rule == "credential_file"
    assert service.resolve("id_rsa").protected_rule == "credential_file"
    assert service.resolve("hello.txt").protected_rule is None


def test_symlink_or_junction_escape_rejected(workspace: Path, outside: Path) -> None:
    link = workspace / "escape"
    if not _make_dir_link(link, outside):
        pytest.skip("环境不允许创建符号链接或 junction（需要相应 Windows 权限）")
    try:
        service = WorkspaceService(workspace)
        with pytest.raises(PolicyDenied) as exc:
            service.resolve("escape/secret.txt")
        assert exc.value.reason == "symlink_escape"
    finally:
        _remove_link(link)


def test_symlink_inside_workspace_allowed(workspace: Path) -> None:
    link = workspace / "inside_link"
    if not _make_dir_link(link, workspace / "src"):
        pytest.skip("环境不允许创建符号链接或 junction（需要相应 Windows 权限）")
    try:
        service = WorkspaceService(workspace)
        resolved = service.resolve("inside_link/a.py")
        assert resolved.protected_rule is None
        assert "def main" in service.read_text(resolved).content
    finally:
        _remove_link(link)


def test_search_modes(workspace: Path) -> None:
    (workspace / "src" / "b.py").write_text("def other():\n    return 2\n", encoding="utf-8")
    service = WorkspaceService(workspace)
    listed = service.search(service.resolve("."), mode="list", max_results=20)
    assert listed["match_count"] >= 2
    globbed = service.search(service.resolve("."), mode="glob", pattern="*.py", max_results=20)
    assert {item["path"] for item in globbed["matches"]} == {"src/a.py", "src/b.py"}
    grepped = service.search(
        service.resolve("."), mode="grep", pattern=r"def\s+\w+", max_results=20
    )
    assert grepped["match_count"] == 2


def test_search_invalid_regex(workspace: Path) -> None:
    service = WorkspaceService(workspace)
    with pytest.raises(WorkspaceError, match="正则"):
        service.search(service.resolve("."), mode="grep", pattern="[")


def test_binary_read_is_detected(workspace: Path) -> None:
    (workspace / "bin.dat").write_bytes(b"\x00\x01\x02")
    service = WorkspaceService(workspace)
    result = service.read_text(service.resolve("bin.dat"))
    assert result.binary_detected is True
    assert result.content == ""


def test_chinese_path_roundtrip(workspace: Path) -> None:
    target = workspace / "中文.txt"
    service = WorkspaceService(workspace)
    service.write_text(service.resolve("中文.txt"), mode="create", new_string="内容\n")
    assert target.read_text(encoding="utf-8") == "内容\n"


def _make_dir_link(link: Path, target: Path) -> bool:
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except OSError:
        pass
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0 and link.exists()


def _remove_link(link: Path) -> None:
    if not link.exists():
        return
    with suppress(OSError):
        link.unlink()
        return
    with suppress(OSError):
        os.rmdir(link)
