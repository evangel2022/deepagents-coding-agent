"""Facade used by the ``codebase`` model-facing tool."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from dca.errors import WorkspaceError
from dca.services.workspace import WorkspaceService
from dca.tools.codebase.context import ContextBuilder
from dca.tools.codebase.index import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_TOTAL_BYTES,
    CodebaseIndexer,
)
from dca.tools.codebase.models import CodebaseIndex, IndexedFile, SearchResult, SymbolResult
from dca.tools.codebase.search import CodeSearch, file_slice
from dca.tools.codebase.symbols import SymbolSearcher


class CodebaseService:
    def __init__(
        self,
        workspace: WorkspaceService,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        self.workspace = workspace
        self.max_files = max_files
        self.max_total_bytes = max_total_bytes
        self.max_file_bytes = max_file_bytes
        self._index: CodebaseIndex | None = None
        self._revision = 0
        self._search: CodeSearch | None = None

    def get_index(self, *, refresh: bool = False) -> CodebaseIndex:
        if self._index is None or refresh:
            index = CodebaseIndexer(
                self.workspace,
                max_files=self.max_files,
                max_total_bytes=self.max_total_bytes,
                max_file_bytes=self.max_file_bytes,
            ).build()
            self._revision += 1
            self._index = replace(index, revision=self._revision)
            self._search = None
        return self._index

    @property
    def search(self) -> CodeSearch:
        if self._search is None:
            self._search = CodeSearch(
                self.get_index(),
                self.workspace,
                max_file_bytes=self.max_file_bytes,
            )
        return self._search

    def map(self, *, max_files: int = 200, refresh: bool = False) -> dict[str, Any]:
        index = self.get_index(refresh=refresh)
        stale = self.stale_files()
        payload = index.to_map(max_files=max_files)
        payload["stale"] = bool(stale)
        payload["stale_files"] = list(stale)
        if stale:
            payload["warnings"] = [
                *payload.get("warnings", []),
                "索引后文件发生变化；请 refresh 或重新读取相关文件",
            ]
        return payload

    def search_code(
        self,
        query: str,
        *,
        mode: str = "text",
        under: str = ".",
        include: str = "",
        language: str = "",
        kind: str = "",
        max_results: int = 50,
        context_lines: int = 1,
        case_sensitive: bool = True,
    ) -> SearchResult:
        return self.search.search(
            query,
            mode=mode,
            under=under,
            include=include,
            language=language,
            kind=kind,
            max_results=max_results,
            context_lines=context_lines,
            case_sensitive=case_sensitive,
        )

    def symbols(
        self,
        name: str,
        *,
        kind: str = "",
        under: str = ".",
        include: str = "",
        language: str = "",
        max_results: int = 50,
        include_calls: bool = True,
    ) -> SymbolResult:
        return SymbolSearcher(
            self.get_index(), self.workspace, max_file_bytes=self.max_file_bytes
        ).find(
            name,
            kind=kind,
            under=under,
            include=include,
            language=language,
            max_results=max_results,
            include_calls=include_calls,
        )

    def read_slice(
        self,
        path: str,
        *,
        start_line: int = 1,
        end_line: int = 200,
        max_chars: int = 12000,
    ) -> dict[str, Any]:
        payload = file_slice(
            self.workspace,
            path,
            start_line=start_line,
            end_line=end_line,
            max_chars=max_chars,
        )
        entry = self.get_index().by_path().get(payload["path"])
        payload["stale"] = self.search.staleness(payload["path"]).stale if entry else True
        payload["index_state"] = "indexed" if entry else "unindexed"
        return payload

    def tests(
        self,
        *,
        query: str = "",
        under: str = ".",
        max_results: int = 30,
    ) -> dict[str, Any]:
        index = self.get_index()
        base = self.workspace.resolve(under)
        base_rel = "." if base.relative in {"", "."} else base.relative.replace("\\", "/")
        candidates = [
            file
            for file in index.indexed_files
            if file.kind.value == "test"
            and (
                base_rel in {"", "."}
                or file.path == base_rel
                or file.path.startswith(base_rel + "/")
            )
        ]
        if query:
            result = self.search_code(
                query,
                mode="text",
                under=under,
                kind="test",
                max_results=max_results,
                context_lines=1,
            )
            return {
                "status": "ok",
                "query": query,
                "tests": [hit.to_dict() for hit in result.hits],
                "hits": [hit.to_dict() for hit in result.hits],
                "truncated": result.truncated,
                "warning": result.warning,
                "untrusted_content": True,
            }
        tests: list[dict[str, Any]] = []
        for file in candidates[:max_results]:
            tests.append(
                {
                    "path": file.path,
                    "language": file.language,
                    "source": file.path,
                    "stale": self.search.staleness(file.path).stale,
                    "indexed_at": index.updated_at,
                    "reason": "test_directory_or_name",
                }
            )
        return {
            "status": "ok",
            "query": "",
            "tests": tests,
            "hits": tests,
            "truncated": len(candidates) > len(tests),
            "warning": "",
            "untrusted_content": True,
        }

    def context(
        self,
        task: str,
        *,
        query: str = "",
        budget_chars: int = 12000,
        max_files: int = 8,
        context_lines: int = 2,
    ) -> dict[str, Any]:
        index = self.get_index()
        return (
            ContextBuilder(index, self.workspace, search=self.search)
            .build(
                task,
                query=query,
                budget_chars=budget_chars,
                max_files=max_files,
                context_lines=context_lines,
            )
            .to_dict()
        )

    def stale_files(self, *, limit: int = 1000) -> tuple[str, ...]:
        result: list[str] = []
        for file in self.get_index().indexed_files[:limit]:
            if self.search.staleness(file.path).stale:
                result.append(file.path)
        return tuple(result)

    def instruction_files(self) -> tuple[IndexedFile, ...]:
        return tuple(file for file in self.get_index().indexed_files if file.is_instruction)

    def indexed_paths(self) -> tuple[str, ...]:
        return tuple(file.path for file in self.get_index().indexed_files)

    def validate_path(self, path: str) -> str:
        resolved = self.workspace.resolve(path)
        if not resolved.exists:
            raise WorkspaceError(f"路径不存在: {path}", error_type="not_found")
        return resolved.relative

    def root_path(self) -> Path:
        return self.workspace.root
