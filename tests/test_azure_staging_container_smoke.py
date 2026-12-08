"""Test the packaged API smoke harness without requiring a Docker daemon."""

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

from scripts import azure_staging_container_smoke as harness


@pytest.fixture
def template():
    return (harness._ROOT / "deploy/azure/application.bicep").read_text(encoding="utf-8")


def test_rehearsal_uses_the_real_source_defined_aca_command(template):
    assert harness.source_api_command(template) == ("python", "/app/scripts/start_azure_staging_api.py")


@pytest.mark.parametrize("rewrite", [
    "'python', '/app/scripts/run_pilot_migrations.py'",
    "'sh', '/app/scripts/container_start.sh'",
    "targetProgram, targetPath",
])
def test_command_drift_or_variables_are_rejected_before_docker(template, rewrite, monkeypatch):
    docker = Mock(side_effect=AssertionError("unexpected docker call"))
    monkeypatch.setattr(harness.subprocess, "run", docker)
    modified = template.replace("'python', '/app/scripts/start_azure_staging_api.py'", rewrite)
    with pytest.raises(harness.ContainerSmokeError, match="^ACA_API_COMMAND_CONTRACT_CHANGED$"):
        harness.smoke(modified)
    docker.assert_not_called()


@pytest.mark.parametrize("exit_code", [0, 125, 126, 127])
def test_unexpected_exit_never_passes_even_if_code_appears_in_output(exit_code, monkeypatch):
    run = Mock(return_value=subprocess.CompletedProcess(
        [], exit_code, stdout="", stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED\n",
    ))
    monkeypatch.setattr(harness.subprocess, "run", run)
    with pytest.raises(harness.ContainerSmokeError, match="unexpected local image result"):
        harness._run("db", {}, command=harness._API_COMMAND,
                     expected_stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED")


def test_extra_output_never_passes_and_is_not_exposed(monkeypatch):
    output = "sensitive provider stack trace\nAZURE_STAGING_DATABASE_TARGET_REJECTED\n"
    run = Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr=output))
    monkeypatch.setattr(harness.subprocess, "run", run)
    with pytest.raises(harness.ContainerSmokeError, match="unexpected local image result") as error:
        harness._run("db", {}, command=harness._API_COMMAND,
                     expected_stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED")
    assert "sensitive" not in str(error.value)


def test_timeout_cleans_up_only_the_unique_local_test_container(monkeypatch):
    run = Mock(side_effect=[subprocess.TimeoutExpired("docker run", 15), subprocess.CompletedProcess([], 0)])
    monkeypatch.setattr(harness.subprocess, "run", run)
    with pytest.raises(harness.ContainerSmokeError, match="denial not observed before timeout"):
        harness._run("db", {}, command=harness._API_COMMAND,
                     expected_stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED")
    started, cleanup = (call.args[0] for call in run.call_args_list)
    container = started[started.index("--name") + 1]
    assert cleanup == ["docker", "--host", "unix:///var/run/docker.sock", "rm", "-f", container]


def test_timeout_cleanup_failure_is_reported(monkeypatch):
    run = Mock(side_effect=[subprocess.TimeoutExpired("docker run", 15), subprocess.CalledProcessError(1, "docker rm")])
    monkeypatch.setattr(harness.subprocess, "run", run)
    with pytest.raises(harness.ContainerSmokeError, match="cleanup unverified"):
        harness._run("db", {}, command=harness._API_COMMAND,
                     expected_stderr="AZURE_STAGING_DATABASE_TARGET_REJECTED")


def test_real_local_launcher_runs_through_docker_cli_shim(tmp_path, monkeypatch):
    """The shim executes real host Python/shell and verifies fake Docker inputs."""
    trace = tmp_path / "calls.jsonl"
    shim = tmp_path / "docker"
    shim.write_text(f"#!{sys.executable}\n" + r'''
import json
import os
from pathlib import Path
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["NEXA_SMOKE_TRACE"], "a", encoding="utf-8") as out:
    out.write(json.dumps(args) + "\n")
assert args[:15] == [
    "--host", "unix:///var/run/docker.sock", "run", "--rm", "--pull", "never",
    "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt",
    "no-new-privileges", "--name", args[14],
]
assert args[14].startswith("nexa-api-")
values = {}
position = 15
while args[position] == "-e":
    key, value = args[position + 1].split("=", 1)
    values[key] = value
    position += 2
assert "NEXA_EXPECT_NEVER_IN_IMAGE" not in values
env = {
    "PYTHONPATH": os.environ["PYTHONPATH"],
    "PATH": os.environ["PATH"],
    **values,
}
root = Path(os.environ["NEXA_SOURCE_TEST_ROOT"])
if args[position] == "--entrypoint":
    assert args[position + 1:position + 3] == ["python", "nexa-azure-api:ci"]
    if args[position + 3] == "-c":
        # The SDK/package code is syntax-checked here, not executed; real
        # installed SDK inspection is only possible in the built image.
        assert not values
        check = args[position + 4]
        compile(check, "<image SDK fixture>", "exec")
        for expected in (
            "azure.identity", "azure.storage.blob", "azure.keyvault.keys",
            "azure.ai.documentintelligence", "azure_staging_catalog_artifact_probe",
        ):
            assert expected in check
        sys.exit(0)
    assert args[position + 3:] == ["/app/scripts/start_azure_staging_api.py"]
    # Even a regressed launcher cannot exec the API from this local unit test.
    command = [sys.executable, "-c",
               "import os, runpy, sys; os.execv=lambda *_: sys.exit(99); "
               "runpy.run_path('scripts/start_azure_staging_api.py', run_name='__main__')"]
else:
    assert args[position:] == ["nexa-azure-api:ci"]
    assert values == {"ENVIRONMENT": "staging"}
    command = ["sh", "scripts/container_start.sh"]
sys.exit(subprocess.run(command, env=env, cwd=root).returncode)
''', encoding="utf-8")
    shim.chmod(0o700)
    (tmp_path / "uvicorn").write_text("#!/bin/sh\nexit 99\n")
    (tmp_path / "uvicorn").chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("NEXA_SMOKE_TRACE", str(trace))
    monkeypatch.setenv("NEXA_SOURCE_TEST_ROOT", str(harness._ROOT))
    monkeypatch.setenv("NEXA_EXPECT_NEVER_IN_IMAGE", "unforwarded-fixture")
    original_path = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", str(harness._ROOT) + os.pathsep + original_path)

    assert harness.main() == 0
    calls = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(calls) == 6
    for args in calls:
        assert "NEXA_EXPECT_NEVER_IN_IMAGE" not in " ".join(args)
        assert "--network" in args and args[args.index("--network") + 1] == "none"
    assert sum("nexa-api-db" in arg for args in calls for arg in args) == 1
    assert sum("nexa-api-qualification" in arg for args in calls for arg in args) == 1
    assert sum("/app/scripts/start_azure_staging_api.py" in args for args in calls) == 4


def test_embedded_image_python_is_well_formed():
    assert isinstance(ast.parse(harness._IMAGE_CHECK), ast.Module)
