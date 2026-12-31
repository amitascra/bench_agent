from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from agent.server import Server

CONFIG = {
    "name": "VM-1",
    "benches_directory": "/home/frappe/benches",
    "nginx_directory": "/home/frappe/agent/nginx",
    "tls_directory": "/home/frappe/agent/tls",
    "web_port": 25052,
    "redis_port": 25025,
    "workers": 2,
    "user": "frappe",
}


class TestAgentConfigFiles(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name
        with patch.object(Server, "__init__", new=lambda x: None):
            self.server = Server()
        self.server.directory = self.directory
        self.server.name = CONFIG["name"]
        self.server.nginx_directory = CONFIG["nginx_directory"]
        config = patch.object(Server, "config", new=CONFIG)
        config.start()
        self.addCleanup(config.stop)

    def _read(self, name):
        with open(os.path.join(self.directory, name)) as f:
            return f.read()

    def test_http2_is_off_and_the_agent_answers_for_unknown_names(self):
        """One block that asks for HTTP/2 turns it on for every site on port 443.

        The platform calls the agent by address, and the sites' own blocks may
        come before this one, so it has to be the default for the port."""
        self.server._generate_agent_nginx_config()
        self.assertIn("listen 443 ssl default_server;", self._read("nginx.conf"))
        self.assertNotIn("http2", self._read("nginx.conf"))

    def test_a_site_that_is_not_here_is_not_answered_as_one_that_works(self):
        """Its page used to come with status 200, so a check took it for the site."""
        self.server._generate_agent_nginx_config()
        block = self._read("nginx.conf").split("location / {")[1].split("}")[0]
        self.assertEqual(
            [line.strip() for line in block.strip().splitlines()],
            ["error_page 503 /home.html;", "return 503;"],
        )

    def test_the_default_for_the_port_accepts_what_the_sites_accept(self):
        """nginx takes the TLS versions of every site from the default for the port."""
        self.server._generate_agent_nginx_config()
        self.assertIn("ssl_protocols TLSv1.2 TLSv1.3;", self._read("nginx.conf"))

    def test_worker_starts_with_an_address_for_errors(self):
        """`rq worker` has no option for it: it is in the environment, and the module
        that reads it is loaded before the first job."""
        from click.testing import CliRunner
        from rq.cli import main

        dsn = "https://key@errors.test/1"
        with patch.object(Server, "config", new={**CONFIG, "sentry_dsn": dsn}):
            self.server._generate_supervisor_config()
        worker = self._read("supervisor.conf").split("[program:worker]")[1]
        self.assertIn(f'environment=PYTHONUNBUFFERED=1, SENTRY_DSN="{dsn}"\n', worker)
        command = worker.split("rq worker ")[1].split('"\n')[0]
        self.assertIn("--config agent.job", command)
        self.assertNotIn(dsn, command)
        # Every option is one that this version of rq knows
        answer = CliRunner().invoke(main, ["worker", *command.split(), "--help"])
        self.assertEqual(answer.exit_code, 0, answer.output)

    def test_worker_does_not_log_the_arguments_of_a_job(self):
        self.server._generate_supervisor_config()
        self.assertIn("rq worker --disable-job-desc-logging", self._read("supervisor.conf"))
