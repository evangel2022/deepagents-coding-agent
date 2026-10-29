"""Model settings modal: non-secret config plus credential reference."""

from __future__ import annotations

import asyncio
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Select, Static

from dca.errors import DcaError
from dca.events.redact import redact_text
from dca.model_config import (
    DEFAULT_PROFILE,
    PROVIDER_DEFAULT_BASE_URLS,
    PROVIDER_DEFAULT_MODELS,
    PROVIDER_LABELS,
    SUPPORTED_PROVIDERS,
    ModelConfigService,
    ModelProfile,
)


class SettingsScreen(ModalScreen[dict[str, Any]]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, service: ModelConfigService, profile_name: str = "") -> None:
        super().__init__()
        self.service = service
        self.profile_name = profile_name
        self._reset_pending = False

    def compose(self) -> ComposeResult:
        service = self.service
        try:
            config = service.load()
        except DcaError as exc:
            with Container(id="settings-dialog"):
                yield Static("无法读取模型配置", id="settings-title")
                yield Static(str(exc), id="settings-status", markup=False)
                yield Button("Close", id="cancel")
            return
        selected = self.profile_name or config.active_profile or DEFAULT_PROFILE
        profile = config.profiles.get(selected) or ModelProfile(
            name=selected, model_name="", provider="openai", timeout_s=120.0
        )
        with Container(id="settings-dialog"):
            yield Static("Model settings", id="settings-title")
            with VerticalScroll(id="settings-form"):
                yield Static("Profile name", classes="settings-label")
                yield Input(value=profile.name, id="profile")
                yield Static("Provider", classes="settings-label")
                yield Select(
                    [(PROVIDER_LABELS[name], name) for name in SUPPORTED_PROVIDERS],
                    value=profile.provider,
                    allow_blank=False,
                    id="provider",
                )
                yield Static("API Base URL (blank = provider default)", classes="settings-label")
                yield Input(value=profile.base_url, id="base-url")
                yield Static("Model ID", classes="settings-label")
                yield Input(value=profile.model_name, id="model")
                yield Static(
                    "API Key (blank = keep existing; never stored in config)",
                    classes="settings-label",
                )
                yield Input(
                    value="",
                    password=True,
                    placeholder="leave blank to keep the existing key",
                    id="api-key",
                )
                yield Static(
                    "Temperature (0..2, blank = provider default)", classes="settings-label"
                )
                yield Input(
                    value="" if profile.temperature is None else str(profile.temperature),
                    id="temperature",
                )
                yield Static(
                    "Max output tokens (blank = provider default)", classes="settings-label"
                )
                yield Input(
                    value=(
                        "" if profile.max_output_tokens is None else str(profile.max_output_tokens)
                    ),
                    id="max-tokens",
                )
                yield Static("Request timeout seconds", classes="settings-label")
                yield Input(value=str(profile.timeout_s), id="timeout")
            yield Static("", id="settings-status", markup=False)
            with Horizontal(id="settings-buttons"):
                yield Button("Save", variant="success", id="save")
                yield Button("Test", id="test")
                yield Button("Reset key", variant="warning", id="reset")
                yield Button("Cancel", id="cancel")

    def _values(self) -> ModelProfile:
        name = self.query_one("#profile", Input).value.strip()
        provider = str(self.query_one("#provider", Select).value)
        base_url = self.query_one("#base-url", Input).value.strip()
        model = self.query_one("#model", Input).value.strip()
        temperature_raw = self.query_one("#temperature", Input).value.strip()
        max_raw = self.query_one("#max-tokens", Input).value.strip()
        timeout_raw = self.query_one("#timeout", Input).value.strip()
        profile = ModelProfile(
            name=name,
            provider=provider,
            model_name=model,
            base_url=base_url,
            temperature=float(temperature_raw) if temperature_raw else None,
            max_output_tokens=int(max_raw) if max_raw else None,
            timeout_s=float(timeout_raw) if timeout_raw else 120.0,
        )
        profile.validate()
        return profile

    def _status(self, text: str, *, error: bool = False) -> None:
        self.query_one("#settings-status", Static).update(redact_text(text))
        if error:
            self.query_one("#settings-status", Static).styles.color = "red"

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "provider":
            return
        provider = str(event.value)
        base_input = self.query_one("#base-url", Input)
        model_input = self.query_one("#model", Input)
        default_url = PROVIDER_DEFAULT_BASE_URLS.get(provider, "")
        if default_url and not base_input.value.strip():
            base_input.value = default_url
        default_model = PROVIDER_DEFAULT_MODELS.get(provider, "")
        if default_model and not model_input.value.strip():
            model_input.value = default_model

    @staticmethod
    def _error_text(exc: BaseException) -> str:
        if isinstance(exc, DcaError):
            return f"{exc.error_type}: {exc.message}"
        return f"{type(exc).__name__}: {exc}"

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        if button in {"cancel"}:
            self.dismiss({"action": "cancel"})
            return
        try:
            profile = self._values()
        except (DcaError, ValueError) as exc:
            self._status(str(exc), error=True)
            return
        key = self.query_one("#api-key", Input).value
        if button == "save":
            try:
                updated = self.service.save_profile(profile, api_key=key or None, make_active=False)
            except Exception as exc:  # noqa: BLE001 - never render a Textual traceback with the key
                self._status(self._error_text(exc), error=True)
                return
            self.dismiss(
                {
                    "action": "save",
                    "profile": updated.name,
                    "has_api_key": bool(updated.credential_ref),
                }
            )
            return
        if button == "test":
            self._status("testing (real network request)...")
            try:
                result = await asyncio.to_thread(self.service.test_profile, profile, key or None)
            except Exception as exc:  # noqa: BLE001
                self._status(self._error_text(exc), error=True)
                return
            if result.get("ok"):
                self._status(f"OK: {result.get('response', '')}")
            else:
                self._status(
                    f"FAILED [{result.get('category')}]: {result.get('error')}",
                    error=True,
                )
            return
        if button == "reset":
            if not self._reset_pending:
                self._reset_pending = True
                self._status(
                    "Reset will delete the saved API key. Click Reset key again to confirm.",
                    error=True,
                )
                return
            try:
                self.service.clear_key(profile.name)
            except Exception as exc:  # noqa: BLE001
                self._status(self._error_text(exc), error=True)
                return
            self._status("API key removed from the OS credential store.")
            self._reset_pending = False

    def action_cancel(self) -> None:
        self.dismiss({"action": "cancel"})


__all__ = ["SettingsScreen"]
