from __future__ import annotations

import datetime
import unittest
from unittest.mock import Mock, patch

from peewee import SqliteDatabase
from redis.exceptions import ConnectionError
from rq.job import Job as RQJob
from rq.job import JobStatus

from agent import job as agent_job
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
        known = patch.object(web.pbkdf2, "verify", return_value=True)
        no_queue = patch.object(agent_job, "connection", side_effect=ConnectionError)
        with patch.object(web, "Server") as server, known, no_queue:
            server.return_value.config = {"access_token": "hash"}
            answer = web.application.test_client().get(
                f"/jobs/{self.job.id}", headers={"Authorization": "Bearer x"}
            )
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(
            {step["name"]: step["duration"] for step in answer.json["steps"]},
            {"Short": 1.5, "Whole seconds": 90.0, "Over a day": 90000.0, "Still running": None},
        )

    def test_every_route_shows_a_job_that_was_killed_as_a_failure(self):
        known = patch.object(web.pbkdf2, "verify", return_value=True)
        redis = patch.object(agent_job, "connection", return_value=Mock(get=Mock(return_value=None)))
        in_queue = Mock(get_status=Mock(return_value=JobStatus.STOPPED))
        for path in (f"/jobs/{self.job.id}", f"/jobs/{self.job.id},0", "/jobs"):
            JobModel.update(status="Running", start=self.start).execute()
            with self.subTest(path=path), patch.object(web, "Server") as server, known, redis:
                server.return_value.config = {"access_token": "hash"}
                with patch.object(RQJob, "fetch", return_value=in_queue):
                    answer = web.application.test_client().get(path, headers={"Authorization": "Bearer x"})
                job = answer.json[0] if isinstance(answer.json, list) else answer.json
                self.assertEqual(job["status"], "Failure")
