"""Subprocess execution with argv-only spawning, timeouts, cancellation, and
best-effort Windows process-tree termination.

This service deliberately does **not** claim an OS sandbox.  It only provides
process lifecycle control.  On Windows it tries a Job Object with
``KILL_ON_JOB_CLOSE`` and falls back to ``taskkill /T /F``; both are reported
honestly, including ``tree_kill_degraded``.
"""

from __future__ import annotations

import ctypes
import fnmatch
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dca.cancel import CancelToken
from dca.config import MAX_COMMAND_TIMEOUT_S, OUTPUT_LIMIT_BYTES
from dca.errors import ExecutionError

_ENV_ALLOWLIST = (
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "NUMBER_OF_PROCESSORS",
    "PATHEXT",
    "COMSPEC",
    "LANG",
)
_ENV_ALLOW_PREFIXES = ("LC_",)
_PROTECTED_ENV = set(_ENV_ALLOWLIST) | {"DCA_SESSION_ID", "DCA_TURN_ID"}
_PROTECTED_ENV_PATTERNS = (
    "*KEY*",
    "*TOKEN*",
    "*SECRET*",
    "*PASSWORD*",
    "*CREDENTIAL*",
    "AWS_*",
    "AZURE_*",
    "OPENAI_*",
    "ANTHROPIC_*",
    "GITHUB_*",
    "GOOGLE_*",
    "SSH_*",
    "KUBE*",
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CREATE_NO_WINDOW = 0x08000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9


@dataclass(frozen=True)
class CommandSpec:
    argv: tuple[str, ...]
    cwd: Path
    timeout_s: float = 120.0
    env_extra: dict[str, str] = field(default_factory=dict)
    session_id: str = ""
    turn_id: str = ""
    uses_shell: bool = False
    network_policy: str = "unrestricted"
    requires_isolation: bool = False


@dataclass(frozen=True)
class ExecResult:
    argv: tuple[str, ...]
    cwd: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool
    cancelled: bool
    truncated: bool
    tree_kill_degraded: bool
    encoding_lossy: bool
    status: str = "ok"
    error_type: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "truncated": self.truncated,
            "tree_kill_degraded": self.tree_kill_degraded,
            "encoding_lossy": self.encoding_lossy,
            "error_type": self.error_type,
            "message": self.message,
        }


class ExecutionService:
    def __init__(self, workspace_root: str | Path) -> None:
        self.root = Path(workspace_root).resolve(strict=True)

    def run(self, spec: CommandSpec, cancel_token: CancelToken | None = None) -> ExecResult:
        argv = tuple(spec.argv)
        _validate_argv(argv)
        if spec.requires_isolation:
            return _error_result(
                argv,
                spec,
                "isolation_unavailable",
                "当前构建没有可用的操作系统级隔离后端；拒绝退化为无隔离宿主机执行",
            )
        if spec.timeout_s <= 0 or spec.timeout_s > MAX_COMMAND_TIMEOUT_S:
            return _error_result(
                argv, spec, "invalid_timeout", f"timeout_s 必须在 0..{MAX_COMMAND_TIMEOUT_S}"
            )
        if spec.uses_shell:
            return _error_result(
                argv,
                spec,
                "shell_not_supported",
                "首版不接受 uses_shell=True；请提供显式 argv",
            )

        try:
            cwd = Path(spec.cwd).resolve(strict=True)
        except OSError as exc:
            return _error_result(argv, spec, "cwd_error", f"工作目录不可用: {exc}")
        if not self._is_within(self.root, cwd):
            return _error_result(argv, spec, "policy_denied", "cwd 越出工作区")
        if not cwd.is_dir():
            return _error_result(argv, spec, "cwd_error", "cwd 不是目录")

        env = self._build_env(spec)
        if isinstance(env, str):
            return _error_result(argv, spec, "invalid_env", env)

        start = time.monotonic()
        creationflags = (
            _CREATE_NO_WINDOW | _CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        )
        try:
            process = subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                creationflags=creationflags,
            )
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            return _error_result(
                argv,
                spec,
                "spawn_error",
                f"无法启动进程: {exc} (win32={winerror})",
                duration_ms=_elapsed_ms(start),
            )

        assert process.stdout is not None
        assert process.stderr is not None
        stdout = bytearray()
        stderr = bytearray()
        readers = [
            threading.Thread(
                target=_drain, args=(process.stdout, stdout), name="dca-exec-stdout", daemon=True
            ),
            threading.Thread(
                target=_drain, args=(process.stderr, stderr), name="dca-exec-stderr", daemon=True
            ),
        ]
        for reader in readers:
            reader.start()

        job = _WindowsJob.try_create()
        tree_kill_degraded = False
        if job is not None and not job.assign(process.pid):
            job.close()
            job = None

        timed_out = False
        cancelled = False
        exit_code: int | None = None
        kill_requested = False
        try:
            deadline = start + spec.timeout_s
            while True:
                if cancel_token is not None and cancel_token.is_set():
                    cancelled = True
                    kill_requested = True
                    break
                polled = process.poll()
                if polled is not None:
                    exit_code = polled
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    kill_requested = True
                    break
                time.sleep(0.02)
            if kill_requested:
                degraded = self._kill_tree(process, job)
                tree_kill_degraded = tree_kill_degraded or degraded
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    tree_kill_degraded = True
            else:
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    tree_kill_degraded = tree_kill_degraded or self._kill_tree(process, job)
        except KeyboardInterrupt:
            # Ctrl-C must not leave a child running.  Re-raise so the session
            # can emit its single terminal event.
            self._kill_tree(process, job)
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
            raise
        finally:
            for reader in readers:
                reader.join(timeout=5)
            if process.poll() is None:
                self._kill_tree(process, job)
                with suppress(subprocess.TimeoutExpired):
                    process.wait(timeout=5)
            if job is not None:
                job.close()
            for stream in (process.stdout, process.stderr):
                with suppress(OSError):
                    stream.close()

        if timed_out:
            exit_code = 124
        elif cancelled:
            exit_code = 130
        else:
            exit_code = process.returncode if exit_code is None else exit_code

        out_text, out_lossy = _decode_output(bytes(stdout))
        err_text, err_lossy = _decode_output(bytes(stderr))
        truncated = len(stdout) >= OUTPUT_LIMIT_BYTES or len(stderr) >= OUTPUT_LIMIT_BYTES
        status = "ok"
        error_type: str | None = None
        message: str | None = None
        if timed_out:
            status, error_type, message = "error", "timeout", "命令超时，已终止进程树"
        elif cancelled:
            status, message = "cancelled", "命令被取消，已终止进程树"
        return ExecResult(
            argv=argv,
            cwd=str(cwd),
            exit_code=exit_code,
            stdout=out_text,
            stderr=err_text,
            duration_ms=_elapsed_ms(start),
            timed_out=timed_out,
            cancelled=cancelled,
            truncated=truncated,
            tree_kill_degraded=tree_kill_degraded,
            encoding_lossy=out_lossy or err_lossy,
            status=status,
            error_type=error_type,
            message=message,
        )

    def cancel(self, token: CancelToken, reason: str = "cancelled") -> None:
        token.cancel(reason)

    def _build_env(self, spec: CommandSpec) -> dict[str, str] | str:
        env: dict[str, str] = {}
        for name in _ENV_ALLOWLIST:
            value = os.environ.get(name)
            if value is not None:
                env[name] = value
        for name, value in os.environ.items():
            if any(name.startswith(prefix) for prefix in _ENV_ALLOW_PREFIXES):
                env[name] = value
        for name, value in spec.env_extra.items():
            if not _ENV_NAME_RE.match(name):
                return f"非法环境变量名: {name}"
            upper = name.upper()
            if upper in _PROTECTED_ENV or any(
                fnmatch.fnmatchcase(upper, pattern) for pattern in _PROTECTED_ENV_PATTERNS
            ):
                return f"不允许覆盖受保护/凭据类环境变量: {name}"
            env[name] = value
        if spec.session_id:
            env["DCA_SESSION_ID"] = spec.session_id
        if spec.turn_id:
            env["DCA_TURN_ID"] = spec.turn_id
        return env

    def _kill_tree(self, process: subprocess.Popen[bytes], job: _WindowsJob | None) -> bool:
        degraded = False
        if job is not None and job.assigned:
            try:
                job.terminate()
            except OSError:
                degraded = True
        else:
            # No Job Object was bound; taskkill is a best-effort fallback.
            degraded = sys.platform == "win32"
        if process.poll() is None:
            if sys.platform == "win32":
                if not _taskkill(process.pid):
                    degraded = True
                    with suppress(OSError):
                        process.kill()
            else:
                with suppress(OSError):
                    process.kill()
        return degraded

    @staticmethod
    def _is_within(root: Path, target: Path) -> bool:
        root_norm = os.path.normcase(os.path.abspath(str(root)))
        target_norm = os.path.normcase(os.path.abspath(str(target)))
        try:
            return os.path.commonpath([root_norm, target_norm]) == root_norm
        except ValueError:
            return False


def _validate_argv(argv: tuple[str, ...]) -> None:
    if not argv:
        raise ExecutionError("argv 不能为空", error_type="invalid_argv")
    if len(argv) > 64:
        raise ExecutionError("argv 参数过多（上限 64）", error_type="invalid_argv")
    for part in argv:
        if not isinstance(part, str) or not part:
            raise ExecutionError("argv 的每个参数必须是非空字符串", error_type="invalid_argv")
        if "\x00" in part or "\n" in part or "\r" in part:
            raise ExecutionError("argv 含控制字符", error_type="invalid_argv")
        if len(part) > 8192:
            raise ExecutionError("单个 argv 参数过长", error_type="invalid_argv")


def _drain(stream: Any, sink: bytearray) -> None:
    while True:
        try:
            chunk = stream.read(8192)
        except (OSError, ValueError):
            break
        if not chunk:
            break
        remaining = OUTPUT_LIMIT_BYTES - len(sink)
        if remaining > 0:
            sink.extend(chunk[:remaining])


def _decode_output(data: bytes) -> tuple[str, bool]:
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), True


def _elapsed_ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _taskkill(pid: int) -> bool:
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    taskkill = Path(system_root) / "System32" / "taskkill.exe"
    try:
        completed = subprocess.run(
            [str(taskkill), "/PID", str(pid), "/T", "/F"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            creationflags=_CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def _error_result(
    argv: tuple[str, ...],
    spec: CommandSpec,
    error_type: str,
    message: str,
    *,
    duration_ms: int = 0,
) -> ExecResult:
    return ExecResult(
        argv=argv,
        cwd=str(spec.cwd),
        exit_code=None,
        stdout="",
        stderr="",
        duration_ms=duration_ms,
        timed_out=False,
        cancelled=False,
        truncated=False,
        tree_kill_degraded=False,
        encoding_lossy=False,
        status="error",
        error_type=error_type,
        message=message,
    )


if sys.platform == "win32":
    from ctypes import wintypes

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    class _WindowsJob:
        def __init__(self) -> None:
            self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
            self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
            self._kernel32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            self._kernel32.SetInformationJobObject.restype = wintypes.BOOL
            self._kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            self._kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
            self._kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            self._kernel32.TerminateJobObject.restype = wintypes.BOOL
            self._kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self._kernel32.OpenProcess.restype = wintypes.HANDLE
            self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            self._kernel32.CloseHandle.restype = wintypes.BOOL

            self._job = self._kernel32.CreateJobObjectW(None, None)
            if not self._job:
                raise OSError(ctypes.get_last_error(), "CreateJobObjectW failed")
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self._kernel32.SetInformationJobObject(
                self._job,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                error = ctypes.get_last_error()
                self.close()
                raise OSError(error, "SetInformationJobObject failed")
            self.assigned = False

        @classmethod
        def try_create(cls) -> _WindowsJob | None:
            try:
                return cls()
            except OSError:
                return None

        def assign(self, pid: int) -> bool:
            if not self._job:
                return False
            process_handle = self._kernel32.OpenProcess(0x0101, False, pid)
            if not process_handle:
                return False
            try:
                self.assigned = bool(
                    self._kernel32.AssignProcessToJobObject(self._job, process_handle)
                )
            finally:
                self._kernel32.CloseHandle(process_handle)
            return self.assigned

        def terminate(self) -> None:
            if self._job:
                self._kernel32.TerminateJobObject(self._job, 1)

        def close(self) -> None:
            if getattr(self, "_job", None):
                self._kernel32.CloseHandle(self._job)
                self._job = None

else:  # pragma: no cover - the product targets Windows; this keeps imports portable
    _WindowsJob = None  # type: ignore[assignment,misc]
