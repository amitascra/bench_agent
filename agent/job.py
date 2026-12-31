from __future__ import annotations

import datetime
import json
import os
import signal
import traceback
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING

import wrapt
from peewee import (
    AutoField,
    CharField,
    DateTimeField,
    ForeignKeyField,
    Model,
    SqliteDatabase,
    TextField,
    TimeField,
)
from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, get_current_job
from rq.command import send_stop_job_command
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQJob
from rq.job import JobStatus

from agent.callbacks import callback
from agent.processes import is_running, start_time, wait_until_ended
from agent.redact import redact_call_arguments, redact_report, redact_text

if TYPE_CHECKING:
    from agent.base import Base


# What an error report leaves out: each of these can hold passwords and keys
NOT_REPORTED = {"stack_frame_variables": False, "http_bodies": [], "queues": False}


def redact_event(event, hint):
    """An error can name the command that failed, with a password in it"""
    return redact_report(event)


def setup_sentry():
    """Report errors without variables, request bodies and the arguments of jobs"""
    try:
        import sentry_sdk
    except ImportError:
        return
    if dsn := os.environ.get("SENTRY_DSN"):
        try:
            sentry_sdk.init(
                dsn=dsn,
                data_collection=NOT_REPORTED,
                before_send=redact_event,
                before_breadcrumb=redact_event,
            )
        except TypeError:
            # Older than 3.0, which cannot leave all of it out
            print("Errors are not reported: this needs sentry-sdk 3 or later")


setup_sentry()

DEFAULT_TIMEOUT = 4 * 3600
# How long a stopped job may take to end its command and to clean up. The web
# server ends a request after 30 seconds.
STOP_SECONDS = 20
KILL_SECONDS = 5
agent_database = SqliteDatabase(
    "jobs.sqlite3",
    timeout=15,
    pragmas={
        "journal_mode": "wal",
        "synchronous": "normal",
        "mmap_size": 2**32 - 1,
        "page_size": 8192,
    },
)


def connection():
    from agent.server import Server

    port = Server().config["redis_port"]
    return Redis(port=port)


def queue(name):
    return Queue(name, connection=connection())


@wrapt.decorator
def save(wrapped, instance: Action, args, kwargs):
    wrapped(*args, **kwargs)
    instance.model.save()


class Action:
    if TYPE_CHECKING:
        model: Model | None

    def success(self, data):
        self.model.status = "Success"
        self.model.data = json.dumps(data, default=str)
        self.end()

    def failure(self, data):
        self.model.data = json.dumps(data, default=str)
        self.model.status = "Failure"
        self.end()

    @save
    def end(self):
        self.model.end = datetime.datetime.now()
        # One that was stopped at once has not started
        self.model.duration = self.model.end - (self.model.start or self.model.end)


class Step(Action):
    if TYPE_CHECKING:
        model: StepModel | None

    @save
    def start(self, name, job):
        self.model = StepModel()
        self.model.name = name
        self.model.job = job
        self.model.start = datetime.datetime.now()
        self.model.status = "Running"


class Job(Action):
    if TYPE_CHECKING:
        model: JobModel | None

    def __init__(self, id=None):
        super().__init__()
        if id:
            self.model = JobModel.get(JobModel.id == id)
            self.redis = connection()
            self.job = RQJob.fetch(str(self.model.id), connection=self.redis)

    @save
    def start(self):
        self.model.start = datetime.datetime.now()
        self.model.status = "Running"

    @save
    def enqueue(self, name, function, args, kwargs, agent_job_id=None):
        self.model = JobModel()
        self.model.name = name
        self.model.status = "Pending"
        self.model.enqueue = datetime.datetime.now()
        # The platform reads this data while the job runs, so it must not carry a password
        args, kwargs = redact_call_arguments(function, args, kwargs)
        self.model.data = json.dumps(
            {
                "function": function.__func__.__name__,
                "args": args,
                "kwargs": kwargs,
            },
            default=str,
            sort_keys=True,
            indent=4,
        )
        self.model.agent_job_id = agent_job_id

    @save
    def cancel(self):
        self.job.cancel()
        self.model.status = "Failure"

    def stop(self):
        """Let the job end its command and clean up. Kill it when that takes too long."""
        process = running_process(self.redis, self.job.id)
        ended = False
        if process:
            with suppress(ProcessLookupError):
                os.kill(process[0], signal.SIGTERM)
            ended = wait_until_ended(*process, timeout=STOP_SECONDS)
        if not ended:
            send_stop_job_command(self.redis, self.job.id)
            if process:
                wait_until_ended(*process, timeout=KILL_SECONDS)
        # The job writes how it ended, unless it was killed
        self.model = JobModel.get_by_id(self.model.id)
        if self.model.status not in ENDED:
            self._record_stop()

    def _record_stop(self):
        self.job.refresh()
        # `data` holds the pickled arguments, passwords included, and so can `description`
        job = {key: value for key, value in self.job.to_dict().items() if key not in ("data", "description")}
        self.model.data = json.dumps(job, default=str)
        self.model.status = "Failure"
        self.end()
        fail_steps(self.model.id)

    def cancel_or_stop(self):
        if self.job.is_started:
            self.stop()
        else:
            self.cancel()


class JobStopped(Exception):
    """The job was stopped by a request"""


ENDED = ("Success", "Failure")


def _process_key(job_id):
    return f"agent:job:{job_id}:process"


def running_process(redis, job_id) -> tuple[int, str] | None:
    """The process that runs a job, as its id and start time"""
    try:
        pid, started = redis.get(_process_key(job_id)).decode().split()
        process = int(pid), started
    except (AttributeError, TypeError, ValueError):
        return None
    return process if is_running(*process) else None


@contextmanager
def stoppable(job_id):
    """While a job runs, a request to stop it is an error in it, as running out
    of time is. So its command is ended and it cleans up like after any error."""

    def ignore(signum, frame):
        # Not SIG_IGN, which the commands of the clean-up would inherit
        pass

    def stop(signum, frame):
        signal.signal(signal.SIGTERM, ignore)
        # Its own time limit must not cut off the clean-up. The worker still has one.
        signal.alarm(0)
        raise JobStopped("The job was stopped")

    redis = connection()
    redis.set(_process_key(job_id), f"{os.getpid()} {start_time(os.getpid())}", ex=25 * 3600)
    try:
        signal.signal(signal.SIGTERM, stop)
        yield
    finally:
        # From here on it only writes down how it ended
        signal.signal(signal.SIGTERM, ignore)


def fail_steps(job_id):
    StepModel.update(status="Failure", end=datetime.datetime.now()).where(
        StepModel.job == job_id, StepModel.status == "Running"
    ).execute()


def fail_if_killed(model: JobModel) -> JobModel:
    """A job that was killed cannot write that it failed. RQ knows it, so the
    record is put right when it is read."""
    if model.status in ENDED:
        return model
    try:
        redis = connection()
        status = RQJob.fetch(str(model.id), connection=redis).get_status()
        # RQ also gives up a job when only its worker is gone
        if status not in (JobStatus.FAILED, JobStatus.STOPPED) or running_process(redis, model.id):
            return model
    except (NoSuchJobError, RedisError):
        return model
    # The job may have written its end since the record was read
    changed = (
        JobModel.update(
            status="Failure",
            end=datetime.datetime.now(),
            data=json.dumps({"traceback": "The job was killed before it was done"}),
        )
        .where(JobModel.id == model.id, JobModel.status.not_in(ENDED))
        .execute()
    )
    if changed:
        fail_steps(model.id)
    return JobModel.get_by_id(model.id)


def step(name):
    @wrapt.decorator
    def wrapper(wrapped, instance: Base, args, kwargs):
        from agent.base import AgentException

        instance.step_record.start(name, instance.job_record.model.id)
        try:
            result = wrapped(*args, **kwargs)
        except AgentException as e:
            instance.step_record.failure(e.data)
            raise e
        except Exception as e:
            instance.step_record.failure({"traceback": redact_text(traceback.format_exc())})
            raise e
        else:
            instance.step_record.success(result)
        finally:
            instance.step_record = None
        return result

    return wrapper


def job(name: str, priority="default", timeout=None, on_success=None, on_failure=None):
    @wrapt.decorator
    def wrapper(wrapped, instance: Base, args, kwargs):
        from flask import has_request_context, request

        from agent.base import AgentException
        from agent.server import Server

        if get_current_job(connection=connection()):
            instance.job_record.start()
            try:
                with stoppable(instance.job_record.model.id):
                    result = wrapped(*args, **kwargs)
            except AgentException as e:
                instance.job_record.failure(e.data)
                raise e
            except Exception as e:
                instance.job_record.failure({"traceback": redact_text(traceback.format_exc())})
                raise e
            else:
                instance.job_record.success(result)
            return result
        agent_job_id = get_agent_job_id()
        agent_job_timeout = None
        if has_request_context() and request and request.is_json:
            agent_job_timeout = request.json.get("agent_job_timeout", None)
        instance.job_record.enqueue(name, wrapped, args, kwargs, agent_job_id)
        final_timeout = (
            agent_job_timeout or timeout or Server().config.get("job_timeout", None) or DEFAULT_TIMEOUT
        )
        if not 0 <= final_timeout <= 24 * 3600:
            final_timeout = DEFAULT_TIMEOUT
        queue(priority).enqueue_call(
            wrapped,
            args=args,
            kwargs=kwargs,
            timeout=final_timeout,
            result_ttl=24 * 3600,
            job_id=str(instance.job_record.model.id),
            # RQ would describe the job by its call, with all arguments
            description=name,
            on_success=on_success or callback,
            on_failure=on_failure or callback,
        )
        return instance.job_record.model.id

    return wrapper


def get_agent_job_id():
    from flask import request

    return request.headers.get("X-Agent-Job-Id")


class JobModel(Model):
    name = CharField()
    status = CharField(
        choices=[
            (0, "Pending"),
            (1, "Running"),
            (2, "Success"),
            (3, "Failure"),
        ]
    )
    agent_job_id = CharField(null=True)
    data = TextField(null=True, default="{}")

    enqueue = DateTimeField(default=datetime.datetime.now)

    start = DateTimeField(null=True)
    end = DateTimeField(null=True)
    duration = TimeField(null=True)

    class Meta:
        database = agent_database


class StepModel(Model):
    name = CharField()
    job = ForeignKeyField(JobModel, backref="steps", lazy_load=False)
    status = CharField(choices=[(1, "Running"), (2, "Success"), (3, "Failure")])
    data = TextField(null=True, default="{}")

    start = DateTimeField()
    end = DateTimeField(null=True)
    duration = TimeField(null=True)

    class Meta:
        database = agent_database


class PatchLogModel(Model):
    name = AutoField()
    patch = TextField()

    class Meta:
        database = agent_database
