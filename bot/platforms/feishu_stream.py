# -*- coding: utf-8 -*-
"""
===================================
飞书 Stream 模式适配器
===================================

使用飞书官方 lark-oapi SDK 的 WebSocket 长连接模式接入机器人，
无需公网 IP 和 Webhook 配置。

优势：
- 不需要公网 IP 或域名
- 不需要配置 Webhook URL
- 通过 WebSocket 长连接接收消息
- 更简单的接入方式
- 内置自动重连和心跳保活

依赖：
pip install lark-oapi

飞书长连接文档：
https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/server-side-sdk/python--sdk/handle-events
"""

import asyncio
import importlib.util
import inspect
import json
import logging
import os
import sys
import threading
import warnings
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable, Dict, Optional
from urllib.parse import urlsplit
import time

if TYPE_CHECKING:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import P2ImMessageReceiveV1

logger = logging.getLogger(__name__)

FEISHU_DOMAIN = "https://open.feishu.cn"
LARK_DOMAIN = "https://open.larksuite.com"
_APP_MAX_REQUEST_BYTES = 30_000

_LARK_SDK_LOCK = threading.Lock()
_LARK_STREAM_CACHE: Dict[str, Any] = {}


def _detect_lark_sdk_available() -> bool:
    """Probe lark_oapi availability without eagerly importing the SDK."""
    if "lark_oapi" in sys.modules:
        existing = sys.modules["lark_oapi"]
        if existing is None:
            return False
        existing_spec = getattr(existing, "__spec__", None)
        if existing_spec is not None and existing_spec.origin is None and existing_spec.loader is None:
            return False
        return True
    try:
        spec = importlib.util.find_spec("lark_oapi")
    except (ValueError, ImportError):
        return False
    return spec is not None and (spec.origin is not None or spec.loader is not None)


FEISHU_SDK_AVAILABLE = _detect_lark_sdk_available()

# Explicit module-level mock hooks (always local in __dict__ so cold
# unittest.mock.patch never triggers real imports or delattr corruption).
lark: Any = None
ws: Any = None
P2ImMessageReceiveV1: Any = None
ReplyMessageRequest: Any = None
ReplyMessageRequestBody: Any = None
CreateMessageRequest: Any = None
CreateMessageRequestBody: Any = None


def _load_lark_stream_sdk() -> bool:
    """Lazy-load lark-oapi symbols into private cache on demand."""
    global FEISHU_SDK_AVAILABLE, FEISHU_DOMAIN, LARK_DOMAIN, _LARK_STREAM_CACHE

    if not FEISHU_SDK_AVAILABLE:
        return False
    if _LARK_STREAM_CACHE:
        return True
    with _LARK_SDK_LOCK:
        if not FEISHU_SDK_AVAILABLE:
            return False
        if _LARK_STREAM_CACHE:
            return True
        try:
            import lark_oapi as _sdk_lark
            from lark_oapi import ws as _sdk_ws
            from lark_oapi.api.im.v1 import (
                CreateMessageRequest as _sdk_create_msg_req,
                CreateMessageRequestBody as _sdk_create_msg_body,
                P2ImMessageReceiveV1 as _sdk_p2_msg,
                ReplyMessageRequest as _sdk_reply_msg_req,
                ReplyMessageRequestBody as _sdk_reply_msg_body,
            )
            from lark_oapi.core.const import (
                FEISHU_DOMAIN as _sdk_feishu_domain,
                LARK_DOMAIN as _sdk_lark_domain,
            )
        except ImportError:
            FEISHU_SDK_AVAILABLE = False
            logger.warning("[Feishu Stream] lark-oapi SDK not installed, Stream mode unavailable")
            logger.warning("[Feishu Stream] Please run: pip install lark-oapi")
            return False

        FEISHU_DOMAIN = _sdk_feishu_domain
        LARK_DOMAIN = _sdk_lark_domain
        _LARK_STREAM_CACHE = {
            "lark": _sdk_lark,
            "ws": _sdk_ws,
            "P2ImMessageReceiveV1": _sdk_p2_msg,
            "ReplyMessageRequest": _sdk_reply_msg_req,
            "ReplyMessageRequestBody": _sdk_reply_msg_body,
            "CreateMessageRequest": _sdk_create_msg_req,
            "CreateMessageRequestBody": _sdk_create_msg_body,
        }
        return True


def _resolve_sdk_symbol(name: str) -> Any:
    """Return a patched module global if set, otherwise lazy-load from private cache."""
    override = globals().get(name)
    if override is not None:
        return override
    if _load_lark_stream_sdk():
        return _LARK_STREAM_CACHE.get(name)
    return None


def _ensure_stream_sdk_available() -> bool:
    """Ensure Stream SDK symbols are available via mock hooks or lazy import."""
    if not FEISHU_SDK_AVAILABLE:
        return False
    if globals().get("lark") is not None and globals().get("ws") is not None:
        return True
    return _load_lark_stream_sdk()


class _StartAbortedError(BaseException):
    """Internal signal raised when stop() cancels an in-flight start() or reconnect."""


class _StreamLoopOwnershipError(RuntimeError):
    """Raised when another FeishuStreamClient already owns lark_oapi.ws.client.loop."""


_ACTIVE_SDK_STREAM_LOCK = threading.Lock()
_ACTIVE_SDK_STREAM_OWNER: Optional[tuple["FeishuStreamClient", int]] = None


def _get_real_ws_client_module(sdk_ws: Any) -> Optional[Any]:
    """Return lark_oapi.ws.client module when sdk_ws.Client is the real SDK class."""
    client_cls = getattr(sdk_ws, "Client", None)
    if not inspect.isclass(client_cls):
        return None
    mod = sys.modules.get(getattr(client_cls, "__module__", ""))
    if mod is None or not hasattr(mod, "loop"):
        return None
    return mod


def _get_installed_thread_event_loop() -> Optional[asyncio.AbstractEventLoop]:
    """Return the calling thread's installed asyncio loop without creating one."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        pass
    policy = asyncio.get_event_loop_policy()
    local_state = getattr(policy, "_local", None)
    if local_state is not None:
        return getattr(local_state, "_loop", None)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            return policy.get_event_loop()
    except RuntimeError:
        return None


class _StopGuardedSDKLoop:
    """Forwards lark_oapi.ws.client.loop calls to worker_loop while persisting stop() across phases."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        is_active: Callable[[], bool],
        on_abort: Callable[[], None],
    ) -> None:
        self._loop = loop
        self._is_active = is_active
        self._on_abort = on_abort

    def run_until_complete(self, future: Any) -> Any:
        if not self._is_active():
            if inspect.iscoroutine(future):
                future.close()
            self._on_abort()
            raise _StartAbortedError()
        result = self._loop.run_until_complete(future)
        if not self._is_active():
            self._on_abort()
            raise _StartAbortedError()
        return result

    def create_task(self, coro: Any, *args: Any, **kwargs: Any) -> Any:
        if not self._is_active():
            if inspect.iscoroutine(coro):
                coro.close()
            self._on_abort()
            raise _StartAbortedError()
        return self._loop.create_task(coro, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._loop, name)

from bot.models import BotMessage, BotResponse, ChatType
from src.formatters import (
    FeishuMarkdownNode,
    PAGE_MARKER_PREFIX,
    format_feishu_markdown_blocks,
    format_feishu_markdown_tree,
)
from src.config import get_config


def _resolve_feishu_domain(domain: Optional[str]) -> str:
    """Resolve the configured Feishu/Lark region to an SDK API domain."""
    raw_domain = str(domain or "feishu").strip().lower()
    if raw_domain in ("feishu", FEISHU_DOMAIN.lower()):
        return FEISHU_DOMAIN
    if raw_domain in ("lark", LARK_DOMAIN.lower()):
        return LARK_DOMAIN

    logger.warning(
        "[Feishu Stream] Invalid FEISHU_DOMAIN=%s, falling back to feishu",
        raw_domain,
    )
    return FEISHU_DOMAIN


class FeishuReplyClient:
    """
    飞书消息回复客户端

    使用飞书 API 发送回复消息。
    """

    def __init__(
            self,
            app_id: str,
            app_secret: str,
            domain: Optional[str] = None
    ):
        """
        Args:
            app_id: 飞书应用 ID
            app_secret: 飞书应用密钥
            domain: 飞书 API 区域（feishu/lark）或 SDK API 域名
        """
        sdk_lark = _resolve_sdk_symbol("lark") if FEISHU_SDK_AVAILABLE else None
        if sdk_lark is None:
            raise ImportError("lark-oapi SDK 未安装")

        config = get_config()
        configured_domain = (
            domain
            if domain is not None
            else getattr(config, 'feishu_domain', 'feishu')
        )
        self._domain = _resolve_feishu_domain(configured_domain)

        self._client = sdk_lark.Client.builder() \
            .app_id(app_id) \
            .app_secret(app_secret) \
            .domain(self._domain) \
            .log_level(sdk_lark.LogLevel.WARNING) \
            .build()

        # 获取配置的最大字节数
        self._max_bytes = getattr(config, 'feishu_max_bytes', 20000)
        self._web_url = self._resolve_web_url()

    @staticmethod
    def _resolve_web_url() -> str:
        raw_url = (
            os.getenv("FEISHU_CARD_WEB_URL", "").strip()
            or os.getenv("DSA_WEB_URL", "").strip()
        )
        if not raw_url:
            return ""
        try:
            parsed = urlsplit(raw_url)
            if (
                parsed.scheme in {"http", "https"}
                and bool(parsed.hostname)
                and not any(ch.isspace() for ch in raw_url)
            ):
                return raw_url
        except ValueError:
            pass
        return ""

    @staticmethod
    def _app_card_wire_bytes(card_json: str, chat_id: str) -> int:
        envelope = {
            "receive_id": chat_id or "",
            "msg_type": "interactive",
            "content": card_json,
            "uuid": "0" * 36,
        }
        return len(json.dumps(envelope, ensure_ascii=False).encode("utf-8"))

    def _send_raw_card_to_chat(
        self,
        card_json: str,
        *,
        chat_id: str,
        receive_id_type: str = "chat_id",
    ) -> str:
        """Send one pre-built interactive card JSON via CreateMessage API.

        Returns ``"ok"``, ``"rejected"`` (explicit Feishu API error code),
        or ``"ambiguous"`` (network/transport exception where delivery is unknown).
        """
        try:
            create_req_cls = _resolve_sdk_symbol("CreateMessageRequest")
            create_body_cls = _resolve_sdk_symbol("CreateMessageRequestBody")
            if create_req_cls is None or create_body_cls is None:
                raise ImportError("lark-oapi SDK 未安装")
            request = (
                create_req_cls.builder()
                .receive_id_type(receive_id_type)
                .request_body(
                    create_body_cls.builder()
                    .receive_id(chat_id)
                    .content(card_json)
                    .msg_type("interactive")
                    .build()
                )
                .build()
            )
            response = self._client.im.v1.message.create(request)
            if not response.success():
                logger.error(
                    "[Feishu Stream] Failed to send Card 2.0: code=%s, msg=%s, log_id=%s",
                    response.code,
                    response.msg,
                    response.get_log_id(),
                )
                return "rejected"
            return "ok"
        except Exception as exc:
            logger.error("[Feishu Stream] Card 2.0 send exception: %s", exc)
            return "ambiguous"

    def _try_send_v2_cards_to_chat(
        self,
        *,
        chat_id: str,
        receive_id_type: str,
        viewmodel: Any,
    ) -> Optional[bool]:
        """Attempt Card JSON 2.0 delivery for stream replies, matching FeishuSender semantics."""
        from src.services.feishu_card_builder import (
            build_feishu_cards_v2,
            extract_card_v2_fallback_markdown,
        )

        max_bytes = getattr(self, "_max_bytes", 20000)
        card_budget = max(2_000, min(max_bytes, _APP_MAX_REQUEST_BYTES) - 4_000)

        def _prepare(web_url: str) -> Optional[list[tuple[dict, str]]]:
            try:
                cards = build_feishu_cards_v2(
                    viewmodel,
                    web_url=web_url,
                    max_card_bytes=card_budget,
                    ensure_ascii_budget=False,
                )
            except Exception as exc:
                logger.warning(
                    "[Feishu Stream] Card 2.0 build failed, falling back to Card 1.0: %s",
                    exc,
                )
                return None
            if not cards:
                return None
            prepared = [(card, json.dumps(card, ensure_ascii=False)) for card in cards]
            if any(
                self._app_card_wire_bytes(payload, chat_id) > _APP_MAX_REQUEST_BYTES
                for _, payload in prepared
            ):
                return None
            return prepared

        configured_web_url = getattr(self, "_web_url", "")
        prepared_cards = _prepare(configured_web_url)
        if prepared_cards is None and configured_web_url:
            logger.warning(
                "[Feishu Stream] Card 2.0 exceeded budget, retrying without workbench button"
            )
            prepared_cards = _prepare("")
        if not prepared_cards:
            logger.warning(
                "[Feishu Stream] Card 2.0 unavailable or over size limit, falling back to Card 1.0"
            )
            return None

        all_ok = True
        for index, (card_obj, card_json) in enumerate(prepared_cards):
            status = self._send_raw_card_to_chat(
                card_json,
                chat_id=chat_id,
                receive_id_type=receive_id_type,
            )
            if status != "ok":
                if status == "ambiguous":
                    logger.error(
                        "[Feishu Stream] Card 2.0 chunk %d/%d had ambiguous error; skipping fallback to prevent duplicates",
                        index + 1,
                        len(prepared_cards),
                    )
                    return False
                if index == 0:
                    logger.warning(
                        "[Feishu Stream] Card 2.0 rejected on first card, falling back to Card 1.0"
                    )
                    return None
                logger.warning(
                    "[Feishu Stream] Card 2.0 chunk %d/%d rejected, falling back to Card 1.0 for remaining card only",
                    index + 1,
                    len(prepared_cards),
                )
                fallback_md = extract_card_v2_fallback_markdown(card_obj)
                if not fallback_md or not self.send_to_chat(
                    chat_id=chat_id,
                    text=fallback_md,
                    receive_id_type=receive_id_type,
                ):
                    all_ok = False
            if index < len(prepared_cards) - 1:
                time.sleep(1)
        return all_ok

    @staticmethod
    def _interactive_card_json(content: str, at_user: bool, user_id: Optional[str]) -> str:
        if at_user and user_id:
            content = f'<at user_id="{user_id}"></at> {content}'
        return json.dumps({
            "config": {"wide_screen_mode": True},
            "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": content}}],
        }, ensure_ascii=False)

    def _send_interactive_card(self, content: str, message_id: Optional[str] = None,
                               chat_id: Optional[str] = None,
                               receive_id_type: str = "chat_id",
                               at_user: bool = False, user_id: Optional[str] = None) -> bool:
        """
        发送交互卡片消息（支持 Markdown 渲染）

        Args:
            content: Markdown 格式的内容
            message_id: 原消息 ID（回复时使用）
            chat_id: 会话 ID（主动发送时使用）
            receive_id_type: 接收者 ID 类型
            at_user: 是否 @用户
            user_id: 用户 open_id（at_user=True 时需要）

        Returns:
            是否发送成功
        """
        try:
            content_json = self._interactive_card_json(content, at_user, user_id)

            if message_id:
                # 回复消息
                reply_req_cls = _resolve_sdk_symbol("ReplyMessageRequest")
                reply_body_cls = _resolve_sdk_symbol("ReplyMessageRequestBody")
                if reply_req_cls is None or reply_body_cls is None:
                    raise ImportError("lark-oapi SDK 未安装")
                request = reply_req_cls.builder() \
                    .message_id(message_id) \
                    .request_body(
                    reply_body_cls.builder()
                    .content(content_json)
                    .msg_type("interactive")
                    .build()
                ) \
                    .build()
                response = self._client.im.v1.message.reply(request)
            else:
                # 主动发送消息
                create_req_cls = _resolve_sdk_symbol("CreateMessageRequest")
                create_body_cls = _resolve_sdk_symbol("CreateMessageRequestBody")
                if create_req_cls is None or create_body_cls is None:
                    raise ImportError("lark-oapi SDK 未安装")
                request = create_req_cls.builder() \
                    .receive_id_type(receive_id_type) \
                    .request_body(
                    create_body_cls.builder()
                    .receive_id(chat_id)
                    .content(content_json)
                    .msg_type("interactive")
                    .build()
                ) \
                    .build()
                response = self._client.im.v1.message.create(request)

            if not response.success():
                logger.error(
                    f"[Feishu Stream] Failed to send interactive card: code={response.code}, "
                    f"msg={response.msg}, log_id={response.get_log_id()}"
                )
                return False

            logger.debug("[Feishu Stream] Interactive card sent successfully")
            return True

        except Exception as e:
            logger.error(f"[Feishu Stream] Interactive card send exception: {e}")
            return False

    def reply_text(self, message_id: str, text: str, at_user: bool = False,
                   user_id: Optional[str] = None) -> bool:
        """
        回复文本消息（支持交互卡片和分段发送）

        Args:
            message_id: 原消息 ID
            text: 回复文本
            at_user: 是否 @用户
            user_id: 用户 open_id（at_user=True 时需要）

        Returns:
            是否发送成功
        """
        return self._send_text_pages(
            text, lambda chunk: self._send_interactive_card(
                chunk, message_id=message_id, at_user=at_user, user_id=user_id,
            ), at_user=at_user, user_id=user_id,
        )

    def send_to_chat(self, chat_id: str, text: str,
                     receive_id_type: str = "chat_id",
                     *,
                     viewmodel: Optional[Any] = None) -> bool:
        """
        发送消息到指定会话（支持 Card 2.0、交互卡片降级和分段发送）

        Args:
            chat_id: 会话 ID
            text: 消息文本
            receive_id_type: 接收者 ID 类型，默认 chat_id
            viewmodel: 可选结构化报告 ViewModel；提供时优先以 Card JSON 2.0 发送

        Returns:
            是否发送成功
        """
        if viewmodel is not None and getattr(self, "_client", None) is not None:
            v2_result = self._try_send_v2_cards_to_chat(
                chat_id=chat_id,
                receive_id_type=receive_id_type,
                viewmodel=viewmodel,
            )
            if v2_result is not None:
                return v2_result

        return self._send_text_pages(
            text, lambda chunk: self._send_interactive_card(
                chunk, chat_id=chat_id, receive_id_type=receive_id_type,
            ), chat_id=chat_id,
        )

    @staticmethod
    def _join_blocks(items: list[tuple[str, str]], start: int, end: int) -> str:
        parts = [items[start][1]]
        for idx in range(start + 1, end):
            sep, block = items[idx]
            parts.append(sep)
            parts.append(block)
        return "".join(parts)

    @staticmethod
    def _split_oversized_line(
        line: str,
        page_num: int,
        fits_for_page: Callable[[str, int], bool],
        max_step: int,
    ) -> Optional[list[str]]:
        parts: list[str] = []
        start = 0
        total = len(line)
        current_page = page_num
        while start < total:
            lo, hi = start, min(total, start + max_step)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fits_for_page(line[start:mid], current_page):
                    lo = mid
                else:
                    hi = mid - 1
            if lo <= start:
                return None
            piece = line[start:lo]
            if piece.strip():
                parts.append(piece)
                current_page += 1
            start = lo
        return parts

    @staticmethod
    def _join_stack_prefix(
        stack: list[FeishuMarkdownNode],
        count: int,
        *,
        include_first_sep: bool,
    ) -> str:
        top_idx = len(stack) - 1
        first = stack[top_idx]
        parts = [f"{first.sep}{first.text}" if include_first_sep else first.text]
        for offset in range(1, count):
            node = stack[top_idx - offset]
            parts.append(node.sep)
            parts.append(node.text)
        return "".join(parts)

    @staticmethod
    def _split_leaf_lines(block: str, first_sep: str = "") -> list[FeishuMarkdownNode]:
        line_nodes: list[FeishuMarkdownNode] = []
        pending_sep = ""
        for sub_line in block.split("\n"):
            if not sub_line.strip():
                if line_nodes:
                    pending_sep += "\n"
                continue
            sep = (pending_sep + "\n") if line_nodes else first_sep
            line_nodes.append(FeishuMarkdownNode(sep=sep, text=sub_line, children=()))
            pending_sep = ""
        return line_nodes

    @classmethod
    def _max_fitting_prefix_count(
        cls,
        stack: list[FeishuMarkdownNode],
        page_num: int,
        fits_for_page: Callable[[str, int], bool],
        *,
        prefix_text: Optional[str] = None,
    ) -> int:
        total = len(stack)
        include_first_sep = prefix_text is not None

        def _candidate(count: int) -> str:
            joined = cls._join_stack_prefix(stack, count, include_first_sep=include_first_sep)
            return f"{prefix_text}{joined}" if prefix_text is not None else joined

        lo = 1
        step = 1
        while lo + step <= total and fits_for_page(_candidate(lo + step), page_num):
            lo += step
            step *= 2
        hi = min(total, lo + step - 1) if lo + step <= total else total
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits_for_page(_candidate(mid), page_num):
                lo = mid
            else:
                hi = mid - 1
        return lo

    @classmethod
    def _pack_nodes(
        cls,
        nodes: list[FeishuMarkdownNode],
        fits_for_page: Callable[[str, int], bool],
        max_step: int,
        *,
        start_page: int = 1,
        base_fits: Optional[Callable[[str], bool]] = None,
    ) -> Optional[list[str]]:
        chunks: list[str] = []
        stack: list[FeishuMarkdownNode] = list(reversed(nodes))
        cur_text: Optional[str] = None

        while stack:
            page_num = start_page + len(chunks)
            head = stack[-1]

            if cur_text is None:
                if fits_for_page(head.text, page_num):
                    count = cls._max_fitting_prefix_count(stack, page_num, fits_for_page)
                    cur_text = cls._join_stack_prefix(stack, count, include_first_sep=False)
                    del stack[len(stack) - count :]
                    continue

                # Never split a section, wide-table record, closed fence, or line that fits
                # intact on a single card without page markers — back off to unmarked pages.
                if base_fits is not None and base_fits(head.text):
                    return None

                if head.children:
                    stack.pop()
                    stack.extend(reversed(head.children))
                    continue

                stack.pop()
                if "\n" in head.text:
                    sub_nodes = cls._split_leaf_lines(head.text)
                    if not sub_nodes:
                        continue
                    sub_chunks = cls._pack_nodes(
                        sub_nodes,
                        fits_for_page,
                        max_step,
                        start_page=page_num,
                        base_fits=base_fits,
                    )
                    if sub_chunks is None:
                        return None
                    chunks.extend(sub_chunks)
                else:
                    line_chunks = cls._split_oversized_line(
                        head.text, page_num, fits_for_page, max_step,
                    )
                    if line_chunks is None:
                        return None
                    chunks.extend(line_chunks)
                continue

            if fits_for_page(f"{cur_text}{head.sep}{head.text}", page_num):
                count = cls._max_fitting_prefix_count(
                    stack, page_num, fits_for_page, prefix_text=cur_text,
                )
                added = cls._join_stack_prefix(stack, count, include_first_sep=True)
                cur_text = f"{cur_text}{added}"
                del stack[len(stack) - count :]
                continue

            head_fits_next_page = fits_for_page(head.text, page_num + 1) or (
                base_fits is not None and base_fits(head.text)
            )
            if not head_fits_next_page and head.children:
                stack.pop()
                stack.extend(reversed(head.children))
                continue

            chunks.append(cur_text)
            cur_text = None

        if cur_text is not None:
            chunks.append(cur_text)
        return chunks

    @classmethod
    def _pack_items(
        cls,
        items: list[tuple[str, str]],
        fits_for_page: Callable[[str, int], bool],
        max_step: int,
        *,
        start_page: int = 1,
        base_fits: Optional[Callable[[str], bool]] = None,
    ) -> Optional[list[str]]:
        leaf_nodes = [FeishuMarkdownNode(sep=sep, text=block, children=()) for sep, block in items]
        return cls._pack_nodes(
            leaf_nodes,
            fits_for_page,
            max_step,
            start_page=start_page,
            base_fits=base_fits,
        )

    def _send_text_pages(
        self, text: str, send_func: Callable[[str], bool], *,
        chat_id: str = "", at_user: bool = False, user_id: Optional[str] = None,
    ) -> bool:
        """先转换整张表，再按分隔线/标题层级/微卡片记录与行分页，同时校验正文与转义后的请求体。"""
        nodes = format_feishu_markdown_tree(text)
        if not nodes:
            return False
        content = nodes[0].text + "".join(f"{node.sep}{node.text}" for node in nodes[1:])

        def fits(chunk: str) -> bool:
            if len(chunk.encode("utf-8")) > self._max_bytes:
                return False
            card = self._interactive_card_json(chunk, at_user, user_id)
            return self._app_card_wire_bytes(card, chat_id) <= _APP_MAX_REQUEST_BYTES

        if fits(content):
            return send_func(content)

        max_step = min(self._max_bytes, _APP_MAX_REQUEST_BYTES)
        chunks: Optional[list[str]] = None
        total_digits = 1
        for _ in range(5):
            total_placeholder = "9" * total_digits

            def fits_marked(
                chunk: str,
                page_num: int,
                placeholder: str = total_placeholder,
            ) -> bool:
                return fits(f"{chunk}{PAGE_MARKER_PREFIX} {page_num}/{placeholder}")

            candidate_chunks = self._pack_nodes(
                nodes,
                fits_marked,
                max_step,
                base_fits=fits,
            )
            if not candidate_chunks:
                chunks = None
                break
            needed_digits = len(str(len(candidate_chunks)))
            if needed_digits <= total_digits:
                marked = [
                    f"{chunk}{PAGE_MARKER_PREFIX} {i}/{len(candidate_chunks)}"
                    for i, chunk in enumerate(candidate_chunks, 1)
                ]
                if len(candidate_chunks) > 1 and all(fits(page) for page in marked):
                    chunks = marked
                else:
                    chunks = candidate_chunks
                break
            total_digits = needed_digits

        if chunks is None:
            chunks = self._pack_nodes(
                nodes,
                lambda chunk, _page_num: fits(chunk),
                max_step,
            )
            if not chunks:
                logger.error("[Feishu Stream] Card budget cannot fit one character")
                return False
            if len(chunks) > 1:
                marked = [
                    f"{chunk}{PAGE_MARKER_PREFIX} {i}/{len(chunks)}"
                    for i, chunk in enumerate(chunks, 1)
                ]
                if all(fits(page) for page in marked):
                    chunks = marked

        success_count = 0
        for i, chunk in enumerate(chunks):
            if send_func(chunk):
                success_count += 1
            else:
                logger.error("[Feishu Stream] Failed to send page %s/%s", i + 1, len(chunks))
            if i < len(chunks) - 1:
                time.sleep(1)
        return success_count == len(chunks)


class FeishuStreamHandler:
    """
    飞书 Stream 模式消息处理器

    将 SDK 的事件转换为统一的 BotMessage 格式，
    并调用命令分发器处理。
    """

    def __init__(
            self,
            on_message: Callable[[BotMessage], BotResponse],
            reply_client: FeishuReplyClient
    ):
        """
        Args:
            on_message: 消息处理回调函数，接收 BotMessage 返回 BotResponse
            reply_client: 飞书回复客户端
        """
        self._on_message = on_message
        self._reply_client = reply_client
        self._logger = logger
        # Different conversations can run in parallel, but one conversation
        # must stay FIFO so multi-turn chat and replies do not get reordered.
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="feishu-msg")
        self._pending_messages: dict[str, deque[BotMessage]] = {}
        self._active_conversations: set[str] = set()
        self._queue_lock = threading.Lock()
        self._shutdown = False

    def _conversation_key(self, bot_message: BotMessage) -> str:
        """Return the ordering key used for per-conversation FIFO processing."""
        if bot_message.chat_type == ChatType.PRIVATE:
            return bot_message.chat_id or bot_message.user_id or bot_message.message_id

        chat_id = bot_message.chat_id or "unknown-chat"
        user_id = bot_message.user_id or "unknown-user"
        return f"{chat_id}:{user_id}"

    def _enqueue_message(self, bot_message: BotMessage) -> None:
        """Queue a message and start a worker when its conversation is idle."""
        if self._shutdown:
            self._logger.debug("[Feishu Stream] Handler already stopped, dropping message")
            return

        conversation_key = self._conversation_key(bot_message)
        should_start_worker = False

        with self._queue_lock:
            self._pending_messages.setdefault(conversation_key, deque()).append(bot_message)
            if conversation_key not in self._active_conversations:
                self._active_conversations.add(conversation_key)
                should_start_worker = True

        if should_start_worker:
            try:
                self._executor.submit(self._drain_conversation, conversation_key)
            except RuntimeError as exc:
                with self._queue_lock:
                    self._active_conversations.discard(conversation_key)
                    self._pending_messages.pop(conversation_key, None)
                self._logger.error("[Feishu Stream] Failed to start message handler thread: %s", exc)

    def _drain_conversation(self, conversation_key: str) -> None:
        """Drain one conversation queue in FIFO order."""
        while True:
            with self._queue_lock:
                queue = self._pending_messages.get(conversation_key)
                if not queue:
                    self._pending_messages.pop(conversation_key, None)
                    self._active_conversations.discard(conversation_key)
                    return
                bot_message = queue.popleft()

            self._process_message(bot_message)

    def _process_message(self, bot_message: BotMessage) -> None:
        """Execute command handling off the SDK callback thread."""
        try:
            response = self._on_message(bot_message)

            if response and response.text:
                self._reply_client.reply_text(
                    message_id=bot_message.message_id,
                    text=response.text,
                    at_user=response.at_user,
                    user_id=bot_message.user_id if response.at_user else None,
                )
        except Exception as e:
            self._logger.error(f"[Feishu Stream] Async message processing failed: {e}")
            self._logger.exception(e)

    @staticmethod
    def _truncate_log_content(text: str, max_len: int = 200) -> str:
        """截断日志内容"""
        cleaned = text.replace("\n", " ").strip()
        if len(cleaned) > max_len:
            return f"{cleaned[:max_len]}..."
        return cleaned

    def _log_incoming_message(self, message: BotMessage) -> None:
        """记录收到的消息日志"""
        content = message.raw_content or message.content or ""
        summary = self._truncate_log_content(content)
        self._logger.info(
            "[Feishu Stream] Incoming message: msg_id=%s user_id=%s "
            "chat_id=%s chat_type=%s content=%s",
            message.message_id,
            message.user_id,
            message.chat_id,
            getattr(message.chat_type, "value", message.chat_type),
            summary,
        )

    def handle_message(self, event: 'P2ImMessageReceiveV1') -> None:
        """
        处理接收到的消息事件

        Args:
            event: 飞书消息接收事件
        """
        try:
            # 解析消息
            bot_message = self._parse_event_message(event)

            if bot_message is None:
                return

            self._log_incoming_message(bot_message)

            self._enqueue_message(bot_message)

        except Exception as e:
            self._logger.error(f"[Feishu Stream] Failed to process message: {e}")
            self._logger.exception(e)

    def _parse_event_message(self, event: 'P2ImMessageReceiveV1') -> Optional[BotMessage]:
        """
        解析飞书事件消息为统一格式

        Args:
            event: P2ImMessageReceiveV1 事件对象
        """
        try:
            event_data = event.event
            if event_data is None:
                return None

            message_data = event_data.message
            sender_data = event_data.sender

            if message_data is None:
                return None

            # 只处理文本消息
            message_type = message_data.message_type or ""
            if message_type != "text":
                self._logger.debug(f"[Feishu Stream] Ignoring non-text message: {message_type}")
                return None

            # 解析消息内容
            content_str = message_data.content or "{}"
            try:
                content_json = json.loads(content_str)
                raw_content = content_json.get("text", "")
            except json.JSONDecodeError:
                raw_content = content_str

            # 提取命令（去除 @机器人）
            content = self._extract_command(raw_content, message_data.mentions)
            mentioned = "@" in raw_content or bool(message_data.mentions)

            # 获取发送者信息
            user_id = ""
            if sender_data and sender_data.sender_id:
                user_id = sender_data.sender_id.open_id or sender_data.sender_id.user_id or ""

            # 获取会话类型
            chat_type_str = message_data.chat_type or ""
            if chat_type_str == "group":
                chat_type = ChatType.GROUP
            elif chat_type_str == "p2p":
                chat_type = ChatType.PRIVATE
            else:
                chat_type = ChatType.UNKNOWN

            # 创建时间
            create_time = message_data.create_time
            try:
                if create_time:
                    timestamp = datetime.fromtimestamp(int(create_time) / 1000)
                else:
                    timestamp = datetime.now()
            except (ValueError, TypeError):
                timestamp = datetime.now()

            # 构建原始数据
            raw_data = {
                "header": {
                    "event_id": event.header.event_id if event.header else "",
                    "event_type": event.header.event_type if event.header else "",
                    "create_time": event.header.create_time if event.header else "",
                    "token": event.header.token if event.header else "",
                    "app_id": event.header.app_id if event.header else "",
                },
                "event": {
                    "message_id": message_data.message_id,
                    "chat_id": message_data.chat_id,
                    "chat_type": message_data.chat_type,
                    "content": message_data.content,
                }
            }

            return BotMessage(
                platform="feishu",
                message_id=message_data.message_id or "",
                user_id=user_id,
                user_name=user_id,  # 飞书不直接返回用户名
                chat_id=message_data.chat_id or "",
                chat_type=chat_type,
                content=content,
                raw_content=raw_content,
                mentioned=mentioned,
                mentions=[m.key or "" for m in (message_data.mentions or [])],
                timestamp=timestamp,
                raw_data=raw_data,
            )

        except Exception as e:
            self._logger.error(f"[Feishu Stream] Failed to parse message: {e}")
            return None

    def _extract_command(self, text: str, mentions: list) -> str:
        """
        提取命令内容（去除 @机器人）

        飞书的 @用户 格式是：@_user_1, @_user_2 等

        Args:
            text: 原始消息文本
            mentions: @提及列表
        """
        import re

        # 方式1: 通过 mentions 列表移除（精确匹配）
        for mention in (mentions or []):
            key = getattr(mention, 'key', '') or ''
            if key:
                text = text.replace(key, '')

        # 方式2: 正则兜底，移除飞书 @用户 格式（@_user_N）
        # 当 mentions 为空或未正确传递时生效
        text = re.sub(r'@_user_\d+\s*', '', text)

        # 清理多余空格
        return ' '.join(text.split())

    def shutdown(self, wait: bool = False) -> None:
        """Stop accepting new messages and tear down worker threads."""
        self._shutdown = True
        with self._queue_lock:
            self._pending_messages.clear()
            self._active_conversations.clear()
        self._executor.shutdown(wait=wait)


class FeishuStreamClient:
    """
    飞书 Stream 模式客户端

    封装 lark-oapi SDK 的 WebSocket 客户端，提供简单的启动接口。

    使用方式：
        client = FeishuStreamClient()
        client.start()  # 阻塞运行

        # 或者在后台运行
        client.start_background()
    """

    def __init__(
            self,
            app_id: Optional[str] = None,
            app_secret: Optional[str] = None,
            domain: Optional[str] = None
    ):
        """
        Args:
            app_id: 应用 ID（不传则从配置读取）
            app_secret: 应用密钥（不传则从配置读取）
            domain: 飞书 API 区域（feishu/lark）或 SDK API 域名
        """
        if not _ensure_stream_sdk_available():
            raise ImportError(
                "lark-oapi SDK 未安装。\n"
                "请运行: pip install lark-oapi"
            )

        from src.config import get_config
        config = get_config()

        self._app_id = app_id or getattr(config, 'feishu_app_id', None)
        self._app_secret = app_secret or getattr(config, 'feishu_app_secret', None)
        configured_domain = (
            domain
            if domain is not None
            else getattr(config, 'feishu_domain', 'feishu')
        )
        self._domain = _resolve_feishu_domain(configured_domain)

        if not self._app_id or not self._app_secret:
            raise ValueError(
                "飞书 Stream 模式需要配置 FEISHU_APP_ID 和 FEISHU_APP_SECRET"
            )

        self._ws_client: Optional[Any] = None
        self._worker_loop: Optional[asyncio.AbstractEventLoop] = None
        self._reply_client: Optional[FeishuReplyClient] = None
        self._message_handler: Optional[FeishuStreamHandler] = None
        self._background_thread: Optional[threading.Thread] = None
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._start_generation = 0
        self._thread_local = threading.local()
        self._running = False

    def _is_generation_active_locked(self, generation: int) -> bool:
        return (
            self._running
            and not self._stop_event.is_set()
            and self._start_generation == generation
        )

    def _is_generation_active(self, generation: int) -> bool:
        with self._lifecycle_lock:
            return self._is_generation_active_locked(generation)

    def _create_message_handler(self) -> Callable[[BotMessage], BotResponse]:
        """创建消息处理函数"""

        def handle_message(message: BotMessage) -> BotResponse:
            from bot.dispatcher import get_dispatcher
            dispatcher = get_dispatcher()
            return dispatcher.dispatch(message)

        return handle_message

    def _create_event_handler(self) -> 'lark.EventDispatcherHandler':
        """创建事件分发处理器"""
        active_generation = getattr(self._thread_local, "generation", None)

        # 创建回复客户端
        reply_client = FeishuReplyClient(
            self._app_id,
            self._app_secret,
            domain=self._domain,
        )

        sdk_lark = _resolve_sdk_symbol("lark")
        if sdk_lark is None:
            raise ImportError("lark-oapi SDK 未安装")

        if active_generation is not None and not self._is_generation_active(active_generation):
            raise _StartAbortedError()

        # 创建消息处理器
        handler = FeishuStreamHandler(
            self._create_message_handler(),
            reply_client
        )

        aborted = False
        with self._lifecycle_lock:
            if active_generation is not None and not self._is_generation_active_locked(active_generation):
                aborted = True
            else:
                self._reply_client = reply_client
                self._message_handler = handler

        if aborted:
            handler.shutdown(wait=False)
            raise _StartAbortedError()

        # 创建并注册事件处理器
        # 注意：encrypt_key 和 verification_token 在长连接模式下不是必需的
        # 但 SDK 要求传入（可以为空字符串）
        from src.config import get_config
        config = get_config()

        encrypt_key = getattr(config, 'feishu_encrypt_key', '') or ''
        verification_token = getattr(config, 'feishu_verification_token', '') or ''

        event_handler = sdk_lark.EventDispatcherHandler.builder(
            encrypt_key=encrypt_key,
            verification_token=verification_token,
            level=sdk_lark.LogLevel.WARNING
        ).register_p2_im_message_receive_v1(
            handler.handle_message
        ).build()

        return event_handler

    def _wrap_ws_client_start_guard(self, ws_client: Any, generation: int) -> None:
        """Guard a real lark_oapi.ws.Client against connecting or reconnecting after stop()."""
        orig_get_conn_url = getattr(ws_client, "_get_conn_url", None)
        if inspect.ismethod(orig_get_conn_url):
            def _guarded_get_conn_url() -> str:
                if not self._is_generation_active(generation):
                    ws_client._auto_reconnect = False
                    raise _StartAbortedError()
                try:
                    conn_url = orig_get_conn_url()
                except Exception:
                    if not self._is_generation_active(generation):
                        ws_client._auto_reconnect = False
                        raise _StartAbortedError()
                    raise
                if not self._is_generation_active(generation):
                    ws_client._auto_reconnect = False
                    raise _StartAbortedError()
                return conn_url

            ws_client._get_conn_url = _guarded_get_conn_url

        orig_reconnect = getattr(ws_client, "_reconnect", None)
        if inspect.ismethod(orig_reconnect):
            async def _guarded_reconnect(*args: Any, **kwargs: Any) -> Any:
                if not self._is_generation_active(generation):
                    ws_client._auto_reconnect = False
                    raise _StartAbortedError()
                return await orig_reconnect(*args, **kwargs)

            ws_client._reconnect = _guarded_reconnect

    @staticmethod
    def _cancel_worker_loop_tasks(worker_loop: asyncio.AbstractEventLoop) -> None:
        """Cancel all active tasks on the dedicated Stream worker event loop."""
        for task in asyncio.all_tasks(worker_loop):
            task.cancel()

    @staticmethod
    def _teardown_worker_loop(
        worker_loop: asyncio.AbstractEventLoop,
        ws_client: Optional[Any],
    ) -> None:
        """Cancel pending SDK tasks, close any open WS connection, and close worker_loop."""
        try:
            pending = asyncio.all_tasks(worker_loop)
            for task in pending:
                task.cancel()
            if pending:
                worker_loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
        except BaseException:
            pass

        if (
            ws_client is not None
            and getattr(ws_client, "_conn", None) is not None
            and inspect.ismethod(getattr(ws_client, "_disconnect", None))
        ):
            try:
                worker_loop.run_until_complete(ws_client._disconnect())
            except BaseException:
                pass

        try:
            worker_loop.run_until_complete(worker_loop.shutdown_asyncgens())
        except BaseException:
            pass

        try:
            worker_loop.close()
        except BaseException:
            pass

    def start(self) -> None:
        """
        启动 Stream 客户端（阻塞）

        此方法会阻塞当前线程，直到客户端停止。
        """
        global _ACTIVE_SDK_STREAM_OWNER

        bg_generation = getattr(self._thread_local, "bg_generation", None)
        acquired_sdk_owner = False
        owner_token: Optional[tuple["FeishuStreamClient", int]] = None
        if bg_generation is None:
            if not _ensure_stream_sdk_available():
                raise ImportError(
                    "lark-oapi SDK 未安装。\n"
                    "请运行: pip install lark-oapi"
                )
            direct_ws_mod = _get_real_ws_client_module(_resolve_sdk_symbol("ws"))
            with _ACTIVE_SDK_STREAM_LOCK:
                if direct_ws_mod is not None and _ACTIVE_SDK_STREAM_OWNER is not None:
                    raise _StreamLoopOwnershipError(
                        "Another FeishuStreamClient start is already active in this process; "
                        "lark-oapi ws.client shares one process-wide event loop"
                    )
                with self._lifecycle_lock:
                    if self._background_thread and self._background_thread.is_alive():
                        raise _StreamLoopOwnershipError(
                            "FeishuStreamClient background thread is already active"
                        )
                    self._start_generation += 1
                    self._stop_event.clear()
                    self._running = True
                    generation = self._start_generation
                if direct_ws_mod is not None:
                    owner_token = (self, generation)
                    _ACTIVE_SDK_STREAM_OWNER = owner_token
                    acquired_sdk_owner = True
        else:
            with self._lifecycle_lock:
                generation = bg_generation
                if not self._is_generation_active_locked(generation):
                    return

        logger.info("[Feishu Stream] Starting...")

        prev_generation = getattr(self._thread_local, "generation", None)
        self._thread_local.generation = generation
        ws_client: Optional[Any] = None
        ws_client_mod: Optional[Any] = None
        worker_loop: Optional[asyncio.AbstractEventLoop] = None
        guarded_sdk_loop: Optional[_StopGuardedSDKLoop] = None
        prev_sdk_loop: Any = None
        prev_thread_loop: Optional[asyncio.AbstractEventLoop] = None
        set_thread_loop = False
        try:
            # 创建事件处理器
            event_handler = self._create_event_handler()

            if not self._is_generation_active(generation):
                return

            # 创建 WebSocket 客户端
            sdk_ws = _resolve_sdk_symbol("ws")
            sdk_lark = _resolve_sdk_symbol("lark")
            if sdk_ws is None or sdk_lark is None:
                raise ImportError("lark-oapi SDK 未安装")

            if not self._is_generation_active(generation):
                return

            ws_client_mod = _get_real_ws_client_module(sdk_ws)
            if ws_client_mod is not None:
                expected_owner = (self, generation)
                with _ACTIVE_SDK_STREAM_LOCK:
                    if _ACTIVE_SDK_STREAM_OWNER not in (None, expected_owner):
                        raise _StreamLoopOwnershipError(
                            "Another FeishuStreamClient start is already active in this process; "
                            "lark-oapi ws.client shares one process-wide event loop"
                        )
                    if _ACTIVE_SDK_STREAM_OWNER is None:
                        _ACTIVE_SDK_STREAM_OWNER = expected_owner
                        owner_token = expected_owner
                        acquired_sdk_owner = True

                worker_loop = asyncio.new_event_loop()
                with self._lifecycle_lock:
                    if not self._is_generation_active_locked(generation):
                        return
                    self._worker_loop = worker_loop

                prev_thread_loop = _get_installed_thread_event_loop()
                asyncio.set_event_loop(worker_loop)
                set_thread_loop = True

                def _disable_ws_auto_reconnect() -> None:
                    if ws_client is not None and isinstance(
                        getattr(ws_client, "_auto_reconnect", None), bool
                    ):
                        ws_client._auto_reconnect = False

                guarded_sdk_loop = _StopGuardedSDKLoop(
                    worker_loop,
                    lambda: self._is_generation_active(generation),
                    _disable_ws_auto_reconnect,
                )
                prev_sdk_loop = getattr(ws_client_mod, "loop", None)
                ws_client_mod.loop = guarded_sdk_loop

            ws_client = sdk_ws.Client(
                app_id=self._app_id,
                app_secret=self._app_secret,
                event_handler=event_handler,
                domain=self._domain,
                log_level=sdk_lark.LogLevel.WARNING,
                auto_reconnect=True
            )
            self._wrap_ws_client_start_guard(ws_client, generation)

            if not self._is_generation_active(generation):
                return

            logger.info("[Feishu Stream] Client started, waiting for messages...")

            with self._lifecycle_lock:
                if not self._is_generation_active_locked(generation):
                    return
                self._ws_client = ws_client

            # 启动（阻塞）
            ws_client.start()
        except _StartAbortedError:
            with self._lifecycle_lock:
                if ws_client is not None and self._ws_client is ws_client:
                    self._ws_client = None
            logger.debug("[Feishu Stream] Startup aborted because client was stopped")
            return
        except asyncio.CancelledError:
            if not self._is_generation_active(generation):
                with self._lifecycle_lock:
                    if ws_client is not None and self._ws_client is ws_client:
                        self._ws_client = None
                logger.debug("[Feishu Stream] Stream loop cancelled because client was stopped")
                return
            if bg_generation is None:
                with self._lifecycle_lock:
                    if self._start_generation == generation:
                        self._running = False
                        self._stop_event.set()
            raise
        except Exception:
            if bg_generation is None:
                with self._lifecycle_lock:
                    if self._start_generation == generation:
                        self._running = False
                        self._stop_event.set()
            raise
        finally:
            if worker_loop is not None:
                with self._lifecycle_lock:
                    if self._worker_loop is worker_loop:
                        self._worker_loop = None
                    if ws_client is not None and self._ws_client is ws_client:
                        self._ws_client = None
                self._teardown_worker_loop(worker_loop, ws_client)
                if ws_client_mod is not None and getattr(ws_client_mod, "loop", None) is guarded_sdk_loop:
                    ws_client_mod.loop = prev_sdk_loop
                if set_thread_loop:
                    asyncio.set_event_loop(prev_thread_loop)
            if acquired_sdk_owner and owner_token is not None:
                with _ACTIVE_SDK_STREAM_LOCK:
                    if _ACTIVE_SDK_STREAM_OWNER == owner_token:
                        _ACTIVE_SDK_STREAM_OWNER = None
            self._thread_local.generation = prev_generation

    def start_background(self) -> None:
        """
        在后台线程启动 Stream 客户端（非阻塞）

        适用于与其他服务（如 WebUI）同时运行的场景。
        """
        global _ACTIVE_SDK_STREAM_OWNER

        if not _ensure_stream_sdk_available():
            raise ImportError(
                "lark-oapi SDK 未安装。\n"
                "请运行: pip install lark-oapi"
            )

        sdk_ws = _resolve_sdk_symbol("ws")
        uses_real_sdk_loop = _get_real_ws_client_module(sdk_ws) is not None
        owner_token: Optional[tuple["FeishuStreamClient", int]] = None

        with _ACTIVE_SDK_STREAM_LOCK:
            if uses_real_sdk_loop and _ACTIVE_SDK_STREAM_OWNER is not None:
                logger.warning(
                    "[Feishu Stream] Another FeishuStreamClient start is already active; refusing overlapping start"
                )
                return

            with self._lifecycle_lock:
                if self._background_thread and self._background_thread.is_alive():
                    if self._running:
                        logger.warning("[Feishu Stream] Client is already running")
                    else:
                        logger.warning(
                            "[Feishu Stream] Previous background thread is still alive; refusing to start a second thread"
                        )
                    return

                self._start_generation += 1
                generation = self._start_generation
                if uses_real_sdk_loop:
                    owner_token = (self, generation)
                    _ACTIVE_SDK_STREAM_OWNER = owner_token
                self._stop_event.clear()
                self._running = True
                thread = threading.Thread(
                    target=self._run_in_background,
                    args=(generation, owner_token),
                    daemon=True,
                    name="FeishuStreamClient"
                )
                self._background_thread = thread

        try:
            thread.start()
        except Exception:
            with self._lifecycle_lock:
                if self._start_generation == generation:
                    self._running = False
                    self._stop_event.set()
                    if self._background_thread is thread:
                        self._background_thread = None
            if owner_token is not None:
                with _ACTIVE_SDK_STREAM_LOCK:
                    if _ACTIVE_SDK_STREAM_OWNER == owner_token:
                        _ACTIVE_SDK_STREAM_OWNER = None
            raise
        logger.info("[Feishu Stream] Background client started")

    def _run_in_background(
        self,
        generation: Optional[int] = None,
        owner_token: Optional[tuple["FeishuStreamClient", int]] = None,
    ) -> None:
        """后台运行（处理异常和重连）"""
        global _ACTIVE_SDK_STREAM_OWNER

        if generation is None:
            with self._lifecycle_lock:
                generation = self._start_generation

        prev_bg_generation = getattr(self._thread_local, "bg_generation", None)
        self._thread_local.bg_generation = generation
        try:
            while self._is_generation_active(generation):
                try:
                    self.start()
                except (ImportError, _StreamLoopOwnershipError) as e:
                    logger.error(f"[Feishu Stream] Stopping background client: {e}")
                    with self._lifecycle_lock:
                        if self._start_generation == generation:
                            self._running = False
                            self._stop_event.set()
                    break
                except Exception as e:
                    logger.error(f"[Feishu Stream] Runtime exception: {e}")
                    if self._is_generation_active(generation):
                        logger.info("[Feishu Stream] Reconnecting in 5 seconds...")
                        self._stop_event.wait(5)
        finally:
            self._thread_local.bg_generation = prev_bg_generation
            if owner_token is not None:
                with _ACTIVE_SDK_STREAM_LOCK:
                    if _ACTIVE_SDK_STREAM_OWNER == owner_token:
                        _ACTIVE_SDK_STREAM_OWNER = None

    def stop(self) -> None:
        """停止客户端"""
        with self._lifecycle_lock:
            self._start_generation += 1
            self._running = False
            self._stop_event.set()
            handler = self._message_handler
            self._message_handler = None
            ws_client = self._ws_client
            if ws_client is not None and isinstance(getattr(ws_client, "_auto_reconnect", None), bool):
                ws_client._auto_reconnect = False
            worker_loop = self._worker_loop
            self._worker_loop = None
            if worker_loop is not None and not worker_loop.is_closed():
                try:
                    worker_loop.call_soon_threadsafe(
                        self._cancel_worker_loop_tasks,
                        worker_loop,
                    )
                except RuntimeError:
                    pass
        if handler is not None:
            handler.shutdown(wait=False)
        logger.info("[Feishu Stream] Client stopped")

    @property
    def is_running(self) -> bool:
        """是否正在运行"""
        with self._lifecycle_lock:
            return self._running


# 全局客户端实例
_stream_client: Optional[FeishuStreamClient] = None


def get_feishu_stream_client() -> Optional[FeishuStreamClient]:
    """获取全局 Stream 客户端实例"""
    global _stream_client

    if _stream_client is None and FEISHU_SDK_AVAILABLE:
        try:
            _stream_client = FeishuStreamClient()
        except (ImportError, ValueError) as e:
            logger.warning(f"[Feishu Stream] Failed to create client: {e}")
            return None

    return _stream_client


def start_feishu_stream_background() -> bool:
    """
    在后台启动飞书 Stream 客户端

    Returns:
        是否成功启动
    """
    client = get_feishu_stream_client()
    if client:
        try:
            client.start_background()
        except ImportError as e:
            logger.warning(f"[Feishu Stream] Failed to start client: {e}")
            return False
        return client.is_running
    return False
