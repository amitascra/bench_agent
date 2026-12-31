from __future__ import annotations

import json
import unittest
from unittest.mock import Mock, patch

from peewee import SqliteDatabase
from rq import Queue
from rq.job import Job as RQJob

from agent import job as agent_job
from agent.base import Base
from agent.job import Job, JobModel, StepModel, job

PASSWORD = "s3cret-pass"


class Worker(Base):
    def __init__(self):
        super().__init__()
        self.job_record = Job()

    @job("Rename Site")
    def rename(self, site, admin_password=None):
        pass


class TestJobInTheQueue(unittest.TestCase):
    def setUp(self):
        self.database = SqliteDatabase(":memory:")
        models = self.database.bind_ctx([JobModel, StepModel])
        models.__enter__()
        self.addCleanup(models.__exit__, None, None, None)
        self.database.connect()
        self.addCleanup(self.database.close)
        self.database.create_tables([JobModel, StepModel])

    def _enqueue(self) -> RQJob:
        """The job as it is put into the queue of the real RQ, without Redis"""
        queue = {
            "connection": Mock(),
            "get_current_job": Mock(return_value=None),
            "get_agent_job_id": Mock(return_value=None),
        }
        put = patch.object(Queue, "enqueue_job", side_effect=lambda job, **_: job)
        with patch.multiple(agent_job, **queue), patch("agent.server.Server") as server, put as put:
            server.return_value.config = {}
            Worker().rename("old.test", admin_password=PASSWORD)
        return put.call_args.args[0]

    def test_description_of_a_job_has_no_arguments(self):
        self.assertEqual(self._enqueue().description, "Rename Site")

    def test_running_job_is_stopped_and_its_record_has_no_password(self):
        queued = self._enqueue()
        # As a job has it that was queued before the description was set
        queued.description = f"rename('old.test', admin_password='{PASSWORD}')"
        in_queue = patch.multiple(RQJob, fetch=Mock(return_value=queued), is_started=True, refresh=Mock())
        redis = patch.object(agent_job, "connection", return_value=Mock())
        with in_queue, redis, patch.object(agent_job, "send_stop_job_command") as stop:
            record = Job(id=int(queued.id))
            record.start()
            record.cancel_or_stop()
        self.assertEqual(stop.call_args.args[1], queued.id)
        model = JobModel.get_by_id(int(queued.id))
        self.assertEqual(model.status, "Failure")
        self.assertIn("created_at", json.loads(model.data))
        self.assertNotIn(PASSWORD, model.data)
