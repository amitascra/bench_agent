from __future__ import annotations

import datetime
import unittest
from unittest.mock import patch

from peewee import SqliteDatabase

from agent import web
from agent.job import JobModel, StepModel


class TestJobSteps(unittest.TestCase):
    def setUp(self):
        self.database = SqliteDatabase(":memory:")
        models = self.database.bind_ctx([JobModel, StepModel])
        models.__enter__()
        self.addCleanup(models.__exit__, None, None, None)
        self.database.connect()
        self.addCleanup(self.database.close)
        self.database.create_tables([JobModel, StepModel])

        self.job = JobModel.create(name="New Bench", status="Running")
        self.start = datetime.datetime(2026, 12, 29, 10, 0, 0)

    def _step(self, name, seconds=None):
        end = None if seconds is None else self.start + datetime.timedelta(seconds=seconds)
        status = "Running" if end is None else "Success"
        StepModel.create(job=self.job, name=name, status=status, start=self.start, end=end)

    def test_each_step_says_how_long_it_took(self):
        self._step("Short", 1.5)
        self._step("Whole seconds", 90)
        self._step("Over a day", 90000)
        self._step("Still running")
        with patch.object(web, "Server") as server, patch.object(web.pbkdf2, "verify", return_value=True):
            server.return_value.config = {"access_token": "hash"}
            answer = web.application.test_client().get(
                f"/jobs/{self.job.id}", headers={"Authorization": "Bearer x"}
            )
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(
            {step["name"]: step["duration"] for step in answer.json["steps"]},
            {"Short": 1.5, "Whole seconds": 90.0, "Over a day": 90000.0, "Still running": None},
        )
