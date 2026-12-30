from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import sentry_sdk

from agent.job import setup_sentry

DSN = "https://key@errors.test/1"


class TestSetupSentry(unittest.TestCase):
    """Variables, request bodies and arguments of jobs can hold passwords and keys"""

    def setUp(self):
        client = sentry_sdk.get_client()
        self.addCleanup(sentry_sdk.get_global_scope().set_client, client)

    def _setup(self, dsn):
        with patch.dict(os.environ, {"SENTRY_DSN": dsn}):
            setup_sentry()

    def test_reports_to_the_address_in_the_environment_without_secrets(self):
        # The real package, which refuses an option that it does not know
        self._setup(DSN)
        options = sentry_sdk.get_client().options
        self.assertEqual(options["dsn"], DSN)
        collected = options["data_collection"]
        self.assertIs(collected["stack_frame_variables"], False)
        self.assertIs(collected["queues"], False)
        self.assertEqual(collected["http_bodies"], [])

    def test_agent_runs_without_reports_when_the_package_is_too_old(self):
        with patch("sentry_sdk.init", side_effect=TypeError("Unknown option")), patch("builtins.print"):
            self._setup(DSN)

    def test_does_nothing_without_an_address(self):
        with patch("sentry_sdk.init") as init:
            self._setup("")
        init.assert_not_called()
