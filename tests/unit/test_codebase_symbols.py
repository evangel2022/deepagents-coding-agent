from __future__ import annotations

from pathlib import Path

from dca.services.workspace import WorkspaceService
from dca.tools.codebase import CodebaseService, SymbolKind


def test_symbols_are_textual_and_include_calls(mini_repo: Path) -> None:
    service = CodebaseService(WorkspaceService(mini_repo))
    result = service.symbols("build_widget", max_results=20)
    assert result.verified_call_graph is False
    assert result.mode == "textual"
    declarations = [item for item in result.symbols if item.kind is SymbolKind.FUNCTION]
    calls = [item for item in result.symbols if item.kind is SymbolKind.CALL]
    assert any(item.path == "src/app.py" and item.line == 8 for item in declarations)
    assert any(item.path == "src/app.py" and item.line == 15 for item in calls)
    assert all(item.verified is False for item in result.symbols)
    assert all(item.confidence == "textual" for item in result.symbols)

    classes = service.symbols("WidgetService", kind="class", max_results=10)
    assert classes.symbols
    assert all(item.kind is SymbolKind.CLASS for item in classes.symbols)

    only_calls = service.symbols("build_widget", kind="call", max_results=10)
    assert only_calls.symbols
    assert all(item.kind is SymbolKind.CALL for item in only_calls.symbols)


def test_unsupported_language_has_explicit_fallback(mini_repo: Path) -> None:
    service = CodebaseService(WorkspaceService(mini_repo))
    result = service.symbols("legacy_build", max_results=10)
    assert result.unsupported_files == ("src/legacy.rb",)
    assert result.symbols
    assert all(item.confidence == "textual_fallback" for item in result.symbols)
    assert any("文本降级" in warning for warning in result.warnings)
    assert result.verified_call_graph is False


def test_typescript_symbol_is_recognized_without_claiming_parse(mini_repo: Path) -> None:
    service = CodebaseService(WorkspaceService(mini_repo))
    result = service.symbols("renderWidget", max_results=10)
    assert result.symbols
    assert result.symbols[0].path == "src/feature.ts"
    assert result.symbols[0].language == "typescript"
    assert result.symbols[0].verified is False
