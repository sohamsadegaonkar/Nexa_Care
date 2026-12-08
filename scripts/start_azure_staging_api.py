"""Fail closed at the synthetic Azure staging qualification boundary."""

import os
import sys
from collections.abc import Sequence

from scripts.azure_staging_blob_selection import select_blob_provider
from scripts.azure_staging_provider_preflight import (
    azure_staging_blob_requirement_blockers,
    azure_staging_provider_blockers,
    has_pinned_azure_staging_wrapping_key_reference,
)
from scripts.azure_staging_targets import check_database, check_redis
from scripts.azure_staging_wrapping_selection import select_wrapping_provider


_SAFE_PROVIDER_REQUIRED_CODES = (
    "AZURE_BLOB_PROVIDER_REQUIRED",
    "AZURE_KEY_VAULT_PROVIDER_REQUIRED",
    "AZURE_OCR_PROVIDER_REQUIRED",
)


def _prepare_candidate():
    # Delay imports until the staging target and provider profile are validated.
    try:
        from app.core.production_runtime import RuntimePreflightError
        from scripts.azure_staging_launch_candidate import prepare_azure_staging_launch_candidate
    except Exception:
        # Import-time dependency errors can expose paths or configuration.
        # This handler cannot depend on either successfully imported module.
        raise ValueError("AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE") from None

    try:
        return prepare_azure_staging_launch_candidate(os.environ)
    except RuntimePreflightError as error:
        # Preserve a stable diagnostic for existing callers with no catalog
        # pin and keep all configuration values and raw failures out of logs.
        message = {
            "AZURE_CATALOG_ARTIFACT_PIN_REQUIRED": "AZURE_ONLY_STAGING_KEY_VAULT_SELECTED_NOT_READY",
            "AZURE_CATALOG_ARTIFACT_PIN_INVALID": "AZURE_ONLY_STAGING_CATALOG_PIN_INVALID",
        }.get(error.code, "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE")
        raise ValueError(message) from None
    except Exception:
        raise ValueError("AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE") from None


def _serve(candidate) -> int:
    """Run one process; the real lifespan gates startup before Uvicorn listens."""
    try:
        import uvicorn

        from app.main import app

        if not candidate.matches_runtime_settings(os.environ):
            raise ValueError("AZURE_STAGING_SETTINGS_CHANGED")
        app.state.azure_startup_candidate = candidate
        try:
            server = uvicorn.Server(uvicorn.Config(
                app, host="0.0.0.0", port=8000,
                lifespan="on", workers=1, reload=False, access_log=False,
                proxy_headers=True, forwarded_allow_ips=os.environ["FORWARDED_ALLOW_IPS"],
            ))
            server.run()
            return 0 if server.started else _fail("AZURE_STAGING_STARTUP_FAILED")
        finally:
            app.state.azure_startup_candidate = None
    except Exception:
        # Raw SDK errors, import paths and environment settings aren't safe logs.
        return _fail("AZURE_STAGING_STARTUP_FAILED")


def _fail(code: str) -> int:
    print(code, file=sys.stderr)
    return 1


def main(argv: Sequence[str] = ()) -> int:
    args = tuple(argv)
    if args not in ((), ("--qualify-and-serve",)):
        return _fail("AZURE_STAGING_COMMAND_INVALID")
    try:
        check_database(os.environ, migration=False)
        check_redis(os.environ)
        if os.environ.get("NEXA_AZURE_STAGING_PROFILE") != "azure-only":
            raise ValueError("AZURE_STAGING_PROFILE_INVALID")
        # Do not fall through to the legacy providers during migration.
        if select_blob_provider(os.environ) is not None:
            blockers = azure_staging_blob_requirement_blockers(os.environ)
            if blockers:
                raise ValueError(", ".join(blockers))
            if select_wrapping_provider(os.environ) is not None:
                key = os.environ.get("AZURE_DEK_KEY_ID", "")
                if not has_pinned_azure_staging_wrapping_key_reference(key):
                    raise ValueError("AZURE_KEY_VAULT_VERSIONED_KEY_REQUIRED")
                blockers = azure_staging_provider_blockers(os.environ)
                if any(
                    blocker != "AZURE_CATALOG_SIGNER_NOT_IMPLEMENTED"
                    for blocker in blockers
                ):
                    # Emit only an allowlisted, fixed code, never the returned strings.
                    provider_code = next(
                        (code for code in _SAFE_PROVIDER_REQUIRED_CODES if code in blockers),
                        "AZURE_ONLY_STAGING_CONFIGURATION_INCOMPLETE",
                    )
                    raise ValueError(provider_code)
                candidate = _prepare_candidate()
                # The default deployment command still only validates and then
                # refuses to serve. An explicit reviewed deployment command may
                # run qualification on every fresh process, not reuse a receipt.
                if not args:
                    raise ValueError("AZURE_ONLY_STAGING_HOSTED_QUALIFICATION_REQUIRED")
                return _serve(candidate)
            raise ValueError("AZURE_ONLY_STAGING_BLOB_SELECTED_NOT_READY")
        raise ValueError("AZURE_ONLY_STAGING_PROFILE_NOT_READY")
    except ValueError as error:
        return _fail(str(error))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
