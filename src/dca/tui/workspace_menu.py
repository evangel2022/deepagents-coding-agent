"""Keyboard workspace picker and directory browser."""

from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from dca.tui.controller import TuiController


class DirectoryBrowserScreen(ModalScreen[Path | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, start: Path) -> None:
        super().__init__()
        self.current = start

    def compose(self) -> ComposeResult:
        with Container(id="directory-dialog"):
            yield Static("Choose a directory", id="directory-title")
            yield Static("", id="directory-path")
            yield OptionList(id="directory-options", markup=False)
            with Horizontal(id="directory-buttons"):
                yield Button("Choose this directory", variant="success", id="choose")
                yield Button("Cancel", id="cancel")

    def on_mount(self) -> None:
        self._load(self.current)

    def _load(self, path: Path) -> None:
        try:
            path = path.resolve(strict=True)
        except OSError as exc:
            self._status(f"无法访问目录: {path}: {exc}", error=True)
            return
        if not path.is_dir():
            self._status(f"不是目录: {path}", error=True)
            return
        try:
            entries = sorted(
                [item for item in path.iterdir() if item.is_dir()],
                key=lambda item: item.name.casefold(),
            )
        except OSError as exc:
            self._status(f"无法读取目录: {path}: {exc}", error=True)
            return
        self.current = path
        self.query_one("#directory-path", Static).update(str(path))
        options: list[Option] = []
        if path.parent != path:
            options.append(Option("..  (parent directory)", id="__parent__"))
        for item in entries[:500]:
            options.append(Option(item.name, id=str(item)))
        if len(entries) > 500:
            options.append(Option("... too many directories", id="__truncated__", disabled=True))
        self.query_one("#directory-options", OptionList).clear_options()
        self.query_one("#directory-options", OptionList).add_options(options)
        self.query_one("#directory-options", OptionList).focus()

    def _status(self, text: str, *, error: bool = False) -> None:
        widget = self.query_one("#directory-path", Static)
        widget.update(text)
        if error:
            widget.styles.color = "red"

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        option = event.option
        if option.id == "__parent__":
            self._load(self.current.parent)
        elif option.id and option.id != "__truncated__":
            self._load(Path(option.id))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
        elif event.button.id == "choose":
            self.dismiss(self.current)

    def action_cancel(self) -> None:
        self.dismiss(None)


class WorkspaceScreen(ModalScreen[str | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, controller: TuiController) -> None:
        super().__init__()
        self.controller = controller

    def compose(self) -> ComposeResult:
        current = str(self.controller.workspace.root)
        with Container(id="workspace-dialog"):
            yield Static("Workspace", id="workspace-title")
            yield Static(f"Current: {current}", id="workspace-current")
            yield Static("Path (absolute)", classes="settings-label")
            yield Input(value=current, id="workspace-path")
            yield Static("Recent workspaces", classes="settings-label")
            yield OptionList(
                *[
                    Option(entry["path"], id=entry["path"])
                    for entry in self.controller.workspace_entries()
                ],
                id="workspace-recent",
                markup=False,
            )
            yield Static("", id="workspace-status", markup=False)
            with Horizontal(id="workspace-buttons"):
                yield Button("Browse…", id="browse")
                yield Button("Validate", id="validate")
                yield Button("Switch", variant="success", id="switch")
                yield Button("New folder", id="new")
                yield Button("Cancel", id="cancel")

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if event.option.id:
            self.query_one("#workspace-path", Input).value = event.option.id

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        if button == "cancel":
            self.dismiss(None)
            return
        if button == "browse":
            start = Path(
                self.query_one("#workspace-path", Input).value or self.controller.workspace.root
            )
            self.app.push_screen(DirectoryBrowserScreen(start), self._browse_done)
            return
        path = self.query_one("#workspace-path", Input).value.strip()
        if not path:
            self._status("请输入绝对路径。", error=True)
            return
        if button == "validate":
            try:
                result = self.controller.validate_workspace(path)
            except Exception as exc:  # noqa: BLE001
                self._status(f"{type(exc).__name__}: {exc}", error=True)
            else:
                self._status(
                    f"OK root={result['root']} readable={result['readable']} "
                    f"writable={result['writable']} created={result['created']}"
                )
            return
        try:
            selected = self.controller.switch_workspace(path, create=button == "new")
        except Exception as exc:  # noqa: BLE001
            self._status(f"{type(exc).__name__}: {exc}", error=True)
            return
        self.dismiss(selected)

    def _browse_done(self, selected: Path | None) -> None:
        if selected is not None:
            self.query_one("#workspace-path", Input).value = str(selected)

    def _status(self, text: str, *, error: bool = False) -> None:
        widget = self.query_one("#workspace-status", Static)
        widget.update(text)
        if error:
            widget.styles.color = "red"

    def action_cancel(self) -> None:
        self.dismiss(None)


__all__ = ["DirectoryBrowserScreen", "WorkspaceScreen"]
