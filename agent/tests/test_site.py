from __future__ import annotations

import contextlib
import json
import os
import shutil
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent.base import AgentException
from agent.bench import Bench, _get_cors_origins, _normalize_cors_origins
from agent.job import JobStopped
from agent.server import Server
from agent.site import Site


class TestSite(unittest.TestCase):
    """Tests for class methods of Site."""

    def _create_needed_paths(self):
        os.makedirs(self.sites_directory)
        os.makedirs(self.apps_directory)
        os.makedirs(self.assets_dir)
        with open(self.common_site_config, "w") as c:
            json.dump({}, c)
        with open(self.bench_config, "w") as c:
            json.dump({"docker_image": "fake_img_url"}, c)
        with open(self.apps_txt, "w") as a:
            a.write("frappe\n")
            a.write("erpnext\n")

    def _make_site_config(self, site_name: str, content: str | None = None):
        if not content:
            content = json.dumps({"db_name": "fake_db_name", "db_password": "fake_db_password"})
        site_config = os.path.join(self.sites_directory, site_name, "site_config.json")
        with open(site_config, "w") as s:
            s.write(content)

    def setUp(self):
        self.test_dir = "test_dir"
        if os.path.exists(self.test_dir):
            raise FileExistsError(
                f"""
                Directory {self.test_dir} exists. This directory will be used
                for running tests and will be deleted.
                """
            )

        self.bench_name = "test-bench"
        self.benches_directory = os.path.join(self.test_dir, "benches")
        self.bench_dir = os.path.join(self.benches_directory, self.bench_name)

        self.sites_directory = os.path.join(self.bench_dir, "sites")
        self.apps_directory = os.path.join(self.bench_dir, "apps")
        self.common_site_config = os.path.join(self.sites_directory, "common_site_config.json")
        self.bench_config = os.path.join(self.bench_dir, "config.json")
        self.apps_txt = os.path.join(self.sites_directory, "apps.txt")
        self.assets_dir = os.path.join(self.sites_directory, "assets")

        self._create_needed_paths()

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def _create_test_site(self, site_name: str):
        site_dir = os.path.join(self.sites_directory, site_name)
        os.makedirs(site_dir)
        site_config = os.path.join(site_dir, "site_config.json")
        with open(site_config, "w") as s:
            json.dump({}, s)

    def _get_test_bench(self) -> Bench:
        with patch.object(Server, "__init__", new=lambda x: None):
            server = Server()
        server.benches_directory = self.benches_directory
        return Bench(self.bench_name, server)

    def _render_bench_nginx(self, cors_origins, standalone=False):
        output_file = os.path.join(self.test_dir, "nginx.conf")
        with patch.object(Server, "__init__", new=lambda x: None):
            server = Server()

        context = {
            "bench_name": self.bench_name,
            "bench_name_slug": self.bench_name.replace("-", "_"),
            "domain": "example.com",
            "sites": [SimpleNamespace(name="site.test", host="site.test")],
            "domains": {},
            "http_timeout": 120,
            "web_port": 8000,
            "socketio_port": 9000,
            "sites_directory": self.sites_directory,
            "standalone": standalone,
            "error_pages_directory": os.path.join(self.test_dir, "errors"),
            "nginx_directory": os.path.join(self.test_dir, "nginx"),
            "tls_protocols": None,
            "code_server": {},
            "cors_origins": cors_origins,
        }
        server._render_template("bench/nginx.conf.jinja2", context, output_file)

        with open(output_file) as f:
            return f.read()

    def test_rename_site_works_for_existing_site(self):
        """Ensure rename_site renames site."""
        bench = self._get_test_bench()
        old_name = "old-site-name"
        self._create_test_site(old_name)
        with patch.object(Site, "config"):
            site = Site(old_name, bench)
        new_name = "new-site-name"

        with patch.object(Site, "rename", new=Site.rename.__wrapped__):
            site.rename(new_name)

        self.assertTrue(os.path.exists(os.path.join(self.sites_directory, new_name)))
        self.assertFalse(os.path.exists(os.path.join(self.sites_directory, old_name)))

    def test_rename_site_refuses_a_name_that_is_taken(self):
        bench = self._get_test_bench()
        self._create_test_site("old-site-name")
        os.makedirs(os.path.join(self.sites_directory, "taken-name"))
        with patch.object(Site, "config"):
            site = Site("old-site-name", bench)

        with patch.object(Site, "rename", new=Site.rename.__wrapped__), self.assertRaises(FileExistsError):
            site.rename("taken-name")

        self.assertTrue(os.path.exists(os.path.join(self.sites_directory, "old-site-name")))
        self.assertEqual(site.name, "old-site-name")

    def _rename_job(self, bench, *args, done=None, fail_at=None, error=None, **kwargs):
        """The job without its queue, and what it did, in order."""
        done = [] if done is None else done

        def note(name):
            def step(*a, **k):
                done.append(name)
                if name == fail_at:
                    raise error or AgentException({"output": f"{name} failed"})

            return step

        plain_rename = Site.rename.__wrapped__

        def rename(site, new_name):
            done.append("rename")
            plain_rename(site, new_name)

        bench.server.reload_nginx = note("reload nginx")
        with contextlib.ExitStack() as stack:
            for target, name, replacement in (
                (Site, "enable_maintenance_mode", note("close")),
                (Site, "wait_till_ready", note("wait")),
                (Site, "disable_maintenance_mode", note("open")),
                (Site, "enable_scheduler", note("scheduler")),
                (Site, "set_admin_password", note("password")),
                (Site, "rename", rename),
                (Bench, "setup_nginx", note("nginx")),
            ):
                stack.enter_context(patch.object(target, name, replacement))
            Bench.rename_site_job.__wrapped__(bench, *args, **kwargs)
        return done

    def test_unused_site_gets_its_password_then_its_name_and_is_never_closed(self):
        bench = self._get_test_bench()
        self._create_test_site("spare.internal")
        self._make_site_config("spare.internal")

        done = self._rename_job(bench, "spare.internal", "shop.test", admin_password="fake", unused=True)

        self.assertEqual(done, ["password", "rename", "nginx", "reload nginx"])
        self.assertTrue(os.path.exists(os.path.join(self.sites_directory, "shop.test")))
        self.assertFalse(os.path.exists(os.path.join(self.sites_directory, "spare.internal")))

    def test_site_in_use_is_closed_while_it_is_renamed(self):
        bench = self._get_test_bench()
        self._create_test_site("old.test")
        self._make_site_config("old.test")

        done = self._rename_job(bench, "old.test", "new.test")

        self.assertEqual(done, ["close", "wait", "rename", "nginx", "reload nginx", "open", "scheduler"])

    def test_same_request_twice_leaves_the_site_open(self):
        bench = self._get_test_bench()
        self._create_test_site("old.test")
        self._make_site_config("old.test")
        self._rename_job(bench, "old.test", "new.test")

        done = self._rename_job(bench, "old.test", "new.test")

        self.assertEqual(done, ["nginx", "reload nginx", "open", "scheduler"])

    def test_name_that_is_taken_meanwhile_is_refused_before_the_site_is_closed(self):
        bench = self._get_test_bench()
        for name in ("old.test", "new.test"):
            self._create_test_site(name)
            self._make_site_config(name)
        done = []
        with self.assertRaises(FileExistsError):
            self._rename_job(bench, "old.test", "new.test", done=done)
        self.assertEqual(done, [])

    def test_site_is_opened_again_when_its_rename_fails(self):
        for step in ("close", "wait", "password", "nginx", "reload nginx"):
            with self.subTest(step=step):
                bench = self._get_test_bench()
                name = f"{step.replace(' ', '-')}.test"
                self._create_test_site(name)
                self._make_site_config(name)
                done = []
                with self.assertRaises(AgentException) as failed:
                    self._rename_job(
                        bench, name, f"new-{name}", admin_password="fake", done=done, fail_at=step
                    )
                self.assertEqual(failed.exception.data["output"], f"{step} failed")
                self.assertEqual(done[-1], "open")

    def test_site_is_opened_again_when_its_rename_is_stopped(self):
        # The command that closes the site can come after the one that opens it
        for closes_late, opened in ((False, 1), (True, 2)):
            with self.subTest(closes_late=closes_late):
                bench = self._get_test_bench()
                name = f"stopped-{opened}.test"
                self._create_test_site(name)
                self._make_site_config(name)

                def late(_, name=name, closes_late=closes_late):
                    if closes_late:
                        config = '{"db_name": "a", "db_password": "b", "maintenance_mode": 1}'
                        self._make_site_config(name, config)

                done = []
                with patch("agent.bench.time.sleep", late), self.assertRaises(JobStopped):
                    self._rename_job(
                        bench, name, f"new-{name}", done=done, fail_at="wait", error=JobStopped("stopped")
                    )
                self.assertEqual(done, ["close", "wait"] + ["open"] * opened)

    def test_site_that_was_closed_before_stays_closed_when_its_rename_fails(self):
        bench = self._get_test_bench()
        self._create_test_site("old.test")
        self._make_site_config("old.test", '{"db_name": "a", "db_password": "b", "maintenance_mode": 1}')
        done = []
        with self.assertRaises(AgentException):
            self._rename_job(bench, "old.test", "new.test", done=done, fail_at="wait")
        self.assertEqual(done, ["close", "wait"])

    def test_two_renames_of_one_spare_do_not_mix_their_passwords(self):
        bench = self._get_test_bench()
        self._create_test_site("spare.internal")
        self._make_site_config("spare.internal")
        bench.server.reload_nginx = lambda: None
        first_is_in, go_on = threading.Event(), threading.Event()
        passwords, results = [], {}

        def set_password(site, password):
            passwords.append(password)
            first_is_in.set()
            go_on.wait(10)

        def run(name):
            try:
                Bench.rename_site_job.__wrapped__(
                    self._get_test_bench_like(bench), "spare.internal", name, admin_password=name, unused=True
                )
                results[name] = "renamed"
            except Exception as e:
                results[name] = type(e).__name__

        plain_rename = Site.rename.__wrapped__
        steps = patch.multiple(Site, set_admin_password=set_password, rename=plain_rename)
        with steps, patch.object(Bench, "setup_nginx"):
            alice = threading.Thread(target=run, args=("alice.test",))
            bob = threading.Thread(target=run, args=("bob.test",))
            alice.start()
            self.assertTrue(first_is_in.wait(10))
            bob.start()
            bob.join(0.5)
            self.assertTrue(bob.is_alive(), "the second rename did not wait")
            go_on.set()
            alice.join(10)
            bob.join(10)

        self.assertEqual(passwords, ["alice.test"])
        self.assertEqual(results, {"alice.test": "renamed", "bob.test": "OSError"})

    def _get_test_bench_like(self, bench):
        """Another worker has objects of its own for the same bench"""
        other = self._get_test_bench()
        other.server = bench.server
        return other

    def test_password_is_never_set_on_a_site_that_has_the_new_name_already(self):
        bench = self._get_test_bench()
        self._create_test_site("shop.test")
        self._make_site_config("shop.test")

        # The site to rename is gone, as after the same request ran twice
        with self.assertRaises(OSError):
            self._rename_job(bench, "spare.internal", "shop.test", admin_password="fake", unused=True)

        self._create_test_site("spare.internal")
        self._make_site_config("spare.internal")
        done = []
        with self.assertRaises(Exception) as refused:
            done = self._rename_job(bench, "spare.internal", "shop.test", admin_password="fake", unused=True)
        self.assertIn("exists already", str(refused.exception))
        self.assertEqual(done, [])
        self.assertTrue(os.path.exists(os.path.join(self.sites_directory, "spare.internal")))

    @unittest.skip("fails with 'Server' has no attr 'job'")
    def test_valid_sites_property_of_bench_throws_if_site_config_is_corrupt(
        self,
    ):
        bench = self._get_test_bench()
        site_name = "corrupt-site.frappe.cloud"
        self._create_test_site(site_name)
        self._make_site_config(
            site_name,
            content="""
{
   "db_name": "fake_db_name",
   "db_password": "fake_db_password"
   "some_key": "some_value"
}
""",  # missing comma above
        )
        with self.assertRaises(AgentException):
            bench._sites(validate_configs=True)

    def test_valid_sites_property_of_bench_doesnt_throw_for_assets_apps_txt(
        self,
    ):
        bench = self._get_test_bench()
        site_name = "corrupt-site.frappe.cloud"
        self._create_test_site(site_name)
        self._make_site_config(site_name)
        try:
            bench._sites()
        except AgentException:
            self.fail("sites property of bench threw error for assets and apps.txt")
        self.assertEqual(len(bench.sites), 1)
        try:
            bench.valid_sites[site_name]
        except KeyError:
            self.fail("Site not found in bench.sites")

    def test_get_cors_origins_normalizes_string_defaults_and_overrides(self):
        sites = [
            SimpleNamespace(name="site-a.test", config={"domains": ["cdn.site-a.test"]}),
            SimpleNamespace(
                name="site-b.test",
                config={"allow_cors": "https://portal.example.com"},
            ),
            SimpleNamespace(name="site-c.test", config={"allow_cors": []}),
        ]

        self.assertCountEqual(
            _get_cors_origins(sites, "https://bench.example.com"),
            [
                ('"site-a.test:https://bench.example.com"', "$http_origin"),
                ('"cdn.site-a.test:https://bench.example.com"', "$http_origin"),
                ('"site-b.test:https://portal.example.com"', "$http_origin"),
            ],
        )

    def test_get_cors_origins_supports_wildcard_values(self):
        sites = [
            SimpleNamespace(
                name="site.test",
                config={"domains": ["cdn.site.test"], "allow_cors": "*"},
            )
        ]

        self.assertCountEqual(
            _get_cors_origins(sites),
            [
                (r"~^site\.test:.*$", '"*"'),
                (r"~^cdn\.site\.test:.*$", '"*"'),
            ],
        )

    def test_rendered_bench_nginx_adds_cors_headers_to_assets(self):
        rendered = self._render_bench_nginx(
            _get_cors_origins(
                [
                    SimpleNamespace(
                        name="site.test",
                        config={"allow_cors": "https://portal.example.com"},
                    )
                ]
            )
        )

        self.assertRegex(
            rendered,
            r"location /assets/ \{\s+try_files \$uri =404;\s+"
            r"add_header Cache-Control \"max-age=31536000, immutable\";\s+"
            r"add_header Access-Control-Allow-Origin \$cors_origin_test_bench always;\s+"
            r"add_header Access-Control-Allow-Methods \$cors_methods_test_bench always;\s+"
            r"add_header Vary \$cors_vary_test_bench always;\s+"
            r"if \(\$request_method = OPTIONS\) \{\s+"
            r"add_header Access-Control-Allow-Origin \$cors_origin_test_bench always;\s+"
            r"add_header Access-Control-Allow-Methods \$cors_methods_test_bench always;\s+"
            r"add_header Access-Control-Max-Age 86400 always;\s+"
            r"add_header Vary \$cors_vary_test_bench always;\s+"
            r"return 204;",
        )

    def test_rendered_standalone_bench_nginx_adds_cors_headers_to_assets(self):
        rendered = self._render_bench_nginx(
            _get_cors_origins(
                [
                    SimpleNamespace(
                        name="site.test",
                        config={"allow_cors": "*"},
                    )
                ]
            ),
            standalone=True,
        )

        self.assertIn('~^site\\.test:.*$ "*";', rendered)
        self.assertIn(
            (
                "map $cors_origin_test_bench $cors_vary_test_bench {\n"
                '\t"" "";\n\t"*" "";\n\tdefault "Origin";\n}'
            ),
            rendered,
        )
        self.assertRegex(
            rendered,
            r"location /assets/ \{\s+try_files \$uri =404;\s+"
            r"add_header Cache-Control \"max-age=31536000, immutable\";\s+"
            r"add_header Access-Control-Allow-Origin \$cors_origin_test_bench always;\s+"
            r"add_header Access-Control-Allow-Methods \$cors_methods_test_bench always;\s+"
            r"add_header Vary \$cors_vary_test_bench always;\s+"
            r"if \(\$request_method = OPTIONS\) \{\s+"
            r"add_header Access-Control-Allow-Origin \$cors_origin_test_bench always;\s+"
            r"add_header Access-Control-Allow-Methods \$cors_methods_test_bench always;\s+"
            r"add_header Access-Control-Max-Age 86400 always;\s+"
            r"add_header Vary \$cors_vary_test_bench always;\s+"
            r"return 204;",
        )

    def test_rendered_bench_nginx_omits_cors_when_no_origins(self):
        rendered = self._render_bench_nginx([])

        self.assertNotIn("cors_origin_test_bench", rendered)
        self.assertNotIn("Access-Control-Allow-Origin", rendered)
        self.assertNotIn("$request_method = OPTIONS", rendered)

    def test_normalize_cors_origins_strips_embedded_quotes(self):
        self.assertEqual(
            _normalize_cors_origins('"https://example.com"'),
            ["https://example.com"],
        )
        self.assertEqual(
            _normalize_cors_origins(['"https://a.com"', "'https://b.com'"]),
            ["https://a.com", "https://b.com"],
        )

    def test_normalize_cors_origins_rejects_invalid_urls(self):
        self.assertEqual(_normalize_cors_origins("not-a-url"), [])
        self.assertEqual(_normalize_cors_origins("javascript:alert(1)"), [])
        self.assertEqual(_normalize_cors_origins(["/relative/path", ""]), [])
        self.assertEqual(
            _normalize_cors_origins(["https://valid.com", "garbage"]),
            ["https://valid.com"],
        )

    def test_normalize_cors_origins_strips_path_from_url(self):
        self.assertEqual(
            _normalize_cors_origins("https://example.com/some/path?q=1"),
            ["https://example.com"],
        )

    def test_get_cors_origins_with_quoted_allow_cors(self):
        sites = [
            SimpleNamespace(
                name="site.test",
                config={
                    "domains": ["cdn.site.test"],
                    "allow_cors": '"https://portal.example.com"',
                },
            )
        ]

        self.assertCountEqual(
            _get_cors_origins(sites),
            [
                ('"site.test:https://portal.example.com"', "$http_origin"),
                ('"cdn.site.test:https://portal.example.com"', "$http_origin"),
            ],
        )
