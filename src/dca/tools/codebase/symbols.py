"""Textual symbol/call-site lookup.

This is deliberately not a parser and never claims to be a verified call graph.
For supported languages it recognizes common declaration forms; for everything
else it falls back to generic textual patterns and reports the degradation.
"""

from __future__ import annotations

import re
from pathlib import Path

from dca.errors import PolicyDenied, WorkspaceError
from dca.services.workspace import WorkspaceService
from dca.tools.codebase.models import (
    CodebaseIndex,
    IndexedFile,
    Symbol,
    SymbolKind,
    SymbolResult,
)
from dca.tools.codebase.text import strip_line_numbers

SUPPORTED_LANGUAGES = (
    "python",
    "javascript",
    "typescript",
    "go",
    "rust",
    "java",
    "kotlin",
    "csharp",
)

_DECLARATION_PATTERNS: dict[str, tuple[tuple[SymbolKind, re.Pattern[str]], ...]] = {
    "python": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)")),
        (SymbolKind.CLASS, re.compile(r"^\s*class\s+([A-Za-z_]\w*)")),
    ),
    "javascript": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*(?:export\s+)?function\s+([A-Za-z_$]\w*)")),
        (
            SymbolKind.FUNCTION,
            re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*="),
        ),
        (SymbolKind.CLASS, re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$]\w*)")),
    ),
    "typescript": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*(?:export\s+)?function\s+([A-Za-z_$]\w*)")),
        (
            SymbolKind.FUNCTION,
            re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$]\w*)\s*="),
        ),
        (SymbolKind.CLASS, re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$]\w*)")),
    ),
    "go": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")),
        (SymbolKind.TYPE, re.compile(r"^\s*type\s+([A-Za-z_]\w*)")),
    ),
    "rust": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*(?:pub\s+)?fn\s+([A-Za-z_]\w*)")),
        (SymbolKind.TYPE, re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)")),
    ),
    "java": (
        (SymbolKind.CLASS, re.compile(r"^\s*(?:public\s+)?(?:final\s+)?class\s+([A-Za-z_]\w*)")),
        (
            SymbolKind.METHOD,
            re.compile(
                r"^\s*(?:public|private|protected|static|final|synchronized|\s)+"
                r"[A-Za-z_<>\[\], ?]+\s+([A-Za-z_]\w*)\s*\("
            ),
        ),
    ),
    "kotlin": (
        (SymbolKind.FUNCTION, re.compile(r"^\s*(?:fun)\s+([A-Za-z_]\w*)")),
        (SymbolKind.CLASS, re.compile(r"^\s*(?:data\s+)?class\s+([A-Za-z_]\w*)")),
    ),
    "csharp": (
        (SymbolKind.CLASS, re.compile(r"^\s*(?:public\s+)?(?:partial\s+)?class\s+([A-Za-z_]\w*)")),
        (
            SymbolKind.METHOD,
            re.compile(
                r"^\s*(?:public|private|protected|internal|static|\s)+"
                r"[A-Za-z_<>\[\], ?]+\s+([A-Za-z_]\w*)\s*\("
            ),
        ),
    ),
}


class SymbolSearcher:
    def __init__(
        self,
        index: CodebaseIndex,
        workspace: WorkspaceService,
        *,
        max_file_bytes: int = 512 * 1024,
    ) -> None:
        self.index = index
        self.workspace = workspace
        self.max_file_bytes = max_file_bytes

    def find(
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
        if not name.strip():
            raise WorkspaceError("symbol name 不能为空", error_type="empty_query")
        if len(name) > 200:
            raise WorkspaceError("symbol name 过长", error_type="query_too_long")
        if max_results < 1 or max_results > 100:
            raise WorkspaceError("max_results 必须在 1..100", error_type="invalid_limit")
        base = self.workspace.resolve(under)
        base_rel = "." if base.relative in {"", "."} else base.relative.replace("\\", "/")
        symbols: list[Symbol] = []
        unsupported: list[str] = []
        warnings: list[str] = []
        truncated = False
        for file in sorted(self.index.indexed_files, key=lambda item: item.path):
            if len(symbols) >= max_results:
                truncated = True
                break
            if not file.text:
                continue
            if file.kind.value not in {"source", "test", "entrypoint"}:
                continue
            if not self._under(file.path, base_rel, base.is_dir):
                continue
            if include and not (Path(file.path).match(include) or Path(file.path).name == include):
                continue
            if language and file.language != language:
                continue
            if file.language not in SUPPORTED_LANGUAGES:
                unsupported.append(file.path)
            if file.language in SUPPORTED_LANGUAGES:
                patterns = _DECLARATION_PATTERNS[file.language]
            else:
                # Explicit degradation: generic textual patterns, marked
                # unverified; this is not a parser result.
                patterns = (
                    (
                        SymbolKind.FUNCTION,
                        re.compile(r"\b(?:def|function|func|fn)\s+([A-Za-z_]\w*)"),
                    ),
                    (SymbolKind.CLASS, re.compile(r"\bclass\s+([A-Za-z_]\w*)")),
                )
                warnings.append(f"{file.path}: {file.language} 无语法解析，使用文本降级")
            try:
                resolved = self.workspace.resolve(file.path)
                read = self.workspace.read_text(
                    resolved, offset=1, limit=2000, max_bytes=min(self.max_file_bytes, 1024 * 1024)
                )
                if read.binary_detected:
                    continue
                lines = strip_line_numbers(read.content)
                stale = self._stale(file)
                for line_number, line in enumerate(lines, start=1):
                    for symbol_kind, pattern in patterns:
                        if kind == "call":
                            continue
                        match = pattern.search(line)
                        if match is None or match.group(1) != name:
                            continue
                        if kind and symbol_kind.value != kind:
                            continue
                        symbols.append(
                            Symbol(
                                name=name,
                                kind=symbol_kind,
                                path=file.path,
                                line=line_number,
                                column=match.start(1) + 1,
                                language=file.language,
                                source=f"{file.path}:{line_number}",
                                snippet=line.strip()[:500],
                                confidence="textual"
                                if file.language in SUPPORTED_LANGUAGES
                                else "textual_fallback",
                                verified=False,
                                stale=stale,
                            )
                        )
                        if len(symbols) >= max_results:
                            truncated = True
                            break
                    if (
                        include_calls
                        and (not kind or kind == "call")
                        and len(symbols) < max_results
                    ):
                        call = re.search(rf"\b{re.escape(name)}\s*\(", line)
                        if call is not None:
                            # Declaration patterns already covered above; a
                            # call line is still only textual, never a
                            # verified call graph edge.
                            symbols.append(
                                Symbol(
                                    name=name,
                                    kind=SymbolKind.CALL,
                                    path=file.path,
                                    line=line_number,
                                    column=call.start() + 1,
                                    language=file.language,
                                    source=f"{file.path}:{line_number}",
                                    snippet=line.strip()[:500],
                                    confidence=(
                                        "textual"
                                        if file.language in SUPPORTED_LANGUAGES
                                        else "textual_fallback"
                                    ),
                                    verified=False,
                                    stale=stale,
                                )
                            )
                    if len(symbols) >= max_results:
                        truncated = True
                        break
                if read.truncated:
                    warnings.append(f"{file.path}: 文件读取截断，符号结果不完整")
            except (OSError, PolicyDenied, WorkspaceError) as exc:
                warnings.append(f"{file.path}: {type(exc).__name__}: {exc}")
        return SymbolResult(
            query=name,
            symbols=tuple(symbols),
            supported_languages=SUPPORTED_LANGUAGES,
            unsupported_files=tuple(sorted(set(unsupported))),
            warnings=tuple(dict.fromkeys(warnings)),
            truncated=truncated,
        )

    @staticmethod
    def _under(path: str, under: str, under_is_dir: bool) -> bool:
        if under in {"", "."}:
            return True
        if under_is_dir:
            return path == under or path.startswith(under + "/")
        return path == under

    def _stale(self, file: IndexedFile) -> bool:
        try:
            indexed = self.index.by_path()[file.path]
            stat = self.workspace.resolve(indexed.path).logical.stat()
            return (
                int(stat.st_mtime_ns) != indexed.mtime_ns or int(stat.st_size) != indexed.size_bytes
            )
        except (KeyError, OSError, PolicyDenied, WorkspaceError):
            return True
