from __future__ import annotations

import os
import signal
import time
from contextlib import suppress
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import subprocess

# How long a command may take to end by itself before it is killed
GRACE_SECONDS = 5
POLL_SECONDS = 0.1


def start_time(pid: int) -> str | None:
    """When a running process was started. With its id this names one process:
    ids are used again. None when it has ended."""
    fields = _stat(pid)
    return fields[19] if fields and fields[0] not in "ZX" else None


def is_running(pid: int, started: str) -> bool:
    return start_time(pid) == started


def wait_until_ended(pid: int, started: str, timeout: float) -> bool:
    give_up = time.monotonic() + timeout
    while is_running(pid, started):
        if time.monotonic() > give_up:
            return False
        time.sleep(POLL_SECONDS)
    return True


def end_command(process: subprocess.Popen, grace: float = GRACE_SECONDS):
    """End a command and all it has started: ask first, then kill.

    A command stays in the process group of its job, so that it also ends when
    the job itself is killed. That group holds the job too, so what belongs to
    the command is found by its parents.

    `docker exec` is only a client: what it started in the container goes on."""
    known = {}
    _signal_new(process, known, signal.SIGTERM)
    give_up = time.monotonic() + grace
    while _any_running(process, known) and time.monotonic() < give_up:
        time.sleep(POLL_SECONDS)
        # Started meanwhile
        _signal_new(process, known, signal.SIGTERM)
    for pid, started in known.items():
        if is_running(pid, started):
            _signal(pid, signal.SIGKILL)
    for pipe in (process.stdin, process.stdout):
        if pipe:
            with suppress(OSError):
                pipe.close()
    # One of another user, such as sudo, cannot be ended and is not waited for
    give_up = time.monotonic() + 1
    while process.poll() is None and time.monotonic() < give_up:
        time.sleep(POLL_SECONDS)


def _signal_new(process, known, number):
    parents = _parents()
    found = {process.pid, *known}
    size = 0
    while len(found) > size:
        size = len(found)
        found |= {pid for pid, parent in parents.items() if parent in found}
    for pid in found - set(known):
        if started := start_time(pid):
            known[pid] = started
            _signal(pid, number)


def _any_running(process, known) -> bool:
    process.poll()
    return any(is_running(pid, started) for pid, started in known.items())


def _signal(pid, number):
    with suppress(ProcessLookupError, PermissionError):
        os.kill(pid, number)


def _parents() -> dict[int, int]:
    pids = [int(name) for name in os.listdir("/proc") if name.isdigit()]
    return {pid: int(fields[1]) for pid in pids if (fields := _stat(pid))}


def _stat(pid) -> list[str] | None:
    """The fields of /proc/<pid>/stat from the state on"""
    try:
        with open(f"/proc/{pid}/stat") as f:
            # The name before it is in brackets and can hold anything
            return f.read().rpartition(")")[2].split()
    except (FileNotFoundError, ProcessLookupError):
        return None
