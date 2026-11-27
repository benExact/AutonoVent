"""Mocked tests for the production deployment workflow. They do not contact the Droplet."""

from __future__ import annotations

import io
import unittest
from contextlib import redirect_stderr, redirect_stdout

from deployment.deploy import (
    COMPOSE_FILE,
    Config,
    CommandResult,
    Deployer,
    DeploymentError,
    load_config,
    main,
    redact,
    script_git,
    script_rollback,
    ssh_argv,
)


class FakeTransport:
    def __init__(self, outputs=None, failures=None):
        self.outputs = outputs or {}
        self.failures = failures or {}
        self.steps: list[str] = []
        self.scripts: list[str] = []

    def run(self, step: str, script: str, timeout: int) -> CommandResult:
        self.steps.append(step)
        self.scripts.append(script)
        if step in self.failures:
            return CommandResult(1, self.failures[step], "")
        return CommandResult(0, self.outputs.get(step, "OMNIPROD_OK=1\n"), "")


def config() -> Config:
    item = Config()
    item.validate()
    return item


def ready_outputs() -> dict[str, str]:
    revision = "OMNIPROD_CURRENT<<EOF\n20261109_0019 (head)\nEOF\nOMNIPROD_HEADS<<EOF\n20261109_0019 (head)\nEOF\n"
    return {
        "Git deployment": "OMNIPROD_PREVIOUS=abc1234\nOMNIPROD_NEW=def5678\n",
        "Database backup": "OMNIPROD_BACKUP_PATH=/var/backups/omniprod/omniprod-test.dump\nOMNIPROD_BACKUP_BYTES=1200\n",
        "Database revisions": revision,
        "Database revision check": revision,
    }


def deploy(transport: FakeTransport, **kwargs) -> tuple[int, Deployer]:
    deployer = Deployer(config(), transport)
    code = deployer.execute(
        dry_run=kwargs.get("dry_run", False),
        skip_frontend=kwargs.get("skip_frontend", False),
        skip_migrations=kwargs.get("skip_migrations", False),
        rollback_code=kwargs.get("rollback_code", ""),
    )
    return code, deployer


class DeploymentTests(unittest.TestCase):
    def test_ssh_failure_stops_before_preflight(self):
        transport = FakeTransport(failures={"SSH connectivity": "OMNIPROD_ERROR=connection refused\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "SSH connectivity")
        self.assertNotIn("Pre-deployment checks", transport.steps)

    def test_dirty_working_tree_stops_before_git_pull(self):
        transport = FakeTransport(failures={"Pre-deployment checks": "OMNIPROD_DIRTY=1\nOMNIPROD_ERROR=The server checkout has uncommitted changes.\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Pre-deployment checks")
        self.assertNotIn("Git deployment", transport.steps)
        self.assertNotIn("reset --hard", script_git(config()))
        self.assertNotIn("clean -fd", script_git(config()))
        self.assertIn("git pull --ff-only", script_git(config()))

    def test_git_pull_failure_stops_before_docker(self):
        transport = FakeTransport(failures={"Git deployment": "OMNIPROD_ERROR=fast-forward refused\n"})
        with self.assertRaises(DeploymentError):
            deploy(transport)
        self.assertNotIn("Backend Docker build", transport.steps)

    def test_docker_build_failure_stops_before_backup_and_migration(self):
        transport = FakeTransport(failures={"Backend Docker build": "OMNIPROD_ERROR=build failed\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Backend Docker build")
        self.assertNotIn("Database backup", transport.steps)
        self.assertNotIn("Database migrations", transport.steps)

    def test_backend_health_failure_stops_before_migration(self):
        transport = FakeTransport(failures={"Backend Docker build": "OMNIPROD_ERROR=The API did not become healthy.\n"})
        with self.assertRaises(DeploymentError):
            deploy(transport)
        self.assertNotIn("Database migrations", transport.steps)

    def test_backup_failure_stops_before_migration(self):
        transport = FakeTransport(ready_outputs(), failures={"Database backup": "OMNIPROD_ERROR=backup failed\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Database backup")
        self.assertNotIn("Database migrations", transport.steps)

    def test_invalid_backup_archive_stops_before_migration(self):
        outputs = ready_outputs()
        outputs["Database backup"] = "OMNIPROD_OK=1\n"
        transport = FakeTransport(outputs)
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Database backup")
        self.assertNotIn("Database migrations", transport.steps)

    def test_pending_migration_runs_only_after_backup(self):
        outputs = ready_outputs()
        outputs["Database revisions"] = "OMNIPROD_CURRENT<<EOF\n20261109_0017\nEOF\nOMNIPROD_HEADS<<EOF\n20261109_0019 (head)\nEOF\n"
        transport = FakeTransport(outputs)
        code, deployer = deploy(transport)
        self.assertEqual(code, 0)
        self.assertLess(transport.steps.index("Database backup"), transport.steps.index("Database migrations"))
        self.assertIn("20261109_0019", deployer.report.render(color=False))

    def test_multiple_heads_stop_before_backup(self):
        outputs = ready_outputs()
        outputs["Database revisions"] = "OMNIPROD_CURRENT<<EOF\n20261109_0019\nEOF\nOMNIPROD_HEADS<<EOF\n20261109_0019 (head)\nabcdef123456 (head)\nEOF\n"
        transport = FakeTransport(outputs)
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Database migrations")
        self.assertNotIn("Database backup", transport.steps)

    def test_migration_failure_reports_backup_and_stops(self):
        outputs = ready_outputs()
        outputs["Database revisions"] = "OMNIPROD_CURRENT<<EOF\n20261109_0017\nEOF\nOMNIPROD_HEADS<<EOF\n20261109_0019 (head)\nEOF\n"
        transport = FakeTransport(outputs, failures={"Database migrations": "OMNIPROD_ERROR=migration failed\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertIn("/var/backups/omniprod/omniprod-test.dump", caught.exception.message)
        self.assertNotIn("Nginx configuration", transport.steps)

    def test_nginx_failure_stops_before_public_health(self):
        transport = FakeTransport(ready_outputs(), failures={"Nginx configuration": "OMNIPROD_ERROR=nginx test failed\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Nginx configuration")
        self.assertNotIn("Production health checks", transport.steps)

    def test_public_health_failure_marks_deployment_failed(self):
        transport = FakeTransport(ready_outputs(), failures={"Production health checks": "OMNIPROD_ERROR=homepage failed\n"})
        with self.assertRaises(DeploymentError) as caught:
            deploy(transport)
        self.assertEqual(caught.exception.stage, "Production health checks")
        self.assertIn("Nginx configuration", transport.steps)

    def test_successful_deployment_report(self):
        transport = FakeTransport(ready_outputs())
        code, deployer = deploy(transport)
        rendered = deployer.report.render(color=False)
        self.assertEqual(code, 0)
        self.assertIn("DEPLOYMENT SUCCESSFUL", rendered)
        self.assertIn("abc1234", rendered)
        self.assertIn("def5678", rendered)
        self.assertIn("/var/backups/omniprod/omniprod-test.dump", rendered)
        self.assertNotIn("FAILED", rendered)

    def test_dry_run_does_not_change_production(self):
        transport = FakeTransport()
        code, deployer = deploy(transport, dry_run=True)
        rendered = deployer.report.render(color=False)
        self.assertEqual(code, 0)
        self.assertIn("PLANNED", rendered)
        self.assertNotIn("Git deployment", transport.steps)
        self.assertNotIn("Backend Docker build", transport.steps)
        self.assertNotIn("Database migrations", transport.steps)

    def test_skip_migrations_does_not_upgrade_or_back_up(self):
        outputs = ready_outputs()
        outputs["Database revisions"] = "OMNIPROD_CURRENT<<EOF\n20261109_0017\nEOF\nOMNIPROD_HEADS<<EOF\n20261109_0019 (head)\nEOF\n"
        transport = FakeTransport(outputs)
        code, deployer = deploy(transport, skip_migrations=True)
        rendered = deployer.report.render(color=False)
        self.assertEqual(code, 2)
        self.assertIn("WARNING", rendered)
        self.assertNotIn("Database backup", transport.steps)
        self.assertNotIn("Database migrations", transport.steps)

    def test_lock_failure_stops_the_workflow(self):
        transport = FakeTransport(failures={"Deployment lock": "OMNIPROD_LOCK=busy\nOMNIPROD_ERROR=locked\n"})
        with self.assertRaises(DeploymentError):
            deploy(transport)
        self.assertNotIn("Pre-deployment checks", transport.steps)

    def test_rollback_uses_keep_and_does_not_downgrade(self):
        script = script_rollback(config(), "abc1234")
        self.assertIn("git reset --keep", script)
        self.assertNotIn("reset --hard", script)
        self.assertNotIn("alembic downgrade", script)
        transport = FakeTransport({"Code rollback": "OMNIPROD_PREVIOUS=def5678\nOMNIPROD_NEW=abc1234\nOMNIPROD_ROLLBACK=ok\n"})
        code, deployer = deploy(transport, rollback_code="abc1234")
        self.assertEqual(code, 0)
        self.assertNotIn("Database migrations", transport.steps)
        self.assertIn("Database migrations were not changed.", deployer.report.render(color=False))

    def test_credentials_are_redacted(self):
        leaked = "postgresql+psycopg://owner:secret-password@db.example:25060/omniprod"
        self.assertNotIn("secret-password", redact(leaked))
        self.assertNotIn("DATABASE_URL=secret", redact("DATABASE_URL=secret"))

    def test_unsafe_host_is_rejected(self):
        with self.assertRaises(DeploymentError):
            load_config(None, "165.22.122.31;rm -rf /")

    def test_development_compose_file_is_rejected(self):
        item = Config(compose_file="docker-compose.yml")
        with self.assertRaises(DeploymentError):
            item.validate()
        self.assertEqual(COMPOSE_FILE, "docker-compose.production.yml")

    def test_ssh_command_is_not_a_shell_string(self):
        command = ssh_argv(config(), "echo hi")
        self.assertIsInstance(command, list)
        self.assertNotIn("BatchMode=yes", command)
        self.assertNotIn("PubkeyAuthentication=no", command)
        self.assertNotIn("s3cret-passphrase", command)
        self.assertEqual(command[:3], ["ssh", "-o", "StrictHostKeyChecking=accept-new"])
        self.assertIn("root@165.22.122.31", command)
        self.assertEqual(command[-3:], ["bash", "-lc", "'echo hi'"])

    def test_remote_script_does_not_use_stdin(self):
        import shlex

        from deployment.deploy import remote_command

        script = remote_command("echo ready\n")
        self.assertNotIn("\n", script)
        self.assertIn("base64 -d", script)
        self.assertNotIn("ready", script)
        parsed = shlex.split(" ".join(ssh_argv(config(), script)[-3:]))
        self.assertEqual(parsed[:2], ["bash", "-lc"])
        self.assertEqual(parsed[2], script)

    def test_help_and_dry_run_entrypoint(self):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            with self.assertRaises(SystemExit) as caught:
                main(["--help"])
        self.assertEqual(caught.exception.code, 0)
        self.assertIn("--dry-run", stdout.getvalue())
        self.assertIn("--skip-migrations", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
