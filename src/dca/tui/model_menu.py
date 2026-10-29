"""Keyboard model picker for configured, non-secret profiles."""

from __future__ import annotations

from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container
from textual.screen import ModalScreen
from textual.widgets import OptionList, Static
from textual.widgets.option_list import Option


class ModelMenuScreen(ModalScreen[str | None]):
    """Choose a persisted profile, or open the settings screen."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    CSS = """
    #model-menu-dialog {
        width: 78;
        height: auto;
        max-height: 80%;
        padding: 1 2;
        border: thick $accent;
        background: $surface;
    }
    #model-menu-title {
        text-style: bold;
        padding-bottom: 1;
    }
    #model-menu-hint {
        color: $text-muted;
        padding-bottom: 1;
    }
    #model-options {
        height: auto;
        max-height: 20;
    }
    """

    def __init__(self, entries: list[dict[str, Any]], current: str = "") -> None:
        super().__init__()
        self.entries = entries
        self.current = current

    def compose(self) -> ComposeResult:
        options: list[Option] = []
        for entry in self.entries:
            name = str(entry.get("name", ""))
            if not name:
                continue
            marker = "●" if entry.get("current") or entry.get("active") else " "
            provider = str(entry.get("provider", ""))
            provider_label = str(entry.get("provider_label", provider))
            model_name = str(entry.get("model_name", ""))
            key_state = "configured (unverified)" if entry.get("has_api_key") else "unconfigured"
            options.append(
                Option(
                    f"{marker} {name}  {provider_label}:{model_name}  [{key_state}]",
                    id=name,
                )
            )
        options.append(Option("Open model settings…", id="__settings__"))
        with Container(id="model-menu-dialog"):
            yield Static("Select model", id="model-menu-title")
            yield Static(
                "Enter select · Esc cancel · current model marked ●",
                id="model-menu-hint",
            )
            yield OptionList(*options, id="model-options", markup=False)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        selected = event.option.id
        self.dismiss(str(selected) if selected is not None else None)

    def action_cancel(self) -> None:
        self.dismiss(None)


__all__ = ["ModelMenuScreen"]
