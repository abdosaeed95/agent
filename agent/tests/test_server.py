from __future__ import annotations

import unittest
from importlib import import_module
from unittest.mock import MagicMock, call, patch

from click.testing import CliRunner
from rq.timeouts import JobTimeoutException

from agent import web
from agent.cli import cli
from agent.exceptions import AgentException
from agent.server import Server


class TestAgentUpdate(unittest.TestCase):
    def test_cli_skips_repository_setup_by_default(self):
        with patch.object(import_module("agent.cli"), "Server") as server:
            result = CliRunner().invoke(cli, ["update"])

        self.assertEqual(result.exit_code, 0)
        self.assertTrue(server.return_value.update_agent_cli.call_args.kwargs["skip_repo_setup"])

    def test_managed_update_preserves_the_provisioned_revision(self):
        server = MagicMock(spec=Server)
        server.directory = "/agent"
        server._is_proxy_server.return_value = False
        with patch("agent.server.get_supervisor_processes_status", return_value={"redis": "RUNNING"}):
            Server.update_agent_cli(
                server,
                restart_redis=False,
                restart_rq_workers=False,
                restart_web_workers=False,
                skip_repo_setup=True,
                skip_patches=True,
            )

        server.execute.assert_not_called()

    def test_explicit_repository_setup_uses_the_checked_out_branch(self):
        server = MagicMock(spec=Server)
        server.directory = "/agent"
        server._is_proxy_server.return_value = False
        server.execute.return_value = {"output": "fodista\n"}
        with patch("agent.server.get_supervisor_processes_status", return_value={"redis": "RUNNING"}):
            Server.update_agent_cli(
                server,
                restart_redis=False,
                restart_rq_workers=False,
                restart_web_workers=False,
                skip_repo_setup=False,
                skip_patches=True,
            )

        self.assertEqual(
            server.execute.call_args_list,
            [
                call("git symbolic-ref --short HEAD", directory="/agent/repo"),
                call("git fetch upstream refs/heads/fodista", directory="/agent/repo"),
                call("git merge --ff-only FETCH_HEAD", directory="/agent/repo"),
                call("./env/bin/pip install -e repo", directory="/agent"),
            ],
        )


class TestServerCleanup(unittest.TestCase):
    def test_cleanup_prunes_docker_after_temporary_file_errors(self):
        errors = (PermissionError("Permission denied: 'node'"), AgentException({"returncode": 1}))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                server = MagicMock(spec=Server)
                server.remove_temporary_files.side_effect = error

                with self.assertRaises(type(error)) as failure:
                    Server.cleanup_unused_files.__wrapped__(server, force=False)

                self.assertIs(failure.exception, error)
                self.assertEqual(
                    server.mock_calls,
                    [
                        call.remove_archived_benches(False),
                        call.remove_temporary_files(False),
                        call.remove_unused_docker_artefacts(),
                    ],
                )

    def test_get_tree_size_passes_path_with_spaces_as_one_argument(self):
        server = MagicMock(spec=Server)
        server.execute.return_value = {"output": "4.0K\t/tmp/yarn-cache with spaces"}

        size = Server._get_tree_size(server, "/tmp/yarn-cache with spaces")

        self.assertEqual(size, "4.0K")
        server.execute.assert_called_once_with("du -sh -- '/tmp/yarn-cache with spaces'")

    def test_cleanup_does_not_prune_docker_after_job_timeout(self):
        server = MagicMock(spec=Server)
        server.remove_temporary_files.side_effect = JobTimeoutException()

        with self.assertRaises(JobTimeoutException):
            Server.cleanup_unused_files.__wrapped__(server)

        server.remove_unused_docker_artefacts.assert_not_called()


class TestServerProxyDetection(unittest.TestCase):
    def _get_server(self, config: dict) -> Server:
        with patch.object(Server, "__init__", new=lambda self: None):
            server = Server()
        server.get_config = MagicMock(return_value=config)
        server.directory = "."
        server.setup_supervisor = MagicMock()
        server.setup_nginx = MagicMock()
        server._config_file_lock = None
        return server

    def test_update_agent_cli_starts_nginx_manager_for_proxy_flag(self):
        server = self._get_server(
            {
                "name": "proxy-server",
                "is_proxy_server": True,
                "domain": "",
                "workers": 0,
            }
        )

        commands = []

        def fake_execute(command, *args, **kwargs):
            commands.append(command)
            return {"output": ""}

        with patch(
            "agent.server.get_supervisor_processes_status",
            side_effect=[
                {"web": "RUNNING", "worker": {}, "redis": "RUNNING"},
                {"redis": "RUNNING"},
            ],
        ), patch.object(Server, "execute", side_effect=fake_execute):
            server.update_agent_cli(
                restart_redis=False,
                restart_rq_workers=False,
                restart_web_workers=False,
                skip_repo_setup=True,
                skip_patches=True,
            )

        self.assertIn("sudo supervisorctl stop agent:nginx_reload_manager", commands)
        self.assertIn("sudo supervisorctl start agent:nginx_reload_manager", commands)

    def test_generate_supervisor_config_marks_proxy_when_domain_present(self):
        server = self._get_server(
            {
                "name": "app-server",
                "domain": "example.com",
                "workers": 1,
                "web_port": 8000,
                "redis_port": 11000,
                "user": "frappe",
            }
        )

        with patch.object(Server, "_render_template") as render_template:
            server._generate_supervisor_config()

        args, _ = render_template.call_args
        _, context, _ = args
        self.assertTrue(context.get("is_proxy_server"))

    def test_generate_supervisor_config_respects_false_proxy_flag(self):
        server = self._get_server(
            {
                "name": "app-server",
                "domain": "example.com",
                "is_proxy_server": False,
                "workers": 1,
                "web_port": 8000,
                "redis_port": 11000,
                "user": "frappe",
            }
        )

        with patch.object(Server, "_render_template") as render_template:
            server._generate_supervisor_config()

        args, _ = render_template.call_args
        _, context, _ = args
        self.assertFalse(context.get("is_proxy_server", False))

    def test_update_site_installs_destination_apps_before_migrate(self):
        server = self._get_server({})
        server.move_site = MagicMock()
        server.reload_nginx = MagicMock()
        source = MagicMock()
        target = MagicMock()
        target.app_names = ["frappe", "erpnext"]
        source_site = MagicMock()
        destination_site = MagicMock()

        with patch("agent.server.Bench", side_effect=[source, target]), patch(
            "agent.server.Site", side_effect=[source_site, destination_site]
        ):
            Server.update_site_migrate_job.__wrapped__(
                server,
                "example.com",
                "source",
                "target",
                False,
                False,
                True,
                install_all_apps=True,
            )

        destination_site.install_apps.assert_called_once_with(target.app_names)
        self.assertLess(
            destination_site.mock_calls.index(call.install_apps(target.app_names)),
            destination_site.mock_calls.index(
                call.migrate(
                    skip_search_index=True,
                    skip_failing_patches=False,
                )
            ),
        )

    def test_install_apps_migrate_route_forces_installation(self):
        server = MagicMock()
        server.update_site_migrate_job.return_value = "job-1"
        payload = {
            "target": "bench-target",
            "activate": True,
            "skip_failing_patches": False,
            "skip_backups": True,
        }

        with web.application.test_request_context(json=payload), patch.object(
            web, "Server", return_value=server
        ):
            result = web.update_site_migrate_install_apps.__wrapped__("bench-source", "example.com")

        self.assertEqual(result, {"job": "job-1"})
        self.assertTrue(server.update_site_migrate_job.call_args.args[-2])
        self.assertFalse(server.update_site_migrate_job.call_args.args[-1])

    def test_failed_migration_logs_touched_tables_without_activating_site(self):
        server = self._get_server({})
        server.move_site = MagicMock()
        server.reload_nginx = MagicMock()
        destination_site = MagicMock()
        destination_site.migrate.side_effect = RuntimeError("migration failed")

        with patch("agent.server.Bench"), patch(
            "agent.server.Site", side_effect=[MagicMock(), destination_site]
        ), self.assertRaises(RuntimeError):
            Server.update_site_migrate_job.__wrapped__(
                server,
                "example.com",
                "source",
                "target",
                True,
                False,
                True,
                install_all_apps=True,
            )

        destination_site.log_touched_tables.assert_called_once()
        destination_site.install_apps.assert_called_once()
        destination_site.disable_maintenance_mode.assert_not_called()

    def test_update_site_can_skip_migrate_command(self):
        server = self._get_server({})
        server.move_site = MagicMock()
        server.reload_nginx = MagicMock()
        source = MagicMock()
        target = MagicMock()
        target.app_names = ["frappe", "erpnext"]
        source_site = MagicMock()
        destination_site = MagicMock()

        with patch("agent.server.Bench", side_effect=[source, target]), patch(
            "agent.server.Site", side_effect=[source_site, destination_site]
        ):
            Server.update_site_migrate_job.__wrapped__(
                server,
                "example.com",
                "source",
                "target",
                False,
                False,
                True,
                install_all_apps=True,
                skip_migrate=True,
            )

        destination_site.install_apps.assert_called_once_with(target.app_names)
        destination_site.migrate.assert_not_called()
        destination_site.log_touched_tables.assert_called_once()

    def test_failed_installation_does_not_migrate_or_activate_site(self):
        server = self._get_server({})
        server.move_site = MagicMock()
        server.reload_nginx = MagicMock()
        destination_site = MagicMock()
        destination_site.install_apps.side_effect = RuntimeError("installation failed")

        with patch("agent.server.Bench"), patch(
            "agent.server.Site", side_effect=[MagicMock(), destination_site]
        ), self.assertRaises(RuntimeError):
            Server.update_site_migrate_job.__wrapped__(
                server,
                "example.com",
                "source",
                "target",
                True,
                False,
                True,
                install_all_apps=True,
            )

        destination_site.log_touched_tables.assert_called_once()
        destination_site.migrate.assert_not_called()
        destination_site.disable_maintenance_mode.assert_not_called()

    def test_update_site_without_installation_keeps_migrate_only_behavior(self):
        server = self._get_server({})
        server.move_site = MagicMock()
        server.reload_nginx = MagicMock()
        destination_site = MagicMock()

        with patch("agent.server.Bench"), patch(
            "agent.server.Site", side_effect=[MagicMock(), destination_site]
        ):
            Server.update_site_migrate_job.__wrapped__(
                server, "example.com", "source", "target", True, False, True
            )

        destination_site.install_apps.assert_not_called()
        destination_site.migrate.assert_called_once_with(skip_search_index=True, skip_failing_patches=False)
        destination_site.log_touched_tables.assert_called_once()
        destination_site.disable_maintenance_mode.assert_called_once()

    def test_migrate_route_passes_skip_migrate(self):
        server = MagicMock()
        server.update_site_migrate_job.return_value = "job-1"
        payload = {"target": "bench-target", "skip_migrate": True}

        with web.application.test_request_context(json=payload), patch.object(
            web, "Server", return_value=server
        ):
            result = web.update_site_migrate.__wrapped__("bench-source", "example.com")

        self.assertEqual(result, {"job": "job-1"})
        self.assertTrue(server.update_site_migrate_job.call_args.args[-1])


if __name__ == "__main__":
    unittest.main()
