"""Bounded, read-only codebase index built from the authorized workspace."""

from __future__ import annotations

import fnmatch
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

from dca.events.types import utc_now_iso
from dca.services.workspace import WorkspaceService
from dca.tools.codebase.models import (
    CodebaseIndex,
    Exclusion,
    FileKind,
    IndexedFile,
    IndexIssue,
    IndexStatus,
)

DEFAULT_MAX_FILES = 5000
DEFAULT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_FILE_BYTES = 512 * 1024

_IGNORED_DIRS = {
    ".git",
    ".dca",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "env",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    ".tox",
    "dist",
    "build",
    "target",
    "coverage",
    "htmlcov",
    ".next",
    ".nuxt",
    ".cache",
    ".idea",
    ".vscode",
    ".acceptance_ws",
    ".acceptance_outside",
    ".tmp_codebase_eval",
    ".tmp_parent",
}
_IGNORED_DIR_SUFFIXES = (".egg-info",)
_SENSITIVE_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "id_rsa*",
    "id_ed25519*",
    "credentials*",
    "secrets*",
    ".npmrc",
    ".pypirc",
    "*.kdbx",
    "*.sqlite",
    "*.sqlite3",
)
_CONFIG_NAMES = {
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "requirements-dev.txt",
    "uv.lock",
    "poetry.lock",
    "Pipfile",
    "package.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tsconfig.json",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "pom.xml",
    "build.gradle",
    "settings.gradle",
    "Gemfile",
    "composer.json",
    "Makefile",
    "Dockerfile",
    "tox.ini",
    ".pre-commit-config.yaml",
}
_ENTRY_NAMES = {
    "main.py",
    "__main__.py",
    "app.py",
    "cli.py",
    "server.py",
    "manage.py",
    "index.js",
    "index.ts",
    "main.js",
    "main.ts",
    "main.go",
    "main.rs",
    "Program.cs",
}
_TEST_DIRS = {"tests", "test", "__tests__", "spec"}
_NON_TEST_DIRS = {"fixtures", "helpers", "data", "resources"}
_TEST_PATTERNS = (
    "test_*.py",
    "*_test.py",
    "*.test.js",
    "*.test.ts",
    "*.spec.js",
    "*.spec.ts",
    "*.test.jsx",
    "*.test.tsx",
)
_LANGUAGES = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".rb": "ruby",
    ".php": "php",
    ".swift": "swift",
    ".scala": "scala",
    ".sh": "shell",
    ".ps1": "powershell",
    ".sql": "sql",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".md": "markdown",
    ".rst": "rst",
    ".txt": "text",
}
_TEXT_SUFFIXES = {suffix for suffix, language in _LANGUAGES.items() if language not in {"sql"}} | {
    ".ini",
    ".cfg",
    ".xml",
    ".html",
    ".css",
    ".scss",
    ".vue",
    ".svelte",
}


def _posix(path: Path, root: Path) -> str:
    relative = path.relative_to(root)
    return relative.as_posix()


def _mtime_iso(mtime_ns: int) -> str:
    return (
        datetime.fromtimestamp(mtime_ns / 1_000_000_000, UTC)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _is_sensitive(name: str) -> bool:
    lowered = name.casefold()
    return any(fnmatch.fnmatch(lowered, pattern.casefold()) for pattern in _SENSITIVE_PATTERNS)


def _is_ignored_dir(name: str) -> bool:
    lowered = name.casefold()
    return lowered in _IGNORED_DIRS or lowered.endswith(_IGNORED_DIR_SUFFIXES)


def _is_test_name(name: str) -> bool:
    lowered = name.casefold()
    return any(fnmatch.fnmatch(lowered, pattern.casefold()) for pattern in _TEST_PATTERNS)


def _language(path: Path) -> str:
    return _LANGUAGES.get(path.suffix.casefold(), "unknown")


def _is_text(path: Path) -> bool:
    return path.suffix.casefold() in _TEXT_SUFFIXES


def _is_link(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    # Windows junctions are reparse points but may report as directories rather
    # than symlinks.  Never traverse a reparse point during indexing.
    try:
        attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    except OSError:
        return False
    return bool(attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


class CodebaseIndexer:
    def __init__(
        self,
        workspace: WorkspaceService,
        *,
        max_files: int = DEFAULT_MAX_FILES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        if max_files < 1 or max_total_bytes < 1 or max_file_bytes < 1:
            raise ValueError("索引上限必须为正数")
        self.workspace = workspace
        self.max_files = max_files
        self.max_total_bytes = max_total_bytes
        self.max_file_bytes = max_file_bytes
        self._files: list[IndexedFile] = []
        self._excluded_dirs: list[Exclusion] = []
        self._excluded_files: list[Exclusion] = []
        self._issues: list[IndexIssue] = []
        self._project_types: set[str] = set()
        self._instruction_files: list[str] = []
        self._entrypoints: list[str] = []
        self._test_dirs: list[str] = []
        self._seen_files = 0
        self._seen_bytes = 0
        self._truncated = False
        self._stopped = False

    def build(self) -> CodebaseIndex:
        created_at = utc_now_iso()
        root = self.workspace.root
        try:
            self._detect_project_types(root)
            self._scan_dir(root, root, depth=0)
        except OSError as exc:
            self._issues.append(IndexIssue(".", "scan_error", str(exc)))
        updated_at = utc_now_iso()
        status = IndexStatus.COMPLETE
        warnings: list[str] = []
        if self._truncated:
            status = IndexStatus.TRUNCATED
            warnings.append("索引达到扫描上限；结果不完整")
        elif self._issues:
            status = IndexStatus.PARTIAL
            warnings.append(f"{len(self._issues)} 个路径无法读取或无法索引")
        return CodebaseIndex(
            index_id=f"idx-{uuid.uuid4().hex[:12]}",
            revision=1,
            workspace_root=str(root),
            real_root=str(self.workspace.root),
            created_at=created_at,
            updated_at=updated_at,
            status=status,
            files=tuple(self._files),
            excluded_dirs=tuple(self._excluded_dirs),
            excluded_files=tuple(self._excluded_files),
            issues=tuple(self._issues),
            project_types=tuple(sorted(self._project_types)),
            instruction_files=tuple(self._instruction_files),
            entrypoints=tuple(self._entrypoints),
            test_dirs=tuple(self._test_dirs),
            total_files_seen=self._seen_files,
            total_bytes_seen=self._seen_bytes,
            limits={
                "max_files": self.max_files,
                "max_total_bytes": self.max_total_bytes,
                "max_file_bytes": self.max_file_bytes,
            },
            warnings=tuple(warnings),
        )

    def _detect_project_types(self, root: Path) -> None:
        markers = {
            "pyproject.toml": "python",
            "setup.py": "python",
            "requirements.txt": "python",
            "package.json": "node",
            "Cargo.toml": "rust",
            "go.mod": "go",
            "pom.xml": "java",
            "build.gradle": "java",
            "Gemfile": "ruby",
            "composer.json": "php",
            "*.csproj": "csharp",
        }
        for name, project_type in markers.items():
            if name.startswith("*"):
                if any(root.glob(name)):
                    self._project_types.add(project_type)
            elif (root / name).is_file():
                self._project_types.add(project_type)

    def _scan_dir(self, directory: Path, root: Path, *, depth: int) -> None:
        if self._stopped or depth > 32:
            return
        relative_dir = _posix(directory, root) if directory != root else "."
        if directory.name.casefold() in _TEST_DIRS and relative_dir != ".":
            parts = {part.casefold() for part in Path(relative_dir).parts}
            if not (parts & _NON_TEST_DIRS):
                self._test_dirs.append(relative_dir)
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name.casefold())
        except OSError as exc:
            self._issues.append(IndexIssue(relative_dir, "unreadable_dir", str(exc)))
            return
        for entry in entries:
            if self._stopped:
                return
            path = Path(entry.path)
            relative = _posix(path, root)
            try:
                if _is_link(entry):
                    # Never follow a link; a link inside the workspace could
                    # still point outside it or create a cycle.
                    self._excluded_files.append(Exclusion(relative, "symlink_not_followed"))
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if _is_ignored_dir(entry.name):
                        self._excluded_dirs.append(Exclusion(relative, "ignored_directory"))
                        continue
                    if self._seen_files >= self.max_files:
                        self._truncated = True
                        self._stopped = True
                        return
                    self._scan_dir(path, root, depth=depth + 1)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                self._index_file(entry, path, relative)
            except OSError as exc:
                self._issues.append(IndexIssue(relative, "unreadable_path", str(exc)))
            except ValueError as exc:
                self._issues.append(IndexIssue(relative, "index_error", str(exc)))

    def _index_file(self, entry: os.DirEntry[str], path: Path, relative: str) -> None:
        name = entry.name
        if _is_sensitive(name):
            self._excluded_files.append(Exclusion(relative, "sensitive_name"))
            return
        if _is_ignored_dir(name):
            self._excluded_dirs.append(Exclusion(relative, "ignored_directory"))
            return
        if self._seen_files >= self.max_files:
            self._truncated = True
            self._stopped = True
            return
        stat_result = self._stat(path)
        size = int(stat_result.st_size)
        self._seen_files += 1
        self._seen_bytes += size
        if self._seen_bytes > self.max_total_bytes:
            self._truncated = True
            self._stopped = True
        is_test = _is_test_name(name)
        parent_parts = {part.casefold() for part in Path(relative).parts[:-1]}
        is_test = is_test or bool(parent_parts & _TEST_DIRS)
        if parent_parts & _NON_TEST_DIRS:
            is_test = False
        is_config = name.casefold() in {item.casefold() for item in _CONFIG_NAMES}
        is_instruction = name.casefold() == "agents.md"
        is_entrypoint = name.casefold() in {item.casefold() for item in _ENTRY_NAMES}
        language = _language(path)
        text = _is_text(path)
        if is_instruction:
            kind = FileKind.INSTRUCTION
            self._instruction_files.append(relative)
        elif is_config:
            kind = FileKind.CONFIG
        elif is_test:
            kind = FileKind.TEST
        elif is_entrypoint:
            kind = FileKind.ENTRYPOINT
            self._entrypoints.append(relative)
        elif language in {
            "python",
            "javascript",
            "typescript",
            "go",
            "rust",
            "java",
            "kotlin",
            "c",
            "cpp",
            "csharp",
            "ruby",
            "php",
            "swift",
            "scala",
            "shell",
            "powershell",
        }:
            kind = FileKind.SOURCE
        elif language in {"markdown", "rst", "text"}:
            kind = FileKind.DOC
        else:
            kind = FileKind.OTHER
        skipped_reason = None
        if size > self.max_file_bytes:
            skipped_reason = "file_too_large"
        self._files.append(
            IndexedFile(
                path=relative,
                kind=kind,
                language=language,
                size_bytes=size,
                mtime_ns=int(stat_result.st_mtime_ns),
                mtime_iso=_mtime_iso(int(stat_result.st_mtime_ns)),
                is_test=is_test,
                is_entrypoint=is_entrypoint,
                is_config=is_config,
                is_instruction=is_instruction,
                text=text,
                skipped_reason=skipped_reason,
            )
        )

    def _stat(self, path: Path) -> os.stat_result:
        return path.stat()
