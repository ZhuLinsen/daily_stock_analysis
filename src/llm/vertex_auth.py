# -*- coding: utf-8 -*-
"""Lazy Google Cloud ADC / Service Account authentication helper for Vertex AI.

Only imported/used when a deployment actually resolves to ``auth_mode="vertex_adc"``.
Zero runtime dependency for all non-Vertex users (OpenAI, DeepSeek, Gemini API key,
Anthropic, Azure, Cohere, Ollama, and third-party relays).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, MutableMapping, Optional, Tuple

from src.llm.native_types import (
    NativeAuthenticationError,
    NativeConfigError,
    NativeTimeoutError,
)

VERTEX_CLOUD_PLATFORM_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
DEFAULT_VERTEX_AUTH_TIMEOUT_SECONDS = 30.0

_CRED_LOCK = threading.Lock()
_CRED_CACHE: Dict[str, Tuple[Any, threading.Lock]] = {}


def reset_vertex_auth_cache() -> None:
    """Clear cached Google Cloud ADC credentials (called by ``reset_transport_cache``)."""
    with _CRED_LOCK:
        _CRED_CACHE.clear()


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    if "timeout" in name:
        return True
    cause = exc.__cause__ or exc.__context__
    if cause is not None and cause is not exc:
        return _is_timeout_exception(cause)
    return False


def _remaining_seconds(deadline: float, *, stage: str) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NativeTimeoutError(
            f"Vertex AI ADC authentication timed out during {stage}",
            provider="vertex_ai",
            error_code="vertex_adc_timeout",
        )
    return remaining


class _BoundedGoogleAuthRequest:
    """Wrapper around ``google.auth.transport.requests.Request`` enforcing one monotonic deadline."""

    def __init__(self, inner: Any, *, deadline: float) -> None:
        self._inner = inner
        self._deadline = float(deadline)

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        remaining = _remaining_seconds(self._deadline, stage="token_request")
        effective = remaining
        if isinstance(timeout, (int, float)) and timeout > 0:
            effective = min(float(timeout), remaining)
        return self._inner(
            url,
            method=method,
            body=body,
            headers=headers,
            timeout=effective,
            **kwargs,
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _credentials_cache_key(vertex_credentials: Any) -> str:
    if vertex_credentials is None or vertex_credentials == "":
        gac = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
        return f"adc:{gac}"
    if isinstance(vertex_credentials, Mapping):
        raw = json.dumps(dict(vertex_credentials), sort_keys=True, default=str)
        return "dict:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()
    text = str(vertex_credentials).strip()
    return "str:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _load_credentials(vertex_credentials: Any = None, *, request: Any = None) -> Any:
    try:
        from google import auth as google_auth
        from google.oauth2 import service_account
    except ImportError:
        raise NativeConfigError(
            "Vertex AI ADC authentication requires the optional 'google-auth' package. "
            "Install it with: pip install google-auth (or configure a Vertex Express API key).",
            status_code=400,
            provider="vertex_ai",
            error_code="vertex_auth_dependency_missing",
        ) from None

    if vertex_credentials is None or vertex_credentials == "":
        try:
            # Pass bounded request adapter when supported by installed google-auth version.
            # Inspect signature instead of catching TypeError so internal TypeErrors never
            # retry discovery without the deadline-bounded adapter.
            default_kwargs: Dict[str, Any] = {"scopes": list(VERTEX_CLOUD_PLATFORM_SCOPES)}
            if request is not None:
                try:
                    sig = inspect.signature(google_auth.default)
                    accepts_request = "request" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                    )
                except (TypeError, ValueError):
                    accepts_request = False
                if accepts_request:
                    default_kwargs["request"] = request
            creds, _project = google_auth.default(**default_kwargs)
            return creds
        except NativeTimeoutError:
            raise
        except Exception as exc:
            if _is_timeout_exception(exc):
                raise NativeTimeoutError(
                    f"Vertex AI ADC discovery timed out ({type(exc).__name__})",
                    provider="vertex_ai",
                    error_code="vertex_adc_timeout",
                ) from None
            raise NativeAuthenticationError(
                f"Failed to load Google Cloud Application Default Credentials for Vertex AI ({type(exc).__name__})",
                status_code=401,
                provider="vertex_ai",
                error_code="vertex_adc_unavailable",
            ) from None

    if isinstance(vertex_credentials, Mapping):
        try:
            return service_account.Credentials.from_service_account_info(
                dict(vertex_credentials),
                scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES),
            )
        except Exception as exc:
            raise NativeConfigError(
                f"Invalid vertex_credentials mapping for Vertex AI ({type(exc).__name__})",
                status_code=400,
                provider="vertex_ai",
                error_code="invalid_vertex_credentials",
            ) from None

    raw_text = str(vertex_credentials).strip()
    if raw_text.startswith("{"):
        try:
            info = json.loads(raw_text)
            if not isinstance(info, Mapping):
                raise ValueError("vertex_credentials JSON must be an object")
            return service_account.Credentials.from_service_account_info(
                dict(info),
                scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES),
            )
        except Exception as exc:
            raise NativeConfigError(
                f"Invalid vertex_credentials JSON for Vertex AI ({type(exc).__name__})",
                status_code=400,
                provider="vertex_ai",
                error_code="invalid_vertex_credentials",
            ) from None

    try:
        cred_path = Path(raw_text).expanduser()
        is_existing_file = cred_path.is_file()
    except OSError:
        is_existing_file = False
    if not is_existing_file:
        raise NativeConfigError(
            "Vertex AI service account credentials file not found",
            status_code=400,
            provider="vertex_ai",
            error_code="invalid_vertex_credentials",
        )
    try:
        return service_account.Credentials.from_service_account_file(
            str(cred_path),
            scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES),
        )
    except Exception as exc:
        raise NativeConfigError(
            f"Failed to load Vertex AI service account credentials file ({type(exc).__name__})",
            status_code=400,
            provider="vertex_ai",
            error_code="invalid_vertex_credentials",
        ) from None


def apply_vertex_adc_auth(
    headers: MutableMapping[str, str],
    *,
    url: str,
    vertex_credentials: Any = None,
    method: str = "POST",
    timeout: Optional[float] = None,
) -> None:
    """Acquire/refresh Google Cloud OAuth2 credentials under one monotonic deadline and apply Bearer auth."""
    if timeout is not None:
        if float(timeout) <= 0:
            raise NativeTimeoutError(
                "Vertex AI ADC authentication timed out before starting",
                provider="vertex_ai",
                error_code="vertex_adc_timeout",
            )
        auth_timeout = min(float(timeout), DEFAULT_VERTEX_AUTH_TIMEOUT_SECONDS)
    else:
        auth_timeout = DEFAULT_VERTEX_AUTH_TIMEOUT_SECONDS

    deadline = time.monotonic() + auth_timeout

    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except ImportError:
        raise NativeConfigError(
            "Vertex AI ADC authentication requires the optional 'google-auth' package. "
            "Install it with: pip install google-auth (or configure a Vertex Express API key).",
            status_code=400,
            provider="vertex_ai",
            error_code="vertex_auth_dependency_missing",
        ) from None

    request_adapter = _BoundedGoogleAuthRequest(GoogleAuthRequest(), deadline=deadline)
    cache_key = _credentials_cache_key(vertex_credentials)

    rem = _remaining_seconds(deadline, stage="cache_lock")
    if not _CRED_LOCK.acquire(timeout=rem):
        raise NativeTimeoutError(
            "Vertex AI ADC authentication timed out waiting for credential cache lock",
            provider="vertex_ai",
            error_code="vertex_adc_timeout",
        )
    try:
        cached = _CRED_CACHE.get(cache_key)
    finally:
        _CRED_LOCK.release()

    if cached is None:
        # Discover credentials OUTSIDE global cache lock using the same bounded request adapter.
        loaded_creds = _load_credentials(vertex_credentials, request=request_adapter)
        rem = _remaining_seconds(deadline, stage="cache_store")
        if not _CRED_LOCK.acquire(timeout=rem):
            raise NativeTimeoutError(
                "Vertex AI ADC authentication timed out storing discovered credentials",
                provider="vertex_ai",
                error_code="vertex_adc_timeout",
            )
        try:
            cached = _CRED_CACHE.setdefault(cache_key, (loaded_creds, threading.Lock()))
        finally:
            _CRED_LOCK.release()

    creds, cred_lock = cached
    rem = _remaining_seconds(deadline, stage="refresh_lock")
    if not cred_lock.acquire(timeout=rem):
        raise NativeTimeoutError(
            "Vertex AI ADC authentication timed out waiting for credential refresh lock",
            provider="vertex_ai",
            error_code="vertex_adc_timeout",
        )
    try:
        _remaining_seconds(deadline, stage="token_refresh")
        temp_headers: Dict[str, str] = dict(headers)
        if hasattr(creds, "before_request"):
            creds.before_request(request_adapter, method, url, temp_headers)
        else:
            if not getattr(creds, "valid", False) or getattr(creds, "expired", False):
                creds.refresh(request_adapter)
            token = str(getattr(creds, "token", "") or "").strip()
            if token:
                temp_headers["Authorization"] = f"Bearer {token}"
        _remaining_seconds(deadline, stage="token_refresh_complete")
        headers.clear()
        headers.update(temp_headers)
    except NativeTimeoutError:
        raise
    except Exception as exc:
        if _is_timeout_exception(exc):
            raise NativeTimeoutError(
                f"Vertex AI ADC access token refresh timed out ({type(exc).__name__})",
                provider="vertex_ai",
                error_code="vertex_adc_timeout",
            ) from None
        # Emit ONLY exception class name + stable error_code (never raw RefreshError body dicts
        # or proxy URLs that may contain refresh_token / id_token / proxy credentials).
        raise NativeAuthenticationError(
            f"Failed to refresh Google Cloud Vertex AI access token ({type(exc).__name__})",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_refresh_failed",
        ) from None
    finally:
        cred_lock.release()

    has_auth = any(str(k).lower() == "authorization" and str(v).strip() for k, v in headers.items())
    if not has_auth:
        raise NativeAuthenticationError(
            "Google Cloud Vertex AI credentials did not yield an Authorization Bearer token",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_empty_token",
        )
