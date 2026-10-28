"""Thread-safe bridge from PermissionService to a Textual approval modal."""

from __future__ import annotations

import json
import threading
from contextlib import suppress
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from dca.services.permission import ApprovalRequest, ApprovalResponse


class ApprovalScreen(ModalScreen[ApprovalResponse]):
    BINDINGS = [Binding("escape", "deny", "Deny")]

    def __init__(self, request: ApprovalRequest) -> None:
        super().__init__()
        self.request = request

    def compose(self) -> ComposeResult:
        request = self.request
        lines = [
            f"Tool: {request.tool}",
            f"Risk: {request.risk}",
        ]
        if request.path:
            lines.append(f"Path: {request.path}")
        if request.argv:
            lines.append("Argv: " + json.dumps(list(request.argv), ensure_ascii=False))
        if request.cwd:
            lines.append(f"Cwd: {request.cwd}")
        lines.extend(["", request.details])
        with Container(id="approval-dialog"):
            yield Static("Approval required", id="approval-title", markup=False)
            yield Static("\n".join(lines), id="approval-details", markup=False)
            yield Static(
                "Approval is not an OS sandbox; approved commands can access host resources.",
                id="approval-warning",
                markup=False,
            )
            with Horizontal(id="approval-buttons"):
                yield Button("Allow", variant="success", id="allow")
                yield Button("Always", variant="primary", id="always")
                yield Button("Deny", variant="error", id="deny")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "allow":
            self.dismiss(ApprovalResponse(True, remember=False))
        elif button_id == "always":
            self.dismiss(ApprovalResponse(True, remember=True))
        else:
            self.dismiss(ApprovalResponse(False, reason="user_denied"))

    def action_deny(self) -> None:
        self.dismiss(ApprovalResponse(False, reason="user_denied"))


class TuiApprovalHandler:
    """ApprovalHandler implementation that waits for a modal in the UI thread."""

    def __init__(self, app: Any, timeout_s: float = 600.0) -> None:
        self.app = app
        self.timeout_s = timeout_s
        self._closed = False
        self._lock = threading.Lock()
        self._pending: tuple[threading.Event, dict[str, ApprovalResponse]] | None = None

    def close(self) -> None:
        self._closed = True
        self.cancel_pending()

    def cancel_pending(self) -> None:
        with self._lock:
            pending = self._pending
        if pending is not None:
            done, result = pending
            result["response"] = ApprovalResponse(False, reason="cancelled")
            done.set()
        self._dismiss_top()

    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        if self._closed:
            return ApprovalResponse(False, reason="ui_closed")
        result: dict[str, ApprovalResponse] = {}
        done = threading.Event()
        with self._lock:
            self._pending = (done, result)

        def complete(response: ApprovalResponse | None) -> None:
            result["response"] = response or ApprovalResponse(False, reason="ui_closed")
            done.set()

        def show() -> None:
            try:
                self.app.push_screen(ApprovalScreen(request), callback=complete)
            except Exception:
                complete(None)

        try:
            self.app.call_from_thread(show)
        except Exception:
            with self._lock:
                self._pending = None
            return ApprovalResponse(False, reason="ui_unavailable")
        if not done.wait(timeout=max(1.0, self.timeout_s)):
            with suppress(Exception):
                self.app.call_from_thread(self._dismiss_top)
            with self._lock:
                self._pending = None
            return ApprovalResponse(False, reason="approval_timeout")
        with self._lock:
            self._pending = None
        return result.get("response") or ApprovalResponse(False, reason="approval_unavailable")

    def _dismiss_top(self) -> None:
        with suppress(Exception):
            if isinstance(self.app.screen, ApprovalScreen):
                self.app.pop_screen()
