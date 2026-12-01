"""Optional, origin-bound Entra authentication for native Azure inference."""

from __future__ import annotations

import logging
import math
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from functools import lru_cache
from importlib import import_module
from typing import TYPE_CHECKING, MutableMapping, Optional
from urllib.parse import urlsplit

from src.llm.native_resolve import allows_azure_default_credential
from src.llm.native_types import NativeAuthenticationError, NativeConfigError, NativeTimeoutError

if TYPE_CHECKING:
    from azure.identity import DefaultAzureCredential

_MAX_AUTH_SECONDS = 10.0
_ACQUISITION_SLOT = threading.Lock()


@lru_cache(maxsize=1)
def _credential() -> DefaultAzureCredential:
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential(
        exclude_interactive_browser_credential=True,
        process_timeout=5,
        connection_timeout=2,
        read_timeout=2,
        retry_total=0,
        logging_enable=False,
    )


def reset_azure_auth_cache() -> None:
    _credential.cache_clear()


def _acquire_token(result: Future[str], scope: str, provider: str) -> None:
    # The SDK's credential-chain warnings include raw child errors even with HTTP logging off.
    # Suppress those records on this worker only, leaving SDK logging elsewhere unchanged.
    worker = threading.get_ident()

    def outside_worker(record: logging.LogRecord) -> bool:
        return record.thread != worker

    filtered_loggers = []
    try:
        import_module("azure.identity")
        for name, logger in logging.root.manager.loggerDict.copy().items():
            if name.split(".", 1)[0] in {"azure", "msal", "msal_extensions"} and isinstance(logger, logging.Logger):
                logger.addFilter(outside_worker)
                filtered_loggers.append(logger)
        token = _credential().get_token(scope).token
        if not token or not token.isascii() or any(char.isspace() for char in token):
            raise ValueError("Invalid Entra access token")
        result.set_result(token)
    except ImportError:
        result.set_exception(NativeConfigError(
            "Azure DefaultAzureCredential requires the optional 'azure-identity' package. "
            "Install it, or configure an Azure API key or Entra token.",
            status_code=400, provider=provider, error_code="azure_auth_dependency_missing",
        ))
    except Exception:
        result.set_exception(NativeAuthenticationError(
            "Could not acquire an Azure Entra access token. Check the configured Azure identity.",
            status_code=401, provider=provider, error_code="azure_default_credential_failed",
        ))
    finally:
        for logger in filtered_loggers:
            logger.removeFilter(outside_worker)
        _ACQUISITION_SLOT.release()


def apply_azure_default_credential(
    headers: MutableMapping[str, str], *, url: str, provider: str, timeout: Optional[float] = None,
) -> None:
    if not allows_azure_default_credential(provider, url):
        raise NativeConfigError(
            "Azure DefaultAzureCredential requires the configured official Azure HTTPS origin.",
            status_code=400, provider=provider, error_code="untrusted_azure_origin",
        )

    wait = _MAX_AUTH_SECONDS if timeout is None else min(timeout, _MAX_AUTH_SECONDS)
    error = NativeTimeoutError(
        "Azure DefaultAzureCredential authentication timed out.",
        provider=provider, error_code="azure_default_credential_timeout",
    )
    deadline = time.monotonic() + wait
    if not math.isfinite(wait) or wait <= 0 or not _ACQUISITION_SLOT.acquire(timeout=wait):
        raise error

    scope = (
        "https://ai.azure.com/.default" if "/openai/v1/" in urlsplit(url).path.lower()
        else "https://cognitiveservices.azure.com/.default"
    )
    result: Future[str] = Future()
    # SDK subprocesses/HTTP calls cannot be cancelled synchronously. Don't queue more work
    # or block a request (or process exit) if the SDK outlives the caller's deadline.
    try:
        threading.Thread(target=_acquire_token, args=(result, scope, provider), daemon=True).start()
    except RuntimeError:
        _ACQUISITION_SLOT.release()
        raise NativeAuthenticationError(
            "Could not start Azure Entra authentication.",
            status_code=401, provider=provider, error_code="azure_default_credential_failed",
        ) from None
    try:
        token = result.result(timeout=max(0.0, deadline - time.monotonic()))
    except FutureTimeoutError:
        raise error from None
    if time.monotonic() >= deadline:
        raise error
    headers["Authorization"] = f"Bearer {token}"
