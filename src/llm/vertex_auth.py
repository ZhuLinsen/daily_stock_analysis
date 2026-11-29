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
import threading
from pathlib import Path
from typing import Any, Dict, Mapping, MutableMapping, Optional

from src.llm.native_types import NativeAuthenticationError, NativeConfigError

VERTEX_CLOUD_PLATFORM_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)

_CRED_LOCK = threading.Lock()
_CRED_CACHE: Dict[str, Any] = {}


def reset_vertex_auth_cache() -> None:
    """Clear cached Google Cloud ADC credentials (called by ``reset_transport_cache``)."""
    with _CRED_LOCK:
        _CRED_CACHE.clear()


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
    except ImportError as exc:
        raise NativeConfigError(
            "Vertex AI ADC authentication requires the optional 'google-auth' package. "
            "Install it with: pip install google-auth (or configure a Vertex Express API key).",
            status_code=400,
            provider="vertex_ai",
            error_code="vertex_auth_dependency_missing",
        ) from exc

    if vertex_credentials is None or vertex_credentials == "":
        try:
            creds, _project = google_auth.default(scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES))
            return creds
        except Exception as exc:
            raise NativeAuthenticationError(
                f"Failed to load Google Cloud Application Default Credentials for Vertex AI: {exc}",
                status_code=401,
                provider="vertex_ai",
                error_code="vertex_adc_unavailable",
            ) from exc

    if isinstance(vertex_credentials, Mapping):
        try:
            return service_account.Credentials.from_service_account_info(
                dict(vertex_credentials),
                scopes=list(VERTEX_CLOUD_PLATFORM_SCOPES),
            )
        except Exception as exc:
            raise NativeConfigError(
                f"Invalid vertex_credentials mapping for Vertex AI: {exc}",
                status_code=400,
                provider="vertex_ai",
                error_code="invalid_vertex_credentials",
            ) from exc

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
                f"Invalid vertex_credentials JSON for Vertex AI: {exc}",
                status_code=400,
                provider="vertex_ai",
                error_code="invalid_vertex_credentials",
            ) from exc

    cred_path = Path(raw_text).expanduser()
    if not cred_path.is_file():
        raise NativeConfigError(
            f"Vertex AI service account credentials file not found: {cred_path}",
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
            f"Failed to load Vertex AI service account file '{cred_path}': {exc}",
            status_code=400,
            provider="vertex_ai",
            error_code="invalid_vertex_credentials",
        ) from exc


def apply_vertex_adc_auth(
    headers: MutableMapping[str, str],
    *,
    url: str,
    vertex_credentials: Any = None,
    method: str = "POST",
) -> None:
    """Acquire/refresh Google Cloud OAuth2 credentials and apply ``Authorization: Bearer``."""
    cache_key = _credentials_cache_key(vertex_credentials)
    with _CRED_LOCK:
        creds = _CRED_CACHE.get(cache_key)
        if creds is None:
            creds = _load_credentials(vertex_credentials)
            _CRED_CACHE[cache_key] = creds

    try:
        from google.auth.transport.requests import Request as GoogleAuthRequest
    except ImportError as exc:
        raise NativeConfigError(
            "Vertex AI ADC authentication requires the optional 'google-auth' package. "
            "Install it with: pip install google-auth.",
            status_code=400,
            provider="vertex_ai",
            error_code="vertex_auth_dependency_missing",
        ) from exc

    try:
        request_adapter = GoogleAuthRequest()
        if hasattr(creds, "before_request"):
            creds.before_request(request_adapter, method, url, headers)
        else:
            if not getattr(creds, "valid", False) or getattr(creds, "expired", False):
                creds.refresh(request_adapter)
            token = str(getattr(creds, "token", "") or "").strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
    except Exception as exc:
        raise NativeAuthenticationError(
            f"Failed to refresh Google Cloud Vertex AI access token: {exc}",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_refresh_failed",
        ) from exc

    has_auth = any(str(k).lower() == "authorization" and str(v).strip() for k, v in headers.items())
    if not has_auth:
        raise NativeAuthenticationError(
            "Google Cloud Vertex AI credentials did not yield an Authorization Bearer token",
            status_code=401,
            provider="vertex_ai",
            error_code="vertex_adc_empty_token",
        )
