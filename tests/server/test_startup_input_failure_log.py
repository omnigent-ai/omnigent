"""A failed startup input names its cause on the session-turn ERROR line.

The startup-input path persists its ``ErrorDetail`` on the conversation item
but published the failed status edge without one, so the log read
``code=none ... no detail`` and could not say why the input failed.
"""

from __future__ import annotations

import unittest

from omnigent.server.routes._sessions import helpers as sessions_helpers
from omnigent.server.schemas import ErrorDetail


class StartupInputFailureLogTest(unittest.TestCase):
    def test_failed_edge_logs_startup_failure_code_and_detail(self) -> None:
        message = "The message could not be delivered: the sandbox refused the launch"

        with self.assertLogs(level="ERROR") as logs:
            sessions_helpers._publish_status(
                "conv_startup_input_failed",
                "failed",
                failure_origin="startup_input_failed",
                failure_detail=ErrorDetail(code="startup_input_failed", message=message),
                persist_live_status=False,
            )

        line = "\n".join(logs.output)
        self.assertIn("origin=startup_input_failed code=startup_input_failed", line)
        self.assertIn(message, line)
        self.assertNotIn("no detail", line)

    def test_failed_edge_without_detail_still_reports_no_detail(self) -> None:
        with self.assertLogs(level="ERROR") as logs:
            sessions_helpers._publish_status(
                "conv_startup_input_failed",
                "failed",
                failure_origin="startup_input_failed",
                persist_live_status=False,
            )

        line = "\n".join(logs.output)
        self.assertIn("code=none", line)
        self.assertIn("no detail", line)


if __name__ == "__main__":
    unittest.main()
