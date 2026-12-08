"""Request and worker scope for a dependency-checked Azure startup candidate."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import os

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


def settings_digest(settings: Mapping[str, str]) -> bytes:
    # Keep neither environment contents nor individual secret hashes in app.state.
    digest = sha256()
    for name, value in sorted(settings.items()):
        for item in (name, value):
            encoded = os.fsencode(item)
            digest.update(len(encoded).to_bytes(8, "big"))
            digest.update(encoded)
    return digest.digest()


class AzureStagingRuntimeScope:
    def __init__(self, digest: bytes) -> None:
        self._digest = digest
        self._open = True

    def close(self) -> None:
        self._open = False

    def permits_current_configuration(self) -> bool:
        settings = dict(os.environ)
        return (
            self._open
            and settings.get("ENVIRONMENT") == "staging"
            and settings.get("NEXA_AZURE_STAGING_PROFILE") == "azure-only"
            and self._digest == settings_digest(settings)
        )


_current_scope: ContextVar[AzureStagingRuntimeScope | None] = ContextVar(
    "azure_staging_runtime_scope", default=None,
)


@contextmanager
def bind_azure_staging_scope(scope: AzureStagingRuntimeScope) -> Iterator[None]:
    token = _current_scope.set(scope)
    try:
        yield
    finally:
        _current_scope.reset(token)


def has_qualified_azure_staging_scope() -> bool:
    scope = _current_scope.get()
    return scope is not None and scope.permits_current_configuration()


def allows_azure_provider_environment(environment: str) -> bool:
    return environment in {"local", "development", "test"} or (
        environment == "staging" and has_qualified_azure_staging_scope()
    )


class AzureStagingRequestScopeMiddleware:
    """Lifespan and request tasks are siblings; bind the verified scope per request."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        state = scope["app"].state
        runtime = getattr(state, "azure_runtime_scope", None)
        if (
            runtime is None
            and getattr(state, "azure_startup_candidate", None) is None
            and os.getenv("NEXA_AZURE_STAGING_PROFILE") != "azure-only"
        ):
            await self.app(scope, receive, send)
            return
        if runtime is None or not runtime.permits_current_configuration():
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            else:
                await JSONResponse({"detail": "AZURE_STAGING_NOT_READY"}, status_code=503)(
                    scope, receive, send,
                )
            return
        with bind_azure_staging_scope(runtime):
            await self.app(scope, receive, send)
