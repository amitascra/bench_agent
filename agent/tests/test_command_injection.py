from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.base import AgentException, Base
from agent.bench import Bench, _get_cors_origins, _get_domains
from agent.names import (
    InvalidNameException,
    InvalidPasswordException,
    check_database_name,
    check_image,
    check_name,
    check_site_name,
)
from agent.server import Server
from agent.site import Site

# Harmless if it ever ran: it would only leave an empty file in the test's own folder
MARKER = "agent_injection_marker"
PAYLOADS = (
    f"x; touch {MARKER}",
    f"x' ; touch {MARKER} ; '",
    f'x" ; touch {MARKER} ; "',
    f"$(touch {MARKER})",
    f"`touch {MARKER}`",
    f"x\ntouch {MARKER}",
    f"x | touch {MARKER} &",
)


class CommandInjectionTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.benches_directory = os.path.join(self.root, "benches")
        self.bench_directory = os.path.join(self.benches_directory, "bench-1")
        self.sites_directory = os.path.join(self.bench_directory, "sites")
        os.makedirs(os.path.join(self.bench_directory, "apps"))
        os.makedirs(os.path.join(self.sites_directory, "assets"))
        self._write(os.path.join(self.sites_directory, "common_site_config.json"), {})
        self._write(os.path.join(self.sites_directory, "apps.txt"), "frappe\n")
        self._write(
            os.path.join(self.bench_directory, "config.json"),
            {"docker_image": "registry.test/bench:1", "single_container": True, "web_port": 18000},
        )
        self.commands = []

    def _write(self, path, content):
        with open(path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))

    def _server(self) -> Server:
        with patch.object(Server, "__init__", new=lambda x: None):
            server = Server()
        server.benches_directory = self.benches_directory
        server.archived_directory = os.path.join(self.root, "archived")
        server.directory = self.root
        return server

    def _bench(self) -> Bench:
        return Bench("bench-1", self._server())

    def _site(self, **config) -> Site:
        directory = os.path.join(self.sites_directory, "site.test")
        os.makedirs(directory, exist_ok=True)
        self._write(
            os.path.join(directory, "site_config.json"),
            {"db_name": "fake_db", "db_password": "fake", **config},
        )
        return Site("site.test", self._bench())

    def _record(self):
        def execute(_, command, *args, **kwargs):
            self.commands.append(command)
            return {"output": "", "returncode": 0}

        return patch.object(Base, "execute", new=execute)

    def assert_one_argument(self, value):
        """The value arrives as part of exactly one word, and running the line leaves no file."""
        found = False
        for command in self.commands:
            words = shlex.split(command)
            found = found or any(value in word for word in words)
            # The same line in a real shell, with every program replaced by one that does nothing
            stubs = " ".join(f"{name}() {{ :; }};" for name in ("docker", "mysql", "mysqldump", "tar", "mv"))
            subprocess.run(
                ["bash", "-c", f"{stubs}\n{command}"],
                cwd=self.root,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        self.assertTrue(found, f"{value!r} is not one word in {self.commands}")
        self.assertFalse(os.path.exists(os.path.join(self.root, MARKER)))

    def check(self, call, value):
        self.commands = []
        with self._record(), patch("agent.job.get_current_job", return_value=None):
            call()
        self.assert_one_argument(value)


class TestQuoting(CommandInjectionTestCase):
    def test_site_values_are_one_argument(self):
        site = self._site()
        for value in PAYLOADS:
            calls = {
                "install app": lambda v=value: Site.install_app.__wrapped__(site, v),
                "uninstall app": lambda v=value: Site.uninstall_app.__wrapped__(site, v),
                "user email": lambda v=value: Site.create_user.__wrapped__(site, v, "a", "b", "c"),
                "user password": lambda v=value: Site.create_user.__wrapped__(site, "a@b.c", "a", "b", v),
                "plan": lambda v=value: Site.update_plan.__wrapped__(site, v),
                "table": lambda v=value: site.describe_database_table(v, [v]),
            }
            for name, call in calls.items():
                with self.subTest(name=name, value=value):
                    self.check(call, value)

    def test_database_login_from_the_site_config_is_one_argument(self):
        for value in PAYLOADS:
            for key in ("db_user", "db_host"):
                with self.subTest(key=key, value=value):
                    site = self._site(**{key: value})
                    self.check(site.get_database_free_size, value)

    def test_bench_values_are_one_argument(self):
        bench = self._bench()
        for value in PAYLOADS:
            calls = {
                "app": lambda v=value: Bench.rebuild.__wrapped__(bench, [v]),
                "apps": lambda v=value: Bench.rebuild.__wrapped__(bench, ["frappe", v]),
                "remote": lambda v=value: bench.set_git_remote("frappe", v, "inplace"),
                "image": lambda v=value: Bench.commit_container_changes.__wrapped__(bench, v),
            }
            for name, call in calls.items():
                with self.subTest(name=name, value=value), patch.object(Bench, "_update_config"):
                    self.check(call, value)

    def test_commit_read_from_the_container_is_one_argument(self):
        bench = self._bench()
        for value in PAYLOADS:
            with self.subTest(value=value):
                self.commands = []

                def execute(_, command, *args, answer=value, **kwargs):
                    self.commands.append(command)
                    return {"output": answer, "returncode": 1}

                with patch.object(Base, "execute", new=execute):
                    bench._pull_app_change({"app": "frappe", "url": "https://git.test/a", "hash": "0a1b"})
                self.assert_one_argument(value)

    def test_code_server_password_is_written_as_it_is(self):
        bench = self._bench()
        path = os.path.join(self.root, "config.yaml")
        for value in (*PAYLOADS[:3], "a/b&c\\d", "plain"):
            with self.subTest(value=value):
                self._write(path, "auth: password\npassword: old\n")
                self.commands = []
                with patch.object(Bench, "docker_execute", lambda _, c, **k: self.commands.append(c)):
                    Bench._start_code_server.__wrapped__(bench, value)
                command = self.commands[0].replace("/home/frappe/.config/code-server/config.yaml", path)
                subprocess.run(command, shell=True, cwd=self.root, check=True, timeout=10)
                with open(path) as f:
                    self.assertEqual(json.loads(f.read().splitlines()[1].split(": ", 1)[1]), value)
                self.assertFalse(os.path.exists(os.path.join(self.root, MARKER)))

    def test_registry_password_is_not_an_argument(self):
        calls = []
        with patch.object(
            Base, "execute", new=lambda _, command, input=None, **k: calls.append((command, input))
        ):
            self._server().docker_login({"url": "registry.test", "username": "u", "password": "s3cret"})
        ((command, stdin),) = calls
        self.assertNotIn("s3cret", command)
        self.assertEqual(stdin, "s3cret")

    def test_database_passwords_reach_mysql_but_no_command(self):
        """The real commands with a `mysql` that writes down what it was given"""
        programs = os.path.join(self.root, "bin")
        os.makedirs(programs)
        log = os.path.join(self.root, "seen")
        self._write(
            os.path.join(programs, "mysql"),
            "#!/bin/sh\nexec >> " + log + '\necho "argv: $*"\n'
            'case "$*" in *-e*) ;; *) cat ;; esac\necho\ncat $HOME/.my.cnf\n',
        )
        os.chmod(os.path.join(programs, "mysql"), 0o700)
        bench, site = self._bench(), self._site(db_password="it's $ite")
        path = patch.dict(os.environ, {"PATH": f"{programs}:{os.environ['PATH']}"})
        recorded = []
        log_data = patch.object(Base, "log", new=lambda self: recorded.append(str(self.data)))
        with path, log_data, patch.object(Base, "update_redis"):
            _, _, limited_password = bench.create_mariadb_user("site.test", "r00t", "fake_db")
            site.tables  # noqa: B018
        with open(log) as f:
            seen = f.read()
        self.assertIn("CREATE OR REPLACE USER 'fake_db_limited'", seen)
        self.assertIn('password="r00t"', seen)
        self.assertIn('password="it\'s $ite"', seen)
        argv = "".join(line for line in seen.splitlines() if line.startswith("argv: "))
        for password in ("r00t", limited_password, "$ite"):
            self.assertNotIn(password, argv)
            self.assertNotIn(password, "".join(recorded))

    def test_administrator_password_is_given_to_bench_as_its_input(self):
        """bench asks for it, once for a site that is there and up to twice for a new one"""
        site, bench = self._site(), self._bench()
        for password in (
            "plain",
            "-dash",
            "--logout-all-sessions",
            'it\'s "$ite" `x`',
            "  spaces ",
            "pässwörd",
        ):
            calls = {
                f"{password}\n": lambda p=password: Site.set_admin_password.__wrapped__(site, p),
                f"{password}\n{password}\n": lambda p=password: Bench.bench_new_site.__wrapped__(
                    bench, "new.test", "root", p
                ),
            }
            for expected, call in calls.items():
                given = []

                def execute(_, command, input=None, given=given, **kwargs):
                    given.append((command, input))
                    return {"output": "", "returncode": 0}

                with self.subTest(expected=expected), patch.object(Base, "execute", new=execute):
                    call()
                    ((command, stdin),) = [(c, i) for c, i in given if "docker exec" in c]
                    self.assertEqual(stdin, expected)
                    self.assertIn(" -i ", command)
                    self.assertNotIn("--admin-password", command)
                    self.assertNotIn(password, shlex.split(command))

    def test_password_that_does_not_fit_in_one_line_is_refused_and_not_repeated(self):
        site, bench = self._site(), self._bench()
        for password in ("", "  ", None, 5, "s3cret\nx", "s3cret\rx", "s3cret\0", "s3cret\ud800"):
            for call in (
                lambda p=password: Site.set_admin_password.__wrapped__(site, p),
                lambda p=password: Bench.bench_new_site.__wrapped__(bench, "new.test", "root", p),
            ):
                self.commands = []
                with self.subTest(password=password), self._record():
                    with self.assertRaises(InvalidPasswordException) as refused:
                        call()
                    self.assertNotIn("s3cret", str(refused.exception))
                    self.assertEqual(self.commands, [])

    def test_exit_code_is_known_when_the_output_ends_first(self):
        base = Base()
        base.directory = self.root
        base.job = base.job_record = None
        with patch.object(Base, "log"), patch.object(Base, "update_redis"), self.assertRaises(AgentException):
            base.execute("exec >&- 2>&-; sleep 0.3; exit 3")

    def test_redis_of_a_bench_is_not_open_to_the_network(self):
        """It has no password, and what is in its cache is unpickled"""
        bench = self._bench()
        bench.set_bench_config(
            {**bench.bench_config, "socketio_port": 19000, "codeserver_port": 18088, "rq_port": 11001}
        )
        with self._record():
            bench.start()
        words = shlex.split(self.commands[-1])
        published = [words[index + 1] for index, word in enumerate(words) if word == "-p"]
        self.assertTrue(any(port.endswith(":13000") for port in published))
        self.assertEqual([port for port in published if not port.startswith("127.0.0.1:")], [])

    def test_command_reads_its_input_to_the_end(self):
        base = Base()
        base.directory = self.root
        base.job = base.job_record = None
        with patch.object(Base, "log"), patch.object(Base, "update_redis"):
            self.assertEqual(base.execute("cat", input="s3cret")["output"], "s3cret")


class TestNames(CommandInjectionTestCase):
    def test_refuses_names_that_are_not_plain(self):
        bad = (*PAYLOADS, "", "..", ".hidden", "-rf", "a/b", "../x", "a b", "a..b", "a\n", None, 5, "x" * 256)
        for value in bad:
            for check in (check_name, check_database_name):
                with self.subTest(value=value, check=check.__name__), self.assertRaises(InvalidNameException):
                    check(value)
        for value in (*PAYLOADS, "", "-v", "a b", "a\n"):
            with self.subTest(image=value), self.assertRaises(InvalidNameException):
                check_image(value)

    def test_name_that_bench_reads_as_something_else_is_not_a_site(self):
        for value in ("all", "ALL", "apps.txt", "assets", "common_site_config.json", *PAYLOADS):
            with self.subTest(value=value), self.assertRaises(InvalidNameException):
                check_site_name(value)
        for value in ("all.test", "shop.example.com", "site1"):
            self.assertEqual(check_site_name(value), value)
        self._site()
        shutil.copytree(
            os.path.join(self.sites_directory, "site.test"), os.path.join(self.sites_directory, "all")
        )
        self.assertEqual(list(self._bench().sites), ["site.test"])

    def test_accepts_names_in_use(self):
        for value in ("bench-1", "bench-0a1b2c", "shop.example.com", "my_app", "erpnext"):
            self.assertEqual(check_name(value), value)
        self.assertEqual(check_database_name("_0a1b2c3d4e5f6071"), "_0a1b2c3d4e5f6071")
        for value in ("bench:1", "registry.test:5000/a/bench:v1", "bench@sha256:0a1b"):
            self.assertEqual(check_image(value), value)

    def test_site_folder_with_a_command_as_its_name_is_not_a_site(self):
        self._site()
        folder = os.path.join(self.sites_directory, f"x; touch {MARKER}")
        os.makedirs(folder)
        self._write(os.path.join(folder, "site_config.json"), {"db_name": "x", "db_password": "x"})
        with self._record():
            self.assertEqual(list(self._bench().sites), ["site.test"])

    def test_database_name_from_the_site_config_never_reaches_the_root_user(self):
        bench = self._bench()
        name = "x.* TO 'a'@'%'; DROP DATABASE other; -- "
        for method in (bench.create_mariadb_user, bench.drop_mariadb_user):
            with self._record(), self.assertRaises(InvalidNameException):
                method("site.test", "root", name)
        self.assertEqual(self.commands, [])

    def test_domains_and_origins_cannot_add_nginx_settings(self):
        bad = "a.test x; } server { listen 81"
        site = SimpleNamespace(
            name="site.test",
            config={
                "domains": ["shop.test", bad, "default", "a.test\nb.test", None],
                "allow_cors": ["https://ok.test:8443", 'https://a";}evil', 5],
            },
        )
        self.assertEqual(_get_domains([site]), {"shop.test": "site.test"})
        self.assertEqual(
            _get_cors_origins([site]),
            [
                ('"shop.test:https://ok.test:8443"', "$http_origin"),
                ('"site.test:https://ok.test:8443"', "$http_origin"),
            ],
        )


class TestRoutes(CommandInjectionTestCase):
    def setUp(self):
        super().setUp()
        from agent import web

        self.client = web.application.test_client()
        for patcher in (
            patch.object(web, "Server", self._server_mock()),
            patch.object(web.pbkdf2, "verify", return_value=True),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _server_mock(self):
        from unittest.mock import MagicMock

        self.server = MagicMock()
        self.server.return_value.config = {
            "access_token": "hash",
            "name": "n1",
            "redis_port": 1,
            "press": {"password": "p"},
        }
        self.server.return_value.new_bench.return_value = 1
        self.server.return_value.archive_bench.return_value = 1
        self.server.return_value.move_site_to_bench.return_value = 1
        self.server.return_value.get_bench.return_value.new_site.return_value = 1
        return self.server

    def _request(self, method, path, data=None):
        return self.client.open(path, method=method, json=data, headers={"Authorization": "Bearer x"})

    def test_bad_names_are_refused(self):
        bench = {"name": "b1", "bench_config": {"docker_image": "bench:1"}}
        site = {"name": "s.test", "config": {}, "apps": [], "mariadb_root_password": "", "admin_password": ""}
        bad = "x; touch y"
        for path, data in (
            ("/benches", {**bench, "name": bad}),
            ("/benches", {**bench, "bench_config": {"docker_image": bad}}),
            (f"/benches/{bad}/archive", {}),
            ("/benches/b1/sites", {**site, "name": bad}),
            ("/benches/b1/sites", {**site, "apps": ["frappe", bad]}),
            ("/benches/b1/sites/s.test/move", {"target": bad}),
            (f"/benches/{bad}/sites/s.test/move", {"target": "b2"}),
            (f"/benches/b1/sites/{bad}/move", {"target": "b2"}),
        ):
            with self.subTest(path=path, data=data):
                self.assertEqual(self._request("POST", path, data).status_code, 400)
        for method in ("new_bench", "archive_bench", "move_site_to_bench"):
            getattr(self.server.return_value, method).assert_not_called()

    def test_good_names_still_work(self):
        for path, data in (
            ("/benches", {"name": "b1", "bench_config": {"docker_image": "bench:1"}}),
            ("/benches/b1/archive", {}),
            ("/benches/b1/sites/s.test/move", {"target": "b2"}),
        ):
            with self.subTest(path=path):
                self.assertEqual(self._request("POST", path, data).json, {"job": 1})

    def _bench_with_sites_in(self, directory):
        bench = self.server.return_value.get_bench.return_value
        bench.sites_directory = directory
        bench.rename_site_job.return_value = 1
        return bench

    def test_rename_takes_the_password_and_says_the_site_is_unused(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bench = self._bench_with_sites_in(directory)
            data = {"new_name": "new.test", "admin_password": "fake", "unused": True}
            answer = self._request("POST", "/benches/b1/sites/old.test/rename", data)
        self.assertEqual(answer.json, {"job": 1})
        bench.rename_site_job.assert_called_once_with(
            "old.test", "new.test", None, None, admin_password="fake", unused=True
        )

    def test_rename_refuses_a_name_that_is_taken_and_a_name_that_is_not_plain(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            bench = self._bench_with_sites_in(directory)
            os.mkdir(os.path.join(directory, "taken.test"))
            taken = self._request("POST", "/benches/b1/sites/old.test/rename", {"new_name": "taken.test"})
            bad = self._request("POST", "/benches/b1/sites/old.test/rename", {"new_name": "x; touch y"})
            folder = self._request("POST", "/benches/b1/sites/old.test/rename", {"new_name": ".."})
        self.assertEqual(taken.status_code, 409)
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(folder.status_code, 400)
        bench.rename_site_job.assert_not_called()

    def test_rename_refuses_wrong_input_before_a_job_is_made(self):
        good = {"new_name": "new.test", "admin_password": "fake"}
        with tempfile.TemporaryDirectory() as directory:
            bench = self._bench_with_sites_in(directory)
            for data in (
                [],
                "text",
                {},
                {"new_name": None},
                {"new_name": 5},
                {"new_name": "all"},
                {"new_name": "apps.txt"},
                {**good, "admin_password": ""},
                {**good, "admin_password": "  "},
                {**good, "admin_password": 12345678},
                {**good, "admin_password": ["fake"]},
                {**good, "admin_password": "s3cret\nx"},
                {**good, "config": "text"},
                {**good, "create_user": []},
                {**good, "unused": "false"},
            ):
                with self.subTest(data=data):
                    answer = self._request("POST", "/benches/b1/sites/old.test/rename", data)
                    self.assertEqual(answer.status_code, 400)
                    self.assertNotIn("s3cret", answer.text)
            answer = self._request("POST", "/benches/b1/sites/all/rename", good)
            self.assertEqual(answer.status_code, 400)
            bench.rename_site_job.assert_not_called()
            # null is the same as not there
            data = {"new_name": "new.test", "admin_password": None, "config": None, "unused": None}
            answer = self._request("POST", "/benches/b1/sites/old.test/rename", data)
        self.assertEqual(answer.json, {"job": 1})

    def test_new_site_refuses_the_name_all_and_a_password_that_is_empty(self):
        site = {
            "name": "s.test",
            "config": {},
            "apps": [],
            "mariadb_root_password": "",
            "admin_password": "x",
        }
        for data in ({**site, "name": "all"}, {**site, "admin_password": ""}):
            with self.subTest(data=data):
                self.assertEqual(self._request("POST", "/benches/b1/sites", data).status_code, 400)
        self.server.return_value.get_bench.return_value.new_site.assert_not_called()
        self.assertEqual(self._request("POST", "/benches/b1/sites", site).json, {"job": 1})

    def test_features_name_the_rename(self):
        self.assertIn("rename-site", self._request("GET", "/features").json["features"])

    def test_server_details_hide_the_secrets(self):
        config = self._request("GET", "/server").json
        self.assertEqual(config["name"], "n1")
        self.assertEqual(config["access_token"], "********")
        self.assertEqual(config["press"]["password"], "********")


if __name__ == "__main__":
    unittest.main()
