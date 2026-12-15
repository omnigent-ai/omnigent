"""A host launch refusal the user fixes on their own host is not logged as a server error."""

from __future__ import annotations

import logging
import unittest

from omnigent.errors import ErrorCode
from omnigent.host.frames import HARNESS_NOT_CONFIGURED_ERROR_CODE, WORKSPACE_MISSING_ERROR_CODE
from omnigent.server.routes._sessions import helpers


class HostLaunchRefusalLogLevelTest(unittest.TestCase):
    def _refusal_record(self, refusal_code: object) -> logging.LogRecord:
        with self.assertLogs(helpers._logger, level=logging.DEBUG) as captured:
            helpers._log_host_launch_refusal(refusal_code)
        (record,) = captured.records
        self.assertEqual(record.getMessage(), "Host refused runner launch")
        self.assertEqual(record.event_name, "runner_launch_failed")
        return record

    def test_user_fixable_refusals_are_warnings(self) -> None:
        for code, category in (
            (HARNESS_NOT_CONFIGURED_ERROR_CODE, "config"),
            (WORKSPACE_MISSING_ERROR_CODE, "user"),
        ):
            record = self._refusal_record(code)
            self.assertEqual(record.levelno, logging.WARNING, code)
            self.assertEqual(
                record.attributes,
                {
                    "stage": "runner_launch",
                    "error_code": code,
                    "error_category": category,
                    "error_impact": "blocking",
                    "error_phase": "runner_launch",
                },
            )

    def test_server_side_refusals_stay_errors(self) -> None:
        record = self._refusal_record(ErrorCode.INTERNAL_ERROR)
        self.assertEqual(record.levelno, logging.ERROR)
        self.assertEqual(record.attributes["error_category"], "server")

    def test_unmapped_refusals_stay_errors(self) -> None:
        for code in ("runner_spawn_failed", None):
            record = self._refusal_record(code)
            self.assertEqual(record.levelno, logging.ERROR, code)
            self.assertIsNone(record.attributes["error_category"], code)


if __name__ == "__main__":
    unittest.main()
