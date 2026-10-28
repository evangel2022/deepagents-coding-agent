"""Child process used by the approval-crash integration test.

It starts a real persistent Session, reaches a human approval, writes a marker
file, then blocks.  The parent kills this process while it is waiting.  The
checkpoint, Turn record, and pending approval are left on disk for recovery.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

# Running this file directly puts tests/helpers, not the repo root, on sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from langchain_core.messages import AIMessage
from tests.support import ScriptedModel

from dca.services.permission import ApprovalRequest, ApprovalResponse
from dca.session import SessionConfig, SessionService, TaskSessionManager


class BlockingApproval:
    def __init__(self, marker: Path) -> None:
        self.marker = marker

    def decide(self, request: ApprovalRequest) -> ApprovalResponse:
        self.marker.write_text(f"{request.tool_call_id}\n{request.args_hash}\n", encoding="utf-8")
        while True:
            time.sleep(0.5)


def main() -> int:
    workspace = Path(sys.argv[1])
    marker = Path(sys.argv[2])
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
                            "old_string": "world",
                            "new_string": "after-crash",
                        },
                        "id": "crash-edit-1",
                    }
                ],
            ),
            AIMessage(content="should not be reached before the parent kills me"),
        ]
    )
    TaskSessionManager().run(
        SessionConfig(
            task="crash during approval",
            workspace_root=workspace,
            model=model,
            lifecycle=SessionService(workspace),
            request_id="crash-approval",
            approval_handler=BlockingApproval(marker),
            interactive=True,
            session_timeout_s=60,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
