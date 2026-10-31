"""Textual TUI for the existing DCA workflow.

The UI is intentionally thin: ``TuiController`` calls the same
``CodeChangeWorkflow`` as the one-shot CLI.  Model work runs in a worker thread;
the Textual event loop only renders events and handles approval/input.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Any

from rich.markdown import Markdown as RichMarkdown
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Header, RichLog, Static, TextArea

from dca.errors import WorkspaceError
from dca.events.redact import redact_text
from dca.tui.approval import TuiApprovalHandler
from dca.tui.controller import TuiController
from dca.tui.events import TuiEvent, TuiEventKind
from dca.tui.model_menu import ModelMenuScreen
from dca.tui.settings import SettingsScreen
from dca.tui.task_monitor import TaskMonitorScreen
from dca.tui.workspace_menu import WorkspaceScreen

CSS = """
Screen {
    background: $surface;
    color: $text;
}

#chat {
    height: 1fr;
    border: round $primary;
    padding: 0 1;
    margin: 0 1;
    overflow-y: auto;
}

#status {
    height: 3;
    padding: 0 1;
    background: $panel;
    color: $text-muted;
}

#stream {
    display: none;
    height: auto;
    max-height: 12;
    margin: 0 1;
    padding: 0 1;
    border: round $accent;
    background: $surface;
    overflow-y: auto;
}

#stream.streaming {
    display: block;
}

#composer {
    height: 5;
    margin: 0 1 1 1;
    border: round $accent;
    background: $surface;
}

#approval-dialog {
    width: 78;
    height: auto;
    padding: 1 2;
    border: thick $warning;
    background: $surface;
}

#approval-title {
    text-style: bold;
    color: $warning;
}

#approval-details {
    height: auto;
    margin: 1 0;
}

#approval-warning {
    color: $text-muted;
}

#approval-buttons {
    height: auto;
    margin-top: 1;
}

#diff-dialog {
    width: 90%;
    height: 85%;
    padding: 1;
    border: thick $primary;
    background: $surface;
}

#diff-title {
    text-style: bold;
}

#diff-text {
    height: 1fr;
    margin: 1 0;
}

DiffScreen {
    align: center middle;
}

ApprovalScreen {
    align: center middle;
}

SettingsScreen {
    align: center middle;
}

WorkspaceScreen {
    align: center middle;
}

DirectoryBrowserScreen {
    align: center middle;
}

TaskMonitorScreen {
    align: center middle;
}

#task-monitor-dialog {
    width: 95%;
    height: 90%;
    padding: 1 2;
    border: thick $accent;
    background: $surface;
}

#task-monitor-title {
    text-style: bold;
    color: $accent;
}

#task-monitor-body {
    height: 1fr;
    margin: 1 0;
}

#monitor-summary {
    height: auto;
    min-height: 2;
    margin: 1 0;
}

#monitor-tasks {
    height: 12;
    margin-bottom: 1;
}

#monitor-detail,
#monitor-agents,
#monitor-resources {
    height: auto;
    min-height: 2;
    margin-bottom: 1;
}

#monitor-events {
    height: 8;
    border: round $primary;
}

#task-monitor-buttons {
    height: auto;
}

#settings-dialog {
    width: 90;
    height: 85%;
    padding: 1 2;
    border: thick $accent;
    background: $surface;
}

#settings-title {
    text-style: bold;
    color: $accent;
}

#settings-form {
    height: 1fr;
    margin: 1 0;
}

.settings-label {
    margin-top: 1;
    color: $text-muted;
}

#settings-status {
    height: auto;
    min-height: 2;
    margin: 1 0;
}

#settings-buttons {
    height: auto;
}

#workspace-dialog,
#directory-dialog {
    width: 86;
    height: auto;
    max-height: 90%;
    padding: 1 2;
    border: thick $accent;
    background: $surface;
}

#workspace-title,
#directory-title {
    text-style: bold;
    color: $accent;
}

#workspace-current,
#directory-path {
    color: $text-muted;
    margin: 0;
}

#workspace-recent,
#directory-options {
    height: 4;
    min-height: 3;
    margin: 0;
}

#workspace-buttons,
#directory-buttons {
    height: auto;
}

#workspace-status {
    height: 2;
    min-height: 2;
    margin: 0;
}
"""


class Composer(TextArea):
    """Multiline input: Enter submits, Shift+Enter/Ctrl+J inserts a newline."""

    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    async def _on_key(self, event: Any) -> None:
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.text))
            self.clear()
            return
        if event.key in {"shift+enter", "ctrl+j"}:
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        await super()._on_key(event)


class ChatLog(RichLog):
    def __init__(self) -> None:
        super().__init__(
            id="chat",
            highlight=True,
            markup=False,
            wrap=True,
            auto_scroll=True,
            max_lines=5000,
        )
        self.transcript: list[str] = []

    def clear(self) -> ChatLog:
        self.transcript.clear()
        super().clear()
        return self

    def user(self, text: str) -> None:
        self.transcript.append(f"user: {text}")
        self.write(Text(f"\n> {text}", style="bold cyan"))

    def assistant(self, text: str) -> None:
        self.transcript.append(f"assistant: {text}")
        self.write(Text("\nAgent", style="bold green"))
        try:
            self.write(RichMarkdown(text))
        except Exception:
            self.write(Text(text))

    def start_assistant_stream(self) -> None:
        self.transcript.append("assistant: ")
        self.write(Text("\nAgent (streaming)", style="bold green"))

    def assistant_delta(self, text: str) -> None:
        if self.transcript and self.transcript[-1].startswith("assistant: "):
            self.transcript[-1] += text
        else:
            self.transcript.append("assistant: " + text)

    def finish_streamed(self, text: str) -> None:
        if self.transcript and self.transcript[-1].startswith("assistant: "):
            self.transcript[-1] = f"assistant: {text}"
        else:
            self.transcript.append(f"assistant: {text}")
        try:
            self.write(RichMarkdown(text))
        except Exception:
            self.write(Text(text))
        self.write(Text("", style="dim"))

    def system(self, text: str, style: str = "dim") -> None:
        self.transcript.append(f"system: {text}")
        self.write(Text(text, style=style))

    def error(self, text: str) -> None:
        text = redact_text(text)
        self.transcript.append(f"error: {text}")
        self.write(Text(f"[error] {text}", style="bold red"))


class StatusBar(Static):
    def update_status(self, text: str) -> None:
        self.update(Text(text))


class StreamView(Static):
    """One live-rendered block for provider deltas.

    RichLog.write() creates a new line per call; writing every provider chunk
    there made CJK output wrap one or two characters per line.  Keep the
    accumulating text in one Static and repaint it as a whole.
    """

    def __init__(self) -> None:
        super().__init__("", id="stream", markup=False)
        self._buffer = ""

    def start(self) -> None:
        self._buffer = ""
        self.update("")
        self.add_class("streaming")

    def append(self, text: str) -> None:
        self._buffer += text
        self.update(Text(self._buffer))

    def finish(self) -> None:
        self._buffer = ""
        self.remove_class("streaming")
        self.update("")


class DiffScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "close", "Close")]

    def __init__(self, diff: str) -> None:
        super().__init__()
        self.diff = diff

    def compose(self) -> ComposeResult:
        with Container(id="diff-dialog"):
            yield Static("Actual workspace Diff", id="diff-title")
            yield TextArea(
                self.diff,
                id="diff-text",
                read_only=True,
                show_line_numbers=True,
                soft_wrap=True,
            )
            with Horizontal():
                yield Button("Close", id="diff-close")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "diff-close":
            self.dismiss(None)

    def action_close(self) -> None:
        self.dismiss(None)


class DcaTuiApp(App[None]):
    TITLE = "DCA · DeepAgents Coding Agent"
    CSS = CSS
    BINDINGS = [
        Binding("ctrl+c", "cancel_or_hint", "Cancel", priority=True),
        Binding("ctrl+q", "quit_request", "Quit", priority=True),
        Binding("ctrl+l", "clear_chat", "Clear"),
    ]

    def __init__(
        self,
        controller: TuiController,
        *,
        approval_timeout_s: float = 600.0,
    ) -> None:
        super().__init__()
        self.controller = controller
        self._busy = False
        self._task: asyncio.Task[Any] | None = None
        self._state = "idle"
        self._assistant_streamed = False
        self._approval_handler = TuiApprovalHandler(self, timeout_s=approval_timeout_s)
        self.controller.set_approval_handler(self._approval_handler)
        self.controller.set_event_handler(self._from_worker)

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield ChatLog()
        yield StreamView()
        yield StatusBar(id="status")
        yield Composer(
            id="composer",
            placeholder="输入任务，Enter 提交；Shift+Enter / Ctrl+J 换行；/help 查看命令",
        )
        yield Footer()

    def on_mount(self) -> None:
        self._write_welcome()
        self._update_status()
        self.query_one("#composer", Composer).focus()

    def _write_welcome(self) -> None:
        chat = self.query_one("#chat", ChatLog)
        chat.system("DCA interactive TUI")
        chat.system("工作区: " + str(self.controller.workspace.root))
        chat.system("模型: " + self.controller.model_label)
        if self.controller.startup_note:
            chat.system(
                "模型配置提示: " + redact_text(self.controller.startup_note),
                style="yellow",
            )
        if self.controller.workspace_config_error:
            chat.system(
                "工作区配置提示: " + redact_text(str(self.controller.workspace_config_error)),
                style="yellow",
            )
        try:
            recovery = self.controller.recovery_summary()
        except Exception as exc:  # noqa: BLE001
            chat.system(f"多 Agent 恢复读取失败: {type(exc).__name__}: {exc}", style="yellow")
        else:
            if not recovery.empty:
                chat.system(
                    "未完成任务恢复: "
                    f"plans={len(recovery.plans)} interrupted={len(recovery.interrupted)} "
                    f"needs_review={len(recovery.needs_review)} "
                    f"blocked={len(recovery.blocked)}",
                    style="yellow",
                )
                if recovery.workspace_missing:
                    chat.system(
                        "有历史任务的工作区不存在；未自动切换目录，请用 /workspace 处理。",
                        style="red",
                    )
        chat.system("输入 /help 查看命令；Enter 提交；Ctrl+C 取消当前任务。")

    def _from_worker(self, event: TuiEvent) -> None:
        try:
            self.call_from_thread(self._handle_tui_event, event)
        except Exception:
            # The UI may be shutting down; do not crash the worker thread.
            return

    def _handle_tui_event(self, event: TuiEvent) -> None:
        chat = self.query_one("#chat", ChatLog)
        if event.kind is TuiEventKind.STATUS:
            state = str(event.details.get("state") or event.text or "running")
            self._state = state
            self.controller.set_state(state)
            chat.system(f"[status] {event.text}")
        elif event.kind is TuiEventKind.TOOL_STARTED:
            chat.system(f"[tool] {event.text}", style="cyan")
        elif event.kind is TuiEventKind.TOOL_COMPLETED:
            chat.system(f"[tool] {event.text}", style="green")
        elif event.kind is TuiEventKind.TOOL_FAILED:
            chat.error(event.text)
        if (
            event.kind is TuiEventKind.APPROVAL_REQUIRED
            or event.kind is TuiEventKind.APPROVAL_RESOLVED
        ):
            chat.system(f"[approval] {event.text}", style="yellow")
        elif event.kind is TuiEventKind.DIFF:
            chat.system(f"[diff] {event.text}", style="magenta")
        elif event.kind is TuiEventKind.ASSISTANT_MESSAGE:
            if self._assistant_streamed:
                chat.finish_streamed(event.text)
                self.query_one("#stream", StreamView).finish()
            else:
                chat.assistant(event.text)
        elif event.kind is TuiEventKind.ASSISTANT_DELTA:
            if not self._assistant_streamed:
                self._assistant_streamed = True
                chat.start_assistant_stream()
                self.query_one("#stream", StreamView).start()
            chat.assistant_delta(event.text)
            self.query_one("#stream", StreamView).append(event.text)
        elif event.kind is TuiEventKind.TURN_COMPLETED:
            self._state = "completed"
            self.controller.set_state("completed")
            chat.system("[turn] completed", style="green")
        elif event.kind is TuiEventKind.TURN_CANCELLED:
            self._state = "cancelled"
            self.controller.set_state("cancelled")
            chat.system("[turn] cancelled", style="yellow")
        elif event.kind is TuiEventKind.TURN_FAILED:
            self._state = "failed"
            self.controller.set_state("failed")
            chat.error(f"turn failed: {event.text}")
        self._update_status()

    def _update_status(self) -> None:
        snapshot = self.controller.snapshot()
        session = snapshot.session_id
        line = (
            f" {snapshot.workspace}  |  session {session}  |  model {snapshot.model}  "
            f"|  {snapshot.state}  |  {snapshot.permission}  "
            "|  Enter send · Ctrl+J newline · Ctrl+C cancel · Ctrl+Q quit"
        )
        with suppress(Exception):
            self.query_one("#status", StatusBar).update_status(line)

    def on_composer_submitted(self, event: Composer.Submitted) -> None:
        text = event.text.strip()
        if not text:
            return
        if text.startswith("/"):
            self._handle_command(text)
            return
        if self._busy:
            self.query_one("#chat", ChatLog).error("任务正在执行；按 Ctrl+C 取消或等待完成。")
            return
        self.query_one("#chat", ChatLog).user(text)
        self._busy = True
        self._assistant_streamed = False
        self._state = "starting"
        self._update_status()
        self._task = asyncio.create_task(self._run_task(text))

    async def _run_task(self, text: str) -> None:
        try:
            report = await asyncio.to_thread(self.controller.run_task, text)
        except Exception as exc:  # noqa: BLE001 - show the actual failure
            self._state = "failed"
            self.query_one("#chat", ChatLog).error(f"{type(exc).__name__}: {redact_text(str(exc))}")
            if isinstance(exc, WorkspaceError) and exc.error_type == "empty_plan":
                self.query_one("#chat", ChatLog).system(
                    "空工作区/未选目标时，请先用 /allow <文件名>，"
                    "例如 /allow binary_search.py，然后重新提交任务。",
                    style="yellow",
                )
        else:
            self._state = report.status.value
            if report.unexecuted:
                self.query_one("#chat", ChatLog).system(
                    "unexecuted: " + "; ".join(report.unexecuted), style="yellow"
                )
            if report.approvals:
                self.query_one("#chat", ChatLog).system(
                    "approvals/scope: " + "; ".join(report.approvals), style="yellow"
                )
                if any("dirty target:" in item for item in report.approvals):
                    self.query_one("#chat", ChatLog).system(
                        "目标已有未提交修改。若要新建文件，先用 /allow <new-file>，"
                        "再重新提交任务；若要修改已有文件，请先合并/提交那些修改。",
                        style="yellow",
                    )
            if not report.passed:
                reasons = "; ".join(report.notes) or "no passing evidence"
                self.query_one("#chat", ChatLog).system(
                    f"workflow result: {report.status.value} ({reasons})",
                    style="yellow",
                )
        finally:
            self._busy = False
            if self._assistant_streamed:
                self.query_one("#stream", StreamView).finish()
            self._update_status()

    def _start_team(self, text: str) -> None:
        self.query_one("#chat", ChatLog).system(f"[team] {text}", style="bold cyan")
        self._busy = True
        self._state = "team_starting"
        self._update_status()
        self._task = asyncio.create_task(self._run_team(text))

    async def _run_team(self, text: str) -> None:
        try:
            report = await asyncio.to_thread(self.controller.run_team, text)
        except Exception as exc:  # noqa: BLE001
            self._state = "team_failed"
            self.query_one("#chat", ChatLog).error(
                f"team {type(exc).__name__}: {redact_text(str(exc))}"
            )
        else:
            self._state = "team_passed" if report.accepted else "team_failed"
            for task in report.tasks:
                self.query_one("#chat", ChatLog).system(
                    f"[team] {task.task_id} role={task.assigned_agent.value} "
                    f"status={task.status.value}"
                    + (f" error={redact_text(task.error)}" if task.error else ""),
                    style="green" if task.status.value == "succeeded" else "yellow",
                )
            self.query_one("#chat", ChatLog).system(
                f"team: {report.summary} accepted={report.accepted}", style="yellow"
            )
            if report.unverified:
                self.query_one("#chat", ChatLog).system(
                    "team unverified: " + "; ".join(report.unverified), style="yellow"
                )
        finally:
            self._busy = False
            self._update_status()

    def _handle_command(self, text: str) -> None:
        command, _, argument = text.partition(" ")
        argument = argument.strip()
        chat = self.query_one("#chat", ChatLog)
        if command == "/help":
            chat.system(
                "/help 帮助\n"
                "/status 会话/执行状态\n"
                "/clear 清空显示（不删除持久化 Session）\n"
                "/model [provider:model] 查看或切换模型\n"
                "/model test 测试当前持久化模型连接（真实网络请求）\n"
                "/settings 打开持久化模型设置面板\n"
                "/allow <path> 为本轮/后续任务增加一个明确允许写入的文件\n"
                "/workspace 查看/切换工作区（工作区绑定下一次任务）\n"
                "/team <task> 运行受控多 Agent 计划（Research/Coding/Test/Review）\n"
                "/tasks 查看最近多 Agent 任务状态\n"
                "/monitor 打开任务监控中心\n"
                "/review 用真实 DiffReviewer 审查最后一次修改\n"
                "/diff 查看实际 workspace Diff\n"
                "/permissions 查看当前真实权限策略\n"
                "/cancel 取消当前任务\n"
                "/quit 安全退出"
            )
        elif command == "/status":
            chat.system(self.controller.status_text())
        elif command == "/clear":
            chat.clear()
            chat.system("显示已清空；持久化 Session/审计未删除。")
        elif command == "/model":
            if argument == "test":
                self._test_model_connection()
            elif argument == "list":
                try:
                    entries = self.controller.model_entries()
                except Exception as exc:  # noqa: BLE001
                    chat.error(f"{type(exc).__name__}: {redact_text(str(exc))}")
                    return
                chat.system(f"当前模型: {self.controller.model_label}")
                if not entries:
                    chat.system("未配置模型；使用 /settings 配置 DeepSeek/OpenAI。")
                for entry in entries:
                    marker = "●" if entry.get("current") or entry.get("active") else " "
                    key_state = "已配置 key（未验证）" if entry.get("has_api_key") else "未配置 key"
                    chat.system(
                        f"{marker} {entry['name']}  "
                        f"{entry.get('provider_label', entry['provider'])}:"
                        f"{entry['model_name']}  [{key_state}]"
                    )
            elif argument:
                if self._busy:
                    chat.error("任务执行中不能切换模型。")
                else:
                    try:
                        selected = self.controller.select_model(argument)
                    except Exception as exc:  # noqa: BLE001
                        chat.error(f"{type(exc).__name__}: {redact_text(str(exc))}")
                    else:
                        chat.system(
                            f"模型已切换为 profile {selected}: {self.controller.model_label}"
                        )
            elif self._busy:
                chat.error("任务执行中不能切换模型。")
            else:
                try:
                    entries = self.controller.model_entries()
                except Exception as exc:  # noqa: BLE001
                    chat.error(f"{type(exc).__name__}: {redact_text(str(exc))}")
                    return
                self.push_screen(
                    ModelMenuScreen(entries, self.controller.active_profile),
                    self._model_menu_done,
                )
        elif command == "/settings":
            self._open_settings()
        elif command == "/review":
            review = self.controller.review_last()
            if review is None:
                chat.system("没有可审查的已完成 Diff。")
            else:
                chat.system(
                    "review "
                    f"blocking={str(review.blocking).lower()} "
                    f"findings={len(review.findings)}"
                )
                for finding in review.findings:
                    chat.system(
                        f"[{finding.severity.value}] {finding.rule} "
                        f"{finding.path}:{finding.line} {finding.message}"
                    )
        elif command == "/diff":
            self.push_screen(DiffScreen(self.controller.diff_text()))
        elif command == "/permissions":
            chat.system(self.controller.permissions())
        elif command == "/allow":
            current = ", ".join(self.controller.allowed_files) or "(none)"
            if not argument:
                chat.system(f"allowed files: {current}")
            elif self._busy:
                chat.error("任务执行中不能修改写入范围。")
            else:
                try:
                    relative = self.controller.add_allowed_file(argument)
                except Exception as exc:  # noqa: BLE001
                    chat.error(f"{type(exc).__name__}: {redact_text(str(exc))}")
                else:
                    chat.system(f"已允许写入: {relative}")
        elif command in {"/workspace", "/cwd"}:
            if self._busy:
                chat.error("任务执行中不能切换工作区；先取消或等待完成。")
            elif argument:
                try:
                    selected = self.controller.switch_workspace(argument)
                except Exception as exc:  # noqa: BLE001
                    chat.error(f"{type(exc).__name__}: {redact_text(str(exc))}")
                else:
                    chat.system(f"工作区已切换: {selected}", style="green")
                    self._update_status()
            else:
                self.push_screen(WorkspaceScreen(self.controller), self._workspace_done)
        elif command == "/team":
            if not argument:
                chat.error("用法: /team <task>；先用 /allow <file> 指定写入目标。")
            elif self._busy:
                chat.error("任务正在执行；先取消或等待完成。")
            else:
                self._start_team(argument)
        elif command == "/tasks":
            chat.system(self.controller.team_summary())
        elif command == "/monitor":
            self.push_screen(TaskMonitorScreen(self.controller))
        elif command == "/cancel":
            self.action_cancel_or_hint()
        elif command == "/quit":
            self.action_quit_request()
        else:
            chat.error(f"未知命令: {command}；输入 /help 查看命令。")
        self._update_status()

    def _open_settings(self) -> None:
        if self._busy:
            self.query_one("#chat", ChatLog).error("任务执行中不能修改模型设置；先取消或等待完成。")
            return
        service = self.controller.model_config
        if service is None:
            self.query_one("#chat", ChatLog).error("模型配置服务不可用。")
            return
        self.push_screen(
            SettingsScreen(service, self.controller.active_profile),
            self._settings_done,
        )

    def _settings_done(self, result: dict[str, Any] | None) -> None:
        if not result or result.get("action") != "save":
            return
        name = str(result.get("profile") or "")
        service = self.controller.model_config
        try:
            self.controller.apply_profile(name)
            if service is not None:
                service.set_active(name)
        except Exception as exc:  # noqa: BLE001
            self.query_one("#chat", ChatLog).error(
                "设置已保存但模型切换失败（旧模型保留）: "
                f"{redact_text(type(exc).__name__ + ': ' + str(exc))}"
            )
        else:
            self.query_one("#chat", ChatLog).system(
                f"设置已保存；活动模型: {self.controller.model_label}",
                style="green",
            )
        self._update_status()

    def _model_menu_done(self, selected: str | None) -> None:
        if not selected:
            return
        if selected == "__settings__":
            self._open_settings()
            return
        try:
            self.controller.select_model(selected)
        except Exception as exc:  # noqa: BLE001
            self.query_one("#chat", ChatLog).error(f"{type(exc).__name__}: {redact_text(str(exc))}")
        else:
            self.query_one("#chat", ChatLog).system(
                f"模型已切换: {self.controller.model_label}", style="green"
            )
        self._update_status()

    def _workspace_done(self, selected: str | None) -> None:
        if selected:
            self.query_one("#chat", ChatLog).system(f"工作区已切换: {selected}", style="green")
        self._update_status()

    def _test_model_connection(self) -> None:
        if self._busy:
            self.query_one("#chat", ChatLog).error("任务执行中不能测试模型。")
            return
        chat = self.query_one("#chat", ChatLog)
        chat.system("正在测试模型连接（真实网络请求）...", style="yellow")

        async def run() -> None:
            try:
                result = await asyncio.to_thread(self.controller.test_connection)
            except Exception as exc:  # noqa: BLE001
                chat.error(f"连接测试失败: {type(exc).__name__}: {redact_text(str(exc))}")
                return
            if result.get("ok"):
                chat.system(f"连接成功: {result.get('response', '')}", style="green")
            else:
                chat.error(f"连接失败 [{result.get('category')}]: {result.get('error')}")

        asyncio.create_task(run())

    def action_cancel_or_hint(self) -> None:
        if self._busy:
            self._approval_handler.cancel_pending()
            if self.controller.cancel():
                self._state = "cancelling"
                self.query_one("#chat", ChatLog).system(
                    "[cancel] 已向真实 Session 发送取消请求。", style="yellow"
                )
            else:
                self.query_one("#chat", ChatLog).error(
                    "当前没有可取消的 Turn（可能尚未启动或已结束）。"
                )
            self._update_status()
        else:
            self.query_one("#chat", ChatLog).system("当前空闲；Ctrl+Q 或 /quit 退出。", style="dim")

    def action_quit_request(self) -> None:
        if self._busy:
            self.query_one("#chat", ChatLog).error(
                "任务仍在运行；先按 Ctrl+C 取消，确认结束后再退出。"
            )
            return
        self._approval_handler.close()
        self.exit()

    def action_clear_chat(self) -> None:
        self.query_one("#chat", ChatLog).clear()
        self.query_one("#stream", StreamView).finish()
        self.query_one("#chat", ChatLog).system("显示已清空。")

    def on_unmount(self) -> None:
        self._approval_handler.close()
        if self._busy:
            self.controller.cancel()


def run_tui(controller: TuiController, *, approval_timeout_s: float = 600.0) -> int:
    app = DcaTuiApp(controller, approval_timeout_s=approval_timeout_s)
    app.run()
    return 0


__all__ = ["DcaTuiApp", "run_tui"]
