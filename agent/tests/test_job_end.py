from __future__ import annotations

import contextlib
import datetime
import json
import os
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from peewee import SqliteDatabase
from redis.exceptions import ConnectionError
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQJob
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException, UnixSignalDeathPenalty

from agent import base, processes
from agent import job as agent_job
from agent.base import AgentException, Base
from agent.job import Job, JobModel, JobStopped, Step, StepModel, fail_if_killed, job, step

# Writes its id, and does not end when it is asked to
STUBBORN = (
    f"{sys.executable} -c 'import os, signal, sys, time; signal.signal(signal.SIGTERM, signal.SIG_IGN);"
    ' open(sys.argv[1], "w").write(str(os.getpid())); time.sleep(60)\' '
)


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value, ex=None):
        self.values[key] = value.encode()

    def __getattr__(self, name):
        return Mock()


class Command(Base):
    def __init__(self, directory):
        super().__init__()
        self.directory = directory
        self.job_record = None
        self.step_record = None
        self.cleaned = False

    @job("Run")
    def run(self, command):
        self.job_record.model.save()
        try:
            self.run_step(command)
        except Exception:
            self.cleaned = True
            raise

    @step("Run Step")
    def run_step(self, command):
        return self.execute(command)


class EndTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.redis = FakeRedis()
        for name in ("SIGTERM", "SIGALRM"):
            number = getattr(signal, name)
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        self.addCleanup(signal.alarm, 0)
        for item in (
            patch("builtins.print"),
            patch.object(processes.end_command, "__defaults__", (0.5,)),
            patch.object(agent_job, "connection", return_value=self.redis),
            patch.object(base, "connection", return_value=self.redis),
            patch.object(agent_job, "get_current_job", return_value=Mock()),
        ):
            item.start()
            self.addCleanup(item.stop)
        database = SqliteDatabase(os.path.join(self.folder, "jobs.sqlite3"))
        models = database.bind_ctx([JobModel, StepModel])
        models.__enter__()
        self.addCleanup(models.__exit__, None, None, None)
        database.connect()
        self.addCleanup(database.close)
        database.create_tables([JobModel, StepModel])

    def _command(self) -> Command:
        command = Command(self.folder)
        command.job_record = Job()
        command.job_record.model = JobModel.create(name="Run", status="Pending")
        command.step_record = Step()
        return command

    def _pid(self, name) -> int:
        path = os.path.join(self.folder, name)
        give_up = time.monotonic() + 10
        while time.monotonic() < give_up:
            with contextlib.suppress(FileNotFoundError, ValueError), open(path) as f:
                return int(f.read())
            time.sleep(0.05)
        raise AssertionError(f"{name} was not started")

    def assert_ended(self, name):
        self.assertIsNone(processes.start_time(self._pid(name)), f"{name} is still running")


class TestCommandOfAJobThatEnds(EndTestCase):
    def test_out_of_time_ends_the_command_and_all_it_started(self):
        command = self._command()
        started = time.monotonic()
        # The time limit of the real RQ
        with self.assertRaises(JobTimeoutException), UnixSignalDeathPenalty(2, JobTimeoutException):
            command.run(f"echo first; (sleep 60 & echo $! > child; wait) | cat & {STUBBORN} stubborn; wait")
        self.assertLess(time.monotonic() - started, 10)
        self.assert_ended("child")
        self.assert_ended("stubborn")
        model = JobModel.get()
        self.assertEqual((model.status, StepModel.get().status), ("Failure", "Failure"))
        self.assertIn("exceeded maximum timeout", model.data)
        self.assertEqual(command.data["status"], "Failure")
        self.assertIsNone(command.data["returncode"])
        self.assertIn("first", command.data["output"])

    def test_command_is_asked_first(self):
        command = self._command()
        with self.assertRaises(JobTimeoutException), UnixSignalDeathPenalty(1, JobTimeoutException):
            command.run("trap 'echo asked > asked; exit' TERM; while true; do sleep 0.1; done")
        self.assertTrue(os.path.exists(os.path.join(self.folder, "asked")))

    def test_command_that_fails_is_reported_as_before(self):
        command = self._command()
        with self.assertRaises(AgentException) as failed:
            command.run("echo out; exit 3")
        self.assertEqual((failed.exception.data["returncode"], failed.exception.data["output"]), (3, "out"))

    def test_error_of_a_command_does_not_name_its_password(self):
        command = self._command()
        with self.assertRaises(AgentException) as failed:
            command.run("false --password s3cret-pass")
        self.assertNotIn("s3cret-pass", str(failed.exception.__cause__))


class TestStop(EndTestCase):
    def _in_child(self, text) -> tuple[int, int]:
        """The job in a process of its own, as a worker runs it"""
        command = self._command()
        id = command.job_record.model.id
        pid = os.fork()
        if not pid:
            os.setpgrp()
            try:
                with patch.object(self.redis, "set", self._set_in_file):
                    command.run(text)
            except JobStopped:
                with open(os.path.join(self.folder, "cleaned"), "w") as f:
                    f.write(str(command.cleaned))
            finally:
                os._exit(0)
        self.addCleanup(self._kill, pid)
        return id, pid

    def _set_in_file(self, key, value, ex=None):
        with open(os.path.join(self.folder, "process"), "w") as f:
            f.write(value)

    def _kill(self, pid):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pid, signal.SIGKILL)

    def _record(self, id) -> Job:
        with open(os.path.join(self.folder, "process")) as f:
            self.redis.set(agent_job._process_key(id), f.read())
        in_queue = Mock(id=str(id), is_started=True)
        in_queue.to_dict.return_value = {"created_at": "now", "data": "secret"}
        with patch.object(RQJob, "fetch", return_value=in_queue):
            return Job(id=id)

    def test_stopped_job_ends_its_command_cleans_up_and_is_a_failure(self):
        id, _pid = self._in_child(f"{STUBBORN} stubborn")
        self._pid("stubborn")
        with patch.object(agent_job, "send_stop_job_command") as kill:
            record = self._record(id)
            record.cancel_or_stop()
        kill.assert_not_called()
        self.assert_ended("stubborn")
        with open(os.path.join(self.folder, "cleaned")) as f:
            self.assertEqual(f.read(), "True")
        self.assertEqual((record.model.status, StepModel.get().status), ("Failure", "Failure"))
        self.assertIn("The job was stopped", JobModel.get_by_id(id).data)

    def test_job_that_does_not_stop_is_killed_and_is_a_failure(self):
        id, pid = self._in_child(f"{STUBBORN} stubborn")
        self._pid("stubborn")
        os.kill(pid, signal.SIGSTOP)  # Takes no notice of a request

        # As RQ does it
        kill = patch.object(agent_job, "send_stop_job_command", side_effect=lambda *_: self._kill(pid))
        with patch.object(agent_job, "STOP_SECONDS", 0.5), kill as kill:
            record = self._record(id)
            record.cancel_or_stop()
        kill.assert_called_once()
        self.assert_ended("stubborn")
        self.assertEqual((record.model.status, StepModel.get().status), ("Failure", "Failure"))
        self.assertNotIn("secret", record.model.data)

    def test_job_is_stopped_before_it_has_noted_its_start(self):
        id = JobModel.create(name="Run", status="Pending").id
        with open(os.path.join(self.folder, "process"), "w") as f:
            f.write("0 0")
        with patch.object(agent_job, "send_stop_job_command") as kill:
            record = self._record(id)
            record.cancel_or_stop()
        kill.assert_called_once()
        self.assertEqual(JobModel.get_by_id(id).status, "Failure")

    def test_job_that_was_done_already_stays_a_success(self):
        id = JobModel.create(name="Run", status="Running").id

        def finish(*_):
            JobModel.update(status="Success").where(JobModel.id == id).execute()

        with open(os.path.join(self.folder, "process"), "w") as f:
            f.write("0 0")
        with patch.object(agent_job, "send_stop_job_command", side_effect=finish):
            record = self._record(id)
            record.cancel_or_stop()
        self.assertEqual(JobModel.get_by_id(id).status, "Success")


class TestJobThatWasKilled(EndTestCase):
    def _read(self, status, **fetch) -> JobModel:
        self.model = JobModel.create(name="Run", status="Running", start=datetime.datetime.now())
        StepModel.create(name="S", job=self.model.id, status="Running", start=datetime.datetime.now())
        if process := fetch.pop("process", None):
            self.redis.set(agent_job._process_key(self.model.id), process)
        in_queue = {"return_value": Mock(get_status=Mock(return_value=status)), **fetch}
        with patch.object(RQJob, "fetch", **in_queue):
            return fail_if_killed(self.model)

    def test_is_a_failure_when_it_is_read(self):
        for status in (JobStatus.FAILED, JobStatus.STOPPED):
            with self.subTest(status=status):
                self.assertEqual(self._read(status).status, "Failure")
                self.assertIn("killed", json.loads(JobModel.get_by_id(self.model.id).data)["traceback"])
                self.assertFalse(StepModel.select().where(StepModel.status == "Running").exists())

    def test_job_that_runs_or_is_not_known_is_left_alone(self):
        own = f"{os.getpid()} {processes.start_time(os.getpid())}"
        self.assertEqual(self._read(JobStatus.STARTED).status, "Running")
        # Its worker is gone, but not the job
        self.assertEqual(self._read(JobStatus.FAILED, process=own).status, "Running")
        self.assertEqual(self._read(None, side_effect=NoSuchJobError).status, "Running")
        self.assertEqual(self._read(None, side_effect=ConnectionError).status, "Running")

    def test_end_that_was_written_meanwhile_is_kept(self):
        def fetch(*_, **__):
            JobModel.update(status="Success").execute()
            return Mock(get_status=Mock(return_value=JobStatus.FAILED))

        self.assertEqual(self._read(None, side_effect=fetch).status, "Success")
