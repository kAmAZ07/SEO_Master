"""Общий runner не читает рабочий dotenv и не разрешает опасные действия."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

from scripts import backend, project


class ProjectCommandTests(unittest.TestCase):
    def test_tilda_adapter_never_gets_the_shared_gateway_key(self) -> None:
        root = Path(__file__).resolve().parents[2]
        services = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
        key = "TILDA_WEBHOOK_FORWARD_API_KEY"
        recipients = {name for name, spec in services.items() if key in spec.get("environment", {})}
        self.assertEqual(recipients, {"tilda-adapter", "client-api-gateway"})
        for name in recipients:
            self.assertEqual(services[name]["environment"][key], "${TILDA_WEBHOOK_FORWARD_API_KEY:?bootstrap required}")
        adapter = services["tilda-adapter"]["environment"]
        self.assertNotIn("INTERNAL_API_KEY", adapter)
        self.assertNotIn("${INTERNAL_API_KEY", str(adapter))

    def test_legacy_demo_commands_fail_closed_before_importing_database(self) -> None:
        root = Path(__file__).resolve().parents[2]
        for script in ('seed_demo_data.py', 'cleanup_demo_data.py'):
            for profile in ('test', 'staging', 'production'):
                with self.subTest(script=script, profile=profile):
                    environment = {**project.build_environment(), 'ENVIRONMENT': profile,
                                   'DATABASE_URL': 'invalid-dsn-with-fixture-private-value'}
                    result = subprocess.run(
                        [sys.executable, '-I', '-B', str(root / 'scripts' / script)], cwd=root,
                        env=environment, check=False, capture_output=True, encoding='utf-8', timeout=15,
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn('DEMO_COMMAND_DISABLED', result.stderr)
                    self.assertNotIn('fixture-private-value', result.stdout + result.stderr)
                    self.assertEqual(result.stdout, '')

    def test_windows_bootstrap_removes_foreign_explicit_permissions(self) -> None:
        if os.name != "nt":
            # POSIX has no Windows ACEs; its permission boundary is tested below.
            self.assertNotEqual(os.name, "nt")
            return
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = root / ".seo-local/dev"
            state.mkdir(parents=True)
            subprocess.run(
                ["icacls.exe", str(state), "/grant", "*S-1-1-0:(OI)(CI)R"],
                check=True, capture_output=True,
            )
            path = project.bootstrap(root, "dev")
            project.validate_private_permissions(state)
            project.validate_private_permissions(path)
            # A direct file ACE must be rejected before reading existing key bytes.
            subprocess.run(
                ["icacls.exe", str(path), "/grant", "*S-1-1-0:R"],
                check=True, capture_output=True,
            )
            with patch.object(Path, "read_text", side_effect=AssertionError("secret read")), self.assertRaises(ValueError):
                project.load_configuration(root, "dev")
            with self.assertRaises(ValueError):
                project.bootstrap(root, "dev")

    def test_powershell_wrapper_fails_when_python_cannot_launch(self) -> None:
        executable = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
        if executable is None:
            raise RuntimeError("Для проверки PowerShell-оболочки нужен PowerShell")
        wrapper = Path(__file__).resolve().parents[2] / "scripts/project.ps1"
        result = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-File", str(wrapper),
             "-Action", "up", "-Python", "seo-nonexistent-python-for-regression"],
            capture_output=True, check=False, timeout=20,
        )
        self.assertNotEqual(result.returncode, 0)

    def test_powershell_wrapper_preserves_real_runner_exit_codes(self) -> None:
        executable = shutil.which("powershell.exe" if os.name == "nt" else "pwsh")
        if executable is None:
            raise RuntimeError("Для проверки PowerShell-оболочки нужен PowerShell")
        wrapper = Path(__file__).resolve().parents[2] / "scripts/project.ps1"
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / ("python fixture.cmd" if os.name == "nt" else "python-fixture")
            for exit_code in (0, 2, 7):
                fixture.write_text(
                    f"@exit /b {exit_code}\r\n" if os.name == "nt"
                    else f"#!/bin/sh\nexit {exit_code}\n",
                    encoding="ascii",
                )
                fixture.chmod(0o700)
                result = subprocess.run(
                    [executable, "-NoProfile", "-NonInteractive", "-File", str(wrapper),
                     "-Action", "up", "-Python", str(fixture)],
                    capture_output=True, check=False, timeout=20,
                )
                self.assertEqual(result.returncode, exit_code)

    def test_common_gate_covers_every_backend_profile_and_resolves_php_from_path(self) -> None:
        self.assertEqual(set(project.BACKEND_PROFILES), {item.name for item in backend.PROFILES})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = root / "tests/wordpress/run.py"
            runner.parent.mkdir(parents=True)
            runner.write_text("# fixture\n", encoding="utf-8")
            tools = root / "tools"
            tools.mkdir()
            fixture = tools / ("python.exe" if os.name == "nt" else "python")
            fixture.touch()
            alias = str(tools / ".." / "tools" / fixture.name)
            for executable in (sys.executable, alias):
                with self.subTest(executable=executable):
                    with (
                        patch.object(sys, "executable", executable),
                        patch("scripts.project.run_checked", return_value=0) as run,
                        patch("scripts.project.check_frontend", return_value=0),
                        patch("scripts.project.shutil.which", return_value=executable),
                    ):
                        self.assertEqual(project.check_quality(root, "test", "php"), 0)
                    self.assertEqual(
                        run.call_args_list[-1].args[0],
                        [executable, "-B", str(runner), "--php", str(Path(executable).resolve(strict=True))],
                    )

    def test_remote_or_malformed_docker_transports_are_rejected_before_daemon_call(self) -> None:
        for endpoint in (
            "npipe:////remote-host/pipe/docker_engine",
            "npipe:////./pipe/../docker_engine",
            "unix://remote-host/docker.sock", "unix:///../docker.sock",
            "unix:///var/run/docker.sock?remote=1", "tcp://127.0.0.1:2375",
        ):
            with (
                self.subTest(endpoint=endpoint),
                patch("scripts.project.subprocess.run", return_value=SimpleNamespace(
                    stdout=endpoint, returncode=0,
                )) as run,
                self.assertRaises(ValueError),
            ):
                project.require_local_docker()
            self.assertEqual(run.call_count, 1)
        for endpoint in ("npipe:////./pipe/dockerDesktopLinuxEngine", "unix:///var/run/docker.sock"):
            with patch("scripts.project.subprocess.run", side_effect=(
                SimpleNamespace(stdout=endpoint, returncode=0),
                SimpleNamespace(stdout="linux", returncode=0),
            )):
                project.require_local_docker()

    def test_php_executable_is_canonicalized_before_changing_child_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            executable = workspace / ("php.exe" if os.name == "nt" else "php")
            executable.write_text("# fixture\n", encoding="ascii")
            executable.chmod(0o700)
            relative_executable = os.path.relpath(executable, Path.cwd())
            self.assertIsNotNone(shutil.which(relative_executable))
            root = workspace / "checkout"
            runner = root / "tests/wordpress/run.py"
            runner.parent.mkdir(parents=True)
            runner.write_text("# fixture\n", encoding="ascii")
            with (
                patch("scripts.project.run_checked", return_value=0) as run,
                patch("scripts.project.check_frontend", return_value=0),
            ):
                self.assertEqual(project.check_quality(root, "test", relative_executable), 0)
            self.assertEqual(run.call_args_list[-1].args[0][-1], str(executable.resolve()))

    def test_frontend_executables_are_canonicalized_before_entering_snapshot(self) -> None:
        relative_python = os.path.relpath(sys.executable, Path.cwd())
        with (
            patch("scripts.project.shutil.which", return_value=relative_python),
            patch("scripts.project.subprocess.run", return_value=SimpleNamespace(
                stdout="v24.14.1", returncode=0,
            )) as version,
            patch("scripts.project.copy_frontend"),
            patch("scripts.project.run_checked", return_value=0) as run,
        ):
            self.assertEqual(project.check_frontend(Path.cwd(), "test"), 0)
        expected = str(Path(sys.executable).resolve())
        self.assertEqual(version.call_args.args[0][0], expected)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], expected)

    def test_frontend_home_cache_and_npm_configuration_are_owned_by_temporary_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory)
            environment = project.prepare_frontend_environment(workspace)
            for name in (
                "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "NPM_CONFIG_CACHE",
                "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG",
                "TEMP", "TMP", "TMPDIR",
            ):
                self.assertTrue(Path(environment[name]).resolve().is_relative_to(workspace.resolve()))
            for name in ("NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG"):
                self.assertEqual(Path(environment[name]).read_bytes(), b"")
            self.assertNotEqual(
                environment["NPM_CONFIG_USERCONFIG"], environment["NPM_CONFIG_GLOBALCONFIG"],
            )
            self.assertEqual(environment["NPM_CONFIG_REGISTRY"], "https://registry.npmjs.org/")

    def test_parent_environment_retains_only_os_locations_for_docker_plugin_discovery(self) -> None:
        with patch.dict(os.environ, {"PROGRAMDATA": "os-program-data"}):
            environment = project.build_environment()
        self.assertEqual(environment["PROGRAMDATA"], "os-program-data")
    def test_project_name_cannot_target_an_existing_shared_stack(self) -> None:
        valid = "seo-local-dev-" + "a" * 24
        self.assertEqual(project.validate_project_name(valid, "dev"), valid)
        for candidate in ("seo-master", "seo-master-dev", "../escape", valid + "-more"):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                project.validate_project_name(candidate, "dev")
        with self.assertRaises(ValueError):
            project.validate_project_name(valid, "prod")

    def test_compose_command_is_explicit_and_down_keeps_volumes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            environment = root / ".seo-local/dev/environment.env"
            command = project.build_compose_command(
                root, environment, "seo-local-dev-" + "a" * 24, "dev", "down",
            )
            self.assertIn("--env-file", command)
            self.assertIn(str(environment), command)
            self.assertIn("--project-name", command)
            self.assertEqual(command[-1], "down")
            for forbidden in ("-v", "--volumes", "--remove-orphans", "--rmi"):
                self.assertNotIn(forbidden, command)
            self.assertEqual(command.count("--file"), 2)
            self.assertIn(str(root / "docker-compose.dev.yml"), command)
            with self.assertRaises(ValueError):
                project.build_compose_command(
                    root, environment, "seo-local-dev-" + "a" * 24, "dev", "rm",
                )

    def test_parent_service_and_compose_variables_are_not_inherited(self) -> None:
        with patch.dict(os.environ, {
            "DATABASE_URL": "must-not-be-inherited",
            "COMPOSE_FILE": "unexpected.yml",
            "COMPOSE_PROFILES": "dangerous",
            "COMPOSE_PROJECT_NAME": "shared",
            "DOCKER_HOST": "tcp://example.invalid",
            "NODE_OPTIONS": "--require=unexpected.js",
            "NPM_CONFIG_USERCONFIG": "unexpected",
        }):
            environment = project.build_environment()
        for name in (
            "DATABASE_URL", "COMPOSE_FILE", "COMPOSE_PROFILES",
            "COMPOSE_PROJECT_NAME", "DOCKER_HOST", "NODE_OPTIONS",
            "NPM_CONFIG_USERCONFIG",
        ):
            self.assertNotIn(name, environment)

    def test_bootstrap_is_private_idempotent_and_does_not_read_working_dotenv(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".env").write_text("do-not-read", encoding="utf-8")
            path = project.bootstrap(root, "dev")
            before = path.read_bytes()
            self.assertEqual(project.bootstrap(root, "dev"), path)
            self.assertEqual(path.read_bytes(), before)
            configuration = project.load_configuration(root, "dev")
            self.assertEqual(configuration.environment_file, path)
            self.assertTrue(configuration.project_name.startswith("seo-local-dev-"))
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(ValueError):
                project.bootstrap(root, "prod")

    def test_tilda_configuration_bounds_quota_and_protects_callback_base(self) -> None:
        cases = {
            'TILDA_SYNC_ENABLED': ('true', 'false', 'yes', '1'),
            'TILDA_REQUESTS_PER_HOUR': ('1', '150', '0', '151', '-1', '1.5'),
            'TILDA_WEBHOOK_PUBLIC_URL': ('', 'https://app.example/api/tilda/webhook',
                'http://app.example/api/tilda/webhook', 'https://user:pass@app.example/api/tilda/webhook',
                'https://app.example/api/tilda/webhook?token=x', 'https://app.example/other'),
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = project.bootstrap(root, 'dev')
            original = path.read_text(encoding='utf-8')
            for name, values in cases.items():
                for index, value in enumerate(values):
                    with self.subTest(name=name, value=value):
                        path.write_text(original + f'{name}={value}\n', encoding='utf-8')
                        if index < 2:
                            project.load_configuration(root, 'dev')
                        else:
                            with self.assertRaises(ValueError):
                                project.load_configuration(root, 'dev')

    def test_configuration_rejects_unknown_values_and_linked_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = project.bootstrap(root, "dev")
            path.write_text(path.read_text(encoding="utf-8") + "DATABASE_URL=outside\n")
            with self.assertRaises(ValueError):
                project.load_configuration(root, "dev")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = project.bootstrap(root, "dev")
            os.link(path, root / "linked.env")
            with self.assertRaises(ValueError):
                project.load_configuration(root, "dev")

    def test_bootstrap_extends_legacy_executor_config_without_rotating_existing_values(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = project.bootstrap(root, "dev")
            legacy = "\n".join(line for line in path.read_text(encoding="utf-8").splitlines()
                               if line.partition("=")[0] not in {"MANAGEMENT_EXECUTOR_API_KEY", "CLIENT_EXECUTION_API_KEY",
                                                                 "BLOCK_PROPOSAL_KEY", "TILDA_WEBHOOK_FORWARD_API_KEY"}) + "\n"
            path.write_text(legacy, encoding="utf-8")
            with self.assertRaises(ValueError):
                project.load_configuration(root, "dev")
            project.bootstrap(root, "dev")
            upgraded = path.read_text(encoding="utf-8")
            self.assertTrue(upgraded.startswith(legacy))
            self.assertEqual(upgraded.count("MANAGEMENT_EXECUTOR_API_KEY="), 1)
            self.assertEqual(upgraded.count("CLIENT_EXECUTION_API_KEY="), 1)
            self.assertEqual(upgraded.count("BLOCK_PROPOSAL_KEY="), 1)
            self.assertEqual(upgraded.count("TILDA_WEBHOOK_FORWARD_API_KEY="), 1)
            project.bootstrap(root, "dev")
            self.assertEqual(path.read_text(encoding="utf-8"), upgraded)
            values = dict(line.split("=", 1) for line in upgraded.splitlines())
            for key in ("CLIENT_EXECUTION_API_KEY", "BLOCK_PROPOSAL_KEY", "TILDA_WEBHOOK_FORWARD_API_KEY",
                        "TILDA_INTERNAL_API_KEY", "MANAGEMENT_EXECUTOR_API_KEY"):
                reused = {**values, key: values["INTERNAL_API_KEY"]}
                path.write_text("".join(f"{name}={value}\n" for name, value in reused.items()), encoding="utf-8")
                with self.assertRaises(ValueError):
                    project.load_configuration(root, "dev")

    def test_shared_e2e_and_prod_start_fail_closed_before_docker(self) -> None:
        with patch("scripts.project.subprocess.run") as run:
            self.assertEqual(project.main(["e2e"]), 2)
            self.assertEqual(project.main(["e2e", "--isolated", "--mode", "prod"]), 2)
            self.assertEqual(project.main(["up", "--isolated"]), 2)
            self.assertEqual(project.main(["up", "--mode", "prod"]), 2)
            run.assert_not_called()

    def test_isolated_e2e_uses_local_context_and_never_opens_dev_configuration(self) -> None:
        context = "desktop-linux" if os.name == "nt" else "default"
        with (
            patch("scripts.project.load_configuration") as load,
            patch("scripts.project.require_local_docker") as preflight,
            patch("scripts.project.run_checked", return_value=7) as run,
        ):
            self.assertEqual(project.main(["e2e", "--isolated"]), 7)
            preflight.assert_called_once_with(context)
            run.assert_called_once_with(
                [sys.executable, "-B", "-m", "scripts.backend", "e2e-isolated"], project.ROOT,
            )
            preflight.side_effect = ValueError("remote")
            self.assertEqual(project.main(["e2e", "--isolated"]), 2)
            run.assert_called_once()
            load.assert_not_called()

    def test_e2e_pins_the_inspected_docker_context(self) -> None:
        with patch("scripts.project.subprocess.run", side_effect=(
            SimpleNamespace(stdout="unix:///var/run/docker.sock", returncode=0),
            SimpleNamespace(stdout="linux", returncode=0),
        )) as run:
            project.require_local_docker("default")
            for call in run.call_args_list:
                self.assertEqual(call.args[0][:3], ["docker", "--context", "default"])
            self.assertEqual(run.call_args_list[0].args[0][-1], "default")
        with patch("scripts.project.subprocess.run") as run, self.assertRaises(ValueError):
            project.require_local_docker("--host=remote")
        run.assert_not_called()

    def test_e2e_uses_the_locked_management_profile_and_committed_connector(self) -> None:
        with (
            patch.object(sys, "argv", ["backend.py", "e2e-isolated"]),
            patch("scripts.backend.run_in_profile", return_value=5) as run,
        ):
            self.assertEqual(backend.main(), 5)
        run.assert_called_once_with(backend.get_profile("management"), [
            "-u", "-m", "tests.e2e.hitl_browser", "--plugin-revision", "HEAD",
            "--docker-context", "desktop-linux" if os.name == "nt" else "default",
        ], child_env=project.build_environment())

    def test_dev_start_requires_migration_before_starting_apps(self) -> None:
        name = "seo-local-dev-" + "a" * 24
        config = project.Configuration(Path("fixture.env"), name)
        with (
            patch("scripts.project.load_configuration", return_value=config),
            patch("scripts.project.require_local_docker") as require_docker,
            patch("scripts.project.run_checked", side_effect=(0, 2)) as run,
        ):
            self.assertEqual(project.main(["up"]), 2)
        require_docker.assert_called_once()
        calls = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][-5:], ["up", "--wait", "--wait-timeout", "90", "postgres"])
        self.assertEqual(calls[1][-5:], ["run", "--rm", "--no-deps", "--build", "database-migrate"])
        for command in calls:
            self.assertEqual(command[command.index("--project-name") + 1], name)

    def test_make_and_powershell_are_thin_wrappers(self) -> None:
        root = Path(__file__).resolve().parents[2]
        makefile = (root / "Makefile").read_text(encoding="utf-8")
        powershell = (root / "scripts/project.ps1").read_text(encoding="utf-8")
        for action in ("bootstrap", "up", "test", "e2e", "lint", "build", "down"):
            self.assertIn(action, makefile)
            self.assertIn(action, powershell)
        self.assertIn("scripts/project.py", makefile)
        self.assertIn("project.py", powershell)
        self.assertIn("e2e --isolated", makefile)
        self.assertIn("--isolated", powershell)
        self.assertNotIn("docker compose", makefile)
        self.assertNotIn("docker compose", powershell)
