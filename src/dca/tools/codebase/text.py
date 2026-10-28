"""Small text helpers for WorkspaceService's line-numbered read output."""

from __future__ import annotations

import re

_LINE_PREFIX = re.compile(r"^\s*\d+\| ?")


def strip_line_numbers(content: str) -> list[str]:
    """Return raw lines from ``read_text`` line-numbered content.

    The existing read_file tool deliberately returns ``   12| text`` so a model
    can cite lines.  Codebase search/context want the source text itself, not
    that presentation prefix; line numbers are carried separately in results.
    """

    return [_LINE_PREFIX.sub("", line, count=1) for line in content.splitlines()]
