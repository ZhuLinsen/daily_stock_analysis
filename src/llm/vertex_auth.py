# -*- coding: utf-8 -*-
"""Lazy Google Cloud ADC / Service Account authentication helper for Vertex AI.

Only imported/used when a deployment actually resolves to ``auth_mode="vertex_adc"``.
Zero runtime dependency for all non-Vertex users (OpenAI, DeepSeek, Gemini API key,
Anthropic, Azure, Cohere, Ollama, and third-party relays).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, MutableMapping, Optional, Tuple

from src.llm.native_types import (
    NativeAuthenticationError,
    NativeConfigError,
    NativeTimeoutError,
    sanitize_error_message,
)

VERTEX_CLOUD_PLATFORM_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)
DEFAULT_VERTEX_AUTH_TIMEOUT_SECONDS = 30.0

_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@]+)@")
_CRED_LOCK = threading.Lock()
_CRED_CACHE: Dict[str, Tuple[Any, threading.Lock]] = {}


def reset_vertex_auth_cache() -> None:
    """Clear cached Google Cloud ADC credentials (called by ``reset_transport_cache``)."""
    with _CRED_LOCK:
        _CRED_CACHE.clear()


def _sanitize_auth_exception_text(exc: BaseException) -> str:
    """Strip URL userinfo (proxy passwords) and secrets from upstream auth exceptions."""
    raw = str(exc or "").strip()
    if not raw:
        return type(exc).__name__
    scrubbed = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", raw)
    scrubbed = sanitize_error_message(scrubbed, ())
    # Collapse newlines and bound length so diagnostics stay concise and safe.
    one_line = " ".join(scrubbed.split())
    if len(one_line) > 180:
        one_line = one_line[:177].rstrip() + "..."
    return f"{type(exc).__name__}: {one_line}" if one_line else type(exc).__name__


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


class _BoundedGoogleAuthRequest:
    """Wrapper around ``google.auth.transport.requests.Request`` enforcing a bounded timeout."""

    def __init__(self, inner: Any, *, timeout: float) -> None:
        self._inner = inner
        self._timeout = max(0.1, float(timeout))

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: Any = None,
        headers: Any = None,
        timeout: Any = None,
        **kwargs: Any,
    ) -> Any:
        effective = self._timeout
        if isinstance(timeout, (int, float)) and timeout > 0:
            effective = min(float(timeout), self._timeout)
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


def _load_credentials(vertex_credentials: Any = None) -> Any:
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
            creds, _project = google_auth.default(scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES))
            return creds
        except Exception as exc:
            detail = _sanitize_auth_exception_text(exc)
            raise NativeAuthenticationError(
                f"Failed to load Google Cloud Application Default Credentials for Vertex AI ({detail})",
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
            detail = _sanitize_auth_exception_text(exc)
            raise NativeConfigError(
                f"Invalid vertex_credentials mapping for Vertex AI ({detail})",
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
            detail = _sanitize_auth_exception_text(exc)
            raise NativeConfigError(
                f"Invalid vertex_credentials JSON for Vertex AI ({detail})",
                status_code=400,
                provider="vertex_ai",
                error_code="invalid_vertex_credentials",
            ) from None

    cred_path = Path(raw_text).expanduser()
    if not cred_path.is_file():
        raise NativeConfigError(
            f"Vertex AI service account credentials file not found: {cred_path.name}",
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
        detail = _sanitize_auth_exception_text(exc)
        raise NativeConfigError(
            f"Failed to load Vertex AI service account file '{cred_path.name}' ({detail})",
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
    """Acquire/refresh Google Cloud OAuth2 credentials and apply ``Authorization: Bearer``."""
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

    cache_key = _credentials_cache_key(vertex_credentials)
    with _CRED_LOCK:
        cached = _CRED_CACHE.get(cache_key)
        if cached is None:
            creds = _load_credentials(vertex_credentials)
            cred_lock = threading.Lock()
            _CRED_CACHE[cache_key] = (creds, cred_lock)
        else:
            creds, cred_lock = cached

    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except ImportError:
        raise NativeConfigError(
            "Vertex AI ADC authentication requires the optional 'google-auth' package. "
            "Install it with: pip install google-auth.",
            status_code=400,
            provider="vertex_ai",
            error_code="vertex_auth_dependency_missing",
        ) from None

    request_adapter = _BoundedGoogleAuthRequest(GoogleAuthRequest(), timeout=auth_timeout)
    try:
        with cred_lock:
            if hasattr(creds, "before_request"):
                creds.before_request(request_adapter, method, url, headers)
            else:
                if not getattr(creds, "valid", False) or getattr(creds, "expired", False):
                    creds.refresh(request_adapter)
                token = str(getattr(creds, "token", "") or "").strip()
                if token:
                    headers["Authorization"] = f"Bearer {token}"
    except NativeTimeoutError:
        raise
    except Exception as exc:
        detail = _sanitize_auth_exception_text(exc)
        if _is_timeout_exception(exc):
            raise NativeTimeoutError(
                f"Vertex AI ADC access token refresh timed out ({detail})",
                provider="vertex_ai",
                error_code="vertex_adc_timeout",
            ) from None
        raise NativeAuthenticationError(
            f"Failed to refresh Google Cloud Vertex AI access token ({detail})",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_refresh_failed",
        ) from None

    has_auth = any(str(k).lower() == "authorization" and str(v).strip() for k, v in headers.items())
    if not has_auth:
        raise NativeAuthenticationError(
            "Google Cloud Vertex AI credentials did not yield an Authorization Bearer token",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_empty_token",
        )
