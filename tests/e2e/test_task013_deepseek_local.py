"""Local HTTP test for the DeepSeek provider adapter.

This is a loopback OpenAI-compatible server, not the real DeepSeek service.
It proves request construction, auth header presence, and response parsing.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dca.model_config import (
    MemoryCredentialStore,
    ModelConfigService,
    ModelConfigStore,
    ModelProfile,
)


class _Handler(BaseHTTPRequestHandler):
    requests: list[dict[str, object]] = []

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        self.requests.append(
            {
                "path": self.path,
                "body": body,
                "has_authorization": bool(self.headers.get("Authorization")),
            }
        )
        model = str(body.get("model", ""))
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunk = {
                "id": "chatcmpl-deepseek-local",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "content": "LOCAL-OK"},
                        "finish_reason": "stop",
                    }
                ],
            }
            self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        payload = {
            "id": "chatcmpl-deepseek-local",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "LOCAL-OK"},
                    "finish_reason": "stop",
                }
            ],
        }
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def server():
    _Handler.requests = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd, _Handler.requests
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_deepseek_factory_and_connection_use_local_http(tmp_path: Path, server) -> None:
    httpd, requests = server
    key = "sk-deepseek-local-not-real"
    service = ModelConfigService(
        ModelConfigStore(tmp_path / "config.json"), MemoryCredentialStore()
    )
    profile = ModelProfile(
        name="deepseek",
        provider="deepseek",
        model_name="deepseek-flash",
        base_url=f"http://127.0.0.1:{httpd.server_port}",
        temperature=0.2,
        max_output_tokens=99,
    )
    result = service.test_profile(profile, key)
    assert result["ok"] is True, result
    assert result["response"] == "LOCAL-OK"
    assert requests
    request = requests[0]
    assert request["path"].endswith("/chat/completions")
    assert request["has_authorization"] is True
    assert request["body"]["model"] == "deepseek-flash"
    assert request["body"]["reasoning_effort"] == "none"
    assert request["body"]["max_tokens"] == 99
    assert key not in json.dumps(request)
