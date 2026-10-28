"""Task 012 live local-provider acceptance.

Uses a real OpenAI-compatible HTTP server, real ChatOpenAI requests, real
Windows Credential Manager (Windows only), and the real Textual TUI headless
driver.  It does not contact any external provider.
"""

from __future__ import annotations

import json
import sys
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from textual.widgets import Input, Select

from dca.model_config import (
    ModelConfigService,
    ModelConfigStore,
    WindowsCredentialStore,
    select_startup_model,
    workspace_config_path,
)
from dca.services.workspace import WorkspaceService
from dca.tui.app import DcaTuiApp
from dca.tui.controller import TuiController
from dca.tui.settings import SettingsScreen

pytestmark = pytest.mark.windows_only


class _OpenAIHandler(BaseHTTPRequestHandler):
    requests: list[dict[str, object]] = []

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {}
        model = str(body.get("model", ""))
        stream = bool(body.get("stream"))
        self.requests.append(
            {
                "path": self.path,
                "model": model,
                "stream": stream,
                "has_authorization": bool(self.headers.get("Authorization")),
            }
        )
        if stream:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            for text in ("LOCAL-", "STREAM-REPLY"):
                payload = {
                    "id": "chatcmpl-local",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": text},
                            "finish_reason": None,
                        }
                    ],
                }
                self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))
                self.wfile.flush()
            done = {
                "id": "chatcmpl-local",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {},
                        "finish_reason": "stop",
                    }
                ],
            }
            self.wfile.write(("data: " + json.dumps(done) + "\n\n").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return
        payload = {
            "id": "chatcmpl-local",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "LOCAL-REPLY"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def local_server():
    _OpenAIHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _OpenAIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, _OpenAIHandler.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fill_settings(screen: SettingsScreen, *, base_url: str, model: str, key: str) -> None:
    screen.query_one("#profile", Input).value = "default"
    screen.query_one("#provider", Select).value = "openai-compatible"
    screen.query_one("#base-url", Input).value = base_url
    screen.query_one("#model", Input).value = model
    screen.query_one("#api-key", Input).value = key


@pytest.mark.asyncio
async def test_task012_tui_settings_restart_live_local_provider(
    tmp_path: Path, local_server
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows Credential Manager test")
    server, requests = local_server
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    config_path = workspace_config_path(tmp_path)
    key = "dca-live-key-6f4c0b"
    credentials = WindowsCredentialStore()
    service = ModelConfigService(ModelConfigStore(config_path), credentials)
    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    controller = TuiController(
        WorkspaceService(tmp_path),
        None,
        allowed_files=("hello.txt",),
        max_repairs=0,
        model_config=service,
    )
    try:
        app = DcaTuiApp(controller)
        async with app.run_test() as pilot:
            composer = app.query_one("#composer")
            composer.focus()
            composer.text = "/settings"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app.screen, SettingsScreen)
            _fill_settings(app.screen, base_url=base_url, model="local-model-1", key=key)
            assert app.screen.query_one("#api-key", Input).password is True
            await pilot.click("#save")
            await pilot.pause()
            assert controller.active_profile == "default"
            composer.focus()
            composer.text = "/model test"
            await pilot.press("enter")
            for _ in range(60):
                await pilot.pause(0.05)
                if "连接成功" in "\n".join(app.query_one("#chat").transcript):
                    break
            assert "连接成功" in "\n".join(app.query_one("#chat").transcript)
            await pilot.press("escape")
            await pilot.pause()
            await pilot.press("ctrl+q")
            await pilot.pause()

        # A fresh process-like service/controller must recover profile + key.
        service2 = ModelConfigService(ModelConfigStore(config_path), WindowsCredentialStore())
        startup = select_startup_model(service2, explicit_model=None, env_model=None)
        assert startup.source == "persisted"
        assert startup.profile_name == "default"
        controller2 = TuiController(
            WorkspaceService(tmp_path),
            startup.model,
            allowed_files=("hello.txt",),
            max_repairs=0,
            model_config=service2,
            active_profile=startup.profile_name,
        )
        app2 = DcaTuiApp(controller2)
        async with app2.run_test() as pilot:
            composer = app2.query_one("#composer")
            composer.focus()
            composer.text = "/settings"
            await pilot.press("enter")
            await pilot.pause()
            assert isinstance(app2.screen, SettingsScreen)
            assert app2.screen.query_one("#api-key", Input).value == ""
            assert service2.snapshot()["profiles"]["default"]["has_api_key"] is True
            app2.screen.query_one("#model", Input).value = "local-model-2"
            await pilot.click("#save")
            await pilot.pause()
            assert controller2.model_label == "openai-compatible:local-model-2"
            composer.focus()
            composer.text = "/model test"
            await pilot.press("enter")
            for _ in range(60):
                await pilot.pause(0.05)
                if "连接成功" in "\n".join(app2.query_one("#chat").transcript):
                    break
            assert "连接成功" in "\n".join(app2.query_one("#chat").transcript)
            await pilot.press("escape")
            await pilot.pause()
            composer.focus()
            composer.text = "say hello"
            await pilot.press("enter")
            for _ in range(100):
                await pilot.pause(0.1)
                if len(requests) >= 3:
                    break
            transcript2 = "\n".join(app2.query_one("#chat").transcript)
            await pilot.press("ctrl+q")
            await pilot.pause()

        config_text = config_path.read_text(encoding="utf-8")
        assert key not in config_text
        assert key not in transcript2
        assert all(key not in str(item) for item in requests)
        for path in tmp_path.rglob("*"):
            if path.is_file():
                try:
                    content = path.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                assert key not in content, f"key leaked into {path}"
        assert any(item["model"] == "local-model-2" for item in requests)
        assert any(item["path"].endswith("/v1/chat/completions") for item in requests)
        assert all(item["has_authorization"] for item in requests)
    finally:
        with suppress(Exception):
            config = service.load()
            if config is not None:
                for profile in config.profiles.values():
                    if profile.credential_ref:
                        with suppress(Exception):
                            credentials.delete(profile.credential_ref)
        config_path.unlink(missing_ok=True)
