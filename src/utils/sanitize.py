# -*- coding: utf-8 -*-
"""Shared text sanitizers for logs, diagnostics, and API payloads."""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import requests
import yaml


_REDACTED = "[REDACTED]"
_SENSITIVE_KEY_PARTS = {
    "authorization",
    "cookie",
    "password",
    "secret",
    "sendkey",
    "token",
    "webhook",
}
_SENSITIVE_KEY_PHRASES = {
    "access_token",
    "accesstoken",
    "api_key",
    "apikey",
    "api_token",
    "apitoken",
    "auth_token",
    "authtoken",
    "authorization_header",
    "authorizationheader",
    "license_key",
    "licensekey",
    "private_key",
    "privatekey",
    "read_key",
    "readkey",
    "refresh_token",
    "refreshtoken",
    "secret_key",
    "secretkey",
    "session_token",
    "sessiontoken",
    "send_key",
    "sendkey",
    "webhook_url",
    "webhookurl",
}
_SENSITIVE_COMPACT_KEY_PHRASES = {
    phrase.replace("_", "") for phrase in _SENSITIVE_KEY_PHRASES
}
_SENSITIVE_COMPACT_KEY_PATTERN = re.compile(
    r"authorization|cookie|password|readkey|secret|sendkey|token(?!s)|webhook"
)
_URL_PATTERN = re.compile(r"https?://[^\s,;)\]}]+", re.IGNORECASE)
_NOTIFICATION_URL_PATTERN = re.compile(
    r"https?://(?:\[REDACTED(?:_PATH|_URL)?\]|\[[0-9A-Fa-f:.]{2,45}\]|[^\s,;)\]}\"'])+",
    re.IGNORECASE,
)
_TRAILING_URL_PUNCTUATION = "\"'`<>“”‘’「」『』《》（）【】.。，；！？:"
_SERVERCHAN_EMBEDDED_URL_PATTERN = re.compile(
    r"https?://[0-9]+\.(?:push|max)\.ft07\.com/(?:send/)?"
    r"[^\s,;)\]}\"'`<>“”‘’「」『』《》（）【】。，；！？]+",
    re.IGNORECASE,
)
_BEARER_PATTERN = re.compile(r"\b(bearer\s+)(?:\"[^\"]*\"|\'[^\']*\'|[^\s,;&]+)", re.IGNORECASE)
_BASIC_AUTH_TOKEN_PATTERN = re.compile(r"\b(Basic\s+)[A-Za-z0-9+/]{8,}={0,2}(?=$|[\s,;&\"')])")
_AUTHORIZATION_HEADER_PATTERN = re.compile(
    r"\b(authorization|proxy[_-]?authorization)(\s*[:=]\s*)"
    r"(?:(?:Bearer|Basic|Token|Digest)\s+)?(?:\"[^\"]*\"|\'[^\']*\'|[^\s,;&]+)",
    re.IGNORECASE,
)
_COOKIE_HEADER_PATTERN = re.compile(
    r"\b(cookie|set[_-]?cookie)(\s*[:=]\s*)(?:\"[^\"]*\"|\'[^\']*\'|[^\s,;&]+)",
    re.IGNORECASE,
)
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"\b(token|secret|password|sendkey|sign|signature|read[_-]?key|readkey|"
    r"x[_-]?api[_-]?key|x[_-]?gotify[_-]?key|api[_-]?key|apikey|api[_-]?token|auth[_-]?token|"
    r"access[_-]?token|refresh[_-]?token|session[_-]?token|license[_-]?key|private[_-]?key|"
    r"secret[_-]?key|webhook[_-]?url|authorization|proxy[_-]?authorization|cookie|set[_-]?cookie)"
    r"(\s*[=:]\s*)(?:\"[^\"]*\"|\'[^\']*\'|[^\s,;&]+)",
    re.IGNORECASE,
)
_TOKEN_LIKE_PATTERN = re.compile(
    r"\b(?:sk-[a-z0-9_\-]{16,}|xox[baprs]-[a-z0-9\-]{16,}|gh[pousr]_[a-z0-9_]{20,})\b",
    re.IGNORECASE,
)
_URLLIB3_RELATIVE_URL_PATTERN = re.compile(
    r"((?:with url:|\burl\s*=)\s*[\"']?)/[^\s)'\"]+",
    re.IGNORECASE,
)
_WEBHOOK_RELATIVE_PATH_PATTERNS = (
    re.compile(r"/open-apis/bot/[^/\s)'\"?#,;]+/hook/[^\s)'\"?#,;]+", re.IGNORECASE),
    re.compile(r"/api/webhooks/[0-9]+/[^\s)'\"?#,;]+", re.IGNORECASE),
    re.compile(r"/services/T[A-Za-z0-9_]+/B[A-Za-z0-9_]+/[^\s)'\"?#,;]+"),
    re.compile(r"/bot[0-9]+:[A-Za-z0-9_%~.-]+(?:/[^\s)'\"?#,;]*)?"),
)
_WEBHOOK_QUERY_PATH_PATTERN = re.compile(
    r"(/(?:cgi-bin/webhook/send|robot/send|message)\?)[^\s)'\",;]+",
    re.IGNORECASE,
)
_SENSITIVE_URL_QUERY_PARAM_PATTERN = re.compile(
    r"([?&](?:key|access[_-]?token|api[_-]?key|token|secret|sign|signature|sendkey)\s*=\s*)[^&\s)'\",;]+",
    re.IGNORECASE,
)
_INLINE_CREDENTIAL_IN_STRUCTURED_TEXT_PATTERN = re.compile(
    r"\b(?:x[_-]?api[_-]?key|x[_-]?gotify[_-]?key|api[_-]?key|apikey|access[_-]?token|"
    r"auth[_-]?token|token|secret|password|sendkey)\b[\"']?\s*[:=]\s*[\"']?([^\s\"',}#;]+)",
    re.IGNORECASE,
)
_INLINE_AUTH_SCHEME_VALUE_PATTERN = re.compile(
    r"\b(?:bearer|basic|token)\s+([^\s\"',}#;]+)",
    re.IGNORECASE,
)
_AUTH_SCHEME_PREFIX_PATTERN = re.compile(
    r"^(?:bearer|basic|token|bot)\s+(.+)$",
    re.IGNORECASE,
)
_TEMPLATE_PLACEHOLDER_PATTERN = re.compile(
    r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|os\.environ/[A-Za-z_][A-Za-z0-9_]*)$"
)
_STRUCTURED_SENSITIVE_KEY_PARTS = frozenset({
    "key",
    "keys",
    "token",
    "secret",
    "secrets",
    "password",
    "passwd",
    "auth",
    "authorization",
    "cookie",
    "sendkey",
    "sign",
    "signature",
    "credential",
    "credentials",
})
_AUTH_PLURAL_TOKENS_SUFFIXES = (
    "_API_TOKENS",
    "_AUTH_TOKENS",
    "_ACCESS_TOKENS",
    "_REFRESH_TOKENS",
    "_BEARER_TOKENS",
    "_BOT_TOKENS",
    "_SESSION_TOKENS",
)
_STRUCTURED_NON_SENSITIVE_KEYS = frozenset({
    "cache_key",
    "prompt_cache_key",
})
_ACTIONS_NON_SECRET_LITERALS = frozenset({
    "true",
    "false",
    "yes",
    "no",
    "on",
    "off",
    "none",
    "null",
    "auto",
    "litellm",
    "native",
    "openai",
    "gemini",
    "anthropic",
    "deepseek",
    "ollama",
    "custom",
    "chat_completions",
    "responses",
    "simple",
    "full",
    "detailed",
    "brief",
    "markdown",
    "text",
    "html",
    "info",
    "debug",
    "warning",
    "warn",
    "error",
    "critical",
    "cn",
    "hk",
    "us",
    "jp",
    "kr",
    "tw",
    "au",
    "both",
    "green_up",
    "red_up",
    "zh",
    "en",
    "http://api.tushare.pro",
    "https://api.openai.com/v1",
    "https://api.deepseek.com",
    "https://modelflare.dev/v1",
    "https://aihubmix.com/v1",
    "https://openapi.longbridge.com",
})
_STATIC_URL_PATH_SEGMENTS = frozenset({
    "api",
    "apis",
    "open-apis",
    "bot",
    "v1",
    "v2",
    "v3",
    "hook",
    "hooks",
    "webhook",
    "webhooks",
    "services",
    "cgi-bin",
    "send",
    "robot",
    "message",
    "messages",
    "chat",
    "completions",
    "responses",
    "models",
    "sendmessage",
    "sendphoto",
})


def _expand_url_variants(raw_url: str) -> list[str]:
    """Return raw, requests-normalized (PreparedRequest), and percent-decoded URL variants."""
    clean = raw_url.strip().rstrip(_TRAILING_URL_PUNCTUATION)
    if not clean:
        return []
    variants: list[str] = []

    def _push(candidate: str) -> None:
        c = candidate.strip()
        if c and c not in variants:
            variants.append(c)

    _push(clean)
    try:
        prep = requests.models.PreparedRequest()
        prep.prepare_url(clean, None)
        if prep.url:
            _push(prep.url)
    except Exception:
        pass
    try:
        _push(unquote(clean))
    except Exception:
        pass
    return variants


def _iter_query_pairs(query: str) -> list[tuple[str, str]]:
    """Yield both raw percent-encoded and decoded query (key, value) pairs."""
    pairs: list[tuple[str, str]] = []
    for raw_part in query.split("&"):
        if "=" in raw_part:
            rk, rv = raw_part.split("=", 1)
            if rv:
                pairs.append((rk, rv))
    try:
        for dk, dv in parse_qsl(query, keep_blank_values=False):
            if dv and (dk, dv) not in pairs:
                pairs.append((dk, dv))
    except ValueError:
        pass
    return pairs


def _is_sensitive_structured_key(key: Any) -> bool:
    key_text = str(key or "").strip()
    if not key_text:
        return False
    parts = _mapping_key_parts(key_text)
    normalized = "_".join(parts)
    if normalized in _STRUCTURED_NON_SENSITIVE_KEYS:
        return False
    if f"_{normalized}".upper().endswith(_AUTH_PLURAL_TOKENS_SUFFIXES):
        return True
    if _is_sensitive_mapping_key(key_text):
        return True
    return bool(set(parts) & _STRUCTURED_SENSITIVE_KEY_PARTS)


def sanitize_notification_error(
    text: Any,
    *secret_values: Any,
    max_length: int = 300,
) -> str:
    """Redact webhook URLs, relative request paths, query tokens, and secrets before truncating."""
    sanitized = str(text or "").strip()
    if not sanitized:
        return ""

    for raw_secret in secret_values:
        if not raw_secret:
            continue
        items = raw_secret if isinstance(raw_secret, (list, tuple, set)) else (raw_secret,)
        for item in items:
            secret = str(item or "").strip()
            if not secret:
                continue
            if secret.startswith(("http://", "https://")):
                for variant in _expand_url_variants(secret):
                    sanitized = sanitized.replace(variant, "[REDACTED_URL]")
                    try:
                        parsed = urlsplit(variant)
                    except ValueError:
                        parsed = None
                    if parsed is None:
                        continue
                    if parsed.password and len(parsed.password) >= 3:
                        sanitized = sanitized.replace(parsed.password, _REDACTED)
                    if parsed.path and parsed.path != "/":
                        if parsed.query:
                            sanitized = sanitized.replace(
                                f"{parsed.path}?{parsed.query}", "[REDACTED_PATH]"
                            )
                        segments = [seg for seg in parsed.path.split("/") if seg]
                        has_non_static_segment = any(
                            seg.lower() not in _STATIC_URL_PATH_SEGMENTS for seg in segments
                        )
                        if has_non_static_segment and len(parsed.path) >= 4:
                            sanitized = sanitized.replace(parsed.path, "[REDACTED_PATH]")
                            trimmed_path = parsed.path.rstrip("/")
                            if len(trimmed_path) >= 4:
                                sanitized = sanitized.replace(trimmed_path, "[REDACTED_PATH]")
                        for seg in segments:
                            if seg.lower() not in _STATIC_URL_PATH_SEGMENTS and (
                                len(seg) >= 4 or seg.lower().startswith("bot")
                            ):
                                sanitized = sanitized.replace(seg, _REDACTED)
                    if parsed.query:
                        for _qk, qv in _iter_query_pairs(parsed.query):
                            if len(qv) >= 3:
                                sanitized = sanitized.replace(qv, _REDACTED)
            elif len(secret) >= 3 and secret.lower() not in _ACTIONS_NON_SECRET_LITERALS:
                for token_variant in {secret, unquote(secret), quote(secret, safe="")}:
                    if len(token_variant) >= 3:
                        sanitized = sanitized.replace(token_variant, _REDACTED)

    sanitized = _SENSITIVE_URL_QUERY_PARAM_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _AUTHORIZATION_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _COOKIE_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _BEARER_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _BASIC_AUTH_TOKEN_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _SECRET_ASSIGNMENT_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _URLLIB3_RELATIVE_URL_PATTERN.sub(r"\1[REDACTED_PATH]", sanitized)
    for pattern in _WEBHOOK_RELATIVE_PATH_PATTERNS:
        sanitized = pattern.sub("[REDACTED_PATH]", sanitized)
    sanitized = _WEBHOOK_QUERY_PATH_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _TOKEN_LIKE_PATTERN.sub(_REDACTED, sanitized)
    sanitized = _NOTIFICATION_URL_PATTERN.sub("[REDACTED_URL]", sanitized)
    return " ".join(sanitized.split())[:max_length]


def collect_actions_env_mask_values(
    values: Mapping[str, Any],
    extra_secret_keys: Iterable[str] = (),
) -> list[str]:
    """Extract single-line credential values and normalized webhook path/token parts for ::add-mask::."""
    secret_key_set = {str(k).strip().upper() for k in extra_secret_keys if str(k).strip()}
    masks: list[str] = []
    seen: set[str] = set()

    def _add_candidate(raw_part: Any, *, explicit_secret: bool = False) -> None:
        if isinstance(raw_part, bool) or raw_part is None:
            return
        text = str(raw_part)
        min_len = 3 if explicit_secret else 6
        for line in text.splitlines():
            candidate = line.strip()
            if not candidate or len(candidate) < min_len:
                continue
            if candidate.lower() in _ACTIONS_NON_SECRET_LITERALS:
                continue
            if _TEMPLATE_PLACEHOLDER_PATTERN.fullmatch(candidate):
                continue
            if not explicit_secret and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", candidate):
                continue
            if candidate.startswith(("-----BEGIN ", "-----END ")):
                continue
            if candidate not in seen:
                seen.add(candidate)
                masks.append(candidate)
            scheme_match = _AUTH_SCHEME_PREFIX_PATTERN.match(candidate)
            if scheme_match:
                inner = scheme_match.group(1).strip()
                if inner and len(inner) >= min_len and inner.lower() not in _ACTIONS_NON_SECRET_LITERALS:
                    if not _TEMPLATE_PLACEHOLDER_PATTERN.fullmatch(inner) and inner not in seen:
                        seen.add(inner)
                        masks.append(inner)

    def _add_url_masks(raw_url: str, *, explicit_secret: bool = False) -> None:
        clean_url = raw_url.strip().rstrip(_TRAILING_URL_PUNCTUATION)
        if not clean_url or clean_url.lower() in _ACTIONS_NON_SECRET_LITERALS:
            return
        min_seg_len = 4 if explicit_secret else 8
        for variant_url in _expand_url_variants(clean_url):
            if variant_url.lower() in _ACTIONS_NON_SECRET_LITERALS:
                continue
            _add_candidate(variant_url, explicit_secret=True)
            try:
                parsed = urlsplit(variant_url)
            except ValueError:
                continue
            if parsed.password:
                _add_candidate(parsed.password, explicit_secret=True)
            if parsed.path and parsed.path != "/":
                if parsed.query:
                    _add_candidate(f"{parsed.path}?{parsed.query}", explicit_secret=True)
                segments = [seg for seg in parsed.path.split("/") if seg]
                has_non_static_segment = any(
                    seg.lower() not in _STATIC_URL_PATH_SEGMENTS for seg in segments
                )
                if has_non_static_segment and len(parsed.path) >= min_seg_len:
                    _add_candidate(parsed.path, explicit_secret=explicit_secret)
                for seg in segments:
                    if seg.lower() not in _STATIC_URL_PATH_SEGMENTS and len(seg) >= min_seg_len:
                        _add_candidate(seg, explicit_secret=explicit_secret)
            if parsed.query:
                for qk, qv in _iter_query_pairs(parsed.query):
                    if _is_sensitive_mapping_key(qk) or qk.lower() in {
                        "key",
                        "sign",
                        "sig",
                        "signature",
                        "code",
                    }:
                        _add_candidate(qv, explicit_secret=True)
                    elif len(qv) >= 8:
                        _add_candidate(qv, explicit_secret=explicit_secret)

    def _walk_structured(
        node: Any,
        *,
        parent_sensitive: bool = False,
        depth: int = 0,
        visited: set[tuple[int, bool]] | None = None,
        budget: list[int] | None = None,
    ) -> None:
        if depth > 32:
            return
        if visited is None:
            visited = set()
        if budget is None:
            budget = [2048]
        if budget[0] <= 0:
            return
        budget[0] -= 1
        if isinstance(node, Mapping):
            state = (id(node), parent_sensitive)
            if state in visited:
                return
            visited.add(state)
            for k, v in node.items():
                key_sensitive = parent_sensitive or _is_sensitive_structured_key(k)
                _walk_structured(
                    v,
                    parent_sensitive=key_sensitive,
                    depth=depth + 1,
                    visited=visited,
                    budget=budget,
                )
        elif isinstance(node, (list, tuple)):
            state = (id(node), parent_sensitive)
            if state in visited:
                return
            visited.add(state)
            for elem in node:
                _walk_structured(
                    elem,
                    parent_sensitive=parent_sensitive,
                    depth=depth + 1,
                    visited=visited,
                    budget=budget,
                )
        elif node is not None and not isinstance(node, bool):
            scalar_str = str(node).strip()
            if not scalar_str:
                return
            if scalar_str.startswith(("http://", "https://")):
                if parent_sensitive or _is_sensitive_url(scalar_str.rstrip(_TRAILING_URL_PUNCTUATION)):
                    _add_url_masks(scalar_str, explicit_secret=parent_sensitive)
            elif parent_sensitive:
                _add_candidate(scalar_str, explicit_secret=True)

    for key, raw_val in values.items():
        if raw_val is None:
            continue
        val_str = str(raw_val).strip()
        if not val_str:
            continue
        key_upper = str(key or "").strip().upper()
        is_structured_credential_blob = (
            key_upper == "LITELLM_CONFIG_YAML" or key_upper.endswith("_EXTRA_HEADERS")
        )
        is_url_secret_key = (
            key_upper.endswith(("_WEBHOOK_URL", "_WEBHOOK_URLS"))
            or key_upper in {"NTFY_URL", "GOTIFY_URL", "ASTRBOT_URL"}
        )
        is_non_secret_id_key = key_upper in {
            "TELEGRAM_CHAT_ID",
            "TELEGRAM_MESSAGE_THREAD_ID",
            "DISCORD_MAIN_CHANNEL_ID",
            "SLACK_CHANNEL_ID",
            "FEISHU_APP_ID",
        }
        is_token_budget_key = key_upper.endswith("_TOKENS") and not key_upper.endswith(
            _AUTH_PLURAL_TOKENS_SUFFIXES
        )
        is_explicit_secret_key = (
            not is_non_secret_id_key
            and not is_token_budget_key
            and not is_url_secret_key
            and not is_structured_credential_blob
            and (
                key_upper in secret_key_set
                or _is_sensitive_mapping_key(key_upper)
                or key_upper.endswith((
                    "_KEY",
                    "_KEYS",
                    "_TOKEN",
                    *_AUTH_PLURAL_TOKENS_SUFFIXES,
                    "_SECRET",
                    "_SECRETS",
                    "_PASSWORD",
                    "_SENDKEY",
                    "_TOKEN_CACHE_B64",
                ))
            )
        )
        is_secret_key = is_explicit_secret_key or is_url_secret_key

        for match in _URL_PATTERN.finditer(val_str):
            matched_url = match.group(0)
            if is_secret_key or is_structured_credential_blob or _is_sensitive_url(
                matched_url.rstrip(_TRAILING_URL_PUNCTUATION)
            ):
                _add_url_masks(matched_url, explicit_secret=is_secret_key)

        for match in _TOKEN_LIKE_PATTERN.finditer(val_str):
            _add_candidate(match.group(0), explicit_secret=True)

        if is_explicit_secret_key:
            _add_candidate(val_str, explicit_secret=True)
            if not val_str.startswith(("{", "[")) and ("," in val_str or ";" in val_str):
                for part in re.split(r"[,;]+", val_str):
                    item = part.strip().strip("\"'")
                    if item.startswith(("http://", "https://")):
                        _add_url_masks(item, explicit_secret=True)
                    else:
                        _add_candidate(item, explicit_secret=True)

        if is_structured_credential_blob or val_str.startswith(("{", "[")):
            parsed_obj = None
            if val_str.startswith(("{", "[")):
                try:
                    parsed_obj = json.loads(val_str)
                except Exception:
                    parsed_obj = None
            if (
                parsed_obj is None
                and is_structured_credential_blob
                and len(val_str) <= 65536
                and (val_str.count("{") + val_str.count("[")) <= 256
            ):
                try:
                    parsed_obj = yaml.safe_load(val_str)
                except Exception:
                    parsed_obj = None
            if isinstance(parsed_obj, (Mapping, list, tuple)):
                _walk_structured(parsed_obj, parent_sensitive=False)
            elif is_structured_credential_blob and isinstance(parsed_obj, (str, int, float)):
                _add_candidate(parsed_obj, explicit_secret=True)
            if is_structured_credential_blob or parsed_obj is None:
                for match in _INLINE_CREDENTIAL_IN_STRUCTURED_TEXT_PATTERN.finditer(val_str):
                    _add_candidate(match.group(1), explicit_secret=True)
                for match in _INLINE_AUTH_SCHEME_VALUE_PATTERN.finditer(val_str):
                    _add_candidate(match.group(0), explicit_secret=True)
        elif is_url_secret_key:
            if "," in val_str or ";" in val_str:
                for part in re.split(r"[,;]+", val_str):
                    item = part.strip().strip("\"'")
                    if item.startswith(("http://", "https://")):
                        _add_url_masks(item, explicit_secret=True)
                    else:
                        _add_candidate(item, explicit_secret=False)
            elif val_str.startswith(("http://", "https://")):
                _add_url_masks(val_str, explicit_secret=True)
            else:
                _add_candidate(val_str, explicit_secret=False)

    return masks


def sanitize_diagnostic_text(text: Any, *, max_length: int = 300) -> str:
    """Redact common secrets and URLs from diagnostic text."""
    sanitized = str(text or "").strip()
    if not sanitized:
        return ""
    sanitized = _AUTHORIZATION_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _COOKIE_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _BEARER_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = re.sub(r"(?i)(token|secret|password|sendkey|read[_-]?key|readkey)([=:]\s*)[^\s,;&]+", r"\1\2[REDACTED]", sanitized)
    sanitized = re.sub(r"https?://[^\s]+", "[REDACTED_URL]", sanitized)
    return " ".join(sanitized.split())[:max_length]


def redact_sensitive_mapping(obj: Any) -> Any:
    """Recursively redact sensitive values from mappings by key name only.

    This helper intentionally does not inspect arbitrary string values. P1 only
    needs a deterministic serializer for AnalysisContextPack dictionaries.
    """
    if isinstance(obj, dict):
        redacted = {}
        for key, value in obj.items():
            if _is_sensitive_mapping_key(key):
                redacted[key] = _REDACTED
            else:
                redacted[key] = redact_sensitive_mapping(value)
        return redacted
    if isinstance(obj, list):
        return [redact_sensitive_mapping(item) for item in obj]
    return obj


def sanitize_decision_signal_text(text: Any) -> str:
    """Redact obvious secrets from persisted decision-signal text without truncating."""
    sanitized = str(text or "").strip()
    if not sanitized:
        return ""
    sanitized = _URL_PATTERN.sub(_redact_sensitive_url_match, sanitized)
    sanitized = _AUTHORIZATION_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _COOKIE_HEADER_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _BEARER_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _BASIC_AUTH_TOKEN_PATTERN.sub(r"\1[REDACTED]", sanitized)
    sanitized = _SECRET_ASSIGNMENT_PATTERN.sub(r"\1\2[REDACTED]", sanitized)
    sanitized = _TOKEN_LIKE_PATTERN.sub("[REDACTED]", sanitized)
    return " ".join(sanitized.split())


def sanitize_decision_signal_payload(obj: Any) -> Any:
    """Redact decision-signal JSON payloads by sensitive keys and string values."""
    redacted = redact_sensitive_mapping(obj)
    return _sanitize_decision_signal_payload_values(redacted)


def _sanitize_decision_signal_payload_values(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            key: _sanitize_decision_signal_payload_values(value)
            for key, value in obj.items()
        }
    if isinstance(obj, list):
        return [_sanitize_decision_signal_payload_values(item) for item in obj]
    if isinstance(obj, str):
        return sanitize_decision_signal_text(obj)
    return obj


def _url_has_sensitive_query_or_fragment(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        _has_sensitive_url_params(parsed.query)
        or _has_sensitive_url_params(parsed.fragment)
    )


def _redact_sensitive_url_match(match: re.Match[str]) -> str:
    raw_url = match.group(0)
    url = raw_url.rstrip(_TRAILING_URL_PUNCTUATION)
    trailing = raw_url[len(url):]
    embedded_sc = _SERVERCHAN_EMBEDDED_URL_PATTERN.match(raw_url)
    if embedded_sc is not None:
        sc_url = embedded_sc.group(0).rstrip(".。，；！？:")
        if sc_url and _is_sensitive_url(sc_url):
            remainder = raw_url[len(sc_url):]
            if not remainder:
                return "[REDACTED_URL]"
            next_url = _URL_PATTERN.search(remainder)
            if next_url is not None:
                before_next_url = remainder[: next_url.start()]
                redacted_from_next = _URL_PATTERN.sub(
                    _redact_sensitive_url_match, remainder[next_url.start() :]
                )
                if _has_sensitive_url_params(
                    before_next_url.lstrip("?&#")
                ) or _url_has_sensitive_query_or_fragment(f"{sc_url}{before_next_url}"):
                    return f"[REDACTED_URL]{redacted_from_next}"
                return f"[REDACTED_URL]{before_next_url}{redacted_from_next}"
            if _url_has_sensitive_query_or_fragment(url):
                return f"[REDACTED_URL]{trailing}"
            return f"[REDACTED_URL]{remainder}"
    if url and _is_sensitive_url(url):
        return f"[REDACTED_URL]{trailing}"
    return raw_url


def _is_sensitive_url(url: str) -> bool:
    if _TOKEN_LIKE_PATTERN.search(url):
        return True
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.username or parsed.password:
        return True
    if _is_webhook_url(parsed.hostname or "", parsed.path):
        return True
    return (
        _has_sensitive_url_params(parsed.query)
        or _has_sensitive_url_params(parsed.fragment)
    )


def _is_webhook_url(hostname: str, path: str) -> bool:
    hostname = str(hostname or "").lower().strip(".")
    normalized_path = f"/{path.lstrip('/').lower()}"
    path_segments = [segment for segment in normalized_path.split("/") if segment]

    if hostname == "hooks.slack.com" and normalized_path.startswith("/services/"):
        return True
    if hostname in {"discord.com", "discordapp.com"} and "/api/webhooks/" in normalized_path:
        return True
    if hostname == "open.feishu.cn" and "/open-apis/bot/" in normalized_path and "/hook/" in normalized_path:
        return True
    if hostname == "oapi.dingtalk.com" and normalized_path.startswith("/robot/send"):
        return True
    if hostname == "qyapi.weixin.qq.com" and normalized_path.startswith("/cgi-bin/webhook/send"):
        return True
    if hostname in {"sctapi.ftqq.com", "sc.ftqq.com"}:
        return True
    if re.fullmatch(r"[0-9]+\.(?:push|max)\.ft07\.com", hostname):
        stripped_path = normalized_path.rstrip("/")
        if stripped_path.endswith(".send") or any(
            segment.startswith(("scx-", "sctp")) for segment in path_segments
        ):
            return True
    if hostname.startswith("hooks."):
        return True
    if {"hook", "webhook", "webhooks"} & set(path_segments):
        return True
    return False


def _has_sensitive_url_params(params_text: str) -> bool:
    if not params_text:
        return False
    try:
        params = parse_qsl(params_text, keep_blank_values=True)
    except ValueError:
        return False
    for key, value in params:
        key_text = str(key or "").strip().lower()
        if _is_sensitive_mapping_key(key_text):
            return True
        if _TOKEN_LIKE_PATTERN.search(str(value or "")):
            return True
    return False


def _is_sensitive_mapping_key(key: Any) -> bool:
    key_text = str(key or "").strip()
    if not key_text:
        return False
    parts = _mapping_key_parts(key_text)
    if _has_sensitive_phrase("_".join(parts)):
        return True
    return bool(set(parts) & _SENSITIVE_KEY_PARTS)


def _has_sensitive_phrase(normalized_key: str) -> bool:
    padded_key = f"_{normalized_key}_"
    if any(f"_{phrase}_" in padded_key for phrase in _SENSITIVE_KEY_PHRASES):
        return True
    compact_key = normalized_key.replace("_", "")
    if any(phrase in compact_key for phrase in _SENSITIVE_COMPACT_KEY_PHRASES):
        return True
    return bool(_SENSITIVE_COMPACT_KEY_PATTERN.search(compact_key))


def _mapping_key_parts(key_text: str) -> list[str]:
    split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key_text)
    return [
        part.lower()
        for part in re.split(r"[^A-Za-z0-9]+", split_camel)
        if part
    ]
