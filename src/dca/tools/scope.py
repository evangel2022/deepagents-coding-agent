"""Small protocol shared by the Tool Layer and workflow scope manager.

Keeping this protocol in the Tool Layer avoids a circular import between
``dca.tools`` and ``dca.workflow``.  The workflow implements it; the edit tool
calls it only when a workflow supplies one.
"""

from __future__ import annotations

from typing import Protocol


class WriteScope(Protocol):
    def assert_write_allowed(self, path: str) -> None:
        """Raise a PolicyDenied subclass if *path* is not allowed."""
