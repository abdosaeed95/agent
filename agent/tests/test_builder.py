# Copyright (c) 2026, Fodista and contributors
# See license.txt

import json
import unittest
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from agent.builder import ImageBuilder


class TestImageBuilder(unittest.TestCase):
    def get_builder(
        self,
        no_push=False,
        maximum_compression=True,
        apply_new_build=True,
        build_slave_image=False,
    ):
        compression = {
            "image_compression": "zstd",
            "image_compression_level": 22,
            "force_compression": True,
            "oci_mediatypes": True,
        }
        with patch("agent.builder.Base.__init__", return_value=None):
            return ImageBuilder(
                filename="context.tar.gz",
                image_repository="registry.example.com/fodista/bench",
                image_tag="candidate",
                no_cache=False,
                no_push=no_push,
                registry={
                    "url": "registry.example.com",
                    "username": "user",
                    "password": "password",
                },
                platform="linux/amd64",
                apply_new_build=apply_new_build,
                build_slave_image=build_slave_image,
                **(compression if maximum_compression else {}),
            )

    def test_legacy_build_uses_original_local_build_command(self):
        command = self.get_builder(apply_new_build=False)._get_build_command()

        self.assertEqual(
            command,
            "docker buildx build --platform linux/amd64 -t registry.example.com/fodista/bench:candidate - ",
        )

    @patch("agent.builder.is_registry_healthy", side_effect=[True, True])
    @patch("agent.builder.docker.from_env")
    def test_legacy_build_uses_original_registry_push(self, from_env, _registry):
        builder = self.get_builder(apply_new_build=False)
        from_env.return_value.images.push.return_value = []

        builder._push_legacy_docker_image()

        from_env.return_value.images.push.assert_called_once_with(
            builder.image_repository,
            builder.image_tag,
            stream=True,
            decode=True,
            auth_config={
                "username": "user",
                "password": "password",
                "serveraddress": "registry.example.com",
            },
        )

    def test_build_command_pushes_maximum_zstd_compression(self):
        command = self.get_builder()._get_build_command()

        self.assertIn("type=image", command)
        self.assertIn("--builder press-image-builder", command)
        self.assertIn("push=true", command)
        self.assertIn("compression=zstd", command)
        self.assertIn("compression-level=22", command)
        self.assertIn("force-compression=true", command)
        self.assertIn("oci-mediatypes=true", command)
        self.assertIn("name-canonical=true", command)

    def test_default_compression_preserves_existing_clients(self):
        command = self.get_builder(maximum_compression=False)._get_build_command()

        self.assertIn("compression=gzip", command)
        self.assertIn("compression-level=0", command)
        self.assertIn("force-compression=false", command)
        self.assertIn("oci-mediatypes=false", command)

    def test_no_push_build_stays_local(self):
        command = self.get_builder(no_push=True)._get_build_command()

        self.assertIn("--load", command)
        self.assertNotIn("--output", command)
        self.assertNotIn("push=true", command)

    @patch("agent.builder.is_registry_healthy", return_value=True)
    @patch("agent.builder.subprocess.run")
    def test_slave_build_reuses_context_and_preserves_primary_digest(self, run, _registry):
        builder = self.get_builder(build_slave_image=True)
        builder.data = {}
        builder.job = Mock()
        builder.step = Mock()
        builder.publish_data = Mock()
        builder._ensure_buildx_builder = Mock()
        builder._get_build_environment = Mock(return_value={})

        def build(command, environment, input_filepath):
            self.assertEqual(input_filepath, builder.filepath)
            tag = "candidate-slave" if "-f Dockerfile.slave" in command else "candidate"
            self.assertIn(f"-t {builder.image_repository}:{tag} ", command)
            self.assertIn(f"name={builder.image_repository}:{tag},push=true,compression=zstd", command)
            Path(builder.metadata_file).write_text(json.dumps({"containerimage.digest": f"sha256:{tag}"}))
            yield "#1 DONE 1.0s\n"

        with TemporaryDirectory() as directory, patch("agent.builder.Step"):
            builder.metadata_file = f"{directory}/metadata.json"
            builder._run = build
            result = builder._build_and_push()

        self.assertEqual(result["image_digest"], "sha256:candidate")
        self.assertEqual(result["slave_image_digest"], "sha256:candidate-slave")
        self.assertEqual(
            [call.args[0][-1] for call in run.call_args_list],
            [f"{builder.image_repository}:{tag}@sha256:{tag}" for tag in ("candidate", "candidate-slave")],
        )
        self.assertEqual(len(builder.output["push"]), 2)
        self.assertEqual(builder.output["build"].count("#1 DONE 1.0s\n"), 1)

    def test_slave_cannot_reuse_primary_build_metadata(self):
        builder = self.get_builder(build_slave_image=True)
        builder.data = {}
        builder.publish_data = Mock()
        builder._run = Mock(return_value=[])
        with TemporaryDirectory() as directory:
            builder.metadata_file = f"{directory}/metadata.json"
            Path(builder.metadata_file).write_text('{"containerimage.digest":"sha256:primary"}')
            builder._build_variant({}, slave=True)
        with self.assertRaisesRegex(RuntimeError, "digest"):
            builder._verify_pushed_image(slave=True)

    @patch.object(ImageBuilder, "_push_docker_image")
    @patch.object(ImageBuilder, "_build_image")
    def test_builds_one_image(self, build_image, _push_image):
        builder = self.get_builder()
        builder.data = {}

        builder._build_and_push()

        build_image.assert_called_once_with()

    @patch.object(ImageBuilder, "_push_docker_image")
    @patch.object(ImageBuilder, "_build_image")
    def test_no_push_builds_once_without_push(self, build_image, push_image):
        builder = self.get_builder(no_push=True)
        builder.data = {}

        builder._build_and_push()

        build_image.assert_called_once_with()
        push_image.assert_not_called()

    @patch("agent.builder.subprocess.run")
    def test_pushed_digest_is_verified(self, run):
        builder = self.get_builder()
        builder.image_digest = "sha256:abc123"
        builder.docker_config_directory = "/tmp/docker-config"

        builder._verify_pushed_image()

        self.assertIn(
            "registry.example.com/fodista/bench:candidate@sha256:abc123",
            run.call_args.args[0],
        )
        self.assertEqual(run.call_args.kwargs["timeout"], 5 * 60)

    @patch("agent.builder.is_registry_healthy", return_value=True)
    @patch.object(ImageBuilder, "_verify_pushed_image")
    def test_verifies_one_published_digest(self, verify, _registry):
        builder = self.get_builder()
        builder.data = {}
        builder.image_digest = "sha256:abc123"
        builder.job = Mock()
        builder.job.model.id = 1
        builder.step = Mock()
        builder.publish_data = Mock()

        output = builder._push_docker_image()

        verify.assert_called_once_with()
        self.assertEqual(
            [item["id"] for item in output],
            [
                "registry.example.com/fodista/bench:candidate",
            ],
        )

    def test_push_fails_without_digest(self):
        builder = self.get_builder()

        with self.assertRaisesRegex(RuntimeError, "did not return an image digest"):
            builder._verify_pushed_image()

    def test_registry_push_failure_is_retryable(self):
        builder = self.get_builder()
        builder.output["build"] = ["ERROR: failed to push: connection reset by peer\n"]

        self.assertTrue(builder._is_retryable_registry_failure())

    def test_dockerfile_failure_is_not_retryable(self):
        builder = self.get_builder()
        builder.output["build"] = ['ERROR: process "/bin/sh -c false" did not complete successfully\n']

        self.assertFalse(builder._is_retryable_registry_failure())

    def test_retry_ignores_previous_attempt_output(self):
        builder = self.get_builder()
        builder.output["build"] = [
            "failed to push: connection reset by peer\n",
            'ERROR: process "/bin/sh -c false" did not complete successfully\n',
        ]

        self.assertFalse(builder._is_retryable_registry_failure(output_start=1))

    @patch.object(ImageBuilder, "_build_image")
    def test_failed_build_cannot_complete_successfully(self, build_image):
        builder = self.get_builder(no_push=True)
        build_image.side_effect = lambda: setattr(builder, "build_failed", True)

        with self.assertRaisesRegex(RuntimeError, "build or registry push failed"):
            builder._build_and_push()

    @patch("agent.builder.subprocess.run")
    def test_missing_builder_uses_docker_container_driver(self, run):
        run.side_effect = [
            CompletedProcess([], 1, stdout=""),
            CompletedProcess([], 0, stdout=""),
            CompletedProcess([], 0, stdout=""),
        ]
        environment = {"BUILDX_CONFIG": "/persistent/docker/buildx"}

        self.get_builder()._ensure_buildx_builder(environment)

        self.assertEqual(run.call_args_list[1].args[0][-2:], ["--driver", "docker-container"])
        self.assertEqual(run.call_args_list[2].args[0][-1], "--bootstrap")
        self.assertIs(run.call_args_list[0].kwargs["env"], environment)
        self.assertIs(run.call_args_list[1].kwargs["env"], environment)
        self.assertIs(run.call_args_list[2].kwargs["env"], environment)

    @patch("agent.builder.tempfile.mkdtemp", return_value="/tmp/docker-config")
    @patch("agent.builder.subprocess.run")
    def test_registry_password_uses_stdin_and_keeps_builder_config(self, run, _mkdtemp):
        with patch.dict("agent.builder.os.environ", {"DOCKER_CONFIG": "/persistent/docker"}, clear=True):
            environment = self.get_builder()._get_build_environment()

        command = run.call_args.args[0]
        self.assertIn("--password-stdin", command)
        self.assertNotIn("password", command)
        self.assertEqual(command[2], "registry.example.com")
        self.assertEqual(run.call_args.kwargs["input"], "password")
        self.assertEqual(environment["DOCKER_CONFIG"], "/tmp/docker-config")
        self.assertEqual(environment["BUILDX_CONFIG"], "/persistent/docker/buildx")

    @patch("agent.builder.time.sleep")
    @patch("agent.builder.subprocess.run")
    def test_registry_login_retries_transient_failure(self, run, sleep):
        run.side_effect = [
            CalledProcessError(1, ["docker", "login"]),
            CompletedProcess([], 0),
        ]
        builder = self.get_builder()
        builder.docker_config_directory = "/tmp/docker-config"

        builder._login_to_registry({})

        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(builder.REGISTRY_RETRY_DELAY)

    @patch("agent.builder.subprocess.run")
    def test_docker_hub_login_uses_canonical_server(self, run):
        builder = self.get_builder()
        builder.registry["url"] = "registry-1.docker.io"
        builder.docker_config_directory = "/tmp/docker-config"

        builder._login_to_registry({})

        self.assertEqual(run.call_args.args[0][2], "docker.io")


if __name__ == "__main__":
    unittest.main()
