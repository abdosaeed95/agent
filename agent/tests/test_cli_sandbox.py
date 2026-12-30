from __future__ import annotations

import json
import shlex
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, PropertyMock, patch

from jinja2 import Environment, PackageLoader

from agent.bench import Bench
from agent.cli_sandbox import POLICY_LABEL, PROFILE_NAME, SECCOMP_PROFILE, setup_cli_sandbox


class TestBenchCLISandbox(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bench = object.__new__(Bench)
        self.bench.name = "test-bench"
        self.bench.sites_directory = str(self.root / "sites")
        self.bench.logs_directory = str(self.root / "logs")
        self.bench.config_directory = str(self.root / "config")
        self.bench.mounts = None
        self.bench.execute = MagicMock(return_value={"output": ""})
        self.config = {
            "single_container": True,
            "cli_sandbox": True,
            "docker_image": "example/bench:test",
            "web_port": 8000,
            "socketio_port": 9000,
            "codeserver_port": 8088,
        }
        patcher = patch.object(Bench, "bench_config", new_callable=PropertyMock, return_value=self.config)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_opted_in_bench_is_verified_before_replacing_its_container(self):
        self.bench.start()
        commands = [call.args[0] for call in self.bench.execute.call_args_list]
        self.assertIn("--entrypoint /usr/bin/bwrap", commands[0])
        self.assertIn("--rm --pull never --network none -u frappe", commands[0])
        self.assertEqual(commands[1:3], ["docker stop test-bench", "docker rm test-bench"])
        for command in (commands[0], commands[-1]):
            args = shlex.split(command)
            self.assertIn(f"seccomp={SECCOMP_PROFILE}", args)
            self.assertIn(f"apparmor={PROFILE_NAME}", args)
            self.assertIn("systempaths=unconfined", args)
            self.assertIn("no-new-privileges", args)
            self.assertIn(f"{POLICY_LABEL}=1", args)
            self.assertNotIn("--privileged", args)
            self.assertNotIn("--cap-add", args)

    def test_vm_bridge_mount_is_read_only_and_requires_an_explicit_boolean(self):
        template = Environment(loader=PackageLoader("agent", "templates")).get_template(
            "bench/docker-compose.yml.jinja2"
        )
        mount = "/var/lib/press-shell/root/bridge:/run/press-shell:ro"
        for value in (True, False, "true", None, 1):
            with self.subTest(value=value):
                self.config["shared_shell"] = value
                self.bench.start()
                args = shlex.split(self.bench.execute.call_args.args[0])
                self.assertEqual(mount in args, value is True)
                self.assertNotIn("/dev/kvm", args)
                self.assertNotIn("shell.sock", self.bench.execute.call_args.args[0])
                compose = template.render(**self.config)
                self.assertEqual(compose.count(mount), 5 if value is True else 0)

    def test_running_bench_refreshes_the_mount_on_opt_in_and_revocation(self):
        self.config["socketio_port"] = 9000
        self.bench.update_config = MagicMock()
        self.bench.setup_nginx = MagicMock()
        self.bench.update_supervisor = MagicMock()
        self.bench.update_runtime_limits = MagicMock()
        self.bench.deploy = MagicMock()
        for old, new, expected in [(None, False, 0), (False, True, 1), (True, True, 0), (True, False, 1)]:
            with self.subTest(old=old, new=new):
                self.bench.deploy.reset_mock()
                self.config["shared_shell"] = new
                before = dict(self.config, shared_shell=old)
                with patch.object(Bench, "bench_config", new_callable=PropertyMock) as config:
                    config.side_effect = [before, self.config, self.config]
                    Bench.update_config_job.__wrapped__(self.bench, {}, self.config)
                self.assertEqual(self.bench.deploy.call_count, expected)

    def test_failed_sandbox_check_preserves_the_running_container(self):
        self.bench.execute.side_effect = RuntimeError("sandbox failed")
        with self.assertRaisesRegex(RuntimeError, "sandbox failed"):
            self.bench.start()
        self.assertEqual(self.bench.execute.call_count, 1)
        self.assertNotIn("docker stop", self.bench.execute.call_args.args[0])

    def test_invalid_launch_configuration_preserves_the_running_container(self):
        self.config.pop("codeserver_port")
        with self.assertRaises(KeyError):
            self.bench.start()
        self.assertEqual(self.bench.execute.call_count, 1)
        self.assertNotIn("docker stop", self.bench.execute.call_args.args[0])

    def test_benches_without_boolean_opt_in_keep_existing_docker_security_defaults(self):
        for value in (None, False, "true", 1):
            with self.subTest(value=value):
                self.config["cli_sandbox"] = value
                self.bench.execute.reset_mock()
                self.bench.start()
                self.assertEqual(self.bench.execute.call_count, 3)
                command = self.bench.execute.call_args.args[0]
                self.assertNotIn("--security-opt", command)
                self.assertNotIn(POLICY_LABEL, command)

    def test_legacy_stack_deploy_is_preserved(self):
        self.config["single_container"] = False
        self.bench.start()
        self.assertEqual(self.bench.execute.call_count, 1)
        self.assertTrue(self.bench.execute.call_args.args[0].startswith("docker stack deploy"))

    def test_policy_loader_supports_old_and_new_apparmor_parsers(self):
        for major, expected in ((3, False), (4, True)):
            with self.subTest(major=major), patch(
                "agent.cli_sandbox.APPARMOR_PROFILE", self.root / PROFILE_NAME
            ), patch(
                "agent.cli_sandbox.subprocess.check_output",
                return_value=f"AppArmor parser version {major}.0.0\n",
            ), patch("agent.cli_sandbox.subprocess.run") as run:
                setup_cli_sandbox()
                policy = self.root / PROFILE_NAME
                text = policy.read_text()
                self.assertEqual("  userns," in text, expected)
                self.assertIn("  deny @{PROC}/{bus,fs,irq,sys}{,/**} wklx,", text)
                self.assertEqual(policy.stat().st_mode & 0o777, 0o644)
                self.assertEqual(run.call_args.args[0][:2], ["apparmor_parser", "--replace"])
                self.assertTrue(run.call_args.kwargs["check"])

    def test_rejected_profile_preserves_the_previous_persistent_policy(self):
        policy = self.root / PROFILE_NAME
        policy.write_text("previous policy")
        with patch("agent.cli_sandbox.APPARMOR_PROFILE", policy), patch(
            "agent.cli_sandbox.subprocess.check_output", return_value="AppArmor parser version 3.0.0\n"
        ), patch(
            "agent.cli_sandbox.subprocess.run", side_effect=RuntimeError("invalid policy")
        ), self.assertRaisesRegex(RuntimeError, "invalid policy"):
            setup_cli_sandbox()
        self.assertEqual(policy.read_text(), "previous policy")
        self.assertEqual(list(self.root.glob(f".{PROFILE_NAME}-*")), [])

    def test_seccomp_keeps_default_denial_and_restricts_unshare_to_user_namespaces(self):
        policy = json.loads(SECCOMP_PROFILE.read_text())
        self.assertEqual(policy["defaultAction"], "SCMP_ACT_ERRNO")
        unshare = next(rule for rule in policy["syscalls"] if rule["names"] == ["unshare"])
        self.assertEqual(unshare["args"], [{"index": 0, "value": 0x10000000, "op": "SCMP_CMP_EQ"}])
        self.assertFalse(
            any("bpf" in rule["names"] and not rule.get("includes") for rule in policy["syscalls"])
        )
