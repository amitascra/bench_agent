from __future__ import annotations

import os
import stat
import tempfile
import time
import unittest
from unittest.mock import patch

from agent import mariadb_client
from agent.mariadb_client import password_env


def read_option_file(env) -> str:
    with open(os.path.join(env["HOME"], ".my.cnf")) as option_file:
        return option_file.read()


class TestPasswordEnv(unittest.TestCase):
    def test_option_file_is_private_and_removed_after_use(self):
        with password_env("fake-password") as env:
            home = env["HOME"]
            self.assertEqual(stat.S_IMODE(os.stat(home).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(home, ".my.cnf")).st_mode), 0o600)

        self.assertFalse(os.path.exists(home))

    def test_quotes_and_backslashes_in_password_are_escaped(self):
        with password_env('a"b\\c#d') as env:
            self.assertEqual(read_option_file(env), '[client]\npassword="a\\"b\\\\c#d"\n')

    def test_missing_password_writes_an_empty_one(self):
        with password_env(None) as env:
            self.assertEqual(read_option_file(env), '[client]\npassword=""\n')


class TestLeftBehind(unittest.TestCase):
    """A process that is killed cannot remove its option file"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        for patcher in (
            patch.object(tempfile, "tempdir", self.directory),
            patch.object(mariadb_client, "_last_look", 0.0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _folder(self, name, age):
        path = os.path.join(self.directory, name)
        os.mkdir(path, 0o700)
        with open(os.path.join(path, ".my.cnf"), "w") as option_file:
            option_file.write("[client]\n")
        self._make_old(path, age)
        return path

    def _make_old(self, path, age):
        then = time.time() - age
        os.utime(path, (then, then), follow_symlinks=False)

    def _use(self):
        with password_env("fake"):
            pass

    def test_old_folders_of_this_user_are_removed_and_nothing_else(self):
        old = self._folder("agent-mariadb-old", 3700)
        kept = [self._folder("agent-mariadb-new", 3000), self._folder("something-else", 9000)]
        link = os.path.join(self.directory, "agent-mariadb-link")
        os.symlink(kept[1], link)
        file = os.path.join(self.directory, "agent-mariadb-file")
        open(file, "w").close()
        for path in (link, file):
            self._make_old(path, 9000)

        self._use()

        self.assertFalse(os.path.exists(old))
        for path in (*kept, os.path.join(kept[1], ".my.cnf"), link, file):
            self.assertTrue(os.path.lexists(path), path)

    def test_folders_of_another_user_stay(self):
        old = self._folder("agent-mariadb-old", 9000)
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            self._use()
        self.assertTrue(os.path.exists(old))

    def test_a_long_command_whose_folder_is_gone_ends_without_an_error(self):
        with password_env("fake") as env:
            self._make_old(env["HOME"], 9000)
            mariadb_client._last_look = 0.0
            self._use()
            self.assertFalse(os.path.exists(env["HOME"]))
