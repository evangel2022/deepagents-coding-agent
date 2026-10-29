"""CLI entry point.

The CLI only talks to the Session layer (ARCHITECTURE.md R6).  It renders
events, collects the final result, and maps the session status to an exit code.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from dca import __version__
from dca.cli.approval import ConsoleApprovalHandler
from dca.cli.render import EventRenderer
from dca.config import (
    DEFAULT_APPROVAL_TIMEOUT_S,
    DEFAULT_COMMAND_TIMEOUT_S,
    DEFAULT_MAX_STEPS,
    DEFAULT_SESSION_TIMEOUT_S,
    DEFAULT_TEST_TIMEOUT_S,
    SECURITY_BANNER,
    SecurityLevel,
)
from dca.diagnostics import default_workspace, run_doctor
from dca.errors import EXIT_FAILURE, DcaError
from dca.session import (
    SessionConfig,
    SessionResult,
    SessionService,
    TaskSessionManager,
    TurnStatus,
    open_workspace,
)
from dca.workflow import (
    CodeChangeWorkflow,
    SessionAgentRunner,
    WorkflowOptions,
    WorkflowProgress,
    WorkflowStatus,
    commands_from_argv,
)

EXIT_CANCELLED = 130


def _configure_stdio() -> None:
    """Make Chinese output readable when stdout/stderr are pipes on Windows."""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(OSError, ValueError):
            reconfigure(encoding="utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dca",
        description="DeepAgents coding CLI — approval-only minimal execution kernel",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="提交一条编程任务")
    run.add_argument("task", nargs="*", help="任务文本（与 --task-file 二选一）")
    run.add_argument("--task-file", type=Path, help="从 UTF-8 文件读取任务")
    run.add_argument("--cwd", type=Path, default=None, help="工作区根目录（默认当前目录）")
    run.add_argument("--model", default=None, help="模型标识，如 anthropic:claude-sonnet-4-5")
    run.add_argument(
        "--security-level",
        choices=[level.value for level in SecurityLevel],
        default=SecurityLevel.L1.value,
        help="安全等级；v1 只实现 L1 strict-approval",
    )
    run.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS, help="最大模型步数")
    run.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_SESSION_TIMEOUT_S,
        help="会话超时秒数（看门狗；不中断已发出的模型请求）",
    )
    run.add_argument(
        "--approval-timeout",
        type=float,
        default=DEFAULT_APPROVAL_TIMEOUT_S,
        help="单次审批等待秒数，超时视为拒绝",
    )
    run.add_argument(
        "--command-timeout",
        type=float,
        default=DEFAULT_COMMAND_TIMEOUT_S,
        help="命令默认超时秒数",
    )
    run.add_argument(
        "--test-timeout",
        type=float,
        default=DEFAULT_TEST_TIMEOUT_S,
        help="测试默认超时秒数",
    )
    run.add_argument("--read-only", action="store_true", help="禁止写文件与执行命令")
    run.add_argument(
        "--non-interactive",
        action="store_true",
        help="不询问审批；所有 ASK 一律拒绝（fail closed）",
    )
    run.add_argument("--quiet", action="store_true", help="不打印进度事件（仍打印结果）")
    run.add_argument(
        "--request-id",
        default=None,
        help="幂等请求 ID；相同 ID 的已完成 Turn 不会被重复执行",
    )

    change = sub.add_parser("change", help="受控修改 -> Diff 审查 -> 验证 -> 报告")
    change.add_argument("task", nargs="*", help="任务文本（与 --task-file 二选一）")
    change.add_argument("--task-file", type=Path, help="从 UTF-8 文件读取任务")
    change.add_argument("--cwd", type=Path, default=None, help="工作区根目录（默认当前目录）")
    change.add_argument("--model", default=None, help="模型标识，如 anthropic:claude-sonnet-4-5")
    change.add_argument(
        "--allow-file",
        action="append",
        default=[],
        help="本轮允许修改的文件（可重复；不传则由代码库上下文规划）",
    )
    change.add_argument(
        "--verify-command",
        action="append",
        default=[],
        help="显式验证命令（可重复；不传则只发现项目支持的 pytest 命令）",
    )
    change.add_argument(
        "--max-repairs",
        type=int,
        default=3,
        help="最多自动修复尝试轮数（0..3）",
    )
    change.add_argument(
        "--human-approved",
        action="store_true",
        help="确认高风险计划；否则高风险计划停在审批阶段",
    )
    change.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    change.add_argument("--timeout", type=float, default=DEFAULT_SESSION_TIMEOUT_S)
    change.add_argument("--approval-timeout", type=float, default=DEFAULT_APPROVAL_TIMEOUT_S)
    change.add_argument("--non-interactive", action="store_true")
    change.add_argument("--quiet", action="store_true")

    tui = sub.add_parser("tui", help="启动交互式 Textual TUI")
    tui.add_argument("--cwd", type=Path, default=None, help="工作区根目录（默认当前目录）")
    tui.add_argument("--model", default=None, help="模型标识；也可用 /model 选择已持久化 profile")
    tui.add_argument(
        "--allow-file",
        action="append",
        default=[],
        help="允许修改的文件（可重复；不传由代码库上下文规划）",
    )
    tui.add_argument("--max-repairs", type=int, default=1, help="自动修复上限 0..3")
    tui.add_argument("--max-steps", type=int, default=DEFAULT_MAX_STEPS)
    tui.add_argument("--timeout", type=float, default=DEFAULT_SESSION_TIMEOUT_S)
    tui.add_argument("--approval-timeout", type=float, default=DEFAULT_APPROVAL_TIMEOUT_S)
    tui.add_argument("--read-only", action="store_true", help="只读模式")

    resume = sub.add_parser("resume", help="恢复 interrupted Turn")
    resume.add_argument("turn_id", help="Turn ID")
    resume.add_argument("--cwd", type=Path, default=None, help="工作区根目录")
    resume.add_argument("--model", default=None, help="覆盖 Session 中记录的模型")
    resume.add_argument("--approval-timeout", type=float, default=DEFAULT_APPROVAL_TIMEOUT_S)
    resume.add_argument("--timeout", type=float, default=DEFAULT_SESSION_TIMEOUT_S)
    resume.add_argument("--non-interactive", action="store_true")
    resume.add_argument("--quiet", action="store_true")

    cancel = sub.add_parser("cancel", help="记录取消请求（跨进程 best-effort）")
    cancel.add_argument("turn_id", help="Turn ID")
    cancel.add_argument("--cwd", type=Path, default=None, help="工作区根目录")
    cancel.add_argument("--reason", default="user")

    session = sub.add_parser("session", help="查询持久化 Session")
    session_sub = session.add_subparsers(dest="session_command", required=True)
    session_list = session_sub.add_parser("list", help="列出 Session")
    session_list.add_argument("--cwd", type=Path, default=None)
    session_show = session_sub.add_parser("show", help="显示 Session 与 Turn")
    session_show.add_argument("session_id", help="Session ID")
    session_show.add_argument("--cwd", type=Path, default=None)
    session_recover = session_sub.add_parser("recover", help="把中断的 Turn 标记为 interrupted")
    session_recover.add_argument("session_id", help="Session ID")
    session_recover.add_argument("--cwd", type=Path, default=None)

    doctor = sub.add_parser("doctor", help="自检环境与依赖")
    doctor.add_argument("--cwd", type=Path, default=None, help="工作区根目录（默认当前目录）")
    doctor.add_argument("--model", default=None, help="模型标识（仅用于显示配置状态）")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    model: Any | None = None,
    approval_handler: Any | None = None,
) -> int:
    _configure_stdio()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "run":
            return _cmd_run(args, parser, model=model, approval_handler=approval_handler)
        if args.command == "change":
            return _cmd_change(args, parser, model=model, approval_handler=approval_handler)
        if args.command == "tui":
            return _cmd_tui(args, parser, model=model)
        if args.command == "resume":
            return _cmd_resume(args, parser, model=model, approval_handler=approval_handler)
        if args.command == "cancel":
            return _cmd_cancel(args)
        if args.command == "session":
            if args.session_command == "list":
                return _cmd_session_list(args)
            if args.session_command == "show":
                return _cmd_session_show(args)
            if args.session_command == "recover":
                return _cmd_session_recover(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        parser.error("未知命令")
    except SystemExit as exc:
        return int(exc.code or 0)


def _cmd_run(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    model: Any | None,
    approval_handler: Any | None,
) -> int:
    task = _read_task(args, parser)
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    if not cwd.exists() or not cwd.is_dir():
        parser.error(f"--cwd 不是存在的目录: {cwd}")
    if args.max_steps < 1:
        parser.error("--max-steps 必须 >= 1")
    for name, value in (
        ("--timeout", args.timeout),
        ("--approval-timeout", args.approval_timeout),
        ("--command-timeout", args.command_timeout),
        ("--test-timeout", args.test_timeout),
    ):
        if value <= 0:
            parser.error(f"{name} 必须 > 0")

    selected_model = model if model is not None else (args.model or None)
    if selected_model is None:
        env_model = os.environ.get("DCA_MODEL")
        selected_model = env_model if env_model else None
    if selected_model is None:
        parser.error("需要 --model 或环境变量 DCA_MODEL（真实模型调用未在无密钥环境中验证）")

    interactive = approval_handler is not None or (not args.non_interactive and sys.stdin.isatty())
    handler = approval_handler
    if handler is None and interactive:
        handler = ConsoleApprovalHandler()

    print(SECURITY_BANNER, file=sys.stderr)
    if not interactive and not args.non_interactive:
        print(
            "警告: stdin 不是 TTY，无法进行人工审批；需要审批的操作将被拒绝。",
            file=sys.stderr,
        )
    try:
        lifecycle = SessionService(cwd)
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    renderer = EventRenderer(quiet=args.quiet)
    config = SessionConfig(
        task=task,
        workspace_root=cwd,
        model=selected_model,
        security_level=SecurityLevel(args.security_level),
        max_steps=args.max_steps,
        session_timeout_s=args.timeout,
        approval_timeout_s=args.approval_timeout,
        command_timeout_s=args.command_timeout,
        test_timeout_s=args.test_timeout,
        read_only=args.read_only,
        interactive=interactive,
        approval_handler=handler,
        event_subscriber=renderer,
        lifecycle=lifecycle,
        request_id=args.request_id,
    )
    try:
        result = TaskSessionManager().run(config)
    except KeyboardInterrupt:
        print("已取消（Ctrl-C）。", file=sys.stderr)
        return EXIT_CANCELLED
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    _print_result(result)
    return result.exit_code


def _cmd_change(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    model: Any | None,
    approval_handler: Any | None,
) -> int:
    task = _read_task(args, parser)
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    if not cwd.exists() or not cwd.is_dir():
        parser.error(f"--cwd 不是存在的目录: {cwd}")
    if args.max_steps < 1:
        parser.error("--max-steps 必须 >= 1")
    if args.max_repairs < 0 or args.max_repairs > 3:
        parser.error("--max-repairs 必须在 0..3")
    if args.timeout <= 0 or args.approval_timeout <= 0:
        parser.error("--timeout/--approval-timeout 必须 > 0")
    selected_model = model if model is not None else (args.model or os.environ.get("DCA_MODEL"))
    if selected_model is None:
        parser.error("需要 --model 或环境变量 DCA_MODEL")
    interactive = approval_handler is not None or (not args.non_interactive and sys.stdin.isatty())
    handler = approval_handler
    if handler is None and interactive:
        handler = ConsoleApprovalHandler()
    try:
        verify_commands = commands_from_argv(args.verify_command) if args.verify_command else None
        workspace = open_workspace(cwd)
        base = SessionConfig(
            task=task,
            workspace_root=cwd,
            model=selected_model,
            max_steps=args.max_steps,
            session_timeout_s=args.timeout,
            approval_timeout_s=args.approval_timeout,
            interactive=interactive,
            approval_handler=handler,
            event_subscriber=EventRenderer(quiet=args.quiet),
            lifecycle=SessionService(cwd),
        )

        def progress(event: WorkflowProgress) -> None:
            if not args.quiet:
                print(
                    f"[workflow] {event.stage.value}: {event.message}",
                    file=sys.stderr,
                )

        workflow = CodeChangeWorkflow(workspace, SessionAgentRunner(base), progress=progress)
        report = workflow.run(
            task,
            WorkflowOptions(
                allowed_files=tuple(args.allow_file),
                verification_commands=verify_commands,
                max_repairs=args.max_repairs,
                human_approved=args.human_approved,
            ),
        )
    except KeyboardInterrupt:
        print("已取消（Ctrl-C）。", file=sys.stderr)
        return EXIT_CANCELLED
    except (DcaError, ValueError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return EXIT_FAILURE
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    if report.status is WorkflowStatus.CANCELLED:
        return EXIT_CANCELLED
    return 0 if report.passed else EXIT_FAILURE


def _cmd_tui(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    model: Any | None,
) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    if not cwd.exists() or not cwd.is_dir():
        parser.error(f"--cwd 不是存在的目录: {cwd}")
    if args.max_steps < 1:
        parser.error("--max-steps 必须 >= 1")
    if args.max_repairs < 0 or args.max_repairs > 3:
        parser.error("--max-repairs 必须在 0..3")
    if args.timeout <= 0 or args.approval_timeout <= 0:
        parser.error("--timeout/--approval-timeout 必须 > 0")
    explicit_model = model if model is not None else args.model
    try:
        from dca.model_config import (
            ModelConfigError,
            ModelConfigService,
            ModelConfigStore,
            select_startup_model,
            workspace_config_path,
        )
        from dca.tui.app import run_tui
        from dca.tui.controller import TuiController
        from dca.workspace_state import (
            WorkspaceConfigStore,
            WorkspaceManager,
            default_workspace_state_path,
        )

        launch_root = cwd
        state_path = default_workspace_state_path(launch_root)
        startup_note = ""
        selected_root = launch_root
        if args.cwd is None:
            try:
                persisted = WorkspaceConfigStore(state_path).load()
            except DcaError as exc:
                persisted = None
                startup_note = f"工作区配置读取失败: {exc.message}；请用 /workspace 重新选择"
            if persisted and persisted.default_workspace:
                try:
                    selected_root = open_workspace(Path(persisted.default_workspace)).root
                except DcaError as exc:
                    startup_note = (
                        f"上次工作区不可用: {persisted.default_workspace}: {exc.message}；"
                        "请用 /workspace 重新选择"
                    )
                    selected_root = launch_root
        workspace = open_workspace(selected_root)
        manager = WorkspaceManager(workspace, state_path=state_path)
        try:
            manager.save_current()
        except DcaError as exc:
            startup_note = (
                (startup_note + "; ") if startup_note else ""
            ) + f"工作区配置保存失败: {exc.message}"
        service = ModelConfigService(ModelConfigStore(workspace_config_path(workspace.root)))
        active_profile = ""
        selected_model: Any | None = explicit_model
        if explicit_model is None:
            try:
                startup = select_startup_model(
                    service,
                    explicit_model=None,
                    env_model=os.environ.get("DCA_MODEL"),
                )
                selected_model = startup.model
                active_profile = startup.profile_name
            except ModelConfigError as exc:
                startup_note = f"{exc.message}；使用 /settings 修复"
                selected_model = None
        controller = TuiController(
            workspace,
            selected_model,
            read_only=args.read_only,
            allowed_files=tuple(args.allow_file),
            max_repairs=args.max_repairs,
            max_steps=args.max_steps,
            session_timeout_s=args.timeout,
            approval_timeout_s=args.approval_timeout,
            model_config=service,
            active_profile=active_profile,
            startup_note=startup_note,
            workspace_manager=manager,
        )
        return run_tui(controller, approval_timeout_s=args.approval_timeout)
    except KeyboardInterrupt:
        print("已取消（Ctrl-C）。", file=sys.stderr)
        return EXIT_CANCELLED
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE


def _cmd_resume(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
    *,
    model: Any | None,
    approval_handler: Any | None,
) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    try:
        service = SessionService(cwd)
        session = service.get_session_by_turn(args.turn_id)
        service.load_session(session.session_id)
        turn = service.get_turn(args.turn_id)
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    if turn.status is not TurnStatus.INTERRUPTED:
        print(f"Turn {args.turn_id} 状态为 {turn.status.value}，不是 interrupted", file=sys.stderr)
        return EXIT_FAILURE
    selected_model = model if model is not None else (args.model or None)
    if selected_model is None:
        env_model = os.environ.get("DCA_MODEL")
        selected_model = env_model if env_model else None
    if selected_model is None and ":" in session.model_label:
        selected_model = session.model_label
    if selected_model is None:
        parser.error("恢复需要 --model 或 DCA_MODEL，或 Session 保存了 provider:model")

    interactive = approval_handler is not None or (not args.non_interactive and sys.stdin.isatty())
    handler = approval_handler
    if handler is None and interactive:
        handler = ConsoleApprovalHandler()
    print(SECURITY_BANNER, file=sys.stderr)
    try:
        result = TaskSessionManager().run(
            SessionConfig(
                task=turn.task,
                workspace_root=Path(session.workspace_root),
                model=selected_model,
                security_level=SecurityLevel(session.security_level),
                max_steps=int(session.config_snapshot.get("max_steps", DEFAULT_MAX_STEPS)),
                session_timeout_s=args.timeout,
                approval_timeout_s=args.approval_timeout,
                read_only=bool(session.config_snapshot.get("read_only", False)),
                interactive=interactive,
                approval_handler=handler,
                event_subscriber=EventRenderer(quiet=args.quiet),
                lifecycle=service,
                session_id=session.session_id,
                turn_id=turn.turn_id,
                resume=True,
            )
        )
    except KeyboardInterrupt:
        print("已取消（Ctrl-C）。", file=sys.stderr)
        return EXIT_CANCELLED
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    _print_result(result)
    return result.exit_code


def _cmd_cancel(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    try:
        service = SessionService(cwd)
        turn = service.get_turn(args.turn_id)
        if turn.status.terminal:
            print(f"Turn {args.turn_id} 已终止（{turn.status.value}），未记录取消请求")
            return 0
        service.request_cancel(args.turn_id, args.reason)
        if turn.status in {TurnStatus.QUEUED, TurnStatus.INTERRUPTED}:
            service.transition(
                args.turn_id,
                TurnStatus.CANCELLED,
                error_type="cancelled",
                error_message=args.reason,
            )
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    print(
        f"已记录取消请求: {args.turn_id} reason={args.reason}; "
        "运行中的进程会轮询该标记，不保证立即终止或撤销已完成的副作用。"
    )
    return 0


def _cmd_session_list(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    try:
        service = SessionService(cwd)
        sessions = service.list_sessions()
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"状态数据库: {service.state_path}")
    if not sessions:
        print("(无 Session)")
        return 0
    for session in sessions:
        turns = service.list_turns(session.session_id)
        print(
            f"{session.session_id}  {session.created_at}  {session.status.value}  "
            f"turns={len(turns)}  model={session.model_label}  cwd={session.workspace_root}"
        )
    return 0


def _cmd_session_show(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    try:
        service = SessionService(cwd)
        session = service.get_session(args.session_id)
        turns = service.list_turns(session.session_id)
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    print(f"Session: {session.session_id}")
    print(f"  workspace: {session.workspace_root}")
    print(f"  security: {session.security_level}")
    print(f"  model: {session.model_label}")
    print(f"  created: {session.created_at}")
    print(f"  updated: {session.updated_at}")
    print(f"  status: {session.status.value}")
    for turn in turns:
        print(
            f"  Turn {turn.turn_id} #{turn.ordinal}: {turn.status.value} "
            f"created={turn.created_at} updated={turn.updated_at}"
        )
        if turn.error_type:
            print(f"    error: {turn.error_type}: {turn.error_message}")
        if turn.checkpoint_id:
            print(f"    checkpoint: {turn.checkpoint_id} ({turn.checkpoint_path})")
        approvals = service.list_approvals(turn.turn_id)
        for approval in approvals:
            print(
                f"    approval {approval.approval_id}: {approval.status.value} "
                f"tool={approval.tool} call={approval.tool_call_id}"
            )
    return 0


def _cmd_session_recover(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else Path.cwd()
    try:
        service = SessionService(cwd)
        turns = service.recover_session(args.session_id)
    except DcaError as exc:
        print(f"错误: {exc.message}", file=sys.stderr)
        return EXIT_FAILURE
    if not turns:
        print("没有需要恢复的 Turn")
        return 0
    for turn in turns:
        print(f"{turn.turn_id}: {turn.status.value} ({turn.error_type or '-'})")
    print("恢复只把 Turn 标记为 interrupted；请用 `dca resume <turn-id>` 显式恢复 Agent。")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd) if args.cwd is not None else default_workspace()
    configured = bool(args.model or os.environ.get("DCA_MODEL"))
    report = run_doctor(cwd, model_configured=configured)
    print("\n".join(report.lines))
    return 0 if report.ok else EXIT_FAILURE


def _read_task(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str:
    positional = " ".join(args.task).strip()
    if args.task_file is not None and positional:
        parser.error("任务文本与 --task-file 不能同时使用")
    if args.task_file is not None:
        try:
            text: str = str(args.task_file.read_text(encoding="utf-8")).strip()
        except OSError as exc:
            parser.error(f"无法读取 --task-file: {exc}")
        except UnicodeDecodeError as exc:
            parser.error(f"--task-file 不是 UTF-8: {exc}")
        if not text:
            parser.error("--task-file 内容为空")
        return text
    if not positional:
        parser.error('缺少任务文本：dca run "<task>" 或 --task-file <path>')
    return positional


def _print_result(result: SessionResult) -> None:
    print("")
    print("=" * 72)
    print(f"会话: {result.session_id}")
    if result.turn_id:
        print(f"Turn: {result.turn_id}")
    print(f"状态: {result.status.value}")
    print(f"模型: {result.model_label}")
    if result.checkpoint_id:
        print(f"Checkpoint: {result.checkpoint_id}")
    if result.final_message:
        print("")
        print(result.final_message)

    print("")
    print("文件变更摘要:")
    if not result.changes:
        print("  (无)")
    else:
        for index, change in enumerate(result.changes):
            marker = "A" if change.created else "M"
            print(f"  {marker} {change.path} (+{change.added_lines}/-{change.removed_lines})")
            if change.diff:
                print("")
                print(f"--- diff {index + 1}: {change.path} ---")
                print(change.diff)

    print("")
    print("测试结果:")
    if not result.tests:
        print("  (未运行测试)")
    else:
        for test in result.tests:
            summary = test.summary
            if summary is None:
                print(
                    f"  {test.command_id}: exit={test.exit_code} parser={test.parser} "
                    "(未能解析，未编造计数)"
                )
            else:
                print(
                    f"  {test.command_id}: exit={test.exit_code} "
                    f"passed={summary.get('passed')} failed={summary.get('failed')} "
                    f"skipped={summary.get('skipped')} errors={summary.get('errors')}"
                )
                failed = summary.get("failed_tests") or []
                for name in failed:
                    print(f"    FAILED {name}")

    print("")
    print(f"拒绝的操作: {result.denials}")
    if result.error:
        print(f"错误: {result.error.get('error_type')}: {result.error.get('message')}")
    if result.audit_degraded:
        print("警告: 审计日志降级，无法完整复盘。")
    if result.audit_path:
        print(f"审计日志: {result.audit_path}")
    print(f"退出码: {result.exit_code}")
    print("=" * 72)


if __name__ == "__main__":
    raise SystemExit(main())
