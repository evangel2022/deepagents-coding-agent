"""Workspace boundary, file reads, atomic writes, search, and diffs.

This service is the only place that turns a model-provided path into an
absolute path.  It rejects anything outside the explicit workspace root,
including paths that escape through symlinks/junctions.  It does **not** make
tool-level allow/deny/ask decisions; that is ``PermissionService``'s job.

Limits are intentional: the application-level check is not an OS sandbox.
A subprocess launched through a separately approved command can still read or
write outside the workspace (documented in README/SECURITY).
"""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import os
import re
import stat
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dca.errors import PolicyDenied, WorkspaceError

_IGNORED_DIRS = {".git", ".dca", "node_modules", ".venv", "venv", "__pycache__", ".tox"}
_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_READ_DEFAULT = 256 * 1024
_READ_MAX = 1024 * 1024
_SCAN_FILE_LIMIT = 5000
_SEARCH_READ_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class ResolvedPath:
    raw: str
    logical: Path
    real: Path
    relative: str
    exists: bool
    is_dir: bool
    protected_rule: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": self.raw,
            "logical_path": str(self.logical),
            "resolved_path": str(self.real),
            "relative_path": self.relative,
            "exists": self.exists,
            "is_dir": self.is_dir,
            "protected_rule": self.protected_rule,
        }


@dataclass(frozen=True)
class ReadResult:
    path: str
    resolved_path: str
    content: str
    lines_returned: int
    total_lines: int
    truncated: bool
    encoding: str
    encoding_lossy: bool
    sha256: str
    binary_detected: bool
    size_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "path": self.path,
            "resolved_path": self.resolved_path,
            "content": self.content,
            "lines_returned": self.lines_returned,
            "total_lines": self.total_lines,
            "truncated": self.truncated,
            "encoding": self.encoding,
            "encoding_lossy": self.encoding_lossy,
            "sha256": self.sha256,
            "binary_detected": self.binary_detected,
            "size_bytes": self.size_bytes,
        }


@dataclass(frozen=True)
class WriteResult:
    path: str
    bytes_written: int
    sha256_before: str | None
    sha256_after: str
    created: bool
    diff: str
    before_text: str | None
    after_text: str
    added_lines: int
    removed_lines: int
    no_precondition: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "path": self.path,
            "bytes_written": self.bytes_written,
            "sha256_before": self.sha256_before,
            "sha256_after": self.sha256_after,
            "created": self.created,
            "diff": self.diff,
            "added_lines": self.added_lines,
            "removed_lines": self.removed_lines,
            "no_precondition": self.no_precondition,
        }


class WorkspaceService:
    def __init__(self, root: str | Path) -> None:
        raw_root = Path(root)
        try:
            resolved_root = raw_root.resolve(strict=True)
        except OSError as exc:
            raise WorkspaceError(
                f"工作区不存在或不可访问: {raw_root}: {exc}", error_type="invalid_workspace"
            ) from exc
        if not resolved_root.is_dir():
            raise WorkspaceError(f"工作区不是目录: {resolved_root}", error_type="invalid_workspace")
        self.root = resolved_root

    # ------------------------------------------------------------------ paths
    def resolve(self, raw: str) -> ResolvedPath:
        if not isinstance(raw, str) or raw == "":
            raise PolicyDenied("路径为空", reason="empty_path")
        if "\x00" in raw:
            raise PolicyDenied("路径含 NUL 字节", reason="nul_byte")
        if "%2e" in raw.casefold() or "%2f" in raw.casefold() or "%5c" in raw.casefold():
            raise PolicyDenied("拒绝 URL 编码的路径分隔符/点点", reason="encoded_traversal")
        normalized = raw
        if normalized.startswith("\\\\?\\"):
            normalized = normalized[4:]
            if normalized.upper().startswith("UNC\\"):
                raise PolicyDenied("拒绝 UNC/设备路径", reason="unc_path")
        if normalized.startswith("\\\\.\\") or normalized.startswith("\\\\"):
            raise PolicyDenied("拒绝 UNC/设备路径", reason="unc_path")
        if normalized.startswith("//"):
            raise PolicyDenied("拒绝 UNC/设备路径", reason="unc_path")
        if normalized.startswith("~"):
            raise PolicyDenied("拒绝 ~ 展开；请使用工作区相对路径", reason="home_expansion")

        candidate = Path(normalized)
        if candidate.drive and str(candidate.drive) not in {str(self.root.drive), ""}:
            raise PolicyDenied("拒绝其它盘符", reason="different_drive")
        if candidate.drive and not candidate.is_absolute():
            raise PolicyDenied("拒绝盘符相对路径", reason="drive_relative")
        if candidate.is_absolute():
            if not candidate.drive:
                raise PolicyDenied("拒绝无盘符的绝对路径", reason="rooted_path")
            logical = Path(os.path.normpath(str(candidate)))
        else:
            if normalized.startswith(("\\", "/")):
                raise PolicyDenied("拒绝无盘符的根相对路径", reason="rooted_path")
            logical = Path(os.path.normpath(str(self.root / candidate)))
        if ":" in logical.name:
            raise PolicyDenied("拒绝 NTFS 备用数据流路径", reason="ads_path")

        if not self._is_within(self.root, logical):
            raise PolicyDenied(
                f"路径越出工作区: {raw}",
                reason="outside_workspace",
                detail={"logical_path": str(logical), "workspace_root": str(self.root)},
            )
        self._validate_parts(logical)

        real = logical.resolve(strict=False)
        if not self._is_within(self.root, real):
            raise PolicyDenied(
                f"符号链接/联接点指向工作区外: {raw}",
                reason="symlink_escape",
                detail={"logical_path": str(logical), "real_path": str(real)},
            )
        self._validate_parts(real)
        relative = self._relative(logical)
        rule = self._protected_rule(relative)
        if rule is None and self._relative(real) != relative:
            rule = self._protected_rule(self._relative(real))
        return ResolvedPath(
            raw=raw,
            logical=logical,
            real=real,
            relative=relative,
            exists=logical.exists(),
            is_dir=logical.is_dir(),
            protected_rule=rule,
        )

    def _relative(self, path: Path) -> str:
        try:
            rel = path.relative_to(self.root)
        except ValueError:
            rel = Path(".")
        value = rel.as_posix()
        return value if value else "."

    def _protected_rule(self, relative: str) -> str | None:
        parts = [p for p in relative.split("/") if p and p != "."]
        lowered = [p.casefold() for p in parts]
        if ".git" in lowered:
            return "git_metadata"
        if ".dca" in lowered:
            return "dca_state"
        if any(part in {".ssh", ".aws", ".azure", ".gcloud", ".kube"} for part in lowered):
            return "credential_directory"
        if any(
            part in {".netrc", ".npmrc", ".pypirc", ".git-credentials", "credentials", "secrets"}
            for part in lowered
        ):
            return "credential_file"
        for part in lowered:
            if (
                part == ".env"
                or part.startswith(".env.")
                or part.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx"))
                or part.startswith(("id_rsa", "id_ed25519"))
            ):
                return "credential_file"
        return None

    @staticmethod
    def _validate_parts(path: Path) -> None:
        for part in path.parts:
            if part in {"\\", "/"} or part.endswith((":", "\\")):
                continue
            stem = part.split(".")[0].rstrip(" ").upper()
            if stem in _RESERVED_NAMES:
                raise PolicyDenied(f"Windows 保留名: {part}", reason="reserved_name")
            if part.endswith((" ", ".")):
                raise PolicyDenied(f"Windows 不接受结尾空格/点: {part!r}", reason="invalid_name")

    @staticmethod
    def _is_within(root: Path, target: Path) -> bool:
        root_norm = os.path.normcase(os.path.abspath(str(root)))
        target_norm = os.path.normcase(os.path.abspath(str(target)))
        try:
            common = os.path.commonpath([root_norm, target_norm])
        except ValueError:
            return False
        return common == root_norm

    # ------------------------------------------------------------------- read
    def read_text(
        self,
        resolved: ResolvedPath,
        *,
        offset: int = 1,
        limit: int = 200,
        max_bytes: int = _READ_DEFAULT,
    ) -> ReadResult:
        if offset < 1:
            raise WorkspaceError("offset 必须 >= 1", error_type="invalid_argument")
        if limit < 1 or limit > 2000:
            raise WorkspaceError("limit 必须在 1..2000", error_type="invalid_argument")
        if max_bytes < 1 or max_bytes > _READ_MAX:
            raise WorkspaceError("max_bytes 必须在 1..1MiB", error_type="invalid_argument")
        path = resolved.logical
        if not path.exists():
            raise WorkspaceError(f"文件不存在: {resolved.raw}", error_type="not_found")
        if path.is_dir():
            raise WorkspaceError(f"目标是目录: {resolved.raw}", error_type="is_directory")
        size = path.stat().st_size
        with path.open("rb") as handle:
            data = handle.read(max_bytes + 1)
        truncated = len(data) > max_bytes or size > max_bytes
        if len(data) > max_bytes:
            data = data[:max_bytes]
        sha256 = hashlib.sha256(data).hexdigest()
        binary = b"\x00" in data[:8192]
        if binary:
            return ReadResult(
                path=resolved.raw,
                resolved_path=str(resolved.real),
                content="",
                lines_returned=0,
                total_lines=0,
                truncated=truncated,
                encoding="binary",
                encoding_lossy=False,
                sha256=sha256,
                binary_detected=True,
                size_bytes=size,
            )
        text, lossy = _decode(data)
        lines = text.splitlines()
        total_lines = len(lines)
        start = offset - 1
        selected = lines[start : start + limit]
        content = "\n".join(
            f"{idx + 1:>6}| {line}" for idx, line in enumerate(selected, start=start)
        )
        return ReadResult(
            path=resolved.raw,
            resolved_path=str(resolved.real),
            content=content,
            lines_returned=len(selected),
            total_lines=total_lines,
            truncated=truncated or start + len(selected) < total_lines,
            encoding="utf-8",
            encoding_lossy=lossy,
            sha256=sha256,
            binary_detected=False,
            size_bytes=size,
        )

    # ----------------------------------------------------------------- search
    def search(
        self,
        resolved: ResolvedPath,
        *,
        mode: str,
        pattern: str = "",
        include: str = "",
        max_results: int = 50,
        context_lines: int = 0,
    ) -> dict[str, Any]:
        if mode not in {"list", "glob", "grep"}:
            raise WorkspaceError("mode 必须是 list/glob/grep", error_type="invalid_argument")
        if max_results < 1 or max_results > 200:
            raise WorkspaceError("max_results 必须在 1..200", error_type="invalid_argument")
        if context_lines < 0 or context_lines > 5:
            raise WorkspaceError("context_lines 必须在 0..5", error_type="invalid_argument")
        base = resolved.logical
        if not base.exists():
            raise WorkspaceError(f"目录不存在: {resolved.raw}", error_type="not_found")
        if not base.is_dir():
            raise WorkspaceError(f"不是目录: {resolved.raw}", error_type="not_directory")

        if mode == "list":
            return self._list_dir(base, resolved, max_results)
        if mode == "glob":
            if not pattern:
                raise WorkspaceError("glob 模式不能为空", error_type="invalid_argument")
            return self._glob(base, pattern, include, max_results)
        if not pattern:
            raise WorkspaceError("grep 模式不能为空", error_type="invalid_argument")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise WorkspaceError(f"正则表达式无效: {exc}", error_type="invalid_pattern") from exc
        return self._grep(base, compiled, include, max_results, context_lines)

    def _list_dir(self, base: Path, resolved: ResolvedPath, max_results: int) -> dict[str, Any]:
        entries: list[dict[str, Any]] = []
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name.casefold())
        except OSError as exc:
            raise WorkspaceError(f"无法列目录: {exc}", error_type="io_error") from exc
        for child in children:
            if len(entries) >= max_results:
                break
            is_symlink = child.is_symlink()
            if child.is_dir():
                kind = "dir"
            elif is_symlink:
                kind = "symlink"
            else:
                kind = "file"
            entry: dict[str, Any] = {
                "name": child.name,
                "path": self._relative(child),
                "type": kind,
            }
            if kind == "file":
                try:
                    entry["size"] = child.stat().st_size
                except OSError:
                    entry["size"] = None
            entries.append(entry)
        return {
            "status": "ok",
            "mode": "list",
            "path": resolved.relative,
            "entries": entries,
            "match_count": len(entries),
            "truncated": len(children) > len(entries),
            "scanned_files": 0,
        }

    def _glob(self, base: Path, pattern: str, include: str, max_results: int) -> dict[str, Any]:
        pattern = pattern.replace("\\", "/")
        matches: list[dict[str, Any]] = []
        scanned = 0
        truncated = False
        for file_path, rel_base, rel_workspace in self._walk_files(base):
            scanned += 1
            if scanned > _SCAN_FILE_LIMIT:
                truncated = True
                break
            name = file_path.name
            if include and not fnmatch.fnmatchcase(name, include):
                continue
            target = rel_base if "/" in pattern else name
            if fnmatch.fnmatchcase(target, pattern):
                matches.append({"path": rel_workspace, "name": name})
                if len(matches) >= max_results:
                    truncated = True
                    break
        return {
            "status": "ok",
            "mode": "glob",
            "matches": matches,
            "match_count": len(matches),
            "truncated": truncated,
            "scanned_files": scanned,
        }

    def _grep(
        self,
        base: Path,
        pattern: re.Pattern[str],
        include: str,
        max_results: int,
        context_lines: int,
    ) -> dict[str, Any]:
        matches: list[dict[str, Any]] = []
        scanned = 0
        truncated = False
        for file_path, _rel_base, rel_workspace in self._walk_files(base):
            scanned += 1
            if scanned > _SCAN_FILE_LIMIT:
                truncated = True
                break
            if include and not fnmatch.fnmatchcase(file_path.name, include):
                continue
            try:
                data = file_path.read_bytes()[:_SEARCH_READ_LIMIT]
            except OSError:
                continue
            if b"\x00" in data[:8192]:
                continue
            text, _ = _decode(data)
            lines = text.splitlines()
            for index, line in enumerate(lines):
                if not pattern.search(line):
                    continue
                match: dict[str, Any] = {
                    "path": rel_workspace,
                    "line": index + 1,
                    "text": line[:500],
                }
                if context_lines:
                    before = lines[max(0, index - context_lines) : index]
                    after = lines[index + 1 : index + 1 + context_lines]
                    match["before"] = [item[:500] for item in before]
                    match["after"] = [item[:500] for item in after]
                matches.append(match)
                if len(matches) >= max_results:
                    truncated = True
                    break
            if len(matches) >= max_results:
                break
        return {
            "status": "ok",
            "mode": "grep",
            "matches": matches,
            "match_count": len(matches),
            "truncated": truncated,
            "scanned_files": scanned,
        }

    def _walk_files(self, base: Path) -> Iterator[tuple[Path, str, str]]:
        for current, dirnames, filenames in os.walk(base, followlinks=False):
            current_path = Path(current)
            dirnames[:] = sorted(
                [
                    name
                    for name in dirnames
                    if name.casefold() not in _IGNORED_DIRS
                    and not (current_path / name).is_symlink()
                ],
                key=str.casefold,
            )
            for filename in sorted(filenames, key=str.casefold):
                path = current_path / filename
                if path.is_symlink():
                    continue
                try:
                    rel_base = path.relative_to(base).as_posix()
                    rel_workspace = path.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                yield path, rel_base, rel_workspace

    # ------------------------------------------------------------------ write
    def write_text(
        self,
        resolved: ResolvedPath,
        *,
        mode: str,
        new_string: str,
        old_string: str = "",
        replace_all: bool = False,
        expected_sha256: str | None = None,
        create_dirs: bool = False,
    ) -> WriteResult:
        if mode not in {"create", "overwrite", "replace"}:
            raise WorkspaceError(
                "mode 必须是 create/overwrite/replace", error_type="invalid_argument"
            )
        path = resolved.logical
        if path.is_dir():
            raise WorkspaceError(f"目标是目录: {resolved.raw}", error_type="is_directory")
        parent = path.parent
        if not parent.exists():
            if not create_dirs:
                raise WorkspaceError(f"父目录不存在: {parent}", error_type="not_found")
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise WorkspaceError(f"无法创建父目录: {exc}", error_type="io_error") from exc

        before_bytes: bytes | None
        if mode == "create":
            if path.exists():
                raise WorkspaceError(f"文件已存在: {resolved.raw}", error_type="already_exists")
            before_bytes = None
            after_text = new_string
        else:
            if not path.exists():
                raise WorkspaceError(f"文件不存在: {resolved.raw}", error_type="not_found")
            before_bytes = path.read_bytes()
            if b"\x00" in before_bytes[:8192]:
                raise WorkspaceError("拒绝编辑二进制文件", error_type="binary")
            before_text, _ = _decode(before_bytes)
            if mode == "overwrite":
                after_text = new_string
            else:
                if old_string == "":
                    raise WorkspaceError(
                        "replace 模式要求 old_string", error_type="invalid_argument"
                    )
                after_text = _replace_text(
                    before_text,
                    old_string,
                    new_string,
                    replace_all=replace_all,
                    raw=resolved.raw,
                )

        before_sha = hashlib.sha256(before_bytes).hexdigest() if before_bytes is not None else None
        if expected_sha256 and (
            before_sha is None or before_sha.casefold() != expected_sha256.casefold()
        ):
            raise WorkspaceError(
                "文件内容已变化（expected_sha256 不匹配）",
                error_type="stale_file",
            )

        after_bytes = after_text.encode("utf-8")
        after_sha = hashlib.sha256(after_bytes).hexdigest()
        created = before_bytes is None
        diff = self._diff_text(
            "" if before_bytes is None else _decode(before_bytes)[0],
            after_text,
            resolved.relative,
        )
        removed, added = _diff_counts(diff)
        if before_bytes != after_bytes:
            self._atomic_write(path, after_bytes, create=created)
        return WriteResult(
            path=resolved.raw,
            bytes_written=len(after_bytes),
            sha256_before=before_sha,
            sha256_after=after_sha,
            created=created,
            diff=diff,
            before_text=None if before_bytes is None else _decode(before_bytes)[0],
            after_text=after_text,
            added_lines=added,
            removed_lines=removed,
            no_precondition=not expected_sha256,
        )

    @staticmethod
    def _diff_text(before: str, after: str, label: str) -> str:
        before_lines = before.splitlines()
        after_lines = after.splitlines()
        diff = difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            lineterm="",
        )
        return "\n".join(diff)

    @staticmethod
    def _atomic_write(path: Path, data: bytes, *, create: bool) -> None:
        temp = path.with_name(f".{path.name}.dca-tmp-{uuid.uuid4().hex}")
        try:
            with temp.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if path.exists():
                with suppress(OSError):
                    os.chmod(temp, stat.S_IMODE(path.stat().st_mode))
            if create:
                try:
                    os.link(temp, path)
                    temp.unlink()
                except OSError:
                    # No hard-link support (or a path raced into existence):
                    # os.rename fails on Windows if the destination exists.
                    os.rename(temp, path)
            else:
                os.replace(temp, path)
        except FileExistsError as exc:
            raise WorkspaceError(f"文件已存在: {path}", error_type="already_exists") from exc
        except OSError as exc:
            raise WorkspaceError(f"写入失败: {exc}", error_type="io_error") from exc
        finally:
            if temp.exists():
                with suppress(OSError):
                    temp.unlink()


def _decode(data: bytes) -> tuple[str, bool]:
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), True


def _replace_text(
    before: str,
    old: str,
    new: str,
    *,
    replace_all: bool,
    raw: str,
) -> str:
    count = before.count(old)
    if count == 0 and "\r\n" in before:
        normalized = before.replace("\r\n", "\n")
        normalized_old = old.replace("\r\n", "\n")
        if normalized_old and normalized_old in normalized:
            normalized_new = new.replace("\r\n", "\n")
            if not replace_all and normalized.count(normalized_old) > 1:
                raise WorkspaceError(
                    "old_string 出现多次，拒绝歧义替换", error_type="ambiguous_match"
                )
            replaced = normalized.replace(normalized_old, normalized_new, -1 if replace_all else 1)
            return replaced.replace("\n", "\r\n")
    if count == 0:
        raise WorkspaceError(f"未找到 old_string: {raw}", error_type="not_found")
    if count > 1 and not replace_all:
        raise WorkspaceError("old_string 出现多次，拒绝歧义替换", error_type="ambiguous_match")
    return before.replace(old, new, -1 if replace_all else 1)


def _diff_counts(diff: str) -> tuple[int, int]:
    removed = 0
    added = 0
    for line in diff.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return removed, added
