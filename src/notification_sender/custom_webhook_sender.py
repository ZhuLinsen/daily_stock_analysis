# -*- coding: utf-8 -*-
"""
自定义 Webhook 发送提醒服务

职责：
1. 发送自定义 Webhook 消息
"""
import logging
import json
import re
import time
from string import Template
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote, unquote_plus, urljoin, urlparse, urlsplit

import requests
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from src.config import Config
from src.formatters import (
    chunk_content_by_max_words,
    format_slack_mrkdwn,
    markdown_tables_to_key_value_rows,
    markdown_to_plain_text,
    strip_hidden_markdown_metadata,
)


logger = logging.getLogger(__name__)

# Bark 经 APNs 下发，APNs 普通通知的整个 payload 上限为 4096 字节
# （含 aps 结构、标题、分组、category 等开销）。正文按 JSON 编码后的
# UTF-8 字节数限制在该预算内，超限时 Bark 服务端会返回 HTTP 500
# (PayloadTooLarge)，手机收不到任何通知。
BARK_BODY_MAX_BYTES = 3000
BARK_TRUNCATION_SUFFIX = "..."

# Linear-time keyword matcher for quoted, arbitrarily nested escaped-JSON, and
# unquoted credential values; all boundary scanning runs in O(n) without regex
# quantifier backtracking.
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(?:access_token|token|secret|password|sendkey|api_?key|device_?key|(?<![A-Za-z])sign)"
)
_GENERIC_PATH_SEGMENTS = frozenset({
    "api", "v1", "v2", "v3", "bot", "hook", "hooks", "open-apis", "robot",
    "send", "push", "ping", "post", "chat", "data", "json", "text", "status",
    "health", "test", "webhook", "webhooks", "notify", "message", "messages",
    "services", "connect", "connection", "timeout", "retries", "failed",
    "https", "error", "errors",
})
_BARK_NON_KEY_SEGMENTS = frozenset({"push", "ping"})
_SECRET_QUERY_KEY_HINTS = (
    "key", "secret", "token", "auth", "pass", "pwd", "sign", "sig", "signature", "credential", "device", "code",
)


def _replace_secret_token(text: str, secret: str, replacement: str) -> str:
    """Replace ``secret`` in ``text``, using token boundaries for short (<8-char) tokens."""
    if not secret or not text:
        return text
    if len(secret) >= 8:
        return text.replace(secret, replacement)
    prefix = (
        r"(?:(?<![A-Za-z0-9_])|(?<=\\[nrtbf]))"
        if (secret[0].isalnum() or secret[0] == "_")
        else ""
    )
    suffix = r"(?![A-Za-z0-9_])" if (secret[-1].isalnum() or secret[-1] == "_") else ""
    return re.sub(f"{prefix}{re.escape(secret)}{suffix}", lambda _m: replacement, text)
_UNQUOTED_VALUE_STOP_CHARS = frozenset(" \t\r\n\f\v,;&\"')]}")


def _scan_credential_value_start(text: str, start: int) -> Tuple[Optional[int], int]:
    """Advance past optional escaped closing quote + '=' / ':' after a key name.

    Returns ``(val_start, next_pos)``. When the matched keyword is not followed
    by a key-value delimiter, ``val_start`` is ``None`` and ``next_pos`` skips
    past any scanned non-letter delimiter characters so callers stay O(n).
    """
    n = len(text)
    j = start
    bs_start = j
    while j < n and text[j] == "\\":
        j += 1
    if j < n and text[j] in ('"', "'"):
        j += 1
    elif j > bs_start:
        return None, j

    while j < n and text[j].isspace():
        j += 1
    if j >= n or text[j] not in ("=", ":"):
        return None, j
    j += 1
    while j < n and text[j].isspace():
        j += 1
    return j, j


def _find_nested_quoted_value_end(text: str, start: int, quote: str, bs_open: int) -> int:
    """Return index past closing quote for arbitrary json.dumps nesting depth.

    At JSON nesting depth ``d >= 0``, an opening/closing quote is preceded by
    ``2^d - 1`` backslashes (plus multiples of ``2^(d+1)`` for trailing literal
    backslashes), while an inner escaped quote is preceded by ``2^(d+1) - 1``
    (plus multiples of ``2^(d+1)``). Any quote whose ``(run + 1)`` is not
    divisible by ``stride = 2^d`` belongs to an outer JSON layer (e.g., when
    the inner value was truncated), so we stop right before the outer delimiter.
    """
    n = len(text)
    # Extract the trailing 1-bits of bs_open so valid depths (0, 1, 3, 7, 15, ...)
    # map to stride = 2^d, and malformed non-(2^d - 1) prefixes degrade safely.
    stride = (bs_open + 1) & -(bs_open + 1)
    period = 2 * stride
    i = start
    while i < n:
        ch = text[i]
        if ch == "\\":
            run = 0
            while i + run < n and text[i + run] == "\\":
                run += 1
            if i + run < n and text[i + run] == quote:
                r1 = run + 1
                rem = r1 % period
                if rem == stride:
                    return i + run + 1
                if rem != 0:
                    outer_bs = (r1 & -r1) - 1
                    return i + run - outer_bs
                i += run + 1
                continue
            i += run
            continue
        if ch == quote:
            if stride == 1:
                return i + 1
            return i
        i += 1
    return n


def redact_quoted_credentials(text: str) -> str:
    """Redact quoted and arbitrarily nested escaped-JSON credential values in O(n)."""
    if not text:
        return text
    n = len(text)
    pos = 0
    search_pos = 0
    parts: List[str] = []
    while search_pos < n:
        match = _CREDENTIAL_KEY_RE.search(text, search_pos)
        if match is None:
            parts.append(text[pos:])
            break
        val_start, next_pos = _scan_credential_value_start(text, match.end())
        if val_start is None:
            search_pos = max(match.end(), next_pos)
            continue
        if val_start >= n:
            parts.append(text[pos:])
            break
        bs_end = val_start
        while bs_end < n and text[bs_end] == "\\":
            bs_end += 1
        if bs_end < n and text[bs_end] in ('"', "'"):
            bs_open = bs_end - val_start
            end = _find_nested_quoted_value_end(text, bs_end + 1, text[bs_end], bs_open)
            parts.append(text[pos:val_start])
            parts.append("[REDACTED]")
            pos = end
            search_pos = end
        else:
            search_pos = max(val_start, bs_end)
    else:
        if pos < n:
            parts.append(text[pos:])
    return "".join(parts)


def redact_unquoted_credentials(text: str) -> str:
    """Redact unquoted credential values in O(n) while preserving existing ``[REDACTED]`` tokens."""
    if not text:
        return text
    n = len(text)
    pos = 0
    search_pos = 0
    parts: List[str] = []
    while search_pos < n:
        match = _CREDENTIAL_KEY_RE.search(text, search_pos)
        if match is None:
            parts.append(text[pos:])
            break
        val_start, next_pos = _scan_credential_value_start(text, match.end())
        if val_start is None:
            search_pos = max(match.end(), next_pos)
            continue
        if val_start >= n:
            parts.append(text[pos:])
            break
        if text.startswith("[REDACTED]", val_start) and (
            val_start + 10 == n or text[val_start + 10] in _UNQUOTED_VALUE_STOP_CHARS
        ):
            search_pos = val_start + 10
            continue
        if text.startswith("***", val_start) and (
            val_start + 3 == n or text[val_start + 3] in _UNQUOTED_VALUE_STOP_CHARS
        ):
            search_pos = val_start + 3
            continue
        end = val_start
        while end < n and text[end] not in _UNQUOTED_VALUE_STOP_CHARS:
            end += 1
        if end > val_start:
            parts.append(text[pos:val_start])
            parts.append("[REDACTED]")
            pos = end
            search_pos = end
        else:
            search_pos = val_start
    else:
        if pos < n:
            parts.append(text[pos:])
    return "".join(parts)


class CustomWebhookSender:

    def __init__(self, config: Config):
        """
        初始化自定义 Webhook 配置

        Args:
            config: 配置对象
        """
        self._custom_webhook_urls = getattr(config, 'custom_webhook_urls', []) or []
        self._custom_webhook_bearer_token = getattr(config, 'custom_webhook_bearer_token', None)
        self._custom_webhook_body_template = getattr(config, 'custom_webhook_body_template', None)
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)
 
    def send_to_custom(self, content: str) -> bool:
        """
        推送消息到自定义 Webhook
        
        支持任意接受 POST JSON 的 Webhook 端点
        默认发送格式：{"text": "消息内容", "content": "消息内容"}
        
        适用于：
        - 钉钉机器人
        - Discord Webhook
        - Slack Incoming Webhook
        - 自建通知服务
        - 其他支持 POST JSON 的服务
        
        Args:
            content: 消息内容（Markdown 格式）
            
        Returns:
            是否至少有一个 Webhook 发送成功
        """
        if not self._custom_webhook_urls:
            logger.warning("Custom Webhook not configured, skipping")
            return False
        
        success_count = 0
        
        for i, url in enumerate(self._custom_webhook_urls):
            try:
                # 通用 JSON 格式，兼容大多数 Webhook
                # 钉钉格式: {"msgtype": "text", "text": {"content": "xxx"}}
                # Slack 格式: {"text": "xxx"}
                # Discord 格式: {"content": "xxx"}
                
                # 钉钉机器人对 body 有字节上限（约 20000 bytes），超长需要分批发送
                if self._is_dingtalk_webhook(url):
                    templated_payload = self._build_custom_webhook_template_payload(content)
                    if templated_payload is not None:
                        sent_ok, allow_chunk_fallback, _ = self._post_custom_webhook_with_detail(
                            url, templated_payload, timeout=30
                        )
                        if sent_ok:
                            logger.info(f"Custom Webhook {i+1} (DingTalk template) sent successfully")
                            success_count += 1
                        elif allow_chunk_fallback and self._send_dingtalk_chunked(url, content, max_bytes=20000):
                            logger.info(
                                f"Custom Webhook {i+1} (DingTalk template failed, "
                                "chunked fallback) sent successfully"
                            )
                            success_count += 1
                        else:
                            logger.error(f"Custom Webhook {i+1} (DingTalk template) send failed")
                    elif self._send_dingtalk_chunked(url, content, max_bytes=20000):
                        logger.info(f"Custom Webhook {i+1} (DingTalk) sent successfully")
                        success_count += 1
                    else:
                        logger.error(f"Custom Webhook {i+1} (DingTalk) send failed")
                    continue

                # Discord Webhook（无自定义模板时压平表格并按 2000 字符完整分片，不再硬截断 1900 字丢尾）
                if self._is_discord_webhook(url) and self._build_custom_webhook_template_payload(content) is None:
                    if self._send_discord_chunked(url, content):
                        logger.info(f"Custom Webhook {i+1} (Discord) sent successfully")
                        success_count += 1
                    else:
                        logger.error(f"Custom Webhook {i+1} (Discord) send failed")
                    continue

                # 其他 Webhook：单次发送
                payload = self._build_custom_webhook_payload(url, content)
                if self._post_custom_webhook(url, payload, timeout=30):
                    logger.info(f"Custom Webhook {i+1} sent successfully")
                    success_count += 1
                else:
                    logger.error(f"Custom Webhook {i+1} send failed")
                    
            except Exception as e:
                logger.error(
                    "Custom Webhook %d send exception: %s",
                    i + 1,
                    self._sanitize_exception_for_log(url, e),
                )
        
        logger.info(f"Custom Webhook dispatch completed: {success_count}/{len(self._custom_webhook_urls)} succeeded")
        return success_count > 0

    
    def _send_custom_webhook_image(
        self, image_bytes: bytes, fallback_content: str = ""
    ) -> bool:
        """Send image to Custom Webhooks; Discord supports file attachment (Issue #289)."""
        if not self._custom_webhook_urls:
            return False
        success_count = 0
        for i, url in enumerate(self._custom_webhook_urls):
            try:
                if self._is_discord_webhook(url):
                    files = {"file": ("report.png", image_bytes, "image/png")}
                    data = {"content": "📈 股票智能分析报告"}
                    headers = {"User-Agent": "StockAnalysis/1.0"}
                    if self._custom_webhook_bearer_token:
                        headers["Authorization"] = (
                            f"Bearer {self._custom_webhook_bearer_token}"
                        )
                    response = requests.post(
                        url, data=data, files=files, headers=headers, timeout=30,
                        verify=self._webhook_verify_ssl
                    )
                    if response.status_code in (200, 204):
                        logger.info("Custom Webhook %d (Discord image) sent successfully", i + 1)
                        success_count += 1
                    else:
                        logger.error(
                            "Custom Webhook %d (Discord image) send failed: HTTP %s",
                            i + 1, response.status_code,
                        )
                else:
                    if fallback_content:
                        payload = self._build_custom_webhook_payload(url, fallback_content)
                        if self._post_custom_webhook(url, payload, timeout=30):
                            logger.info(
                                "Custom Webhook %d (image unsupported, text fallback) sent successfully", i + 1
                            )
                            success_count += 1
                    else:
                        logger.warning(
                            "Custom Webhook %d does not support images and has no fallback content, skipping",
                            i + 1,
                        )
            except Exception as e:
                logger.error(
                    "Custom Webhook %d image send exception: %s",
                    i + 1,
                    self._sanitize_exception_for_log(url, e),
                )
        return success_count > 0

    _DINGTALK_RATE_LIMIT_ERRCODES = frozenset({88, 130101, 410100})
    _DINGTALK_RETRYABLE_ERRCODES = frozenset({-1}) | _DINGTALK_RATE_LIMIT_ERRCODES
    _DINGTALK_OVERSIZE_ERRCODES = frozenset({400002})

    @staticmethod
    def _mask_url_for_log(raw_url: str) -> str:
        """Strip query secret values and userinfo from URLs before logging or returning diagnostics."""
        try:
            parsed = urlsplit((raw_url or "").strip())
        except ValueError:
            return "[REDACTED_URL]"
        if not parsed.scheme or not parsed.netloc:
            return "[REDACTED_URL]"
        host = parsed.netloc.rsplit("@", 1)[-1]
        is_bark_host = (parsed.hostname or "").lower() == "api.day.app"
        safe_segments: List[str] = []
        seen_non_empty = False
        for segment in parsed.path.split("/"):
            if not segment:
                safe_segments.append(segment)
                continue
            is_first_segment = not seen_non_empty
            seen_non_empty = True
            lower = segment.lower()
            if (
                ";" in segment
                or (is_bark_host and is_first_segment and lower not in _BARK_NON_KEY_SEGMENTS)
                or len(segment) >= 16
                or lower.startswith("bot")
                or "token" in lower
                or "secret" in lower
            ):
                safe_segments.append("[REDACTED]")
            else:
                safe_segments.append(segment)
        query = ""
        if parsed.query:
            query = "&".join(
                f"{part.split('=', 1)[0]}=[REDACTED]" if "=" in part else "[REDACTED]"
                for part in parsed.query.split("&")
                if part
            )
        sanitized = f"{parsed.scheme}://{host}{'/'.join(safe_segments)}"
        return f"{sanitized}?{query}" if query else sanitized

    @classmethod
    def _sanitize_error_text(cls, text: Any, max_len: int = 200) -> str:
        """Redact URLs, tokens, and inline secrets from untrusted webhook response messages."""
        raw = re.sub(r"\s+", " ", "" if text is None else str(text)).strip()
        if not raw:
            return ""
        # Redact quoted/escaped-JSON credentials before URL masking so trailing `\"`
        # or `\\` after a URL inside a secret value is not split apart by URL rewriting.
        sanitized = redact_quoted_credentials(raw)
        sanitized = re.sub(
            r"(?i)(bearer\s+)(?:\"[^\"]*\"|'[^']*'|[a-z0-9._\-:+/=]+)",
            r"\1[REDACTED]",
            sanitized,
        )
        sanitized = redact_unquoted_credentials(sanitized)
        sanitized = re.sub(
            r"(?i)(\bwith url:\s*)(?!/?\[REDACTED\]|/\*\*\*)([^\s'\"\)\]]+)",
            r"\1/[REDACTED]",
            sanitized,
        )
        def _mask_url_match(match: re.Match) -> str:
            raw_match = match.group(0)
            stripped = raw_match.rstrip(";")
            trailing = raw_match[len(stripped):]
            return f"{cls._mask_url_for_log(stripped)}{trailing}"

        sanitized = re.sub(
            r"(?i)(?:https?|socks[45][ah]?)://(?:(?!;(?:https?|socks[45][ah]?)://)[^\s\"'\\<>\)\],])+",
            _mask_url_match,
            sanitized,
        )
        return sanitized[:max_len]

    @staticmethod
    def _is_opaque_query_secret(value: str) -> bool:
        """Return True for opaque (>=8-char) credential-like query values."""
        if len(value) < 8 or "://" in value or any(ch.isspace() for ch in value):
            return False
        has_digit = any(ch.isdigit() for ch in value)
        has_upper = any(ch.isupper() for ch in value)
        has_lower = any(ch.islower() for ch in value)
        return has_digit and (has_upper or (has_lower and len(value) >= 12))

    @classmethod
    def _collect_query_secret_values(cls, query: str) -> List[str]:
        """Extract credential-named or opaque query parameter values while preserving literal '+'."""
        secrets_found: List[str] = []
        for part in query.split("&"):
            if not part or "=" not in part:
                continue
            raw_key, raw_val = part.split("=", 1)
            key_lower = unquote_plus(raw_key).strip().lower()
            is_secret_key = any(hint in key_lower for hint in _SECRET_QUERY_KEY_HINTS)
            candidates: List[str] = []
            for candidate in (raw_val, unquote(raw_val), unquote_plus(raw_val)):
                cleaned = candidate.strip()
                if len(cleaned) >= 2 and cleaned not in candidates:
                    candidates.append(cleaned)
            if not is_secret_key and not any(cls._is_opaque_query_secret(c) for c in candidates):
                continue
            secrets_found.extend(candidates)
        return secrets_found

    @staticmethod
    def _expand_secret_variants(secret: str) -> List[str]:
        variants = [secret]

        def _add(val: str) -> None:
            if val and val not in variants:
                variants.append(val)

        if '"' in secret or "\\" in secret or not secret.isascii():
            for ensure_ascii in (False, True):
                try:
                    _add(json.dumps(secret, ensure_ascii=ensure_ascii)[1:-1])
                except (TypeError, ValueError, UnicodeEncodeError):
                    pass
        if "/" in secret:
            for base in list(variants):
                _add(base.replace("/", r"\/"))
        html_escape_chars = {
            "=": r"\u003d",
            "<": r"\u003c",
            ">": r"\u003e",
            "&": r"\u0026",
            "+": r"\u002b",
            "'": r"\u0027",
        }
        if any(ch in secret for ch in html_escape_chars):
            for base in list(variants):
                lower_escaped = base
                upper_escaped = base
                for ch, esc in html_escape_chars.items():
                    if ch in base:
                        lower_escaped = lower_escaped.replace(ch, esc)
                        upper_escaped = upper_escaped.replace(ch, esc[:2] + esc[2:].upper())
                _add(lower_escaped)
                _add(upper_escaped)
        return variants

    @staticmethod
    def _normalize_json_escapes_for_redaction(text: str) -> str:
        """Unescape JSON ``\\/`` and printable ASCII ``\\u00XX`` (except quote/backslash) for secret matching."""
        if r"\/" not in text and "\\u00" not in text.lower():
            return text
        normalized = text.replace(r"\/", "/")

        def _unescape_ascii(match: re.Match) -> str:
            code_point = int(match.group(1), 16)
            if 0x20 <= code_point <= 0x7E and code_point not in (0x22, 0x5C):
                return chr(code_point)
            return match.group(0)

        return re.sub(r"(?i)\\u00([2-7][0-9a-f])", _unescape_ascii, normalized)

    @staticmethod
    def _collect_response_urls(initial_url: str, response: Any) -> List[str]:
        """Collect initial, final, and redirect-chain URLs from a requests Response."""
        urls: List[str] = []

        def _add(candidate: Any, base: str = "") -> None:
            if not isinstance(candidate, str):
                return
            cleaned = candidate.strip()
            if not cleaned:
                return
            if base and "://" not in cleaned:
                try:
                    cleaned = urljoin(base, cleaned)
                except ValueError:
                    pass
            if cleaned not in urls:
                urls.append(cleaned)

        _add(initial_url)
        if response is None:
            return urls

        history = getattr(response, "history", None)
        chain = list(history) if isinstance(history, (list, tuple)) else []
        chain.append(response)
        for item in chain:
            item_url = getattr(item, "url", None)
            _add(item_url)
            req = getattr(item, "request", None)
            req_url = getattr(req, "url", None) if req is not None else None
            _add(req_url)
            headers = getattr(item, "headers", None)
            if headers is not None and hasattr(headers, "get"):
                loc = headers.get("Location") or headers.get("location")
                base = (
                    item_url
                    if isinstance(item_url, str) and item_url.strip()
                    else (req_url if isinstance(req_url, str) and req_url.strip() else initial_url)
                )
                _add(loc, base=base)
        return urls

    @classmethod
    def _collect_exception_urls(cls, initial_url: str, exc: BaseException) -> List[str]:
        """Collect initial, redirected request/response, and urllib3 pool URLs from an exception chain."""
        urls: List[str] = []

        def _add_url(candidate: Any) -> None:
            if isinstance(candidate, str):
                cleaned = candidate.strip()
                if cleaned and cleaned not in urls:
                    urls.append(cleaned)

        _add_url(initial_url)
        queue: List[BaseException] = [exc]
        seen: set[int] = set()
        while queue and len(seen) < 16:
            node = queue.pop(0)
            node_id = id(node)
            if node_id in seen:
                continue
            seen.add(node_id)

            req = getattr(node, "request", None)
            if req is not None:
                _add_url(getattr(req, "url", None))
            resp = getattr(node, "response", None)
            if resp is not None:
                for u in cls._collect_response_urls("", resp):
                    _add_url(u)

            node_url = getattr(node, "url", None)
            if isinstance(node_url, str) and node_url.strip():
                raw_node_url = node_url.strip()
                if "://" in raw_node_url:
                    _add_url(raw_node_url)
                else:
                    pool = getattr(node, "pool", None)
                    scheme = getattr(pool, "scheme", None) or "https"
                    host = getattr(pool, "host", None) or "redirect.invalid"
                    path = raw_node_url if raw_node_url.startswith("/") else f"/{raw_node_url}"
                    _add_url(f"{scheme}://{host}{path}")

            for attr in ("__cause__", "__context__", "reason"):
                child = getattr(node, attr, None)
                if isinstance(child, BaseException) and id(child) not in seen:
                    queue.append(child)
            for arg in getattr(node, "args", ()):
                if isinstance(arg, BaseException) and id(arg) not in seen:
                    queue.append(arg)
        return urls

    @staticmethod
    def _summarize_request_exception(exc: BaseException) -> str:
        """Build a safe diagnostic summary for HTTP/network exceptions without raw request targets."""
        parts = [type(exc).__name__]
        response = getattr(exc, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool):
            parts.append(f"HTTP {status_code}")

        leaf: Optional[BaseException] = None
        current: Optional[BaseException] = exc
        seen: set[int] = set()
        while current is not None and id(current) not in seen and len(seen) < 16:
            seen.add(id(current))
            next_exc: Optional[BaseException] = None
            for candidate in (
                getattr(current, "reason", None),
                getattr(current, "__cause__", None),
                getattr(current, "__context__", None),
                *(a for a in getattr(current, "args", ()) if isinstance(a, BaseException)),
            ):
                if isinstance(candidate, BaseException) and id(candidate) not in seen:
                    next_exc = candidate
                    break
            if next_exc is None:
                break
            leaf = next_exc
            current = next_exc

        details: List[str] = []
        if leaf is not None:
            details.append(f"cause={type(leaf).__name__}")
            if isinstance(leaf, OSError) and isinstance(leaf.errno, int) and not isinstance(leaf.errno, bool):
                # Omit untrusted leaf.strerror because proxy/network wrappers can embed URLs or credentials.
                details.append(f"errno={leaf.errno}")
        elif isinstance(exc, requests.exceptions.TooManyRedirects):
            details.append("too many redirects")

        if details:
            return f"{' '.join(parts)} ({', '.join(details)})"
        return " ".join(parts)

    @classmethod
    def _sanitize_error_text_for_urls(
        cls,
        urls: Iterable[str],
        raw_text: Any,
        *,
        extra_secrets: Iterable[str] = (),
        max_len: int = 300,
    ) -> str:
        """Redact target/redirected webhook URL paths, params, queries, userinfo, and echoed secrets."""
        text = "" if raw_text is None else str(raw_text)
        url_variants: List[str] = []
        path_targets: List[str] = []
        standalone_secrets: set[str] = set()
        for raw_secret in extra_secrets:
            if isinstance(raw_secret, str):
                cleaned_secret = raw_secret.strip()
                if cleaned_secret:
                    standalone_secrets.update(cls._expand_secret_variants(cleaned_secret))

        for raw_url in urls:
            cleaned_url = (raw_url or "").strip() if isinstance(raw_url, str) else ""
            if not cleaned_url:
                continue
            if cleaned_url not in url_variants:
                url_variants.append(cleaned_url)
            try:
                prepared = requests.models.PreparedRequest()
                prepared.prepare_url(cleaned_url, None)
                if prepared.url and prepared.url not in url_variants:
                    url_variants.append(prepared.url)
                if prepared.path_url:
                    path_targets.append(prepared.path_url)
                    decoded_path_url = unquote(prepared.path_url)
                    if decoded_path_url != prepared.path_url:
                        path_targets.append(decoded_path_url)
            except Exception:
                pass

        if url_variants:
            for variant in url_variants:
                try:
                    parsed = urlsplit(variant)
                except ValueError:
                    continue
                if parsed.password:
                    for pwd in {parsed.password, unquote(parsed.password)}:
                        if pwd:
                            standalone_secrets.update(cls._expand_secret_variants(pwd))

                raw_target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                if raw_target and raw_target != "/":
                    path_targets.append(raw_target)
                    decoded_target = unquote(raw_target)
                    if decoded_target != raw_target:
                        path_targets.append(decoded_target)
                if parsed.path and parsed.path != "/":
                    path_targets.append(parsed.path)
                    decoded_path = unquote(parsed.path)
                    if decoded_path != parsed.path:
                        path_targets.append(decoded_path)

                if parsed.query:
                    for query in {parsed.query, unquote(parsed.query)}:
                        if query:
                            standalone_secrets.add(query)
                    for val in cls._collect_query_secret_values(parsed.query):
                        standalone_secrets.update(cls._expand_secret_variants(val))

                is_bark_host = (parsed.hostname or "").lower() == "api.day.app"
                seen_non_empty = False
                for raw_segment in parsed.path.split("/"):
                    if not raw_segment:
                        continue
                    is_first_segment = not seen_non_empty
                    seen_non_empty = True
                    # Split RFC 3986 path parameters (e.g. /push;key=SECRET) so semicolon
                    # parameter values are also extracted and redacted when echoed standalone.
                    seg_parts = raw_segment.split(";")
                    base_segment = seg_parts[0]
                    for param_part in seg_parts[1:]:
                        if "=" in param_part:
                            for val in cls._collect_query_secret_values(param_part):
                                standalone_secrets.update(cls._expand_secret_variants(val))
                        elif len(param_part) >= 3:
                            for val in {param_part, unquote(param_part)}:
                                if val:
                                    standalone_secrets.update(cls._expand_secret_variants(val))

                    for segment in {base_segment, unquote(base_segment)} if base_segment else ():
                        if not segment:
                            continue
                        if is_bark_host and is_first_segment and segment.lower() not in _BARK_NON_KEY_SEGMENTS:
                            standalone_secrets.update(cls._expand_secret_variants(segment))
                        elif len(segment) >= 3 and segment.lower() not in _GENERIC_PATH_SEGMENTS:
                            standalone_secrets.update(cls._expand_secret_variants(segment))

        if url_variants or standalone_secrets:
            sorted_targets = sorted({t for t in path_targets if t and t != "/"}, key=len, reverse=True)
            sorted_secrets = sorted(standalone_secrets, key=len, reverse=True)

            def _apply_replacements(value: str) -> str:
                for variant in url_variants:
                    value = value.replace(variant, cls._mask_url_for_log(variant))
                for target in sorted_targets:
                    value = value.replace(target, "/[REDACTED]")
                for secret in sorted_secrets:
                    value = _replace_secret_token(value, secret, "[REDACTED]")
                return value

            text = _apply_replacements(text)
            normalized = cls._normalize_json_escapes_for_redaction(text)
            if normalized != text:
                text = _apply_replacements(normalized)
        return cls._sanitize_error_text(text, max_len=max_len)

    @classmethod
    def _sanitize_error_text_for_url(cls, url: str, raw_text: Any, *, max_len: int = 300) -> str:
        """Redact target webhook URL path/params/query/userinfo and echoed secrets from log text."""
        return cls._sanitize_error_text_for_urls((url,), raw_text, max_len=max_len)

    def _sanitize_text_for_urls(self, urls: Iterable[str], raw_text: Any, *, max_len: int = 300) -> str:
        """Redact bearer token and target/redirected webhook URL credentials from log text."""
        extra = (self._custom_webhook_bearer_token,) if self._custom_webhook_bearer_token else ()
        return self._sanitize_error_text_for_urls(urls, raw_text, extra_secrets=extra, max_len=max_len)

    def _sanitize_text_for_url(self, url: str, raw_text: Any, *, max_len: int = 300) -> str:
        """Redact bearer token and target webhook URL credentials from log text."""
        return self._sanitize_text_for_urls((url,), raw_text, max_len=max_len)

    def _sanitize_exception_for_log(self, url: str, exc: Exception) -> str:
        """Log safe exception type/status without raw request targets and redact related URL secrets."""
        related_urls = self._collect_exception_urls(url, exc)
        if isinstance(exc, (requests.exceptions.RequestException, Urllib3HTTPError)):
            summary = self._summarize_request_exception(exc)
            return self._sanitize_text_for_urls(related_urls, summary, max_len=300)
        return self._sanitize_text_for_urls(related_urls, exc, max_len=300)

    @staticmethod
    def _resolve_final_response_url(initial_url: str, response: Any) -> str:
        """Return the actual final URL that produced ``response``, falling back to ``initial_url``."""
        if response is not None:
            resp_url = getattr(response, "url", None)
            if isinstance(resp_url, str) and resp_url.strip():
                return resp_url.strip()
            req = getattr(response, "request", None)
            req_url = getattr(req, "url", None) if req is not None else None
            if isinstance(req_url, str) and req_url.strip():
                return req_url.strip()
        return (initial_url or "").strip()

    @classmethod
    def _inspect_dingtalk_response(
        cls,
        url: str,
        response: Any,
        *,
        bearer_token: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Inspect DingTalk JSON payloads on HTTP 2xx and classify retryability and chunk fallback."""
        final_url = cls._resolve_final_response_url(url, response)
        if not cls._is_dingtalk_api_host(final_url):
            return None
        try:
            data = response.json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        errcode = data.get("errcode")
        if errcode is None:
            return None
        if isinstance(errcode, bool):
            errcode_int = None
        else:
            try:
                errcode_int = int(errcode)
            except (TypeError, ValueError):
                errcode_int = None
        if errcode_int == 0 or str(errcode).strip() == "0":
            return None

        raw_errmsg = str(data.get("errmsg") or "unknown error")
        raw_lower = raw_errmsg.lower()
        rate_limited = (
            (errcode_int in cls._DINGTALK_RATE_LIMIT_ERRCODES)
            or any(token in raw_lower for token in ("rate limit", "too fast", "frequency", "频繁", "限流"))
        )
        retryable = rate_limited or (errcode_int in cls._DINGTALK_RETRYABLE_ERRCODES)
        allow_chunk_fallback = (
            not retryable
            and (
                (errcode_int in cls._DINGTALK_OVERSIZE_ERRCODES)
                or any(token in raw_lower for token in ("too long", "超长", "长度"))
                or ("size" in raw_lower and "exceed" in raw_lower)
            )
        )
        related_urls = cls._collect_response_urls(url, response)
        extra_secrets = (bearer_token,) if bearer_token else ()
        raw_errcode_str = str(errcode)
        safe_errcode = (
            cls._sanitize_error_text_for_urls(
                related_urls,
                raw_errcode_str,
                extra_secrets=extra_secrets,
                max_len=64,
            )
            or "unknown"
        )
        safe_errmsg = (
            cls._sanitize_error_text_for_urls(
                related_urls,
                raw_errmsg,
                extra_secrets=extra_secrets,
                max_len=200,
            )
            or "unknown error"
        )
        return {
            "errcode": errcode if safe_errcode == raw_errcode_str else safe_errcode,
            "summary": f"errcode={safe_errcode} ({safe_errmsg})",
            "retryable": retryable,
            "rate_limited": rate_limited,
            "allow_chunk_fallback": allow_chunk_fallback,
        }

    @classmethod
    def _extract_dingtalk_error(
        cls,
        url: str,
        response: Any,
        *,
        bearer_token: Optional[str] = None,
    ) -> Optional[str]:
        """Inspect DingTalk JSON payloads on HTTP 2xx so API-level errors fail closed."""
        info = cls._inspect_dingtalk_response(url, response, bearer_token=bearer_token)
        return info["summary"] if info is not None else None

    def _post_custom_webhook_with_detail(self, url: str, payload: dict, timeout: int = 30) -> Tuple[bool, bool, bool]:
        """Post one webhook payload and return ``(success, allow_chunk_fallback, rate_limited)``."""
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'User-Agent': 'StockAnalysis/1.0',
        }
        # 支持 Bearer Token 认证（#51）
        if self._custom_webhook_bearer_token:
            headers['Authorization'] = f'Bearer {self._custom_webhook_bearer_token}'
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        response = requests.post(url, data=body, headers=headers, timeout=timeout, verify=self._webhook_verify_ssl)
        if 200 <= response.status_code < 300:
            dingtalk_info = self._inspect_dingtalk_response(
                url,
                response,
                bearer_token=self._custom_webhook_bearer_token,
            )
            if dingtalk_info is not None:
                logger.error("Custom Webhook DingTalk API error: %s", dingtalk_info["summary"])
                return False, bool(dingtalk_info["allow_chunk_fallback"]), bool(dingtalk_info["rate_limited"])
            return True, False, False
        logger.error(f"Custom Webhook send failed: HTTP {response.status_code}")
        logger.debug(
            "Response body: %s",
            self._sanitize_text_for_urls(
                self._collect_response_urls(url, response),
                getattr(response, "text", ""),
                max_len=200,
            ),
        )
        return False, response.status_code != 429, response.status_code == 429

    def _post_custom_webhook(self, url: str, payload: dict, timeout: int = 30) -> bool:
        ok, _, _ = self._post_custom_webhook_with_detail(url, payload, timeout=timeout)
        return ok

    def test_custom_webhooks(self, content: str, *, timeout_seconds: float = 20.0) -> List[Dict[str, Any]]:
        """Send a test message to each custom webhook and return raw per-URL attempts."""
        attempts: List[Dict[str, Any]] = []
        for index, url in enumerate(self._custom_webhook_urls):
            try:
                payload = self._build_custom_webhook_payload(url, content)
                attempts.append(
                    self._post_custom_webhook_attempt(
                        url=url,
                        payload=payload,
                        timeout_seconds=timeout_seconds,
                        index=index,
                    )
                )
            except Exception as exc:
                safe_exc = self._sanitize_exception_for_log(url, exc)
                attempts.append({
                    "channel": "custom",
                    "success": False,
                    "message": f"自定义 Webhook {index + 1} 测试异常: {safe_exc}",
                    "target": url,
                    "error_code": self._classify_custom_webhook_exception(exc)[0],
                    "stage": "notification_send",
                    "retryable": self._classify_custom_webhook_exception(exc)[1],
                    "latency_ms": None,
                    "http_status": None,
                })
        return attempts

    def _post_custom_webhook_attempt(
        self,
        *,
        url: str,
        payload: dict,
        timeout_seconds: float,
        index: int,
    ) -> Dict[str, Any]:
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'User-Agent': 'StockAnalysis/1.0',
        }
        if self._custom_webhook_bearer_token:
            headers['Authorization'] = f'Bearer {self._custom_webhook_bearer_token}'

        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        started_at = time.perf_counter()
        try:
            response = requests.post(
                url,
                data=body,
                headers=headers,
                timeout=timeout_seconds,
                verify=self._webhook_verify_ssl,
            )
        except Exception as exc:
            error_code, retryable = self._classify_custom_webhook_exception(exc)
            safe_exc = self._sanitize_exception_for_log(url, exc)
            return {
                "channel": "custom",
                "success": False,
                "message": f"自定义 Webhook {index + 1} 测试失败: {safe_exc}",
                "target": url,
                "error_code": error_code,
                "stage": "notification_send",
                "retryable": retryable,
                "latency_ms": int((time.perf_counter() - started_at) * 1000),
                "http_status": None,
            }

        latency_ms = int((time.perf_counter() - started_at) * 1000)
        if 200 <= response.status_code < 300:
            dingtalk_info = self._inspect_dingtalk_response(
                url,
                response,
                bearer_token=self._custom_webhook_bearer_token,
            )
            if dingtalk_info is not None:
                return {
                    "channel": "custom",
                    "success": False,
                    "message": f"自定义 Webhook {index + 1} 测试失败: DingTalk {dingtalk_info['summary']}",
                    "target": url,
                    "error_code": "api_error",
                    "stage": "notification_send",
                    "retryable": bool(dingtalk_info["retryable"]),
                    "latency_ms": latency_ms,
                    "http_status": response.status_code,
                }
            return {
                "channel": "custom",
                "success": True,
                "message": f"自定义 Webhook {index + 1} 测试发送成功",
                "target": url,
                "error_code": None,
                "stage": "notification_send",
                "retryable": False,
                "latency_ms": latency_ms,
                "http_status": response.status_code,
            }

        retryable = response.status_code == 429 or response.status_code >= 500
        return {
            "channel": "custom",
            "success": False,
            "message": f"自定义 Webhook {index + 1} 测试失败: HTTP {response.status_code}",
            "target": url,
            "error_code": "http_error",
            "stage": "notification_send",
            "retryable": retryable,
            "latency_ms": latency_ms,
            "http_status": response.status_code,
        }

    @staticmethod
    def _classify_custom_webhook_exception(exc: Exception) -> Tuple[str, bool]:
        if isinstance(exc, requests.exceptions.Timeout):
            return "timeout", True
        if isinstance(exc, requests.exceptions.ConnectionError):
            return "network_error", True
        if isinstance(exc, requests.exceptions.RequestException):
            return "network_error", True
        return "unexpected_error", False
    
    def _build_custom_webhook_payload(self, url: str, content: str) -> dict:
        """
        根据 URL 构建对应的 Webhook payload
        
        自动识别常见服务并使用对应格式
        """
        payload = self._build_custom_webhook_payload_untruncated(url, content)
        if self._is_bark_webhook(url) and isinstance(payload.get("body"), str):
            # 在模板渲染并解析之后再截断 Bark 的 body 字段，避免截断原始正文
            # 破坏模板中的 JSON 转义，同时覆盖全局模板与自动 payload 两条路径
            payload["body"] = self._truncate_bark_body(payload["body"])
        return payload

    def _build_custom_webhook_payload_untruncated(self, url: str, content: str) -> dict:
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        templated_payload = self._build_custom_webhook_template_payload(sanitized_content)
        if templated_payload is not None:
            return templated_payload

        url_lower = url.lower()
        
        # 钉钉机器人
        if self._is_dingtalk_webhook(url):
            return {
                "msgtype": "markdown",
                "markdown": {
                    "title": "股票分析报告",
                    "text": markdown_tables_to_key_value_rows(sanitized_content, bullet="•")
                }
            }
        
        # Discord Webhook
        if 'discord.com/api/webhooks' in url_lower or 'discordapp.com/api/webhooks' in url_lower:
            formatted_discord = markdown_tables_to_key_value_rows(sanitized_content, bullet="•")
            truncated = (
                formatted_discord[:1997] + "..."
                if len(formatted_discord) > 2000
                else formatted_discord
            )
            return {
                "content": truncated
            }
        
        # Slack Incoming Webhook
        if 'hooks.slack.com' in url_lower:
            return {
                "text": format_slack_mrkdwn(sanitized_content),
                "mrkdwn": True
            }
        
        # Bark (iOS 推送)，先转清爽纯文本再由调用方按 APNs payload 字节上限截断
        if self._is_bark_webhook(url):
            return {
                "title": "股票分析报告",
                "body": markdown_to_plain_text(sanitized_content),
                "group": "stock"
            }
        
        # 通用格式（兼容大多数服务）
        return {
            "text": sanitized_content,
            "content": sanitized_content,
            "message": sanitized_content,
            "body": sanitized_content
        }

    def _build_custom_webhook_template_payload(self, content: str) -> Optional[dict]:
        """Build payload from CUSTOM_WEBHOOK_BODY_TEMPLATE when configured."""
        content = strip_hidden_markdown_metadata(content).strip()
        template = (self._custom_webhook_body_template or "").strip()
        if not template:
            return None

        title = "股票分析报告"
        variables = {
            "title": title,
            "title_json": json.dumps(title, ensure_ascii=False),
            "content": content,
            "content_json": json.dumps(content, ensure_ascii=False),
        }
        rendered = Template(template).safe_substitute(variables)
        try:
            payload: Any = json.loads(rendered)
        except json.JSONDecodeError as exc:
            logger.error(
                "CUSTOM_WEBHOOK_BODY_TEMPLATE is not valid JSON, falling back to default Webhook payload: %s",
                exc,
            )
            return None
        if not isinstance(payload, dict):
            logger.error(
                "CUSTOM_WEBHOOK_BODY_TEMPLATE must render to a JSON object, falling back to default Webhook payload"
            )
            return None
        return payload
    
    @staticmethod
    def _build_dingtalk_markdown_payload(text: str) -> dict:
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": "股票分析报告",
                "text": text,
            },
        }

    @classmethod
    def _dingtalk_payload_bytes(cls, text: str) -> int:
        payload = cls._build_dingtalk_markdown_payload(text)
        return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    @classmethod
    def _split_dingtalk_chunks(cls, content: str, max_bytes: int) -> List[str]:
        """Split content losslessly so every serialized DingTalk payload fits within ``max_bytes``."""
        if cls._dingtalk_payload_bytes(content) <= max_bytes:
            return [content]

        total_hint = 10
        for _ in range(4):
            marker_sample = f"\n\n📄 *({total_hint}/{total_hint})*"
            if cls._dingtalk_payload_bytes(marker_sample) >= max_bytes:
                return []

            chunks: List[str] = []
            remaining = content
            while remaining:
                if cls._dingtalk_payload_bytes(remaining[:1] + marker_sample) > max_bytes:
                    return []
                low = 1
                high = len(remaining)
                while low < high:
                    mid = (low + high + 1) // 2
                    if cls._dingtalk_payload_bytes(remaining[:mid] + marker_sample) <= max_bytes:
                        low = mid
                    else:
                        high = mid - 1
                split_at = low
                if split_at < len(remaining):
                    newline_pos = remaining.rfind("\n", max(0, split_at // 2), split_at)
                    if newline_pos >= 0:
                        split_at = newline_pos + 1
                chunks.append(remaining[:split_at])
                remaining = remaining[split_at:]

            if len(chunks) <= total_hint:
                return chunks
            total_hint = max(len(chunks) * 2, int("9" * max(2, len(str(len(chunks))))))
        return []

    def _send_discord_chunked(self, url: str, content: str, max_chars: int = 2000) -> bool:
        """Flatten tables and split long Discord webhook messages cleanly within 2000 chars."""
        sanitized = strip_hidden_markdown_metadata(content).strip()
        if not sanitized:
            logger.warning("Custom Webhook Discord message content is empty, skipping")
            return False
        formatted = markdown_tables_to_key_value_rows(sanitized, bullet="•")
        chunks = chunk_content_by_max_words(formatted, max_chars)
        if len(chunks) > 1:
            chunks = chunk_content_by_max_words(formatted, max_chars, add_page_marker=True)
        total = len(chunks)
        ok = 0
        for idx, chunk in enumerate(chunks):
            try:
                if self._post_custom_webhook(url, {"content": chunk}, timeout=30):
                    ok += 1
                else:
                    logger.error("Custom Webhook Discord chunk %d/%d send failed", idx + 1, total)
            except Exception as exc:
                logger.error(
                    "Custom Webhook Discord chunk %d/%d exception: %s",
                    idx + 1,
                    total,
                    self._sanitize_exception_for_log(url, exc),
                )
            if idx < total - 1:
                time.sleep(1)
        return ok == total

    def _send_dingtalk_chunked(self, url: str, content: str, max_bytes: int = 20000) -> bool:
        import time as _time
        content = strip_hidden_markdown_metadata(content).strip()
        if not content:
            logger.warning("Custom Webhook DingTalk message content is empty, skipping")
            return False
        content = markdown_tables_to_key_value_rows(content, bullet="•")

        chunks = self._split_dingtalk_chunks(content, max_bytes)
        if not chunks:
            logger.error("Custom Webhook DingTalk content cannot fit within max_bytes=%d", max_bytes)
            return False

        total = len(chunks)
        ok = 0

        for idx, chunk in enumerate(chunks):
            marker = f"\n\n📄 *({idx+1}/{total})*" if total > 1 else ""
            payload = self._build_dingtalk_markdown_payload(chunk + marker)
            body_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if body_bytes > max_bytes:
                logger.error(
                    "DingTalk chunk %d/%d serialized size (%d) exceeded max_bytes=%d; aborting chunk send",
                    idx + 1,
                    total,
                    body_bytes,
                    max_bytes,
                )
                return False

            try:
                sent_ok, _allow_fallback, rate_limited = self._post_custom_webhook_with_detail(url, payload, timeout=30)
                if sent_ok:
                    ok += 1
                elif rate_limited:
                    logger.warning(
                        "DingTalk chunk %d/%d hit rate limit; aborting remaining chunks",
                        idx + 1,
                        total,
                    )
                    return False
                else:
                    logger.error(f"DingTalk chunked send failed: chunk {idx+1}/{total}")
            except Exception as exc:
                logger.error(
                    "DingTalk chunked send exception: chunk %d/%d: %s",
                    idx + 1,
                    total,
                    self._sanitize_exception_for_log(url, exc),
                )

            if idx < total - 1:
                _time.sleep(1)

        return ok == total

    @staticmethod
    def _is_dingtalk_api_host(url: str) -> bool:
        try:
            hostname = (urlparse((url or "").strip()).hostname or "").lower()
        except ValueError:
            return False
        return hostname in ("oapi.dingtalk.com", "dingtalk.com") or hostname.endswith(".dingtalk.com")

    @staticmethod
    def _is_dingtalk_webhook(url: str) -> bool:
        url_lower = (url or "").lower()
        return 'dingtalk' in url_lower or 'oapi.dingtalk.com' in url_lower

    @staticmethod
    def _is_bark_webhook(url: str) -> bool:
        # 按解析后的主机名识别，避免路径/查询参数中含 api.day.app 的非 Bark 地址被误判
        try:
            hostname = urlparse((url or "").strip()).hostname
        except ValueError:
            return False
        return hostname == "api.day.app"

    @staticmethod
    def _bark_encoded_bytes(text: str) -> int:
        """Estimate the bytes ``text`` occupies inside the APNs JSON payload.

        Bark server encodes the payload with Go's ``encoding/json``: non-ASCII
        stays raw UTF-8, control characters and quotes are escaped, and
        ``<`` / ``>`` / ``&`` become 6-byte ``\\u003c``-style escapes, and
        U+2028 / U+2029 become 6-byte ``\\u2028`` escapes (3 raw UTF-8 bytes
        in Python's output).
        """
        encoded = len(json.dumps(text, ensure_ascii=False).encode('utf-8')) - 2
        return (
            encoded
            + 5 * sum(text.count(ch) for ch in '<>&')
            + 3 * sum(text.count(ch) for ch in '\u2028\u2029')
        )

    @classmethod
    def _truncate_bark_body(cls, content: str, max_bytes: int = BARK_BODY_MAX_BYTES) -> str:
        """Truncate Bark body so the APNs payload stays under its 4096-byte limit."""
        if cls._bark_encoded_bytes(content) <= max_bytes:
            return content
        budget = max_bytes - cls._bark_encoded_bytes(BARK_TRUNCATION_SUFFIX)
        # 二分查找满足字节预算的最长字符前缀
        low, high = 0, len(content)
        while low < high:
            mid = (low + high + 1) // 2
            if cls._bark_encoded_bytes(content[:mid]) <= budget:
                low = mid
            else:
                high = mid - 1
        return content[:low].rstrip() + BARK_TRUNCATION_SUFFIX

    @staticmethod
    def _is_discord_webhook(url: str) -> bool:
        url_lower = (url or "").lower()
        return (
            'discord.com/api/webhooks' in url_lower
            or 'discordapp.com/api/webhooks' in url_lower
        )


def sanitize_webhook_log_text(
    url: Optional[str],
    raw_text: Any,
    *,
    response: Any = None,
    exc: Optional[BaseException] = None,
    extra_secrets: Iterable[Optional[str]] = (),
    max_len: int = 200,
) -> str:
    """Redact configured and redirected webhook credentials from dedicated-sender log text.

    Exceptions from ``requests`` are reduced to a safe summary before redaction.
    """
    urls: List[str] = [url or ""]
    if exc is not None:
        urls = CustomWebhookSender._collect_exception_urls(url or "", exc)
    if response is not None:
        urls.extend(CustomWebhookSender._collect_response_urls(url or "", response))
    if exc is not None and isinstance(exc, (requests.exceptions.RequestException, Urllib3HTTPError)):
        raw_text = CustomWebhookSender._summarize_request_exception(exc)
    return CustomWebhookSender._sanitize_error_text_for_urls(
        urls,
        raw_text,
        extra_secrets=[item for item in extra_secrets if isinstance(item, str) and item.strip()],
        max_len=max_len,
    )
