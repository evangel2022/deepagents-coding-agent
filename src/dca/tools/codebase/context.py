"""Deterministic context assembly with provenance and explicit budgets."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dca.errors import PolicyDenied, WorkspaceError
from dca.events.types import utc_now_iso
from dca.services.workspace import WorkspaceService
from dca.tools.codebase.models import (
    CodebaseIndex,
    ContextBudget,
    ContextBundle,
    ContextExclusion,
    ContextFile,
    ContextSnippet,
    SearchHit,
)
from dca.tools.codebase.search import CodeSearch
from dca.tools.codebase.symbols import SymbolSearcher
from dca.tools.codebase.text import strip_line_numbers

_STOPWORDS = {
    "the",
    "and",
    "with",
    "that",
    "this",
    "from",
    "into",
    "where",
    "what",
    "when",
    "用户",
    "任务",
    "需要",
    "实现",
    "相关",
    "文件",
    "代码",
    "请",
    "一个",
    "以及",
    "进行",
    "可以",
    "使用",
    "如何",
}
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_SUSPICIOUS_RE = re.compile(
    r"(ignore\s+(all\s+)?previous|system\s+prompt|you\s+are\s+now|"
    r"run\s+(this|the)\s+command|exfiltrate|curl\s+|powershell|rm\s+-rf|"
    r"drop\s+table)",
    re.IGNORECASE,
)
SnippetAdder = Callable[..., None]


@dataclass
class _Candidate:
    path: str
    kind: str
    language: str
    score: float
    reasons: set[str]
    snippets: list[ContextSnippet]
    stale: bool = False


class ContextBuilder:
    def __init__(
        self,
        index: CodebaseIndex,
        workspace: WorkspaceService,
        *,
        search: CodeSearch | None = None,
        symbols: SymbolSearcher | None = None,
    ) -> None:
        self.index = index
        self.workspace = workspace
        self.search = search or CodeSearch(index, workspace)
        self.symbols = symbols or SymbolSearcher(index, workspace)

    def build(
        self,
        task: str,
        *,
        query: str = "",
        budget_chars: int = 12000,
        max_files: int = 8,
        context_lines: int = 2,
    ) -> ContextBundle:
        if not task.strip():
            raise WorkspaceError("task 不能为空", error_type="empty_task")
        if budget_chars < 500 or budget_chars > 100_000:
            raise WorkspaceError("budget_chars 必须在 500..100000", error_type="invalid_budget")
        if max_files < 1 or max_files > 50:
            raise WorkspaceError("max_files 必须在 1..50", error_type="invalid_limit")
        keywords = self._keywords(task)
        candidates: dict[str, _Candidate] = {}
        warnings: list[str] = []
        errors: list[ContextExclusion] = []
        seen_snippets: set[tuple[str, int, int, str]] = set()

        def add_snippet(
            path: str,
            kind: str,
            language: str,
            snippet: ContextSnippet,
            *,
            reason: str,
            score: float,
        ) -> None:
            key = (path, snippet.start_line, snippet.end_line, snippet.text)
            if key in seen_snippets:
                return
            seen_snippets.add(key)
            candidate = candidates.get(path)
            if candidate is None:
                candidate = _Candidate(
                    path,
                    kind,
                    language,
                    self._path_bonus(path),
                    set(),
                    [],
                    snippet.stale,
                )
                candidates[path] = candidate
            candidate.score += score
            candidate.reasons.add(reason)
            candidate.stale = candidate.stale or snippet.stale
            candidate.snippets.append(snippet)

        queries: list[str] = []
        if query.strip():
            queries.append(query)
            for part in re.split(r"[.:/#\s]+", query):
                if len(part) >= 3 and part not in queries:
                    queries.append(part)
        queries.extend(term for term in keywords[:8] if term not in queries)
        for term in queries:
            try:
                hits = self.search.search(
                    term,
                    mode="text",
                    max_results=12,
                    context_lines=context_lines,
                )
            except (OSError, PolicyDenied, WorkspaceError) as exc:
                errors.append(ContextExclusion(".", "search_error", f"{term}: {exc}"))
                continue
            for hit in hits.hits:
                snippet = self._hit_snippet(hit)
                add_snippet(
                    hit.path,
                    self._kind_of(hit.path),
                    self._language_of(hit.path),
                    snippet,
                    reason=f"search:{term}",
                    score=hit.score + self._term_weight(term),
                )
            if hits.stale_files:
                warnings.append(f"索引后发生变化的文件: {', '.join(hits.stale_files[:5])}")

        # Include declaration/type evidence for likely symbols, but keep the
        # result explicitly textual and unverified.
        for term in keywords[:5]:
            try:
                found = self.symbols.find(term, max_results=5, include_calls=False)
            except (OSError, PolicyDenied, WorkspaceError):
                continue
            for symbol in found.symbols:
                if symbol.kind.value not in {"function", "class", "method", "type"}:
                    continue
                snippet = ContextSnippet(
                    path=symbol.path,
                    start_line=symbol.line,
                    end_line=symbol.line,
                    source=symbol.source,
                    text=symbol.snippet,
                    sha256=None,
                    stale=symbol.stale,
                    suspicious_instruction=self._suspicious(symbol.snippet),
                    score=2.0,
                )
                add_snippet(
                    symbol.path,
                    self._kind_of(symbol.path),
                    symbol.language,
                    snippet,
                    reason=f"symbol:{term}",
                    score=8.0,
                )

        self._add_supporting_files(keywords, add_snippet)
        self._add_package_siblings(candidates, add_snippet)
        self._add_instructions(add_snippet)
        path_terms = [term.casefold() for term in queries if len(term) >= 4]
        for candidate in candidates.values():
            if any(term in candidate.path.casefold() for term in path_terms):
                candidate.score += 8.0

        ordered = sorted(
            candidates.values(),
            key=lambda candidate: (-candidate.score, candidate.path),
        )
        selected: list[_Candidate] = []
        excluded: list[ContextExclusion] = []
        if len(ordered) > max_files:
            for candidate in ordered[max_files:]:
                excluded.append(
                    ContextExclusion(candidate.path, "max_files", f"score={candidate.score:.3f}")
                )
            warnings.append(f"{len(ordered) - max_files} 个文件因 max_files 被排除")
            ordered = ordered[:max_files]

        used = 0
        truncated = False
        for candidate in ordered:
            kept: list[ContextSnippet] = []
            for snippet in sorted(candidate.snippets, key=lambda item: item.start_line):
                remaining = budget_chars - used
                if remaining <= 0:
                    excluded.append(ContextExclusion(candidate.path, "budget", "预算已用尽"))
                    truncated = True
                    break
                if len(snippet.text) <= remaining:
                    kept.append(snippet)
                    used += len(snippet.text)
                    continue
                if remaining >= 80:
                    kept.append(
                        ContextSnippet(
                            path=snippet.path,
                            start_line=snippet.start_line,
                            end_line=snippet.end_line,
                            source=snippet.source,
                            text=snippet.text[:remaining],
                            sha256=snippet.sha256,
                            stale=snippet.stale,
                            suspicious_instruction=snippet.suspicious_instruction,
                            score=snippet.score,
                        )
                    )
                    used += remaining
                excluded.append(
                    ContextExclusion(
                        candidate.path,
                        "budget",
                        f"snippet {snippet.start_line}-{snippet.end_line} 被裁剪",
                    )
                )
                truncated = True
                break
            if kept:
                candidate.snippets = kept
                selected.append(candidate)
            elif candidate.path not in {item.path for item in excluded}:
                excluded.append(
                    ContextExclusion(candidate.path, "budget", "没有片段能在预算内保留")
                )

        selected.sort(key=lambda candidate: (-candidate.score, candidate.path))
        files = []
        snippets: list[ContextSnippet] = []
        for candidate in selected:
            snippets.extend(candidate.snippets)
            files.append(
                ContextFile(
                    path=candidate.path,
                    kind=candidate.kind,
                    language=candidate.language,
                    score=round(candidate.score, 3),
                    stale=candidate.stale,
                    reasons=tuple(sorted(candidate.reasons)),
                    snippet_count=len(candidate.snippets),
                )
            )
            if any(item.suspicious_instruction for item in candidate.snippets):
                warnings.append(f"检测到疑似提示注入: {candidate.path}")

        for item in self.index.excluded_dirs[:30]:
            excluded.append(ContextExclusion(item.path, item.reason))
        for item in self.index.excluded_files[:30]:
            excluded.append(ContextExclusion(item.path, item.reason))
        for warning in self.index.warnings:
            warnings.append(warning)
        if truncated:
            warnings.append("上下文预算不足，已按确定性顺序裁剪；被排除项保留在 excluded")
        instructions = tuple(
            snippet for snippet in snippets if self._kind_of(snippet.path) == "instruction"
        )
        tests = tuple(file for file in files if file.kind == "test")
        configs = tuple(file for file in files if file.kind == "config")
        summary = (
            f"任务关键词: {', '.join(keywords[:8]) or '(无)'}; "
            f"索引 {self.index.index_id} (revision {self.index.revision}); "
            f"选中 {len(files)} 个文件、{len(snippets)} 个片段; "
            f"已用 {used}/{budget_chars} 字符"
        )
        return ContextBundle(
            task=task,
            task_summary=summary,
            index_id=self.index.index_id,
            index_updated_at=self.index.updated_at,
            generated_at=utc_now_iso(),
            files=tuple(files),
            snippets=tuple(snippets),
            instructions=instructions,
            tests=tests,
            configs=configs,
            excluded=tuple(excluded),
            warnings=tuple(dict.fromkeys(warnings)),
            budget=ContextBudget(
                limit_chars=budget_chars,
                used_chars=used,
                remaining_chars=max(0, budget_chars - used),
                truncated=truncated,
            ),
            keywords=tuple(keywords),
        )

    def _add_supporting_files(
        self,
        keywords: list[str],
        add_snippet: SnippetAdder,
    ) -> None:
        selected_paths = {
            file.path
            for file in self.index.indexed_files
            if file.kind.value in {"source", "entrypoint"}
        }
        test_files = [file for file in self.index.indexed_files if file.kind.value == "test"]
        source_stems = {
            Path(path).stem.casefold() for path in selected_paths if Path(path).stem != "__init__"
        }
        source_stems -= {"index", "app", "main", "util", "config", "model", "types"}
        for file in test_files[:20]:
            name = Path(file.path).stem.casefold()
            if name == "__init__":
                continue
            if any(stem and stem in name for stem in source_stems):
                self._add_file_snippet(
                    file.path,
                    reason="related_test",
                    score=10.0,
                    add_snippet=add_snippet,
                )
        for file in [item for item in self.index.indexed_files if item.is_entrypoint][:3]:
            self._add_file_snippet(
                file.path,
                reason="entrypoint",
                score=0.5,
                add_snippet=add_snippet,
            )
        for file in [item for item in self.index.indexed_files if item.is_config][:3]:
            self._add_file_snippet(
                file.path,
                reason="config",
                score=1.5,
                add_snippet=add_snippet,
            )
        if keywords:
            for file in self.index.indexed_files:
                if file.is_test or file.is_config or file.is_instruction:
                    continue
                path_lower = file.path.casefold()
                if any(term.casefold() in path_lower for term in keywords[:6]):
                    self._add_file_snippet(
                        file.path,
                        reason="path_keyword",
                        score=1.0,
                        add_snippet=add_snippet,
                    )

    def _add_package_siblings(
        self, candidates: dict[str, _Candidate], add_snippet: SnippetAdder
    ) -> None:
        top = sorted(
            (
                item
                for item in candidates.values()
                if item.kind in {"source", "entrypoint"} and Path(item.path).stem != "__init__"
            ),
            key=lambda item: (-item.score, item.path),
        )[:1]
        for candidate in top:
            parent = Path(candidate.path).parent
            for file in self.index.indexed_files:
                if (
                    file.kind.value == "source"
                    and Path(file.path).parent == parent
                    and Path(file.path).stem in {"models", "types", "schemas", "schema"}
                ):
                    self._add_file_snippet(
                        file.path,
                        reason="related_types",
                        score=6.0,
                        add_snippet=add_snippet,
                        max_lines=40,
                    )

    def _add_instructions(self, add_snippet: SnippetAdder) -> None:
        for path in self.index.instruction_files[:3]:
            if path.startswith("tests/"):
                continue
            self._add_file_snippet(
                path,
                reason="project_instruction",
                score=25.0,
                add_snippet=add_snippet,
                max_lines=80,
            )

    def _add_file_snippet(
        self,
        path: str,
        *,
        reason: str,
        score: float,
        add_snippet: SnippetAdder,
        max_lines: int = 30,
    ) -> None:
        try:
            resolved = self.workspace.resolve(path)
            read = self.workspace.read_text(
                resolved, offset=1, limit=min(max_lines, 2000), max_bytes=64 * 1024
            )
            if read.binary_detected or not read.content:
                return
            text = "\n".join(strip_line_numbers(read.content)[:max_lines])
            stale = self._stale(path)
            snippet = ContextSnippet(
                path=path,
                start_line=1,
                end_line=max(1, read.lines_returned),
                source=f"{path}:1-{max(1, read.lines_returned)}",
                text=text,
                sha256=read.sha256,
                stale=stale,
                suspicious_instruction=self._suspicious(text),
                score=score,
            )
            add_snippet(
                path,
                self._kind_of(path),
                self._language_of(path),
                snippet,
                reason=reason,
                score=score,
            )
        except (OSError, PolicyDenied, WorkspaceError):
            return

    def _hit_snippet(self, hit: SearchHit) -> ContextSnippet:
        start = max(1, hit.line - len(hit.context_before))
        end = hit.line + len(hit.context_after)
        return ContextSnippet(
            path=hit.path,
            start_line=start,
            end_line=end,
            source=hit.source,
            text=hit.snippet,
            sha256=hit.sha256,
            stale=hit.stale,
            suspicious_instruction=self._suspicious(hit.snippet),
            score=hit.score,
        )

    def _stale(self, path: str) -> bool:
        return self.search.staleness(path).stale

    @staticmethod
    def _path_bonus(path: str) -> float:
        """Keep product code above scripts/docs while staying deterministic."""

        if path.startswith("src/dca/"):
            return 12.0
        if path.startswith("src/"):
            return 8.0
        if path.startswith("tests/"):
            return 3.0
        if path.startswith("evals/"):
            return -100.0
        if path.startswith("docs/"):
            return -2.0
        return 0.0

    def _kind_of(self, path: str) -> str:
        entry = self.index.by_path().get(path)
        return entry.kind.value if entry else "other"

    def _language_of(self, path: str) -> str:
        entry = self.index.by_path().get(path)
        return entry.language if entry else "unknown"

    @staticmethod
    def _keywords(task: str) -> list[str]:
        values: list[str] = []
        seen: set[str] = set()
        for match in _TOKEN_RE.finditer(task):
            value = match.group(0)
            lowered = value.casefold()
            if lowered in _STOPWORDS or lowered in seen:
                continue
            if len(value) < 3 or value.isdigit():
                continue
            seen.add(lowered)
            values.append(value)
        return values[:12]

    @staticmethod
    def _term_weight(term: str) -> float:
        return min(2.5, 0.5 + len(term) / 20)

    @staticmethod
    def _suspicious(text: str) -> bool:
        return bool(_SUSPICIOUS_RE.search(text))
