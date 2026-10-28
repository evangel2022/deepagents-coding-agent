from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "dca"


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_cli_does_not_import_services() -> None:
    for path in (SRC / "cli").rglob("*.py"):
        modules = _imports(path)
        forbidden = {
            module
            for module in modules
            if module.startswith(("dca.services.workspace", "dca.services.execution"))
        }
        assert not forbidden, f"{path} imports {forbidden}"


def test_agent_adapter_does_not_import_workspace_or_execution() -> None:
    for path in (SRC / "agent").rglob("*.py"):
        modules = _imports(path)
        forbidden = {
            module
            for module in modules
            if module.startswith(("dca.services.workspace", "dca.services.execution"))
        }
        assert not forbidden, f"{path} imports {forbidden}"


def test_persistence_does_not_import_business_modules() -> None:
    for path in (SRC / "persistence").rglob("*.py"):
        modules = _imports(path)
        forbidden = {
            module
            for module in modules
            if module.startswith(("dca.session", "dca.agent", "dca.tools", "dca.services"))
        }
        assert not forbidden, f"{path} imports {forbidden}"


def test_workflow_does_not_import_execution_directly() -> None:
    for path in (SRC / "workflow").rglob("*.py"):
        modules = _imports(path)
        forbidden = {module for module in modules if module.startswith("dca.services.execution")}
        assert not forbidden, f"{path} imports {forbidden}; use dca.tools.process"


def test_no_shell_true_anywhere_in_source() -> None:
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg == "shell" and isinstance(keyword.value, ast.Constant):
                    assert keyword.value.value is not True, f"{path}: shell=True"


def test_no_print_in_business_modules() -> None:
    for path in SRC.rglob("*.py"):
        if "cli" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "print", f"{path}: print is CLI-only"


def test_agent_does_not_call_open_or_subprocess() -> None:
    for path in (SRC / "agent").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id != "open", f"{path}: direct open()"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert node.value.id != "subprocess", f"{path}: direct subprocess use"
