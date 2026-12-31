from __future__ import annotations

import json
import os
import subprocess
import unittest
from unittest.mock import patch

import sentry_sdk

from agent.job import setup_sentry

DSN = "https://key@errors.test/1"
SECRET = "s3cret"
COMMANDS = (
    f"bench new-site --mariadb-root-password {SECRET} shop.test",
    f"""bench --site a.test add-system-manager --password 'it'"'"'s {SECRET} x' a@b.test""",
    f"bench --site a.test set-admin-password {SECRET}",
    f"mysql -u root -p{SECRET} -e 'select 1'",
    ["bench", "new-site", "--admin-password", SECRET],
)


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

    def test_reports_have_no_passwords(self):
        events = []
        with patch(
            "sentry_sdk.transport.HttpTransport.capture_envelope", lambda _, sent: events.append(sent)
        ):
            self._setup(DSN)
            for command in COMMANDS:
                sentry_sdk.add_breadcrumb(
                    message=f"run {command}", data={"command": command, "password": SECRET}
                )
                try:
                    raise subprocess.CalledProcessError(1, command)
                except subprocess.CalledProcessError as e:
                    sentry_sdk.capture_exception(e)
            sentry_sdk.capture_message(f"failed: {COMMANDS[0]}")
            sent = [json.dumps(item.payload.json) for envelope in events for item in envelope.items]
        self.assertEqual(len(sent), len(COMMANDS) + 1)
        self.assertIn("CalledProcessError", sent[0])
        self.assertIn("breadcrumbs", sent[0])
        for event in sent:
            self.assertNotIn(SECRET, event)

    def test_agent_runs_without_reports_when_the_package_is_too_old(self):
        with patch("sentry_sdk.init", side_effect=TypeError("Unknown option")), patch("builtins.print"):
            self._setup(DSN)

    def test_does_nothing_without_an_address(self):
        with patch("sentry_sdk.init") as init:
            self._setup("")
        init.assert_not_called()
