"""Deterministic, bounded code search over an indexed workspace."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Any

from dca.errors import PolicyDenied, WorkspaceError
from dca.services.workspace import WorkspaceService
from dca.tools.codebase.models import (
    CodebaseIndex,
    IndexedFile,
    IndexIssue,
    SearchHit,
    SearchMode,
    SearchResult,
    Staleness,
)
from dca.tools.codebase.text import strip_line_numbers

DEFAULT_MAX_RESULTS = 50
DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_FILE_BYTES = 512 * 1024
MAX_QUERY_CHARS = 200
MAX_SNIPPET_CHARS = 500
MAX_TOTAL_SNIPPET_CHARS = 50_000
_KIND_PRIORITY = {
    "entrypoint": 0,
    "source": 1,
    "test": 2,
    "config": 3,
    "instruction": 4,
    "doc": 5,
    "other": 6,
}


def _relative_under(path: str, under: str, under_is_dir: bool) -> bool:
    cleaned = under.strip("/\\")
    if cleaned in {"", "."}:
        return True
    if under_is_dir:
        return path == cleaned or path.startswith(cleaned + "/")
    return path == cleaned


def _matches_include(path: str, include: str) -> bool:
    if not include:
        return True
    name = Path(path).name
    return fnmatch.fnmatch(path, include) or fnmatch.fnmatch(name, include)


class CodeSearch:
    def __init__(
        self,
        index: CodebaseIndex,
        workspace: WorkspaceService,
        *,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        self.index = index
        self.workspace = workspace
        self.max_total_bytes = max_total_bytes
        self.max_file_bytes = max_file_bytes

    def staleness(self, path: str) -> Staleness:
        indexed = self.index.by_path().get(path)
        if indexed is None:
            return Staleness(path, True, None, None, None, None, "unindexed")
        try:
            resolved = self.workspace.resolve(path)
            stat = self._stat(resolved.logical)
        except (OSError, PolicyDenied, WorkspaceError) as exc:
            return Staleness(
                path,
                True,
                indexed.mtime_ns,
                None,
                indexed.size_bytes,
                None,
                f"unreadable:{type(exc).__name__}",
            )
        current_mtime = int(stat.st_mtime_ns)
        current_size = int(stat.st_size)
        stale = current_mtime != indexed.mtime_ns or current_size != indexed.size_bytes
        reason = "mtime_or_size_changed" if stale else "fresh"
        return Staleness(
            path,
            stale,
            indexed.mtime_ns,
            current_mtime,
            indexed.size_bytes,
            current_size,
            reason,
        )

    def search(
        self,
        query: str,
        *,
        mode: str = "text",
        under: str = ".",
        include: str = "",
        language: str = "",
        kind: str = "",
        max_results: int = DEFAULT_MAX_RESULTS,
        context_lines: int = 1,
        case_sensitive: bool = True,
    ) -> SearchResult:
        if mode not in {item.value for item in SearchMode}:
            raise WorkspaceError("search mode 必须是 name/text/regex", error_type="invalid_mode")
        if not isinstance(query, str) or not query.strip():
            raise WorkspaceError("query 不能为空", error_type="empty_query")
        if len(query) > MAX_QUERY_CHARS:
            raise WorkspaceError(
                f"query 不能超过 {MAX_QUERY_CHARS} 字符", error_type="query_too_long"
            )
        if max_results < 1 or max_results > 100:
            raise WorkspaceError("max_results 必须在 1..100", error_type="invalid_limit")
        if context_lines < 0 or context_lines > 5:
            raise WorkspaceError("context_lines 必须在 0..5", error_type="invalid_limit")
        if "\x00" in query:
            raise WorkspaceError("query 不能包含 NUL", error_type="invalid_query")
        compiled: re.Pattern[str] | None = None
        if mode == SearchMode.REGEX.value:
            try:
                compiled = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
            except re.error as exc:
                raise WorkspaceError(f"正则表达式无效: {exc}", error_type="invalid_regex") from exc

        base = self.workspace.resolve(under)
        base_relative = "." if base.relative in {"", "."} else base.relative.replace("\\", "/")
        under_is_dir = base.is_dir
        candidates = [
            file
            for file in self.index.indexed_files
            if file.text
            and _relative_under(file.path, base_relative, under_is_dir)
            and _matches_include(file.path, include)
            and (not language or file.language == language)
            and (not kind or file.kind.value == kind)
        ]
        candidates.sort(key=lambda file: (_KIND_PRIORITY.get(file.kind.value, 9), file.path))
        hits: list[SearchHit] = []
        total_matches = 0
        bytes_scanned = 0
        files_scanned = 0
        stale_files: set[str] = set()
        errors: list[IndexIssue] = []
        truncated = False
        warning_parts: list[str] = []
        snippet_chars = 0
        for file in candidates:
            if len(hits) >= max_results:
                truncated = True
                break
            if bytes_scanned >= self.max_total_bytes:
                truncated = True
                warning_parts.append("达到总扫描字节上限")
                break
            files_scanned += 1
            staleness = self.staleness(file.path)
            if staleness.stale:
                stale_files.add(file.path)
            try:
                resolved = self.workspace.resolve(file.path)
                if mode == SearchMode.NAME.value:
                    if self._name_matches(file.path, query, case_sensitive):
                        hits.append(self._name_hit(file, staleness, query, len(hits)))
                        total_matches += 1
                    continue
                read = self.workspace.read_text(
                    resolved,
                    offset=1,
                    limit=2000,
                    max_bytes=min(self.max_file_bytes, 1024 * 1024),
                )
                bytes_scanned += min(file.size_bytes, self.max_file_bytes)
                if read.binary_detected:
                    errors.append(IndexIssue(file.path, "binary_skipped", "二进制文件不检索"))
                    continue
                if read.truncated:
                    warning_parts.append(f"{file.path} 读取被截断")
                lines = strip_line_numbers(read.content)
                for line_number, line in enumerate(lines, start=1):
                    match = self._match_line(line, query, mode, compiled, case_sensitive)
                    if match is None:
                        continue
                    total_matches += 1
                    before = tuple(lines[max(0, line_number - 1 - context_lines) : line_number - 1])
                    after = tuple(lines[line_number : line_number + context_lines])
                    snippet = self._make_snippet(line, before, after)
                    if snippet_chars + len(snippet) > MAX_TOTAL_SNIPPET_CHARS:
                        truncated = True
                        break
                    snippet_chars += len(snippet)
                    hits.append(
                        SearchHit(
                            path=file.path,
                            line=line_number,
                            column=match.start() + 1,
                            snippet=snippet,
                            mode=mode,
                            source=f"{file.path}:{line_number}",
                            stale=staleness.stale,
                            index_state="stale" if staleness.stale else "fresh",
                            indexed_at=self.index.updated_at,
                            sha256=read.sha256,
                            match=match.group(0),
                            context_before=before,
                            context_after=after,
                            score=1.0 + (2.0 if not staleness.stale else 0.0),
                        )
                    )
                    if len(hits) >= max_results:
                        truncated = True
                        break
                if len(hits) >= max_results:
                    break
            except (OSError, PolicyDenied, WorkspaceError) as exc:
                errors.append(IndexIssue(file.path, "search_error", str(exc)))
        if stale_files:
            warning_parts.append(f"{len(stale_files)} 个文件在索引后发生变化；结果标记 stale")
        return SearchResult(
            query=query,
            mode=mode,
            hits=tuple(hits),
            total_matches=total_matches,
            truncated=truncated,
            bytes_scanned=bytes_scanned,
            files_scanned=files_scanned,
            stale_files=tuple(sorted(stale_files)),
            errors=tuple(errors),
            limits={
                "max_results": max_results,
                "max_total_bytes": self.max_total_bytes,
                "max_file_bytes": self.max_file_bytes,
                "max_snippet_chars": MAX_TOTAL_SNIPPET_CHARS,
            },
            warning="; ".join(dict.fromkeys(warning_parts)),
        )

    def _name_hit(
        self,
        file: IndexedFile,
        staleness: Staleness,
        query: str,
        rank: int,
    ) -> SearchHit:
        return SearchHit(
            path=file.path,
            line=1,
            column=1,
            snippet=file.path,
            mode=SearchMode.NAME.value,
            source=file.path,
            stale=staleness.stale,
            index_state="stale" if staleness.stale else "fresh",
            indexed_at=self.index.updated_at,
            match=query,
            score=2.0 - min(rank, 100) * 0.001,
        )

    @staticmethod
    def _name_matches(path: str, query: str, case_sensitive: bool) -> bool:
        haystack = path if case_sensitive else path.casefold()
        needle = query if case_sensitive else query.casefold()
        return needle in haystack or fnmatch.fnmatch(haystack, needle)

    @staticmethod
    def _match_line(
        line: str,
        query: str,
        mode: str,
        compiled: re.Pattern[str] | None,
        case_sensitive: bool,
    ) -> re.Match[str] | None:
        if mode == SearchMode.REGEX.value:
            return compiled.search(line) if compiled is not None else None
        if mode == SearchMode.NAME.value:
            return None
        flags = 0 if case_sensitive else re.IGNORECASE
        return re.search(re.escape(query), line, flags)

    @staticmethod
    def _make_snippet(line: str, before: tuple[str, ...], after: tuple[str, ...]) -> str:
        value = "\n".join((*before, line, *after))
        return value[:MAX_SNIPPET_CHARS]

    def _stat(self, path: Path) -> Any:
        return path.stat()


def file_slice(
    workspace: WorkspaceService,
    path: str,
    *,
    start_line: int = 1,
    end_line: int = 200,
    max_chars: int = 12000,
) -> dict[str, Any]:
    if start_line < 1 or end_line < start_line or end_line - start_line > 2000:
        raise WorkspaceError("行号范围无效或过大", error_type="invalid_range")
    if max_chars < 1 or max_chars > 100_000:
        raise WorkspaceError("max_chars 必须在 1..100000", error_type="invalid_limit")
    resolved = workspace.resolve(path)
    read = workspace.read_text(resolved, offset=start_line, limit=end_line - start_line + 1)
    content = read.content[:max_chars]
    return {
        "status": "ok",
        "path": resolved.relative,
        "source": f"{resolved.relative}:{start_line}-{start_line + read.lines_returned - 1}",
        "start_line": start_line,
        "end_line": start_line + read.lines_returned - 1,
        "content": content,
        "sha256": read.sha256,
        "truncated": read.truncated or len(read.content) > max_chars,
        "encoding": read.encoding,
        "binary_detected": read.binary_detected,
        "untrusted_content": True,
    }
