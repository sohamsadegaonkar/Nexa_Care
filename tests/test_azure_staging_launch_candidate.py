"""Run the real launcher and prove preparation is not hosted qualification."""

import builtins
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import pytest

from scripts import azure_staging_blob_probe as blob
from scripts import azure_staging_catalog_artifact_probe as catalog
from scripts import azure_staging_launch_candidate as launch
from scripts import azure_staging_ocr_probe as ocr
from scripts import azure_staging_runtime_composition_candidate as composition
from scripts import start_azure_staging_api as launcher
from tests.test_azure_staging_startup_configuration_candidate import azure_config

_RELEASE_ID = "f3832d5b-1691-48cf-a42a-04c07a6941ee"
_DIGEST = "b" * 64


def environment():
    return azure_config() | {
        "DOCUMENT_STORAGE_AZURE_ACCOUNT": "nexademofixture",
        "DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-documents",
        "NEXA_AZURE_STAGING_CATALOG_RELEASE_ID": _RELEASE_ID,
        "NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256": _DIGEST,
    }


@pytest.fixture
def io_boundary(monkeypatch):
    mocks = {
        "postgres": (composition, "_postgres", AsyncMock()),
        "redis": (composition, "_redis", AsyncMock()),
        "clamd": (composition, "patient_source_scanner_health", AsyncMock()),
        "key-metadata": (composition, "check_azure_staging_catalog_metadata", AsyncMock()),
        "blob": (blob, "check_azure_document_blob_canary", AsyncMock()),
        "key-vault": (composition, "check_azure_staging_wrapping_round_trip", AsyncMock()),
        "ocr": (ocr, "check_azure_layout_staging_canary", AsyncMock()),
        "artifact": (catalog, "_verify_pinned_catalog", AsyncMock()),
        "exec": (launcher.os, "execv", Mock()),
    }
    for _, (owner, name, double) in mocks.items():
        monkeypatch.setattr(owner, name, double)
    return {name: double for name, (_, _, double) in mocks.items()}


def test_actual_launcher_prepares_real_provider_stack_then_denies_without_io(io_boundary, monkeypatch, capsys):
    bind = Mock(wraps=launch.prepare_azure_staging_launch_candidate)
    monkeypatch.setattr(launch, "prepare_azure_staging_launch_candidate", bind)
    with patch.dict(os.environ, environment() | {
        "NEXA_AZURE_STAGING_HOSTED_QUALIFIED": "YES",
        "NEXA_AZURE_STAGING_APPROVED": "YES",
    }, clear=True):
        assert launcher.main() == 1
    bind.assert_called_once()
    assert capsys.readouterr().err.strip() == "AZURE_ONLY_STAGING_HOSTED_QUALIFICATION_REQUIRED"
    for double in io_boundary.values():
        double.assert_not_called()


def test_normal_cli_fails_closed_with_real_module_rules():
    # A real subprocess invokes the same module as the deployment template;
    # its static Azure-only preparation may not create a provider client or exec.
    child_env = environment() | {"PYTHONPATH": os.environ.get("PYTHONPATH", "")}
    if os.name == "nt":
        # Windows needs these OS paths for Winsock initialization. Keep the
        # child isolated from the parent's provider settings and credentials.
        for key in ("SystemRoot", "WINDIR"):
            if key in os.environ:
                child_env[key] = os.environ[key]
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.start_azure_staging_api"],
        env=child_env,
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert proc.returncode == 1
    assert not proc.stdout
    assert proc.stderr.strip() == "AZURE_ONLY_STAGING_HOSTED_QUALIFICATION_REQUIRED"


@pytest.mark.parametrize(("invalid", "expected"), [
    ({"NEXA_AZURE_STAGING_CATALOG_RELEASE_ID": "secret-like-release-value"},
     "AZURE_ONLY_STAGING_CATALOG_PIN_INVALID"),
    ({"NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256": ""},
     "AZURE_ONLY_STAGING_CATALOG_PIN_INVALID"),
    ({"NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256": "A" * 64},
     "AZURE_ONLY_STAGING_CATALOG_PIN_INVALID"),
    ({"DOCUMENT_STORAGE_AZURE_CONTAINER": "nexa-demo-backup"},
     "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
    ({"MEDICATION_CATALOG_TEST_SIGNER": "test-only://medication-catalog-p256"},
     "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
    ({"AZURE_KMS_MANAGED_IDENTITY_CLIENT_ID": str(UUID(int=0))},
     "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
    ({"AWS_SESSION_TOKEN": "private-do-not-emit-token"},
     "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
    ({"FORWARDED_ALLOW_IPS": "0.0.0.0/0"},
     "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"),
])
def test_scope_pin_or_bad_binding_never_execs_and_reports_only_fixed_codes(invalid, expected, io_boundary, capsys):
    with patch.dict(os.environ, environment() | invalid, clear=True):
        assert launcher.main() == 1
    assert capsys.readouterr().err.strip() == expected
    for double in io_boundary.values():
        double.assert_not_called()


def test_missing_pair_preserves_existing_denial(io_boundary, capsys):
    env = environment()
    env.pop("NEXA_AZURE_STAGING_CATALOG_RELEASE_ID")
    env.pop("NEXA_AZURE_STAGING_CATALOG_MANIFEST_SHA256")
    with patch.dict(os.environ, env, clear=True):
        assert launcher.main() == 1
    assert capsys.readouterr().err.strip() == "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY"
    for double in io_boundary.values():
        double.assert_not_called()


@pytest.mark.parametrize("profile", ["hybrid", None])
def test_retired_profile_fails_without_preparing_any_azure_pipeline(profile, io_boundary, monkeypatch, capsys):
    bind = Mock(side_effect=AssertionError("legacy launcher loaded Azure-only providers"))
    monkeypatch.setattr(launch, "prepare_azure_staging_launch_candidate", bind)
    env = environment()
    if profile is None:
        env.pop("NEXA_AZURE_STAGING_PROFILE")
    else:
        env["NEXA_AZURE_STAGING_PROFILE"] = profile
    with patch.dict(os.environ, env, clear=True):
        assert launcher.main() == 1
    bind.assert_not_called()
    io_boundary["exec"].assert_not_called()
    for name, double in io_boundary.items():
        if name != "exec":
            double.assert_not_called()
    assert capsys.readouterr().err.strip() == "AZURE_STAGING_PROFILE_INVALID"


@pytest.mark.asyncio
async def test_explicit_qualification_entry_point_has_actual_bound_operations(io_boundary):
    io_boundary["postgres"].return_value = "20261120_document_access"
    io_boundary["clamd"].return_value = ("configured", "ready")
    supplied = environment()
    candidate = launch.prepare_azure_staging_launch_candidate(supplied)
    supplied["AZURE_DOCUMENT_AI_ENDPOINT"] = "https://wrong-target.cognitiveservices.azure.com"
    assert _RELEASE_ID not in repr(candidate)
    assert _DIGEST not in repr(candidate)
    assert supplied["DATABASE_URL"] not in repr(candidate)

    for double in io_boundary.values():
        double.assert_not_called()
    report = await candidate.check_dependencies()

    assert report.observed_checks == (
        "configuration", "postgres_schema", "redis", "clamd", "catalog_key_metadata",
        "blob_encrypted_round_trip", "key_vault_wrap_unwrap",
        "ocr_synthetic_extraction", "catalog_artifact_signature",
    )
    for name, double in io_boundary.items():
        if name != "exec":
            double.assert_awaited_once()
    assert io_boundary["blob"].await_args.kwargs["account"] == "nexademofixture"
    assert io_boundary["blob"].await_args.kwargs["container"] == "nexa-demo-documents"
    assert io_boundary["key-vault"].await_args.args[0] == supplied["AZURE_DEK_KEY_ID"]
    assert io_boundary["ocr"].await_args.kwargs["endpoint"] == azure_config()["AZURE_DOCUMENT_AI_ENDPOINT"]
    target = io_boundary["artifact"].await_args.args[2]
    assert target.catalog_artifact == composition.CatalogArtifactPin(UUID(_RELEASE_ID), _DIGEST)
    assert not hasattr(report, "startup_authorized")
    io_boundary["exec"].assert_not_called()


@pytest.mark.asyncio
async def test_qualification_failure_cannot_leave_report_or_progress_to_next_probe(io_boundary):
    io_boundary["postgres"].return_value = "20261120_document_access"
    io_boundary["clamd"].return_value = ("configured", "ready")
    io_boundary["ocr"].side_effect = RuntimeError("sensitive raw provider output")
    with pytest.raises(composition.RuntimePreflightError, match="^AZURE_OCR_SYNTHETIC_EXTRACTION_UNVERIFIED$"):
        await launch.prepare_azure_staging_launch_candidate(environment()).check_dependencies()
    io_boundary["artifact"].assert_not_awaited()
    io_boundary["exec"].assert_not_called()


@pytest.mark.parametrize("module", [
    "app.core.production_runtime", "scripts.azure_staging_launch_candidate",
])
@pytest.mark.parametrize("error_type", [ImportError, RuntimeError])
def test_lazy_import_failure_is_sanitized_through_real_launcher(
    module, error_type, io_boundary, monkeypatch, capsys,
):
    original_import = builtins.__import__
    seen = []

    def import_error(name, *args, **kwargs):
        if name == module:
            seen.append(name)
            raise error_type("private import marker with SDK path/credential")
        return original_import(name, *args, **kwargs)

    with patch.dict(os.environ, environment(), clear=True), monkeypatch.context() as context:
        context.setattr(builtins, "__import__", import_error)
        assert launcher.main() == 1

    assert seen == [module]
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE\n"
    assert "private import marker" not in result.err
    assert "Traceback" not in result.err
    for double in io_boundary.values():
        double.assert_not_called()


@pytest.mark.parametrize("profile", ["hybrid", None])
def test_disabled_launch_never_attempts_the_lazy_azure_imports(profile, io_boundary, monkeypatch, capsys):
    original_import = builtins.__import__

    def refuse_azure(name, *args, **kwargs):
        if name in {"app.core.production_runtime", "scripts.azure_staging_launch_candidate"}:
            raise AssertionError("hybrid must not import the Azure-only preparation path")
        return original_import(name, *args, **kwargs)

    env = environment()
    if profile is None:
        env.pop("NEXA_AZURE_STAGING_PROFILE")
    else:
        env["NEXA_AZURE_STAGING_PROFILE"] = profile
    with patch.dict(os.environ, env, clear=True), monkeypatch.context() as context:
        context.setattr(builtins, "__import__", refuse_azure)
        assert launcher.main() == 1
    io_boundary["exec"].assert_not_called()
    assert capsys.readouterr().err.strip() == "AZURE_STAGING_PROFILE_INVALID"


def test_explicit_command_wires_single_lifespan_qualified_server(io_boundary, monkeypatch):
    from types import SimpleNamespace
    import uvicorn
    from app.main import app

    config = Mock(return_value=object())
    fake_server = SimpleNamespace(started=True)
    seen = []

    def run():
        active = app.state.azure_startup_candidate
        assert type(active) is launch.AzureStagingLaunchCandidate
        assert active.matches_runtime_settings(os.environ)
        seen.append(active)

    fake_server.run = run
    monkeypatch.setattr(uvicorn, "Config", config)
    monkeypatch.setattr(uvicorn, "Server", Mock(return_value=fake_server))
    env = environment() | {"WEB_CONCURRENCY": "16", "PORT": "1234"}
    with patch.dict(os.environ, env, clear=True):
        assert launcher.main(("--qualify-and-serve",)) == 0
    assert len(seen) == 1 and app.state.azure_startup_candidate is None
    config.assert_called_once_with(
        app, host="0.0.0.0", port=8000, lifespan="on", workers=1, reload=False,
        access_log=False, proxy_headers=True, forwarded_allow_ips=env["FORWARDED_ALLOW_IPS"],
    )
    for double in io_boundary.values():
        double.assert_not_called()


@pytest.mark.parametrize("argv", [("--force",), ("--qualify-and-serve", "--workers", "2")])
def test_unknown_command_fails_closed_without_binding(argv, capsys, monkeypatch):
    prepare = Mock()
    monkeypatch.setattr(launcher, "_prepare_candidate", prepare)
    assert launcher.main(argv) == 1
    assert capsys.readouterr().err.strip() == "AZURE_STAGING_COMMAND_INVALID"
    prepare.assert_not_called()


def test_explicit_command_failed_lifespan_reports_failure(io_boundary, monkeypatch, capsys):
    from types import SimpleNamespace
    import uvicorn
    from app.main import app

    server = SimpleNamespace(started=False, run=Mock())
    monkeypatch.setattr(uvicorn, "Server", Mock(return_value=server))
    with patch.dict(os.environ, environment(), clear=True):
        assert launcher.main(("--qualify-and-serve",)) == 1
    assert capsys.readouterr().err.strip() == "AZURE_STAGING_STARTUP_FAILED"
    assert app.state.azure_startup_candidate is None
    server.run.assert_called_once()


def test_explicit_command_keeps_proxy_guard_before_server(monkeypatch, capsys):
    run = Mock(side_effect=AssertionError("unsafe profile must not reach Uvicorn"))
    monkeypatch.setattr(launcher, "_serve", run)
    with patch.dict(os.environ, environment() | {"FORWARDED_ALLOW_IPS": "*"}, clear=True):
        assert launcher.main(("--qualify-and-serve",)) == 1
    assert capsys.readouterr().err.strip() == "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE"
    run.assert_not_called()
