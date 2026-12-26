# -*- coding: utf-8 -*-
"""Runtime scheduler service for long-lived API/Web/Desktop processes."""

from __future__ import annotations

import logging
import multiprocessing
import re
import os
import secrets
import signal
import subprocess
import sys
import threading
import _thread
import time
from datetime import datetime
from functools import partial
from queue import Empty
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import quote, unquote, urlsplit

from src.config import Config, get_config
from src.scheduler import Scheduler, normalize_schedule_times

logger = logging.getLogger(__name__)
CLI_SCHEDULER_OWNER_ENV = "DSA_CLI_SCHEDULER_OWNS_SCHEDULE"
RUNTIME_SCHEDULER_FORCE_ENABLED_ENV = "DSA_RUNTIME_SCHEDULER_FORCE_ENABLED"
RUNTIME_SCHEDULER_RUN_IMMEDIATELY_ENV = "DSA_RUNTIME_SCHEDULER_RUN_IMMEDIATELY"
RUNTIME_SCHEDULER_SUPPRESS_START_ENV = "DSA_RUNTIME_SCHEDULER_SUPPRESS_START"
RUNTIME_SCHEDULER_ARGS_ENV = "DSA_RUNTIME_SCHEDULER_ARGS"
RUNTIME_SCHEDULER_TIMEOUT_ENV = "DSA_RUNTIME_SCHEDULER_TIMEOUT_SECONDS"
# spawn 子进程自标记（OR-COR-84d93ecb）：子进程无法复用父进程的长连接单例，
# 下游惰性连接路径（如企微推送 sender）据此拒绝在子进程内再起同 Bot ID 的
# 第二条连接——新订阅认证成功会踢掉父进程的对话连接。
RUNTIME_SCHEDULER_CHILD_ENV = "DSA_RUNTIME_SCHEDULER_CHILD"
DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS = 45 * 60
WORKER_EXIT_GRACE_SECONDS = 15.0
_RUNTIME_ANALYSIS_LOCK = threading.Lock()
SCHEDULE_ARGS_OVERRIDE_KEYS = {
    "no_notify",
    "no_market_review",
    "dry_run",
    "force_run",
    "single_notify",
    "no_context_snapshot",
    "workers",
    "portfolio",
}


def run_with_global_analysis_lock(
    task_runner: Callable[[Config, Any, Optional[List[str]]], Any],
    config: Config,
    args: Any,
    stock_codes: Optional[List[str]] = None,
    *,
    blocking: bool = True,
) -> bool:
    """Execute a task while holding the shared runtime analysis lock."""
    if not _RUNTIME_ANALYSIS_LOCK.acquire(blocking=blocking):
        return False
    try:
        task_runner(config, args, stock_codes)
    finally:
        _RUNTIME_ANALYSIS_LOCK.release()
    return True


def mark_runtime_scheduler_child_process() -> None:
    """Mark the current process as a runtime-scheduler spawn child.

    Called at the top of the spawn target so the whole analysis subtree
    (grandchildren inherit the environment) is identifiable in-process —
    the only reliable cross-process signal, since module singletons and
    locks do not survive the process boundary (OR-COR-84d93ecb).
    """
    os.environ[RUNTIME_SCHEDULER_CHILD_ENV] = "1"


def is_runtime_scheduler_child_process() -> bool:
    """True inside a runtime-scheduler spawned analysis child process."""
    return bool(os.environ.get(RUNTIME_SCHEDULER_CHILD_ENV))


# Spawn 子进程内暂存的企微推送（OR-COR-a35bdd10）：子进程拿不到父进程的
# 长连接单例（同 Bot ID 第二条连接会把父进程对话连接踢下线），sender 因此
# 把报告暂存到这里而不是静默丢弃；worker 结果协议（``pending_wecom_reports``）
# 把列表交回持有连接的父进程代发。单个 spawn 子进程只跑一次分析然后退出，
# 不存在并发污染，模块级列表即可。
PENDING_WECOM_REPORTS: List[Tuple[str, str]] = []

# relay 代启互斥（OR-COR-a35bdd10 深化）：父进程客户端未运行时带锁惰性
# start_background，防止并发 relay（多 worker 结果同批回传）双启。与 sender
# 侧 ``_wecom_aibot_push_start_lock`` 模式一致：锁内双检 is_running，恰好
# 一次启动；start_background 自身对存活线程也拒绝二次启动（纵深防御）。
_wecom_relay_start_lock = threading.Lock()


def record_pending_wecom_report(chat_id: str, content: str) -> None:
    """Queue one deferred wecom push for delivery by the parent process."""
    PENDING_WECOM_REPORTS.append((str(chat_id), str(content)))


def _drain_pending_wecom_reports() -> List[Tuple[str, str]]:
    """Return and clear the deferred reports (worker-exit handoff)."""
    reports = list(PENDING_WECOM_REPORTS)
    PENDING_WECOM_REPORTS.clear()
    return reports


def _send_wecom_report_content(client: Any, chat_id: str, content: str) -> bool:
    """Send one deferred wecom report, chunking oversized bodies.

    OR-COR-1f63b4e7: the relay used to hand the full sanitized report to a
    single ``send_to_chat`` markdown body. Reports over the capability
    table's ``max_text_bytes`` (4096) were rejected by the server, so a
    Web/API scheduled report was lost entirely even though the analysis
    succeeded. This reuses the sender module's chunking mechanism — the
    shared ``chunk_content_by_max_bytes`` plus the declared
    ``WECOM_AIBOT_MAX_TEXT_BYTES`` — with the same delivery semantics as
    ``WecomAibotSender._send_chunked``: chunks are sent in order, the
    first failed chunk stops the remaining ones, and the delivered count
    is logged (no fabricated success). Content within the limit keeps the
    plain single-send behavior.
    """
    from src.formatters import chunk_content_by_max_bytes
    from src.notification_sender.wecom_aibot_sender import (
        WECOM_AIBOT_MAX_TEXT_BYTES,
    )

    content_bytes = len(content.encode("utf-8"))
    if content_bytes <= WECOM_AIBOT_MAX_TEXT_BYTES:
        return bool(client.send_to_chat(chat_id, content))
    logger.info(
        "Runtime scheduler relays an oversized deferred wecom report to "
        "chat %s in chunks (%d bytes > %d)",
        chat_id,
        content_bytes,
        WECOM_AIBOT_MAX_TEXT_BYTES,
    )
    chunks = chunk_content_by_max_bytes(
        content, WECOM_AIBOT_MAX_TEXT_BYTES, add_page_marker=True
    )
    total_chunks = len(chunks)
    delivered = 0
    for index, chunk in enumerate(chunks):
        try:
            ok = bool(client.send_to_chat(chat_id, chunk))
        except Exception as exc:  # noqa: BLE001 - mirror sender chunk isolation
            logger.error(
                "Runtime scheduler relay chunk %d/%d to chat %s raised "
                "(%s); %d/%d chunk(s) delivered before failure",
                index + 1,
                total_chunks,
                chat_id,
                exc,
                delivered,
                total_chunks,
            )
            return False
        if not ok:
            logger.error(
                "Runtime scheduler relay chunk %d/%d to chat %s was "
                "rejected; %d/%d chunk(s) delivered before failure",
                index + 1,
                total_chunks,
                chat_id,
                delivered,
                total_chunks,
            )
            return False
        delivered += 1
    return delivered == total_chunks


SCHEDULED_WORKER_LOG_PREFIX = "stock_analysis_worker"


def _worker_console() -> Any:
    # PyInstaller --noconsole may set both streams to None.
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and stream.writable():
                return stream
        except (AttributeError, OSError, ValueError):
            continue
    return None


_WORKER_QUERY_SECRET = re.compile(
    r"([?&](?:token|api_?key|access_token|device_key|auth|key|secret|sign|signature|sig|pass|pwd)=)(?!\[REDACTED\])[^&#\s'\"\)\]]+",
    re.IGNORECASE,
)
_WORKER_CODE_QUERY_PARAM = re.compile(
    r"([?&]code=)(?!\[REDACTED\]|\*\*\*)([^&#\s'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_STOCK_CODE_ALLOWLIST_RE = re.compile(
    r"^(?:"
    r"\d{4,6}"
    r"|[01]\.\d{6}"
    r"|(?:sh|sz|bj|hk|us|csi|SH|SZ|BJ|HK|US|CSI)\.?\d{4,6}"
    r"|\d{4,6}\.(?:SH|SZ|BJ|SS|HK|T|KS|KQ|TW|TWO|sh|sz|bj|ss|hk|t|ks|kq|tw|two)"
    r"|[A-Z]{1,5}(?:\.[A-Z]{1,2})?"
    r"|\^[A-Z0-9]{2,6}"
    r")$"
)
_WORKER_URL_USERINFO_SECRET = re.compile(
    r"((?:https?|socks[45][ah]?)://)([^/\s@]+)(@)",
    re.IGNORECASE,
)
_WORKER_URL_ASSIGN_SECRET = re.compile(
    r"(\burl=)((?:https?|socks[45][ah]?)://(?:(?!;(?:url=)?(?:https?|socks[45][ah]?)://)[^\s'\"\)\],])+)",
    re.IGNORECASE,
)
_WORKER_WITH_URL_SECRET = re.compile(
    r"(\bwith url:\s*)([^\s'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_SAFE_REDACTED_WITH_URL_RE = re.compile(
    r"^(?:/\*\*\*|/?\[REDACTED\]"
    r"|/bot\*\*\*/[A-Za-z][A-Za-z0-9_]*"
    r"|/open-apis/bot/v\d+/hook/\*\*\*"
    r"|(?:/api(?:/v\d+)?)?/webhooks/\*\*\*/\*\*\*"
    r"|/services/\*\*\*/\*\*\*/\*\*\*"
    r"|(?:/send)?/\*\*\*\.send)$"
)
_WORKER_TELEGRAM_BOT_PATH_SECRET = re.compile(
    r"(/bot)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)(?=/[A-Za-z][A-Za-z0-9_]*)",
    re.IGNORECASE,
)
_WORKER_FEISHU_WEBHOOK_SECRET = re.compile(
    r"(/open-apis/bot/v\d+/hook/)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_DISCORD_WEBHOOK_SECRET = re.compile(
    r"((?:/api(?:/v\d+)?)?/webhooks/)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)/([^/\s?#'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_SLACK_WEBHOOK_SECRET = re.compile(
    r"(/services/)(T[A-Za-z0-9]+)/(B[A-Za-z0-9]+)/([^/\s?#'\"\)\]]+)",
)
_WORKER_SLACK_HOST_WEBHOOK_SECRET = re.compile(
    r"(hooks\.slack(?:-gov)?\.com[^\n]{0,120}?/services/)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)/([^/\s?#'\"\)\]]+)/([^/\s?#'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_SERVERCHAN_PATH_SECRET = re.compile(
    r"(/(?:send/)?)(sc(?:x-[^/\s?#'\"\)\]]+|tp[^/\s?#'\"\)\]]+|t[^/\s?#'\"\)\]]+))(\.send)",
    re.IGNORECASE,
)
_WORKER_BARK_URL_SECRET = re.compile(
    r"(https?://(?:[^/\s@]+@)?api\.day\.app(?::\d+)?/)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)",
    re.IGNORECASE,
)
_WORKER_BARK_POOL_SECRET = re.compile(
    r"(api\.day\.app[^\n]{0,120}?url:\s*/)(?!\[REDACTED\])([^/\s?#'\"\)\]]+)",
    re.IGNORECASE,
)
# Redirect targets can contain unknown credentials even on private gateways.
_WORKER_HTTP_REQUEST_TARGET = re.compile(
    r'("(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS|CONNECT|TRACE)\s+)\S+(?=\s+HTTP/[\d.]+")',
    re.IGNORECASE,
)
_WORKER_BARK_DEBUG_HTTP_SECRET = re.compile(
    r'(api\.day\.app[^\n]{0,120}?"(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+/)(?!\[REDACTED\])([^/\s?#\'"\)\]]+)',
    re.IGNORECASE,
)
_WORKER_CRUMB_SECRET = re.compile(
    r"(\bcrumb\b['\"]?\s*[:=]\s*['\"]?)(?!\*\*\*|\[REDACTED\])([^\s,'\"&)\]}]+)",
    re.IGNORECASE,
)
_WORKER_AUTH_HEADER_SECRET = re.compile(
    r"((?:authorization|x-gotify-key|x-api-key|x-auth-token)['\"]?\s*[:=]\s*['\"]?(?:(?:bearer|bot|basic)\s+)?|\bBearer\s+)(?!\[REDACTED\])([^\s,'\"}\]\)]+)",
    re.IGNORECASE,
)
_WORKER_SCALAR_SECRET_ATTRS = (
    "telegram_bot_token",
    "telegram_webhook_secret",
    "feishu_app_secret",
    "feishu_webhook_secret",
    "feishu_folder_token",
    "feishu_verification_token",
    "feishu_encrypt_key",
    "dingtalk_secret",
    "dingtalk_app_secret",
    "discord_bot_token",
    "slack_bot_token",
    "gotify_token",
    "ntfy_token",
    "pushplus_token",
    "pushover_user_key",
    "pushover_api_token",
    "serverchan3_sendkey",
    "astrbot_token",
    "custom_webhook_bearer_token",
    "email_password",
    "wecom_token",
    "wecom_encoding_aes_key",
    "wecom_aibot_secret",
    "tushare_token",
    "finnhub_api_key",
    "gemini_api_key",
    "anthropic_api_key",
    "openai_api_key",
)
_WORKER_LIST_SECRET_ATTRS = (
    "gemini_api_keys",
    "anthropic_api_keys",
    "openai_api_keys",
    "deepseek_api_keys",
    "bocha_api_keys",
    "minimax_api_keys",
    "tavily_api_keys",
    "brave_api_keys",
    "serpapi_keys",
)
_WORKER_URL_SECRET_ATTRS = (
    "wechat_webhook_url",
    "feishu_webhook_url",
    "dingtalk_webhook_url",
    "discord_webhook_url",
    "slack_webhook_url",
    "ntfy_url",
    "gotify_url",
    "astrbot_url",
)
_WORKER_WEBHOOK_PATH_URL_ATTRS = frozenset({
    "feishu_webhook_url",
    "dingtalk_webhook_url",
    "discord_webhook_url",
    "slack_webhook_url",
})


def _extract_worker_secret_literals(config: Any) -> Tuple[str, ...]:
    """Collect configured non-empty credential literals from ``config`` for worker log redaction."""
    if config is None:
        return ()
    from src.notification_sender.custom_webhook_sender import (
        _BARK_NON_KEY_SEGMENTS,
        _GENERIC_PATH_SEGMENTS,
        CustomWebhookSender,
    )

    literals: Set[str] = set()

    def _add_secret(value: Any, *, min_len: int = 3) -> None:
        if not isinstance(value, str):
            return
        cleaned = value.strip()
        if len(cleaned) < min_len:
            return
        for variant in CustomWebhookSender._expand_secret_variants(cleaned):
            if len(variant) >= min_len:
                literals.add(variant)
        try:
            encoded = quote(cleaned, safe="")
        except (ValueError, UnicodeEncodeError):
            encoded = ""
        if encoded and encoded != cleaned and len(encoded) >= min_len:
            literals.add(encoded)

    for attr in _WORKER_SCALAR_SECRET_ATTRS:
        _add_secret(getattr(config, attr, None))
    for attr in _WORKER_LIST_SECRET_ATTRS:
        values = getattr(config, attr, None)
        if isinstance(values, (list, tuple, set)):
            for item in values:
                _add_secret(item)

    url_entries: List[Tuple[str, bool]] = []
    for attr in _WORKER_URL_SECRET_ATTRS:
        raw_url = getattr(config, attr, None)
        if isinstance(raw_url, str) and raw_url.strip():
            url_entries.append((raw_url.strip(), attr in _WORKER_WEBHOOK_PATH_URL_ATTRS))
    custom_urls = getattr(config, "custom_webhook_urls", None)
    if isinstance(custom_urls, (list, tuple, set)):
        for item in custom_urls:
            if isinstance(item, str) and item.strip():
                url_entries.append((item.strip(), True))

    import requests

    for raw_url, extract_path_tokens in url_entries:
        url_variants = [raw_url]
        try:
            prepared = requests.models.PreparedRequest()
            prepared.prepare_url(raw_url, None)
            if prepared.url and prepared.url not in url_variants:
                url_variants.append(prepared.url)
        except Exception:
            pass

        for variant_url in url_variants:
            try:
                parsed = urlsplit(variant_url)
            except (ValueError, UnicodeEncodeError):
                continue
            if parsed.password:
                _add_secret(parsed.password, min_len=2)
                _add_secret(unquote(parsed.password), min_len=2)
            if parsed.query:
                for val in CustomWebhookSender._collect_query_secret_values(parsed.query):
                    _add_secret(val, min_len=2)
            is_bark_host = (parsed.hostname or "").lower() == "api.day.app"
            seen_non_empty = False
            for raw_segment in parsed.path.split("/"):
                if not raw_segment:
                    continue
                is_first = not seen_non_empty
                seen_non_empty = True
                seg_parts = raw_segment.split(";")
                base_seg = seg_parts[0]
                for param_part in seg_parts[1:]:
                    if "=" in param_part:
                        for val in CustomWebhookSender._collect_query_secret_values(param_part):
                            _add_secret(val, min_len=2)
                    elif len(param_part) >= 3:
                        _add_secret(param_part, min_len=3)
                        _add_secret(unquote(param_part), min_len=3)
                if is_bark_host and is_first and base_seg.lower() not in _BARK_NON_KEY_SEGMENTS:
                    _add_secret(base_seg, min_len=2)
                    _add_secret(unquote(base_seg), min_len=2)
                elif extract_path_tokens and len(base_seg) >= 3 and base_seg.lower() not in _GENERIC_PATH_SEGMENTS:
                    _add_secret(base_seg, min_len=3)
                    _add_secret(unquote(base_seg), min_len=3)

    ntfy_url = getattr(config, "ntfy_url", None)
    if isinstance(ntfy_url, str) and ntfy_url.strip():
        try:
            ntfy_segments = [seg for seg in urlsplit(ntfy_url.strip()).path.split("/") if seg]
        except (ValueError, UnicodeEncodeError):
            ntfy_segments = []
        if ntfy_segments:
            _add_secret(ntfy_segments[-1], min_len=3)
            _add_secret(unquote(ntfy_segments[-1]), min_len=3)

    return tuple(sorted(literals, key=len, reverse=True))


def _redact_worker_code_query_param(match: re.Match) -> str:
    """Redact all ``?code=...`` values unless they match the strict stock/index symbol allowlist."""
    raw_value = match.group(2).strip()
    if _WORKER_STOCK_CODE_ALLOWLIST_RE.match(raw_value):
        return match.group(0)
    if raw_value.upper().startswith("%5E") and _WORKER_STOCK_CODE_ALLOWLIST_RE.match(unquote(raw_value)):
        return match.group(0)
    return f"{match.group(1)}***"


def _redact_worker_url_assign(match: re.Match) -> str:
    """Mask urllib3 ``url=http(s)://...`` diagnostic URLs down to scheme and host."""
    raw_match = match.group(2)
    raw_url = raw_match.rstrip(";")
    trailing = raw_match[len(raw_url):]
    try:
        parsed = urlsplit(raw_url)
    except (ValueError, UnicodeEncodeError):
        return f"{match.group(1)}[REDACTED_URL]{trailing}"
    if not parsed.scheme or not parsed.netloc:
        return f"{match.group(1)}[REDACTED_URL]{trailing}"
    host = parsed.netloc.rsplit("@", 1)[-1]
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        return f"{match.group(1)}{parsed.scheme}://{host}/[REDACTED]{trailing}"
    return f"{match.group(1)}{parsed.scheme}://{host}{parsed.path}{trailing}"


def _redact_worker_with_url(match: re.Match) -> str:
    """Mask raw urllib3 ``with url: <target>`` paths/queries unless already channel-redacted."""
    target = match.group(2)
    if _WORKER_SAFE_REDACTED_WITH_URL_RE.match(target):
        return match.group(0)
    return f"{match.group(1)}/***"


def _sanitize_worker_text(
    text: str,
    secret_literals: Iterable[str] = (),
) -> str:
    from src.notification_sender.custom_webhook_sender import (
        _replace_secret_token,
        redact_quoted_credentials,
        redact_unquoted_credentials,
    )

    redacted = _WORKER_HTTP_REQUEST_TARGET.sub(r"\1/***", text)
    for secret in secret_literals:
        if secret and secret in redacted:
            redacted = _replace_secret_token(redacted, secret, "***")
    redacted = _WORKER_URL_ASSIGN_SECRET.sub(_redact_worker_url_assign, redacted)
    redacted = _WORKER_QUERY_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_CODE_QUERY_PARAM.sub(_redact_worker_code_query_param, redacted)
    redacted = _WORKER_URL_USERINFO_SECRET.sub(r"\1***\3", redacted)
    redacted = _WORKER_TELEGRAM_BOT_PATH_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_FEISHU_WEBHOOK_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_DISCORD_WEBHOOK_SECRET.sub(r"\1***/***", redacted)
    redacted = _WORKER_SLACK_WEBHOOK_SECRET.sub(r"\1***/***/***", redacted)
    redacted = _WORKER_SLACK_HOST_WEBHOOK_SECRET.sub(r"\1***/***/***", redacted)
    redacted = _WORKER_SERVERCHAN_PATH_SECRET.sub(r"\1***\3", redacted)
    redacted = _WORKER_BARK_URL_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_BARK_POOL_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_BARK_DEBUG_HTTP_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_WITH_URL_SECRET.sub(_redact_worker_with_url, redacted)
    redacted = _WORKER_AUTH_HEADER_SECRET.sub(r"\1***", redacted)
    redacted = _WORKER_CRUMB_SECRET.sub(r"\1***", redacted)
    redacted = redact_quoted_credentials(redacted)
    return redact_unquoted_credentials(redacted)


class _WorkerFormatter(logging.Formatter):
    """Filter formatted text, including exception tracebacks, without mutating shared records."""

    def __init__(
        self,
        original: Optional[logging.Formatter],
        *,
        secret_literals: Tuple[str, ...] = (),
    ):
        super().__init__()
        self.original = original or logging.Formatter()
        self.secret_literals = secret_literals

    def format(self, record: logging.LogRecord) -> str:
        return _sanitize_worker_text(self.original.format(record), self.secret_literals)


def _ignore_console_handler_error(_record: logging.LogRecord) -> None:
    """Suppress StreamHandler emit errors without dumping raw unformatted records to stderr."""
    return None


def _initialize_child_worker_logging(config: Any, log_id: str, result_queue: Any = None) -> bool:
    """Isolate rotation per scheduler instance, reusing its files across runs."""
    from src.logging_config import _configure_third_party_log_levels, setup_logging

    secret_literals = _extract_worker_secret_literals(config)
    reported = False
    report_lock = threading.Lock()

    def report_error(_record: logging.LogRecord) -> None:
        # Both rotation and stream errors reach handleError. Do not log recursively
        # or write the unformatted record (which may include credentials) to stderr.
        nonlocal reported
        if result_queue is None:
            return
        with report_lock:
            if not reported:
                try:
                    result_queue.put_nowait({"event": "worker_log_unavailable"})
                    reported = True
                except (OSError, ValueError):
                    pass  # Worker teardown may already have closed the queue.

    def configure_handler(handler: logging.Handler) -> None:
        handler.setFormatter(_WorkerFormatter(handler.formatter, secret_literals=secret_literals))
        if isinstance(handler, logging.FileHandler):
            handler.handleError = report_error
        else:
            handler.handleError = _ignore_console_handler_error

    raw_log_dir = getattr(config, "log_dir", None)
    log_dir = (
        str(raw_log_dir)
        if isinstance(raw_log_dir, (str, os.PathLike)) and str(raw_log_dir).strip()
        else "./logs"
    )
    raw_level = str(getattr(config, "log_level", "") or "").strip().upper()
    debug = bool(getattr(config, "debug", False)) or raw_level == "DEBUG"
    console_level = logging.DEBUG if debug else {
        "WARNING": logging.WARNING, "ERROR": logging.ERROR, "CRITICAL": logging.CRITICAL,
    }.get(raw_level, logging.INFO)
    root = logging.getLogger()
    stream = _worker_console()
    try:
        setup_logging(
            log_prefix=f"{SCHEDULED_WORKER_LOG_PREFIX}_{log_id}",
            log_dir=log_dir,
            console_level=console_level,
            debug=debug,
            configure_handler=configure_handler,
        )
    except OSError as exc:
        # setup_logging may have installed some handlers before opening the
        # debug log failed. A spawned worker owns its logging configuration.
        for handler in list(root.handlers):
            root.removeHandler(handler)
            if isinstance(handler, logging.FileHandler):
                handler.close()
        _configure_third_party_log_levels()
        root.setLevel(console_level)
        if stream is None:
            root.addHandler(logging.NullHandler())
            return False
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"))
        configure_handler(handler)
        root.addHandler(handler)
        logger.log(
            max(logging.WARNING, console_level),
            "File logging initialization failed in scheduler worker, degraded to %s: %s",
            "stdout" if stream is sys.stdout else "stderr", exc,
        )
        return False

    # The shared setup always adds a console handler, even in a windowed app.
    for handler in list(root.handlers):
        if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
            if stream is None:
                root.removeHandler(handler)
            elif handler.stream is not stream:
                handler.stream = stream
    return True


def _flush_logging_handlers() -> None:
    """Flush all configured logging handlers before a spawned worker exits."""
    for handler in list(logging.getLogger().handlers):
        flush = getattr(handler, "flush", None)
        if callable(flush):
            try:
                flush()
            except Exception:  # noqa: BLE001 - best-effort exit flush
                pass


def _run_scheduled_analysis_process(
    result_queue: Any,
    stock_codes: Optional[List[str]],
    schedule_args_overrides: Dict[str, Any],
) -> None:
    """Run one analysis in a spawn-safe child process."""
    mark_runtime_scheduler_child_process()
    if os.name == "posix":
        try:
            os.setsid()
        except OSError:
            # Being a session leader already is equivalent to success. Any
            # other failure would make process-tree cleanup unsafe, so fail
            # before analysis can create descendants.
            if os.getsid(0) != os.getpid():
                raise
    schedule_args_overrides = dict(schedule_args_overrides)
    scheduled_for = schedule_args_overrides.pop("_scheduled_for", None)
    service = RuntimeSchedulerService(schedule_args_overrides=schedule_args_overrides)
    service._worker_log_id = schedule_args_overrides.get("_worker_log_id", service._worker_log_id)
    service._worker_result_queue = result_queue
    success = service._run_analysis_locked(
        stock_codes,
        scheduled_for=datetime.fromisoformat(scheduled_for) if scheduled_for else None,
    )
    try:
        _flush_logging_handlers()
        result_queue.put({
            "success": success,
            "error": (
                _sanitize_worker_text(
                    service._last_error,
                    getattr(service, "_worker_secret_literals", ()),
                )
                if service._last_error
                else None
            ),
            "skipped": service._last_skip_reason,
            # OR-COR-a35bdd10：子进程内被推迟的企微推送，交父进程代发。
            "pending_wecom_reports": _drain_pending_wecom_reports(),
        })
    finally:
        close_queue = getattr(result_queue, "close", None)
        if callable(close_queue):
            close_queue()
        join_thread = getattr(result_queue, "join_thread", None)
        if callable(join_thread):
            join_thread()


def _posix_descendant_process_ids(root_pid: int) -> Set[int]:
    """Return a best-effort snapshot of descendants before the root exits."""
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,ppid="],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return set()

    children_by_parent: Dict[int, List[int]] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            pid, parent_pid = (int(value) for value in parts)
        except ValueError:
            continue
        children_by_parent.setdefault(parent_pid, []).append(pid)

    descendants: Set[int] = set()
    pending = list(children_by_parent.get(root_pid, []))
    while pending:
        pid = pending.pop()
        if pid in descendants:
            continue
        descendants.add(pid)
        pending.extend(children_by_parent.get(pid, []))
    return descendants


def _terminate_analysis_process_tree(process: Any) -> None:
    """Stop an analysis worker and any descendants it created."""
    root_alive = process.is_alive()
    process_id = process.pid

    posix_process_groups: Set[int] = set()
    if os.name == "posix" and process_id:
        posix_process_groups.add(process_id)
        current_process_group = os.getpgrp()
        if root_alive:
            for descendant_pid in _posix_descendant_process_ids(process_id):
                try:
                    descendant_group = os.getpgid(descendant_pid)
                except ProcessLookupError:
                    continue
                if descendant_group != current_process_group:
                    posix_process_groups.add(descendant_group)

    try:
        if os.name == "posix" and process_id:
            for process_group in posix_process_groups:
                try:
                    os.killpg(process_group, signal.SIGTERM)
                except ProcessLookupError:
                    continue
            # The spawned worker calls setsid(), but stop/timeout can win the
            # race before that happens. In that window killpg(worker_pid, ...)
            # has no target, so also terminate the multiprocessing handle.
            if process.is_alive():
                process.terminate()
        elif os.name == "nt" and process_id:
            subprocess.run(
                ["taskkill", "/PID", str(process_id), "/T", "/F"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        elif root_alive:
            process.terminate()
    except (OSError, subprocess.SubprocessError):
        if root_alive:
            process.terminate()

    process.join(2)
    if os.name == "posix" and process_id:
        remaining_process_groups: Set[int] = set()
        for process_group in posix_process_groups:
            try:
                os.killpg(process_group, 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            remaining_process_groups.add(process_group)
        if not remaining_process_groups:
            return
    elif not process.is_alive():
        return

    try:
        if os.name == "posix" and process_id:
            for process_group in remaining_process_groups:
                try:
                    os.killpg(process_group, signal.SIGKILL)
                except ProcessLookupError:
                    continue
        else:
            process.kill()
    except (OSError, AttributeError):
        if process.is_alive():
            process.terminate()
    process.join(10)


def _agent_event_monitor_interval_seconds(config: Config) -> int:
    """Return the validated Event Monitor polling interval in seconds."""
    interval_minutes = getattr(config, "agent_event_monitor_interval_minutes", 5)
    try:
        interval_minutes = max(1, int(interval_minutes))
    except (TypeError, ValueError):  # pragma: no cover - defensive branch
        logger.warning(
            "Invalid AGENT_EVENT_MONITOR_INTERVAL_MINUTES=%r; use fallback 5",
            interval_minutes,
        )
        interval_minutes = 5
    return interval_minutes * 60


def build_agent_event_monitor_background_tasks(
    config: Config,
    *,
    config_provider: Callable[[], Config],
) -> List[Dict[str, Any]]:
    """Build scheduler background tasks used by the runtime scheduler."""
    if not getattr(config, "agent_event_monitor_enabled", False):
        return []

    from src.services.alert_worker import AlertWorker

    interval_seconds = _agent_event_monitor_interval_seconds(config)
    try:
        alert_worker = AlertWorker(config_provider=config_provider)
    except Exception as exc:  # pragma: no cover - defensive branch
        logger.warning("Failed to initialize AlertWorker for event monitor: %s", exc)
        return []

    def event_monitor_task() -> None:
        stats = alert_worker.run_once()
        triggered_count = stats.get("triggered", 0)
        if triggered_count:
            logger.info("[EventMonitor] triggered %d alert(s)", triggered_count)

    return [{
        "task": event_monitor_task,
        "interval_seconds": interval_seconds,
        "run_immediately": True,
        "name": "agent_event_monitor",
    }]


class RuntimeSchedulerService:
    """Manage scheduled analysis inside the current API/Web/Desktop process."""

    def __init__(
        self,
        *,
        config_provider: Callable[[], Config] = get_config,
        task_runner: Optional[Callable[[Config, Any, Optional[List[str]]], Any]] = None,
        owns_schedule: Optional[bool] = None,
        force_enabled: bool = False,
        run_immediately_in_background: bool = False,
        background_tasks_provider: Optional[Callable[[Config], List[Dict[str, Any]]]] = None,
        schedule_args_overrides: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._config_provider = config_provider
        self._task_runner = task_runner
        if owns_schedule is None:
            owns_schedule = os.getenv(CLI_SCHEDULER_OWNER_ENV, "").strip().lower() not in {
                "1",
                "true",
                "yes",
                "on",
            }
        self._owns_schedule = owns_schedule
        self._force_enabled = force_enabled
        self._run_immediately_in_background = run_immediately_in_background
        self._background_tasks_provider = background_tasks_provider
        self._schedule_args_overrides = {
            key: value
            for key, value in (schedule_args_overrides or {}).items()
            if key in SCHEDULE_ARGS_OVERRIDE_KEYS
        }
        self._background_task_cache: Dict[str, Dict[str, Any]] = {}
        self._background_task_registered_names: Set[str] = set()
        self._lock = threading.RLock()
        self._run_lock = _RUNTIME_ANALYSIS_LOCK
        self._scheduler: Optional[Scheduler] = None
        self._thread: Optional[threading.Thread] = None
        self._enabled = False
        self._last_run_at: Optional[str] = None
        self._last_success_at: Optional[str] = None
        self._last_error: Optional[str] = None
        self._last_warning: Optional[str] = None
        self._last_skipped_at: Optional[str] = None
        self._last_skip_reason: Optional[str] = None
        # One instance may run many sequential workers. Distinct services,
        # including containers with the same PID, must never rotate one file.
        self._worker_log_id = secrets.token_hex(6)
        self._worker_result_queue: Optional[Any] = None
        self._worker_secret_literals: Tuple[str, ...] = ()
        self._analysis_process_target = _run_scheduled_analysis_process
        self._analysis_process: Optional[Any] = None
        self._analysis_process_lock = threading.Lock()
        self._analysis_generation = 0

    def _make_schedule_args(self) -> SimpleNamespace:
        defaults = {
            "schedule": True,
            "no_run_immediately": True,
            "no_notify": False,
            "no_market_review": False,
            "dry_run": False,
            "force_run": False,
            "single_notify": False,
            "no_context_snapshot": False,
            "market_review": False,
            "serve": False,
            "serve_only": True,
            "stocks": None,
            "portfolio": None,
            "workers": None,
        }
        defaults.update(self._schedule_args_overrides)
        return SimpleNamespace(**defaults)

    def _reload_config(self) -> Config:
        from main import _reload_runtime_config

        return _reload_runtime_config()

    def _record_analysis_busy_skip(self) -> None:
        self._last_skipped_at = datetime.now().isoformat()
        self._last_skip_reason = "analysis_already_running"
        logger.warning("Runtime scheduler skipped run: analysis already running")

    def _run_analysis_locked(
        self, stock_codes: Optional[List[str]], *, scheduled_for: Optional[datetime] = None,
    ) -> bool:
        from src.services.scheduled_analysis_claim import ScheduledAnalysisSkipped

        worker_started = time.monotonic()
        is_spawn_child = (
            is_runtime_scheduler_child_process()
            and multiprocessing.current_process().name != "MainProcess"
        )
        try:
            config = self._reload_config()
            if is_spawn_child:
                self._worker_secret_literals = _extract_worker_secret_literals(config)
                if not _initialize_child_worker_logging(config, self._worker_log_id, self._worker_result_queue):
                    if self._worker_result_queue is not None:
                        # Send before analysis so a hung worker cannot hide the warning.
                        self._worker_result_queue.put({"event": "worker_log_unavailable"})
                logger.info(
                    "Runtime scheduled analysis worker started (pid=%s, scheduled_for=%s)",
                    os.getpid(),
                    scheduled_for.isoformat() if scheduled_for is not None else "immediate",
                )
            runner = self._task_runner
            if runner is None:
                from main import run_scheduled_analysis

                runner = run_scheduled_analysis
            self._last_run_at = datetime.now().isoformat()
            args = self._make_schedule_args()
            args._scheduled_for = scheduled_for
            result = runner(config, args, stock_codes)
            if result is False:
                raise RuntimeError("runtime scheduled analysis reported failure")
            self._last_success_at = datetime.now().isoformat()
            self._last_error = None
            if is_spawn_child:
                logger.info(
                    "Runtime scheduled analysis worker completed (pid=%s, elapsed=%.2fs)",
                    os.getpid(),
                    time.monotonic() - worker_started,
                )
            return True
        except ScheduledAnalysisSkipped:
            self._last_skipped_at = datetime.now().isoformat()
            self._last_skip_reason = "scheduled_occurrence_already_claimed"
            self._last_error = None
            logger.info("Runtime scheduler skipped already claimed occurrence %s", scheduled_for)
            return True
        except Exception as exc:  # noqa: BLE001 - scheduled runs must not kill API process.
            self._last_error = str(exc)
            logger.exception("Runtime scheduled analysis failed: %s", exc)
            return False

    def _run_analysis_once(self, stock_codes: Optional[List[str]] = None) -> bool:
        if not self._run_lock.acquire(blocking=False):
            self._record_analysis_busy_skip()
            return False
        try:
            self._run_analysis_locked(stock_codes)
        finally:
            self._run_lock.release()
        return True

    def _analysis_timeout_seconds(self) -> int:
        try:
            value = os.getenv(
                RUNTIME_SCHEDULER_TIMEOUT_ENV,
                str(DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS),
            )
            return max(60, int(value))
        except ValueError:
            logger.warning(
                "Invalid %s; using %ss",
                RUNTIME_SCHEDULER_TIMEOUT_ENV,
                DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS,
            )
            return DEFAULT_RUNTIME_SCHEDULER_TIMEOUT_SECONDS

    def _build_timeout_last_error(
        self,
        *,
        timeout_seconds: int,
        run_started_at: datetime,
        stock_codes: Optional[List[str]],
    ) -> str:
        """Collect partial DB results and build a structured timeout error.

        Notify-channel failures are fail-open and do not change this string.
        Collect/import failures are also fail-open: this may return a
        ``completed=0`` structured message (indistinguishable from no saved
        rows) or, if the helper itself raises, the baseline timeout fallback.
        ``status().last_error`` therefore cannot be used as a collect-failure
        signal; grep ``Failed to collect completed analyses after timeout``
        or ``Timeout partial delivery failed open``.
        """
        fallback = f"runtime scheduled analysis timed out after {timeout_seconds}s"
        try:
            from src.services.analysis_timeout_partial import handle_runtime_analysis_timeout

            config = None
            try:
                config = self._config_provider()
            except Exception as exc:  # noqa: BLE001 - config is optional for diagnostics
                logger.warning("Timeout partial notify could not load config: %s", exc)

            no_notify = bool(getattr(self._make_schedule_args(), "no_notify", False))
            outcome = handle_runtime_analysis_timeout(
                timeout_seconds=timeout_seconds,
                run_started_at=run_started_at,
                stock_codes=stock_codes,
                no_notify=no_notify,
                config=config,
            )
            if outcome.notified:
                logger.info(
                    "Timeout partial notification sent: completed=%s pending=%s",
                    len(outcome.completed),
                    len(outcome.pending_codes),
                )
            elif outcome.notify_skipped_reason:
                logger.info(
                    "Timeout partial notification skipped (%s): completed=%s pending=%s",
                    outcome.notify_skipped_reason,
                    len(outcome.completed),
                    len(outcome.pending_codes),
                )
            return outcome.error_message or fallback
        except Exception as exc:  # noqa: BLE001 - never lose the original timeout signal
            logger.warning("Timeout partial delivery failed open: %s", exc)
            return fallback

    def _apply_timeout_partial_outcome(self, context: Dict[str, Any]) -> None:
        """Enrich timeout diagnostics after the run lock is released.

        Runs in a daemon thread so DB/import work cannot delay the next run or
        keep the watchdog finally block occupied.

        Consistency with ``status()``:
        - The watchdog first writes a baseline ``timed out after Ns`` string
          under ``_analysis_process_lock``, then releases ``_run_lock``.
        - This thread later replaces ``_last_error`` with the structured
          completed/pending message, still under ``_analysis_process_lock``.
        - The replace is skipped if ``generation`` no longer matches (a newer
          run started) or if ``_last_error`` no longer contains
          ``timed out after`` (another outcome already replaced it).
        - ``status()`` reads ``_last_error`` without that lock. CPython
          pointer assignment is atomic, so callers observe either the baseline
          or the fully replaced string—never a torn mix. They may briefly see
          the baseline until this thread finishes.
        - Notify-channel exceptions stay inside this thread and cannot
          re-acquire ``_run_lock``. Collect/import fail-open is only visible
          in warning logs, not as a distinct ``last_error`` code.
        """
        generation = context.get("generation")

        def _enrich() -> None:
            try:
                enriched = self._build_timeout_last_error(
                    timeout_seconds=int(context["timeout_seconds"]),
                    run_started_at=context["run_started_at"],
                    stock_codes=context.get("stock_codes"),
                )
            except Exception as exc:  # noqa: BLE001 - baseline timeout error remains
                logger.warning("Timeout partial enrichment failed open: %s", exc)
                return
            with self._analysis_process_lock:
                if generation is not None and generation != self._analysis_generation:
                    return
                current = self._last_error or ""
                if "timed out after" not in current:
                    return
                self._last_error = enriched

        threading.Thread(
            target=_enrich,
            daemon=True,
            name="runtime-timeout-partial",
        ).start()

    def _run_analysis_with_watchdog(
        self,
        stock_codes: Optional[List[str]] = None,
        *,
        lock_held: bool = False,
        generation: Optional[int] = None,
        scheduled_for: Optional[datetime] = None,
    ) -> None:
        if not lock_held and not self._run_lock.acquire(blocking=False):
            self._record_analysis_busy_skip()
            return
        if generation is None:
            with self._analysis_process_lock:
                generation = self._analysis_generation

        result_queue = None
        timeout_partial_context: Optional[Dict[str, Any]] = None
        try:
            context = multiprocessing.get_context("spawn")
            result_queue = context.Queue()
            overrides = dict(self._schedule_args_overrides)
            overrides["_worker_log_id"] = self._worker_log_id
            if scheduled_for is not None:
                overrides["_scheduled_for"] = scheduled_for.isoformat()
            process = context.Process(
                target=self._analysis_process_target,
                args=(result_queue, stock_codes, overrides),
                name="runtime-scheduled-analysis",
            )
            timeout = self._analysis_timeout_seconds()
            run_started_at = datetime.now()
            with self._analysis_process_lock:
                if generation != self._analysis_generation:
                    return
                process.start()
                self._analysis_process = process
                self._last_run_at = run_started_at.isoformat()
                self._last_warning = None

            result = None
            deadline = time.monotonic() + timeout
            while result is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    result = result_queue.get(timeout=min(0.2, remaining))
                    if result and result.get("event") == "worker_log_unavailable":
                        warning_message = (
                            f"Scheduled worker {self._worker_log_id} could not open or write log files. "
                            "Check LOG_DIR permissions and free disk space."
                        )
                        with self._analysis_process_lock:
                            if generation == self._analysis_generation:
                                self._last_warning = warning_message
                        logger.warning("%s", warning_message)
                        result = None
                except Empty:
                    if not process.is_alive():
                        deadline = min(deadline, time.monotonic() + 2)

            if result is None and process.is_alive():
                logger.error(
                    "Runtime scheduled analysis exceeded %ss; terminating worker",
                    timeout,
                )
                _terminate_analysis_process_tree(process)
                with self._analysis_process_lock:
                    if generation != self._analysis_generation:
                        return
                    # Baseline error first so status.running can clear quickly.
                    self._last_error = (
                        f"runtime scheduled analysis timed out after {timeout}s"
                    )
                    timeout_partial_context = {
                        "timeout_seconds": timeout,
                        "run_started_at": run_started_at,
                        "stock_codes": stock_codes,
                        "generation": generation,
                    }
                return

            if result is None:
                exit_code = process.exitcode
                _terminate_analysis_process_tree(process)
                with self._analysis_process_lock:
                    if generation != self._analysis_generation:
                        return
                    self._last_error = (
                        "runtime scheduled analysis worker exited without a result "
                        f"(exit code {exit_code})"
                    )
                return

            process.join(WORKER_EXIT_GRACE_SECONDS)
            if process.is_alive():
                logger.warning(
                    "Runtime scheduled analysis worker pid=%s did not exit within %.1fs "
                    "after reporting result; terminating process tree",
                    getattr(process, "pid", None),
                    WORKER_EXIT_GRACE_SECONDS,
                )
                _terminate_analysis_process_tree(process)

            with self._analysis_process_lock:
                if generation != self._analysis_generation:
                    return
                if result.get("skipped"):
                    self._last_skipped_at = datetime.now().isoformat()
                    self._last_skip_reason = result["skipped"]
                    self._last_error = None
                elif result.get("success"):
                    self._last_success_at = datetime.now().isoformat()
                    self._last_error = None
                else:
                    self._last_error = result.get("error") or "runtime scheduled analysis failed"
            self._relay_pending_wecom_reports(
                result.get("pending_wecom_reports") or []
            )
        except Exception as exc:  # noqa: BLE001 - watchdog failures must release the scheduler.
            with self._analysis_process_lock:
                if generation == self._analysis_generation:
                    self._last_error = str(exc)
            logger.exception("Runtime scheduler watchdog failed: %s", exc)
        finally:
            self._run_lock.release()
            if "process" in locals():
                with self._analysis_process_lock:
                    if self._analysis_process is process:
                        self._analysis_process = None
            if result_queue is not None:
                result_queue.cancel_join_thread()
                result_queue.close()
            if timeout_partial_context is not None:
                self._apply_timeout_partial_outcome(timeout_partial_context)

    def _relay_pending_wecom_reports(self, reports: List[Tuple[str, str]]) -> None:
        """Deliver spawn-child-deferred wecom pushes from the parent process.

        OR-COR-a35bdd10: the spawn child cannot hold the parent's
        long-connection singleton (a second connection with the same bot id
        kicks the conversation client off), so its sender deferred the
        reports here. The parent delivers them synchronously with its own
        client.

        语义修订（OR-COR-a35bdd10 深化）：当父进程客户端尚未运行时（
        ``uvicorn server:app`` 直启形态从不经过 ``main.py`` 的
        ``start_bot_stream_clients`` 钩子，这是 server.py 文档化的启动
        方式），relay 不再仅 log 放弃，而是**带锁惰性代启**连接后逐条
        代发——子进程已被守卫禁止建连，此时父进程是唯一能安全建连的
        进程，"父进程负责确保连接"正是该形态下的正确职责。代启失败
        （SDK 缺失/认证放弃）或总开关关闭时如实 log warning 放弃；每一
        步失败都只记日志、绝不抛出：分析已成功完成，通知问题不得把调度
        状态翻成失败。投递按能力表声明的字节上限分块（OR-COR-1f63b4e7，
        见 ``_send_wecom_report_content``）：超限报告整条发送会被服务端
        拒绝并导致报告丢失。
        """
        if not reports:
            return
        config = self._config_provider()
        if not bool(getattr(config, "wecom_aibot_enabled", False)):
            logger.warning(
                "Runtime scheduler holds %d deferred wecom report(s) from the "
                "analysis child but WECOM_AIBOT_ENABLED is off in the parent "
                "process; reports cannot be delivered",
                len(reports),
            )
            return
        try:
            from bot.platforms.wecom_aibot import get_wecom_aibot_client
        except Exception as exc:  # noqa: BLE001 - bot layer is optional
            logger.warning(
                "Runtime scheduler cannot load the wecom aibot client factory "
                "(%s); %d deferred report(s) not delivered",
                exc,
                len(reports),
            )
            return
        try:
            client = get_wecom_aibot_client()
        except Exception as exc:  # noqa: BLE001 - factory must not crash the scheduler
            logger.warning(
                "Runtime scheduler wecom client factory failed (%s); "
                "%d deferred report(s) not delivered",
                exc,
                len(reports),
            )
            return
        if client is None:
            logger.warning(
                "Runtime scheduler wecom client unavailable (SDK missing or "
                "credentials not configured); %d deferred report(s) not "
                "delivered",
                len(reports),
            )
            return
        if not getattr(client, "is_running", False):
            if not self._lazily_start_wecom_client_for_relay(client, len(reports)):
                return
        for chat_id, content in reports:
            try:
                # OR-COR-1f63b4e7：超限报告按能力表声明的字节上限分块投递
                # （复用 sender 模块的分块机制与语义），限额内保持单发不变。
                delivered = _send_wecom_report_content(client, chat_id, content)
            except Exception as exc:  # noqa: BLE001 - per-item isolation
                logger.error(
                    "Runtime scheduler failed to relay a deferred wecom "
                    "report to chat %s: %s",
                    chat_id,
                    exc,
                )
                continue
            if delivered:
                logger.info(
                    "Runtime scheduler relayed a deferred wecom report to "
                    "chat %s",
                    chat_id,
                )
            else:
                logger.error(
                    "Runtime scheduler wecom client rejected a deferred "
                    "report for chat %s (send_to_chat returned False)",
                    chat_id,
                )

    def _lazily_start_wecom_client_for_relay(self, client: Any, report_count: int) -> bool:
        """父进程带锁惰性代启企微长连接（OR-COR-a35bdd10 深化）。

        uvicorn 直启形态（``uvicorn server:app``，server.py 文档化的启动
        方式）不经过 ``main.start_bot_stream_clients``，父进程长连接可能
        从未被启动——子进程已被守卫禁止建连，父进程是唯一能安全建连的
        进程，relay 在此代启连接。守卫两道：总开关
        ``wecom_aibot_enabled``（relay 入口已查）+ 非 spawn 子进程
        （纵深防御：子进程内绝不以同 Bot ID 拉第二条连接踢掉父进程会话）。

        Returns:
            True = 客户端可用（原本就运行或本次代启成功且认证就绪）；
            False = 无法确保连接（代启失败/认证放弃/子进程守卫命中），
            调用方按"未投递"放弃并只记日志。
        """
        if is_runtime_scheduler_child_process():
            logger.warning(
                "Runtime-scheduler spawn child must never start a second "
                "connection for the same bot id; %d deferred report(s) not "
                "delivered (defense in depth, relay runs in the parent)",
                report_count,
            )
            return False
        with _wecom_relay_start_lock:
            # 双检：等锁期间并发 relay 可能已完成启动
            if getattr(client, "is_running", False):
                return True
            logger.info(
                "Runtime scheduler lazily starting the parent wecom aibot "
                "client for deferred report relay (uvicorn direct-start mode "
                "never ran the main.py client hooks)"
            )
            try:
                started = bool(client.start_background())
            except Exception as exc:  # noqa: BLE001 - 通知问题不得翻调度状态
                logger.warning(
                    "Runtime scheduler failed to lazily start the wecom "
                    "client (%s); %d deferred report(s) not delivered",
                    exc,
                    report_count,
                )
                return False
        if not started:
            logger.warning(
                "Runtime scheduler could not start the wecom client (SDK "
                "missing or already-running thread); %d deferred report(s) "
                "not delivered",
                report_count,
            )
            return False
        try:
            auth_ready = bool(client.wait_for_auth_ready())
        except Exception as exc:  # noqa: BLE001 - 通知问题不得翻调度状态
            logger.warning(
                "Runtime scheduler auth-ready wait failed (%s); %d deferred "
                "report(s) not delivered",
                exc,
                report_count,
            )
            return False
        if not auth_ready:
            logger.warning(
                "Runtime scheduler wecom client authentication not ready "
                "within budget; %d deferred report(s) not delivered",
                report_count,
            )
            return False
        return True

    def _start_analysis_watchdog(
        self,
        stock_codes: Optional[List[str]] = None,
        *,
        generation: Optional[int] = None,
        scheduled_for: Optional[datetime] = None,
    ) -> bool:
        with self._analysis_process_lock:
            current_generation = self._analysis_generation
            if generation is not None and generation != current_generation:
                return False
            generation = current_generation
        if not self._run_lock.acquire(blocking=False):
            self._record_analysis_busy_skip()
            return False
        worker = threading.Thread(
            target=lambda: self._run_analysis_with_watchdog(
                stock_codes,
                lock_held=True,
                generation=generation,
                scheduled_for=scheduled_for,
            ),
            daemon=True,
            name="runtime-scheduler-watchdog",
        )
        try:
            worker.start()
        except Exception:
            self._run_lock.release()
            raise
        return True

    def _current_times(self) -> List[str]:
        config = self._config_provider()
        return normalize_schedule_times(
            getattr(config, "schedule_times", None),
            fallback_time=getattr(config, "schedule_time", "18:00"),
        )

    def _is_schedule_enabled(self, config: Config) -> bool:
        return self._force_enabled or bool(getattr(config, "schedule_enabled", False))

    def _current_background_tasks(self, config: Config) -> List[Dict[str, Any]]:
        if self._background_tasks_provider is not None:
            return self._background_tasks_provider(config)
        return self._current_agent_event_monitor_background_tasks(config)

    def _current_agent_event_monitor_background_tasks(self, config: Config) -> List[Dict[str, Any]]:
        name = "agent_event_monitor"
        if not getattr(config, "agent_event_monitor_enabled", False):
            self._background_task_cache.pop(name, None)
            self._background_task_registered_names.discard(name)
            return []

        cached = self._background_task_cache.get(name)
        if cached is None:
            entries = build_agent_event_monitor_background_tasks(
                config,
                config_provider=self._reload_config,
            )
            if not entries:
                self._background_task_cache.pop(name, None)
                self._background_task_registered_names.discard(name)
                return []
            cached = dict(entries[0])
            cached["name"] = name
            self._background_task_cache[name] = cached
            interval_seconds = int(cached["interval_seconds"])
        else:
            interval_seconds = _agent_event_monitor_interval_seconds(config)

        run_immediately = (
            bool(cached.get("run_immediately", False))
            and name not in self._background_task_registered_names
        )
        self._background_task_registered_names.add(name)
        return [{
            "task": cached["task"],
            "interval_seconds": interval_seconds,
            "run_immediately": run_immediately,
            "name": name,
        }]

    @staticmethod
    def _run_in_background_thread(target: Callable[[], None]) -> None:
        """Run a callback in a background thread without blocking startup."""
        try:
            _thread.start_new_thread(target, ())
            return
        except Exception:
            # Best-effort fallback for environments where the low-level thread API
            # is unavailable or restricted.
            thread = threading.Thread(target=target, daemon=True)
            thread.start()

    def start(self, *, run_immediately: bool = False) -> None:
        with self._lock:
            if not self._owns_schedule:
                self.stop()
                return
            config = self._config_provider()
            if not self._is_schedule_enabled(config):
                self.stop()
                return
            background_tasks = self._current_background_tasks(config)
            self.stop()
            with self._analysis_process_lock:
                generation = self._analysis_generation
            scheduled_analysis = partial(
                self._start_analysis_watchdog,
                generation=generation,
            )
            times = normalize_schedule_times(
                getattr(config, "schedule_times", None),
                fallback_time=getattr(config, "schedule_time", "18:00"),
            )
            scheduler = Scheduler(
                schedule_time=getattr(config, "schedule_time", "18:00"),
                schedule_times=times,
                schedule_times_provider=self._current_times,
                register_signals=False,
                pass_scheduled_for=True,
            )
            if run_immediately and self._run_immediately_in_background:
                scheduler.set_daily_task(scheduled_analysis, run_immediately=False)
            else:
                scheduler.set_daily_task(
                    scheduled_analysis,
                    run_immediately=run_immediately,
                )
            for entry in background_tasks:
                scheduler.add_background_task(
                    entry["task"],
                    interval_seconds=entry["interval_seconds"],
                    run_immediately=entry.get("run_immediately", False),
                    name=entry.get("name"),
                )
            if run_immediately and self._run_immediately_in_background:
                self._run_in_background_thread(scheduled_analysis)
            thread = threading.Thread(
                target=scheduler.run,
                daemon=True,
                name="runtime-scheduler",
            )
            self._scheduler = scheduler
            self._thread = thread
            self._enabled = True
            thread.start()

    def stop(self) -> None:
        with self._lock:
            with self._analysis_process_lock:
                self._analysis_generation += 1
                process = self._analysis_process
            scheduler = self._scheduler
            if scheduler is not None:
                scheduler.stop()
            if process is not None:
                _terminate_analysis_process_tree(process)
            self._scheduler = None
            self._thread = None
            self._enabled = False

    def reconcile_from_config(
        self,
        *,
        run_immediately: bool = False,
        clear_enabled_override: bool = False,
    ) -> None:
        if clear_enabled_override:
            self._force_enabled = False
        if not self._owns_schedule:
            self.stop()
            return
        config = self._config_provider()
        if self._is_schedule_enabled(config):
            self.start(run_immediately=run_immediately)
        else:
            self.stop()

    def run_now(self) -> Dict[str, Any]:
        if not self._start_analysis_watchdog():
            return {
                "accepted": False,
                "running": True,
                "reason": "analysis_already_running",
            }
        return {"accepted": True, "running": True}

    def is_background_task_active(self, name: str) -> bool:
        """Return whether a named task is registered on the live scheduler."""
        with self._lock:
            scheduler = self._scheduler
            thread = self._thread
            if (
                not self._enabled
                or scheduler is None
                or thread is None
                or not thread.is_alive()
            ):
                return False
            return any(
                str(entry.get("name") or "") == name
                for entry in getattr(scheduler, "_background_tasks", [])
            )

    def status(self) -> Dict[str, Any]:
        scheduler = self._scheduler
        jobs = scheduler.schedule.get_jobs() if scheduler is not None else []
        next_run = None
        if jobs:
            next_run = min(job.next_run for job in jobs).isoformat()
        if scheduler is not None:
            schedule_times = list(getattr(scheduler, "schedule_times", []))
        else:
            try:
                schedule_times = self._current_times()
            except Exception:  # pragma: no cover - defensive status fallback
                schedule_times = []
        running = self._run_lock.locked()
        return {
            "enabled": self._enabled,
            "running": running,
            "schedule_times": schedule_times,
            "next_run_at": next_run,
            "last_run_at": self._last_run_at,
            "last_success_at": self._last_success_at,
            # Unlocked read: may briefly show the baseline timeout string
            # until _apply_timeout_partial_outcome finishes. See that method.
            "last_error": self._last_error,
            "last_warning": self._last_warning,
            "last_skipped_at": self._last_skipped_at,
            "last_skip_reason": self._last_skip_reason,
        }
