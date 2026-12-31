from __future__ import annotations

import os
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager, suppress

PREFIX = "agent-mariadb-"
# The clients read the file when they start, so an old one is of a process that was killed
LEFT_BEHIND_SECONDS = 3600
_last_look = 0.0


@contextmanager
def password_env(password: str | None):
    """Env that gives the MariaDB clients the password through an option file, not argv"""
    _remove_left_behind()
    with tempfile.TemporaryDirectory(prefix=PREFIX) as home:
        # Clients read ~/.my.cnf last, so this file wins over the other option files, like -p did
        _write_option_file(os.path.join(home, ".my.cnf"), password or "")
        # MYSQL_PWD is not used: clients from 11.4 then skip server certificate checks and warn
        yield {"HOME": home}


def _write_option_file(path: str, password: str):
    escaped = password.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as option_file:
        option_file.write(f'[client]\npassword="{escaped}"\n')


def _remove_left_behind():
    """Remove the folders of processes that were killed before they could do it

    Each job runs in a process of its own, so this looks once for each job.
    """
    global _last_look
    now = time.time()
    if now - _last_look < LEFT_BEHIND_SECONDS:
        return
    _last_look = now
    with suppress(OSError), os.scandir(tempfile.gettempdir()) as entries:
        for entry in entries:
            with suppress(OSError):
                if entry.name.startswith(PREFIX) and _is_left_behind(entry.stat(follow_symlinks=False), now):
                    shutil.rmtree(entry.path, ignore_errors=True)


def _is_left_behind(status: os.stat_result, now: float) -> bool:
    return (
        stat.S_ISDIR(status.st_mode)
        and status.st_uid == os.geteuid()
        and now - status.st_mtime > LEFT_BEHIND_SECONDS
    )
