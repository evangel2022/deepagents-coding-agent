from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from tests.support import AllowAll, ScriptedModel
from textual.widgets import Button, Input, Select

from dca.model_config import (
    MemoryCredentialStore,
    ModelConfigService,
    ModelConfigStore,
    ModelProfile,
)
from dca.services.workspace import WorkspaceService
from dca.tui.app import DcaTuiApp, DiffScreen, StreamView
from dca.tui.approval import ApprovalScreen
from dca.tui.controller import TuiController
from dca.tui.events import TuiEvent, TuiEventKind
from dca.tui.model_menu import ModelMenuScreen
from dca.tui.settings import SettingsScreen
from dca.tui.workspace_menu import DirectoryBrowserScreen, WorkspaceScreen
from dca.workflow import WorkflowStatus


@pytest.mark.asyncio
async def test_tui_starts_and_quits(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        assert app.query_one("#chat")
        assert app.query_one("#composer")
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_command_help_and_status(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), "test:model", max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.text = "/help"
        await pilot.press("enter")
        await pilot.pause()
        assert any("/status" in item for item in app.query_one("#chat").transcript)
        composer.text = "/status"
        await pilot.press("enter")
        await pilot.pause()
        assert any("workspace:" in item for item in app.query_one("#chat").transcript)
        composer.focus()
        composer.text = "/quit"
        await pilot.press("enter")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_runs_real_workflow_with_scripted_model(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8"
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "tui-calc"\nversion = "0.1.0"\n\n'
        '[tool.pytest.ini_options]\npythonpath = ["."]\ntestpaths = ["tests"]\n'
        'addopts = "-p no:cacheprovider"\n',
        encoding="utf-8",
    )
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "calc.py",
                            "mode": "replace",
                            "old_string": "return a - b",
                            "new_string": "return a + b",
                        },
                        "id": "tui-edit",
                    }
                ],
            ),
            AIMessage(content="fixed"),
        ]
    )
    controller = TuiController(
        WorkspaceService(tmp_path),
        model,
        allowed_files=("calc.py",),
        max_repairs=0,
    )
    controller.set_approval_handler(AllowAll())
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "fix calculator"
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(120):
            await pilot.pause(0.05)
            if isinstance(app.screen, ApprovalScreen):
                await pilot.pause()
                with suppress(Exception):
                    await pilot.click("#allow")
            if controller.last_report is not None:
                break
        assert controller.last_report is not None
        assert controller.last_report.passed is True
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "fixed" in transcript
        assert "completed" in transcript.lower()
        assert "analyzing task" in transcript
        assert "edit_file" in transcript
        assert "verification" in transcript
        assert "diff" in transcript.lower()

        composer.focus()
        composer.text = "/review"
        await pilot.press("enter")
        await pilot.pause()
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "review blocking=false" in transcript
        composer.text = "/diff"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, DiffScreen)
        assert "return a + b" in app.screen.query_one("#diff-text").text
        await pilot.press("escape")
        await pilot.pause()
        composer.text = "/clear"
        await pilot.press("enter")
        await pilot.pause()
        assert not any("fixed" in item for item in app.query_one("#chat").transcript)
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_approval_denial_does_not_write(tmp_path: Path) -> None:
    target = tmp_path / "hello.txt"
    target.write_text("original\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "replace",
                            "old_string": "original",
                            "new_string": "mutated",
                        },
                        "id": "tui-denied",
                    }
                ],
            ),
            AIMessage(content="done"),
        ]
    )
    controller = TuiController(
        WorkspaceService(tmp_path),
        model,
        allowed_files=("hello.txt",),
        max_repairs=0,
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "change hello"
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause(0.05)
            if isinstance(app.screen, ApprovalScreen):
                await pilot.pause()
                details = str(app.screen.query_one("#approval-details").render())
                assert "hello.txt" in details
                assert "edit_file" in details
                with suppress(Exception):
                    await pilot.click("#deny")
            if controller.last_report is not None:
                break
        assert controller.last_report is not None
        assert controller.last_report.passed is False
        assert target.read_text(encoding="utf-8") == "original\n"
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_accepts_multiline_chinese_without_model(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), None, max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "修复中文输入\n第二行"
        await pilot.press("enter")
        await pilot.pause()
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "修复中文输入" in transcript
        assert "第二行" in transcript
        assert "missing_model" in transcript or "模型未配置" in transcript
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_cancel_reaches_real_session(tmp_path: Path) -> None:
    target = tmp_path / "hello.txt"
    target.write_text("original\n", encoding="utf-8")
    model = ScriptedModel(
        delay_s=2.0,
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "edit_file",
                        "args": {
                            "path": "hello.txt",
                            "mode": "replace",
                            "old_string": "original",
                            "new_string": "mutated",
                        },
                        "id": "cancel-edit",
                    }
                ],
            ),
            AIMessage(content="done"),
        ],
    )
    controller = TuiController(
        WorkspaceService(tmp_path),
        model,
        allowed_files=("hello.txt",),
        max_repairs=0,
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "change hello"
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause(0.05)
            if controller.events.turn_id:
                break
        assert controller.events.turn_id
        await pilot.press("ctrl+c")
        for _ in range(100):
            await pilot.pause(0.05)
            if controller.last_report is not None:
                break
        assert controller.last_report is not None
        assert controller.last_report.status is WorkflowStatus.CANCELLED
        assert target.read_text(encoding="utf-8") == "original\n"
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_long_output_keeps_ui_responsive(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), None, max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        app._handle_tui_event(TuiEvent(TuiEventKind.ASSISTANT_MESSAGE, "line of output\n" * 5000))
        app._handle_tui_event(TuiEvent(TuiEventKind.TOOL_FAILED, "run_command: exit 7"))
        await pilot.pause()
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/status"
        await pilot.press("enter")
        await pilot.pause()
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "exit 7" in transcript
        assert "workspace:" in transcript
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app.is_running
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_stream_delta_then_final_does_not_duplicate(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), None, max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        app._handle_tui_event(TuiEvent(TuiEventKind.ASSISTANT_DELTA, "Hel"))
        app._handle_tui_event(TuiEvent(TuiEventKind.ASSISTANT_DELTA, "lo"))
        await pilot.pause()
        stream = app.query_one("#stream", StreamView)
        assert stream._buffer == "Hello"
        assert stream.size.width > 40
        assert stream.has_class("streaming")
        app._handle_tui_event(TuiEvent(TuiEventKind.ASSISTANT_MESSAGE, "Hello"))
        await pilot.pause()
        transcript = app.query_one("#chat").transcript
        assert transcript[-1] == "assistant: Hello"
        assert sum(item == "assistant: Hello" for item in transcript) == 1
        assert not stream.has_class("streaming")
        assert stream._buffer == ""
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_stream_callback_gets_provider_chunk(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    model = ScriptedModel(responses=[AIMessageChunk(content="streamed")])
    controller = TuiController(
        WorkspaceService(tmp_path), model, allowed_files=("hello.txt",), max_repairs=0
    )
    events = []
    controller.set_event_handler(events.append)
    controller.set_approval_handler(AllowAll())
    report = await asyncio.to_thread(controller.run_task, "summarize")
    assert report is not None
    assert any(event.kind is TuiEventKind.ASSISTANT_DELTA for event in events)


@pytest.mark.asyncio
async def test_tui_agent_reply_comes_from_model_graph(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    marker = "MODEL-REPLY-6c1f0b"
    model = ScriptedModel(responses=[AIMessage(content=marker)])
    controller = TuiController(
        WorkspaceService(tmp_path), model, allowed_files=("hello.txt",), max_repairs=0
    )
    controller.set_approval_handler(AllowAll())
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "reply test"
        await pilot.press("enter")
        for _ in range(80):
            await pilot.pause(0.05)
            if any(marker in item for item in app.query_one("#chat").transcript):
                break
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert marker in transcript
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_tool_failure_displays_real_error(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    model = ScriptedModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "read_file",
                        "args": {"path": "missing.txt"},
                        "id": "missing-read",
                    }
                ],
            ),
            AIMessage(content="could not read"),
        ]
    )
    controller = TuiController(
        WorkspaceService(tmp_path), model, allowed_files=("hello.txt",), max_repairs=0
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "read missing"
        await pilot.press("enter")
        for _ in range(80):
            await pilot.pause(0.05)
            transcript = "\n".join(app.query_one("#chat").transcript)
            if "missing.txt" in transcript and "error" in transcript.lower():
                break
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "missing.txt" in transcript
        assert "failed" in transcript.lower() or "error" in transcript.lower()
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_settings_save_persists_without_secret(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    credentials = MemoryCredentialStore()
    service = ModelConfigService(
        ModelConfigStore(config_path),
        credentials,
        model_factory=lambda _resolved: ScriptedModel(
            responses=[AIMessage(content="settings model")]
        ),
    )
    controller = TuiController(
        WorkspaceService(tmp_path),
        None,
        max_repairs=0,
        model_config=service,
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/settings"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        app.screen.query_one("#profile", Input).value = "dev"
        app.screen.query_one("#model", Input).value = "gpt-test"
        app.screen.query_one("#base-url", Input).value = "https://example.invalid/v1"
        app.screen.query_one("#api-key", Input).value = "sk-test-not-real"
        app.screen.query_one("#temperature", Input).value = "0.2"
        app.screen.query_one("#timeout", Input).value = "30"
        await pilot.click("#save")
        await pilot.pause()
        assert "sk-test-not-real" not in config_path.read_text(encoding="utf-8")
        saved = config_path.read_text(encoding="utf-8")
        assert '"provider": "openai"' in saved
        assert "credential_ref" in saved
        assert controller.active_profile == "dev"
        assert controller.model is not None
        assert controller.model_label == "openai:gpt-test"
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_settings_cancel_does_not_change_config(tmp_path: Path) -> None:
    config_path = tmp_path / "config.json"
    service = ModelConfigService(
        ModelConfigStore(config_path),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: ScriptedModel(responses=[AIMessage(content="x")]),
    )
    service.save_profile(
        ModelProfile(name="default", provider="openai", model_name="gpt-before"),
        api_key="key-before",
    )
    before = config_path.read_text(encoding="utf-8")
    controller = TuiController(
        WorkspaceService(tmp_path),
        None,
        max_repairs=0,
        model_config=service,
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/settings"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        app.screen.query_one("#model", Input).value = "gpt-after"
        await pilot.click("#cancel")
        await pilot.pause()
        assert config_path.read_text(encoding="utf-8") == before
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_model_test_uses_real_config_path(tmp_path: Path) -> None:
    class FakeModel:
        def invoke(self, prompt: str) -> object:
            assert prompt
            return type("Reply", (), {"content": "OK"})()

    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: FakeModel(),
    )
    service.save_profile(
        ModelProfile(name="default", provider="openai", model_name="m"),
        api_key="secret",
    )
    controller = TuiController(
        WorkspaceService(tmp_path), None, max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/model test"
        await pilot.press("enter")
        for _ in range(50):
            await pilot.pause(0.05)
            if "连接成功" in "\n".join(app.query_one("#chat").transcript):
                break
        assert "连接成功" in "\n".join(app.query_one("#chat").transcript)
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_settings_reset_requires_confirmation(tmp_path: Path) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: ScriptedModel(responses=[AIMessage(content="x")]),
    )
    profile = service.save_profile(
        ModelProfile(name="default", provider="openai", model_name="m"),
        api_key="secret",
    )
    controller = TuiController(
        WorkspaceService(tmp_path), None, max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/settings"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        await pilot.click("#reset")
        await pilot.pause(0.2)
        assert service.get_profile("default").credential_ref == profile.credential_ref
        await pilot.click("#reset")
        await pilot.pause(0.2)
        assert service.get_profile("default").credential_ref == ""
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_settings_write_failure_is_shown_without_key(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    service = ModelConfigService(ModelConfigStore(blocked / "config.json"), MemoryCredentialStore())
    controller = TuiController(
        WorkspaceService(tmp_path), None, max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/settings"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        screen = app.screen
        screen.query_one("#model", Input).value = "m"
        screen.query_one("#api-key", Input).value = "sk-must-not-leak"
        await pilot.click("#save")
        await pilot.pause()
        status = str(screen.query_one("#settings-status").render())
        assert "config_write_failed" in status
        assert "DCA_CONFIG_HOME" in status
        assert "sk-must-not-leak" not in status
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_allow_adds_new_write_target(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), None, max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/allow binary_search.py"
        await pilot.press("enter")
        await pilot.pause()
        assert controller.allowed_files == ("binary_search.py",)
        composer.text = "/status"
        await pilot.press("enter")
        await pilot.pause()
        assert "binary_search.py" in "\n".join(app.query_one("#chat").transcript)
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_workspace_menu_cancel_and_switch(tmp_path: Path) -> None:
    a = tmp_path / "Project A 中文"
    b = tmp_path / "Project B with spaces"
    a.mkdir()
    b.mkdir()
    (a / "a.txt").write_text("A\n", encoding="utf-8")
    (b / "b.txt").write_text("B\n", encoding="utf-8")
    controller = TuiController(WorkspaceService(a), "test:model", max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/workspace"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, WorkspaceScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert controller.workspace.root == a.resolve()
        composer.text = "/workspace"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, WorkspaceScreen)
        app.screen.query_one("#workspace-path", Input).value = str(b)
        app.screen.query_one("#switch", Button).press()
        await pilot.pause()
        assert controller.workspace.root == b.resolve()
        assert (b / "b.txt").read_text(encoding="utf-8") == "B\n"
        assert (a / "a.txt").exists()
        composer.text = "/workspace"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, WorkspaceScreen)
        app.screen.query_one("#browse", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, DirectoryBrowserScreen)
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_team_command_tracks_real_subtask(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    controller = TuiController(
        WorkspaceService(tmp_path),
        ScriptedModel(responses=[AIMessage(content="research ok")]),
        max_repairs=0,
        max_steps=3,
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/team inspect hello"
        await pilot.press("enter")
        for _ in range(100):
            await pilot.pause(0.05)
            if controller.last_team is not None:
                break
        assert controller.last_team is not None
        assert controller.last_team.tasks[0].task_id == "research-1"
        assert controller.last_team.tasks[0].status.value == "succeeded"
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "[team]" in transcript
        composer.text = "/tasks"
        await pilot.press("enter")
        await pilot.pause()
        assert "research-1" in "\n".join(app.query_one("#chat").transcript)
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_slash_permissions_and_model(tmp_path: Path) -> None:
    controller = TuiController(WorkspaceService(tmp_path), "old:model", max_repairs=0)
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/permissions"
        await pilot.press("enter")
        composer.text = "/model new:model"
        await pilot.press("enter")
        await pilot.pause()
        transcript = "\n".join(app.query_one("#chat").transcript)
        assert "security_level=L1 strict-approval" in transcript
        assert "模型配置服务不可用" in transcript
        assert controller.model_label == "old:model"
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_settings_deepseek_defaults(tmp_path: Path) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: object(),
    )
    controller = TuiController(
        WorkspaceService(tmp_path), None, max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/settings"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        screen = app.screen
        screen.query_one("#provider", Select).value = "deepseek"
        await pilot.pause()
        assert screen.query_one("#base-url", Input).value == "https://api.deepseek.com"
        assert screen.query_one("#model", Input).value == "deepseek-flash"
        screen.query_one("#api-key", Input).value = "test-key"
        await pilot.click("#save")
        await pilot.pause()
        assert controller.model_label == "deepseek:deepseek-flash"
        assert service.load().profiles["default"].provider == "deepseek"
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_model_menu_cancel_does_not_switch(tmp_path: Path) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: object(),
    )
    service.save_profile(
        ModelProfile(name="ds", provider="deepseek", model_name="deepseek-flash"),
        api_key="test-key",
    )
    controller = TuiController(
        WorkspaceService(tmp_path), "old:model", max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/model"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ModelMenuScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ModelMenuScreen)
        assert controller.model_label == "old:model"
        assert controller.active_profile == ""
        await pilot.press("ctrl+q")
        await pilot.pause()


@pytest.mark.asyncio
async def test_tui_model_menu_switches_real_profile(tmp_path: Path) -> None:
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"),
        MemoryCredentialStore(),
        model_factory=lambda _resolved: object(),
    )
    service.save_profile(
        ModelProfile(
            name="deepseek-dev",
            provider="deepseek",
            model_name="deepseek-flash",
            base_url="",
            temperature=0.2,
        ),
        api_key="test-key",
    )
    service.save_profile(
        ModelProfile(
            name="other",
            provider="openai",
            model_name="gpt-test",
            base_url="https://example.invalid/v1",
        ),
        api_key="test-key",
        make_active=False,
    )
    controller = TuiController(
        WorkspaceService(tmp_path), "old:model", max_repairs=0, model_config=service
    )
    app = DcaTuiApp(controller)
    async with app.run_test() as pilot:
        composer = app.query_one("#composer")
        composer.focus()
        composer.text = "/model"
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ModelMenuScreen)
        await pilot.press("down", "enter")
        await pilot.pause()
        assert controller.active_profile == "other"
        assert controller.model_label == "openai:gpt-test"
        assert service.load().active_profile == "other"
        assert service.get_profile("deepseek-dev").model_name == "deepseek-flash"
        await pilot.press("ctrl+q")
        await pilot.pause()
