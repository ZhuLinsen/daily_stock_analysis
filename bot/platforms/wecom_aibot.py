# -*- coding: utf-8 -*-
"""
===================================
企业微信智能机器人（AI Bot）长连接适配器
===================================

使用官方 ``wecom-aibot-python-sdk`` 通过 WebSocket 长连接接入企业微信智能机器人，
无需公网 IP 和回调 URL 配置（回调 URL 模式需要公网 HTTPS，自部署场景不可行，
本仓库明确不做）。

协议要点（官方文档 developer.work.weixin.qq.com/document/path/101463 / 101138）：
- 连接地址 ``wss://openws.work.weixin.qq.com``，认证走 ``aibot_subscribe`` 帧
  （bot_id + secret，secret 是长连接专用凭据，与 Webhook 模式的
  Token/EncodingAESKey 不同）。
- 心跳：每 30 秒发送 ``ping`` 帧，服务端停止收到心跳即断开；SDK 内置心跳与
  指数退避重连（1s → 2s → 4s … 上限 30s）。
- 单机器人仅一条有效连接：新连接订阅成功会踢掉旧连接。本适配器以
  「单后台线程 + 单 SDK 客户端实例 + start_background 互斥」防护重连风暴。
- 认证失败（subscribe errcode != 0）时 SDK 只上报 error 不重试，本适配器
  在适配器层做指数退避重试，超过上限放弃并告警。
- 收消息走 ``aibot_msg_callback`` 帧（body.msgid 用于排重）；回复走
  ``aibot_respond_msg`` 帧并透传回调帧 headers.req_id；reply_stream
  （body.msgtype=stream，10 分钟内须 finish）默认关闭，可用
  WECOM_AIBOT_REPLY_STREAM 开启。
- 会话级限流：单会话回复上限 30 条/分钟（另 1000 条/小时），本适配器复用
  bot.dispatcher.RateLimiter 在入口对齐 30 条/分钟；超限消息丢弃并告警
  （回执也占额度，不回执以免加剧超限）。

已知限制（Phase 1 标注，不阻塞）：
- 非超管创建的机器人，回调 ``from.userid`` 为密文（官方要求通过自建应用/
  机器人的 userid 转换接口换取明文）。官方 SDK v1.0.2 未内置该转换
  （源码核查：仅含文件解密 crypto_utils 与文件下载 api，无 userid 转换）。
  本适配器原样透传 userid；涉及按用户区分的逻辑（如 dispatcher 管理员名单）
  在密文场景下语义不变（同一密文稳定指向同一用户）。

依赖：
pip install wecom-aibot-python-sdk

官方 SDK：https://github.com/WecomTeam/wecom-aibot-python-sdk
"""

import asyncio
import logging
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 官方长连接协议命令常量（developer.work.weixin.qq.com/document/path/101463）
AIBOT_SUBSCRIBE_CMD = "aibot_subscribe"
AIBOT_RESPOND_CMD = "aibot_respond_msg"
AIBOT_CALLBACK_CMD = "aibot_msg_callback"
WECOM_AIBOT_WS_URL = "wss://openws.work.weixin.qq.com"

# 官方 SDK 回执拒绝标记（wecom-aibot-python-sdk 1.0.2 aibot/ws.py
# `_handle_reply_ack`：errcode≠0 时向 ack Future set_exception
# RuntimeError(f"Reply ack error: errcode={errcode}, errmsg={...}")——
# 消息内嵌 "errcode=" 文本，SDK 无结构化异常属性，仅能按消息甄别）
SERVER_REJECTION_MARKER = "errcode="

# 主动推送在认证就绪前的有界等待预算（秒）。与 send 的 ACK timeout_seconds
# 分离：这里是「等 aibot_subscribe 完成」的预算，固定常量不进配置
# （OR-COR-1de3f759：并发发送者在 start_background 返回、认证尚未完成时
# 跳过等待，被服务端认证闸 errcode=44001 拒绝而静默丢消息）。
AUTH_READY_WAIT_SECONDS = 10.0


def _is_server_rejection_error(exc: Optional[BaseException]) -> bool:
    """判别异常是否为服务端明确拒绝（errcode≠0，确定性失败）

    真实 SDK 链路上服务端拒绝以 RuntimeError 形态送达（消息内嵌
    "errcode=" 标记）；断线清理 pending ACK 的 RuntimeError、队列满、
    ACK 超时等无法证明帧未送达——均不算服务端拒绝（保守保留记账）。
    """
    if exc is None:
        return False
    return SERVER_REJECTION_MARKER in str(exc)


# 尝试导入官方 SDK（可选依赖，缺失时模块仍可导入、功能关闭）
try:
    from aibot import WSClient, WSClientOptions

    WECOM_AIBOT_SDK_AVAILABLE = True
except ImportError:
    WECOM_AIBOT_SDK_AVAILABLE = False
    WSClient = None
    WSClientOptions = None
    logger.warning("[WeCom AI Bot] wecom-aibot-python-sdk SDK not installed, long-connection mode unavailable")
    logger.warning("[WeCom AI Bot] Please run: pip install wecom-aibot-python-sdk")

from bot.dispatcher import RateLimiter
from bot.models import BotMessage, ChatType
from src.config import get_config


def _extract_command(text: str) -> str:
    """提取命令内容（去除群聊中 @机器人 前缀）"""
    import re

    text = re.sub(r"^@\S+\s*", "", text.strip())
    return text.strip()


class WecomAibotHandler:
    """
    企微智能机器人消息处理器

    将 ``aibot_msg_callback`` 帧转换为统一 BotMessage，做 msgid 排重与会话级
    限流（30 条/分钟），在独立线程池中调用命令分发器（避免阻塞 SDK 事件循环
    上的 30s 心跳），再经 ``aibot_respond_msg`` 帧回复。
    """

    _MSGID_CACHE_SIZE = 512

    def __init__(
        self,
        sdk_client: Optional[Any] = None,
        reply_stream_enabled: bool = False,
    ):
        """
        Args:
            sdk_client: 官方 SDK WSClient 实例（用于 aibot_respond_msg 回复）
            reply_stream_enabled: 是否用 stream 流式回复（默认 False，一次性
                markdown 回复；True 时单帧 finish=True 的 stream 回复）
        """
        self.sdk_client = sdk_client
        self._reply_stream_enabled = reply_stream_enabled
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # msgid 排重（协议要求：msgid 是回调唯一性标志）
        self._seen_msgids: set = set()
        self._msgid_order: deque = deque()
        self._dedup_lock = threading.Lock()

        # 会话级限流：复用 dispatcher 的 RateLimiter，对齐官方 30 条/分钟
        self._rate_limiter = RateLimiter(max_requests=30, window_seconds=60)

        # 回复（出站）双窗口配额：官方单会话发送上限 30 条/分钟且 1000 条/小时
        # （aibot_respond_msg 被动回复与 aibot_send_msg 主动推送共用该额度）。
        # 与入站限流（_rate_limiter）分离计数，避免入站消费挤占出站配额。
        self._outbound_minute_limiter = RateLimiter(max_requests=30, window_seconds=60)
        self._outbound_hour_limiter = RateLimiter(max_requests=1000, window_seconds=3600)
        # 配额决策临界区锁：两窗口的检查与扣量必须不可分割（OR-COM-62e2b418）
        self._outbound_quota_lock = threading.Lock()

        # 不同会话可并行，单会话保持 FIFO（飞书 Stream 处理器同款模式）
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="wecom-msg")
        self._pending_messages: dict = {}
        self._active_conversations: set = set()
        self._queue_lock = threading.Lock()
        self._shutdown = False

    # ------------------------------------------------------------------ #
    #  SDK 事件入口                                                       #
    # ------------------------------------------------------------------ #

    def handle_frame(self, frame: dict) -> None:
        """处理一条 aibot_msg_callback 帧（SDK 事件循环线程上同步调用）"""
        try:
            # 全局机器人开关（BOT_ENABLED）契约对齐：与 webhook 统一入口
            # （bot/handler.py）同型——关闭时静默忽略消息（不分发、不回复），
            # 先于排重/限流检查。与 WECOM_AIBOT_ENABLED（企微通道开关）正交：
            # 前者管全局机器人功能，后者管企微通道是否启用。
            config = get_config()
            if not getattr(config, "bot_enabled", True):
                logger.info(
                    "[WeCom AI Bot] Bot feature disabled (BOT_ENABLED=false), ignoring message"
                )
                return

            bot_message = self._parse_frame(frame)
            if bot_message is None:
                return

            if self._is_duplicate_msgid(bot_message.message_id):
                logger.warning(
                    "[WeCom AI Bot] Duplicate message dropped: msgid=%s",
                    bot_message.message_id,
                )
                return

            conversation_key = self._conversation_key(bot_message)
            if not self._allow_conversation(conversation_key):
                logger.warning(
                    "[WeCom AI Bot] Conversation rate limit exceeded (30/min), message dropped: key=%s",
                    conversation_key,
                )
                return

            self._log_incoming_message(bot_message)
            self._enqueue_message(bot_message)
        except Exception as exc:
            logger.error("[WeCom AI Bot] Failed to process message: %s", exc)
            logger.exception(exc)

    # ------------------------------------------------------------------ #
    #  解析与防护                                                         #
    # ------------------------------------------------------------------ #

    def _parse_frame(self, frame: dict) -> Optional[BotMessage]:
        """解析 aibot_msg_callback 帧为统一消息（Phase 1 仅处理文本消息）"""
        try:
            body = (frame or {}).get("body") or {}
            if body.get("msgtype") != "text":
                logger.debug(
                    "[WeCom AI Bot] Ignoring non-text message: msgtype=%s", body.get("msgtype")
                )
                return None

            raw_content = (body.get("text") or {}).get("content", "") or ""
            content = _extract_command(raw_content)

            from_info = body.get("from") or {}
            # 已知限制：非超管创建的机器人 from.userid 为密文，原样透传
            # （官方 SDK v1.0.2 不含 userid 转换；转换接口属 Phase 2 评估项）。
            user_id = from_info.get("userid", "") or ""

            chattype = body.get("chattype")
            if chattype == "single":
                chat_type = ChatType.PRIVATE
            elif chattype == "group":
                chat_type = ChatType.GROUP
            else:
                chat_type = ChatType.UNKNOWN

            # chatid 仅群聊返回；单聊用 userid 充当会话标识
            chat_id = body.get("chatid") or user_id

            req_id = ((frame or {}).get("headers") or {}).get("req_id", "")

            return BotMessage(
                platform="wecom",
                message_id=body.get("msgid", "") or "",
                user_id=user_id,
                user_name=user_id,
                chat_id=chat_id,
                chat_type=chat_type,
                content=content,
                raw_content=raw_content,
                mentioned=True,
                mentions=[],
                timestamp=datetime.now(),
                raw_data={
                    "_wecom_req_id": req_id,
                    "_wecom_frame": frame or {},
                },
            )
        except Exception as exc:
            logger.error("[WeCom AI Bot] Failed to parse message: %s", exc)
            return None

    def _is_duplicate_msgid(self, msgid: str) -> bool:
        """msgid 排重；缓存有界，最旧条目淘汰后可再次处理"""
        if not msgid:
            return False

        with self._dedup_lock:
            if msgid in self._seen_msgids:
                return True
            self._seen_msgids.add(msgid)
            self._msgid_order.append(msgid)
            while len(self._msgid_order) > self._MSGID_CACHE_SIZE:
                oldest = self._msgid_order.popleft()
                self._seen_msgids.discard(oldest)
            return False

    def _conversation_key(self, bot_message: BotMessage) -> str:
        """会话级限流的键：单聊按 userid，群聊按 chatid"""
        return bot_message.chat_id or bot_message.user_id or "unknown"

    def _allow_conversation(self, conversation_key: str) -> bool:
        """入站 flood 防护（30 条/分钟）；回复配额另见 _allow_outbound_reply"""
        return self._rate_limiter.is_allowed(conversation_key)

    def _allow_outbound_reply(self, conversation_key: str) -> bool:
        """出站回复双窗口配额（官方单会话发送上限：30 条/分钟且 1000 条/小时）

        原子决策（OR-COM-62e2b418）：单一临界区内先只读检查两窗口
        （RateLimiter.would_allow，不记账），均允许才统一扣量
        （RateLimiter.record）；并发线程（命令回执线程 × 分析完成通知线程）
        经进程内锁串行化，检查与扣量不可分割——不会双双过检导致超额，
        分钟窗口拒绝也不消耗小时额度。任一窗口拒绝即返回 False（调用方
        丢弃回复并记日志，不回执以免加剧配额压力、不排队积压）。
        """
        with self._outbound_quota_lock:
            if not self._outbound_minute_limiter.would_allow(conversation_key):
                return False
            if not self._outbound_hour_limiter.would_allow(conversation_key):
                return False
            self._outbound_minute_limiter.record(conversation_key)
            self._outbound_hour_limiter.record(conversation_key)
            return True

    def _acquire_outbound_slot(self, conversation_key: str) -> Optional[str]:
        """可用性前置的配额获取（r4：记账不得先于发送确认）

        与 :meth:`_allow_outbound_reply` 同一临界区原子语义，另在扣量前
        检查 SDK 事件循环可用性：循环不可用（如重连周期间隙）直接拒绝且
        **零记账**——不会出现"记账了但发不出去"，恢复后额度完整可用。

        Returns:
            本次发送的唯一 token（uuid4）；双窗口记录携带该 token，失败
            退款时按 token 精确移除本次记录（r5）。被拒绝时返回 None。
        """
        with self._outbound_quota_lock:
            if not self._outbound_minute_limiter.would_allow(conversation_key):
                logger.warning(
                    "[WeCom AI Bot] Conversation reply rate limit exceeded (30/min or 1000/hour quota), "
                    "reply dropped: key=%s",
                    conversation_key,
                )
                return None
            if not self._outbound_hour_limiter.would_allow(conversation_key):
                logger.warning(
                    "[WeCom AI Bot] Conversation reply rate limit exceeded (30/min or 1000/hour quota), "
                    "reply dropped: key=%s",
                    conversation_key,
                )
                return None
            loop = self._loop
            if loop is None or loop.is_closed():
                logger.error("[WeCom AI Bot] Cannot reply: SDK event loop unavailable")
                return None
            token = uuid.uuid4().hex
            self._outbound_minute_limiter.record(conversation_key, token=token)
            self._outbound_hour_limiter.record(conversation_key, token=token)
            return token

    def _refund_outbound_send(self, conversation_key: str, token: str) -> None:
        """发送失败回滚：在配额临界区内按发送标识精确退还双窗口本次扣量
        （r4/r5）——同会话发送交错完成时不会退错记录。"""
        with self._outbound_quota_lock:
            self._outbound_minute_limiter.refund(conversation_key, token=token)
            self._outbound_hour_limiter.refund(conversation_key, token=token)

    @staticmethod
    def _outbound_key_from_frame(frame: dict) -> str:
        """从回调帧提取回复配额的会话键（群聊 chatid / 单聊 from.userid）"""
        body = (frame or {}).get("body") or {}
        return (
            body.get("chatid")
            or (body.get("from") or {}).get("userid")
            or "unknown"
        )

    @staticmethod
    def _truncate_log_content(text: str, max_len: int = 200) -> str:
        cleaned = text.replace("\n", " ").strip()
        if len(cleaned) > max_len:
            return f"{cleaned[:max_len]}..."
        return cleaned

    def _log_incoming_message(self, message: BotMessage) -> None:
        content = message.raw_content or message.content or ""
        summary = self._truncate_log_content(content)
        logger.info(
            "[WeCom AI Bot] Incoming message: msg_id=%s user_id=%s chat_id=%s "
            "chat_type=%s content=%s",
            message.message_id,
            message.user_id,
            message.chat_id,
            getattr(message.chat_type, "value", message.chat_type),
            summary,
        )

    # ------------------------------------------------------------------ #
    #  单会话 FIFO 线程池（避免阻塞 SDK 事件循环上的心跳）                  #
    # ------------------------------------------------------------------ #

    def _enqueue_message(self, bot_message: BotMessage) -> None:
        if self._shutdown:
            logger.debug("[WeCom AI Bot] Handler already stopped, dropping message")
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
                logger.error("[WeCom AI Bot] Failed to start message handler thread: %s", exc)

    def _drain_conversation(self, conversation_key: str) -> None:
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
        """分发到命令分发器并回复（工作线程上下文，无事件循环竞争）"""
        frame = (bot_message.raw_data or {}).get("_wecom_frame") or {}
        try:
            from bot.dispatcher import get_dispatcher

            dispatcher = get_dispatcher()
            # 工作线程无运行中的事件循环，asyncio.run 起临时循环执行异步分发，
            # 与钉钉 Stream 的 dispatch_async 管线保持一致。
            response = asyncio.run(dispatcher.dispatch_async(bot_message))

            if response and response.text:
                self._reply_to_frame(frame, response.text)
        except Exception as exc:
            logger.error("[WeCom AI Bot] Async message processing failed: %s", exc)
            logger.exception(exc)

    # ------------------------------------------------------------------ #
    #  回复（aibot_respond_msg，透传回调 req_id）                          #
    # ------------------------------------------------------------------ #

    @staticmethod
    def _generate_stream_id() -> str:
        return f"stream_{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"

    _CHUNK_REPLY_ACK_TIMEOUT_SECONDS = 15.0

    def _reply_to_frame(self, frame: dict, text: str) -> bool:
        """向回调帧回复文本（默认一次性 markdown；超 4096 UTF-8 字节自动分块）

        同步命令（如 /ask、/chat、/research、大自选列表）常超过单条 4096 字节上限，
        在适配器层按声明字节上限安全切分并逐块等待服务端回执；任一块被拒绝、
        超时或调度失败立即停止后续分片并返回 False。
        """
        if not frame:
            logger.warning("[WeCom AI Bot] No callback frame, cannot reply")
            return False

        from src.formatters import chunk_content_by_max_bytes
        from src.notification_capabilities import get_channel_profile

        max_bytes = get_channel_profile("wecom_aibot").max_text_bytes or 4096
        if len(text.encode("utf-8")) <= max_bytes:
            return self._reply_single_chunk(frame, text, await_ack=False)

        chunks = chunk_content_by_max_bytes(text, max_bytes, add_page_marker=True)
        total = len(chunks)
        delivered = 0
        for index, chunk in enumerate(chunks, start=1):
            if not self._reply_single_chunk(
                frame,
                chunk,
                await_ack=True,
                ack_timeout=self._CHUNK_REPLY_ACK_TIMEOUT_SECONDS,
            ):
                logger.error(
                    "[WeCom AI Bot] Reply chunk %d/%d failed after delivering %d chunk(s)",
                    index,
                    total,
                    delivered,
                )
                return False
            delivered += 1
        return True

    def _reply_single_chunk(
        self,
        frame: dict,
        text: str,
        *,
        await_ack: bool = False,
        ack_timeout: float = 15.0,
    ) -> bool:
        """发送单块回调帧回复（单块 ≤ max_text_bytes）。

        配额获取（`_acquire_outbound_slot`）可用性前置：双窗口检查与事件
        循环可用性在同一临界区内，全部通过才记账（r4：无循环时零记账，
        不虚报已放行）。调度失败或调度后发送失败（服务端明确拒绝 errcode != 0）
        按发送标识退还本次扣量（r5）。

        当 ``await_ack=True``（多片长回复路径）时同步等待服务端 ACK：
        仅在确认回执成功后返回 True，服务端拒绝立即退款并中止后续分片，
        超时/断线等不确定结果按保守记账原则保留配额、挂终态回调并返回 False。
        """
        if await_ack and self._loop is not None:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is self._loop:
                logger.error(
                    "[WeCom AI Bot] Cannot synchronously await multi-chunk reply ACK on the SDK event loop thread"
                )
                return False

        outbound_key = self._outbound_key_from_frame(frame)
        token = self._acquire_outbound_slot(outbound_key)
        if token is None:
            return False

        if self._reply_stream_enabled:
            stream_id = self._generate_stream_id()
            coro = self.sdk_client.reply_stream(frame, stream_id, text, True)
        else:
            body = {"msgtype": "markdown", "markdown": {"content": text}}
            coro = self.sdk_client.reply(frame, body)

        try:
            future = self._schedule_reply(coro)
        except Exception as exc:
            self._refund_outbound_send(outbound_key, token)
            logger.error(
                "[WeCom AI Bot] Reply dispatch failed, quota refunded: key=%s, error=%s",
                outbound_key,
                exc,
            )
            return False

        if future is None:
            # 槽位检查后循环被清理：如实拒绝并退还本次扣量（r5）
            self._refund_outbound_send(outbound_key, token)
            logger.error(
                "[WeCom AI Bot] SDK event loop unavailable at dispatch (quota refunded): key=%s",
                outbound_key,
            )
            return False

        if not await_ack:
            if hasattr(future, "add_done_callback"):
                future.add_done_callback(
                    lambda done: self._on_outbound_send_done(done, outbound_key, token)
                )
            return True

        try:
            ack = future.result(timeout=ack_timeout)
        except Exception as exc:
            if _is_server_rejection_error(exc):
                self._refund_outbound_send(outbound_key, token)
                logger.warning(
                    "[WeCom AI Bot] Reply chunk rejected by server (quota refunded): key=%s, error=%s",
                    outbound_key,
                    exc,
                )
                return False
            if hasattr(future, "add_done_callback"):
                future.add_done_callback(
                    lambda done: self._on_outbound_send_done(done, outbound_key, token)
                )
            logger.warning(
                "[WeCom AI Bot] Reply chunk result uncertain (quota kept): key=%s, error=%s",
                outbound_key,
                exc,
            )
            return False

        errcode = ack.get("errcode") if isinstance(ack, dict) else None
        if errcode:
            self._refund_outbound_send(outbound_key, token)
            logger.warning(
                "[WeCom AI Bot] Reply chunk rejected (quota refunded): key=%s, errcode=%s, errmsg=%s",
                outbound_key,
                errcode,
                ack.get("errmsg") if isinstance(ack, dict) else None,
            )
            return False
        return True

    def _on_outbound_send_done(self, done, conversation_key: str, token: str) -> None:
        """出站发送的异步终态回调（被动/主动共用，r6/r7/r8）

        保守退款原则——宁可高估不可低估（r7 收窄 + r8 甄别）：
        - **一切异常均保留记账**，除：消息携带官方 SDK 回执拒绝标记
          （`errcode=`，ws.py `_handle_reply_ack` 对 errcode≠0 的
          set_exception 形态）→ 服务端明确拒绝 → 按 token 退还；
        - 断线清理 pending ACK 的 RuntimeError（ws.py
          `_clear_pending_messages`）、ACK 超时（TimeoutError 族）、队列满
          等——帧可能已写出，无法证明未送达 → 保留记账；
        - 成功 / Future 永不完成 → 维持记账。
        写入前本地失败（loop 不可用等）不进入本回调——那类路径在记账前
        已拒绝（零记账）。"""
        try:
            try:
                ack = done.result()
            except Exception as exc:
                if _is_server_rejection_error(exc):
                    self._refund_outbound_send(conversation_key, token)
                    logger.warning(
                        "[WeCom AI Bot] Send rejected by server (quota refunded): "
                        "key=%s, error=%s",
                        conversation_key,
                        exc,
                    )
                else:
                    logger.warning(
                        "[WeCom AI Bot] Send result uncertain (quota kept): key=%s, "
                        "error=%s",
                        conversation_key,
                        exc,
                    )
                return
            errcode = ack.get("errcode") if isinstance(ack, dict) else None
            if errcode:
                self._refund_outbound_send(conversation_key, token)
                logger.warning(
                    "[WeCom AI Bot] Send rejected (quota refunded): key=%s, errcode=%s, "
                    "errmsg=%s",
                    conversation_key,
                    errcode,
                    ack.get("errmsg") if isinstance(ack, dict) else None,
                )
        except Exception as exc:  # 回调自身异常不影响主流程
            logger.error("[WeCom AI Bot] Send completion callback exception: %s", exc)

    def _schedule_reply(self, coro):
        """把回复协程调度到 SDK 事件循环（回复必须走持有 WebSocket 的循环）

        Returns:
            concurrent.futures.Future（异步发送回执），循环不可用时返回
            None（协程已关闭，调用方应如实按未发送处理）。
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.error("[WeCom AI Bot] Cannot reply: SDK event loop unavailable")
            coro.close()
            return None
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def shutdown(self, wait: bool = False) -> None:
        """停止接受新消息并回收线程池"""
        self._shutdown = True
        with self._queue_lock:
            self._pending_messages.clear()
            self._active_conversations.clear()
        self._executor.shutdown(wait=wait)


class WecomAibotClient:
    """
    企微智能机器人长连接客户端

    封装官方 SDK WSClient：
    - 单后台线程运行（单机器人单连接互斥，防重连风暴——新连接订阅成功会踢掉
      旧连接，两条并发客户端会互相踢形成风暴）
    - 认证失败（aibot_subscribe errcode != 0）时适配器层指数退避重试
    - 30s 心跳与断线重连由 SDK 内置（heartbeat_interval=30000）
    """

    _AUTH_RETRY_BASE_DELAY_SECONDS = 2.0
    _AUTH_RETRY_MAX_DELAY_SECONDS = 30.0
    _AUTH_RETRY_MAX_ATTEMPTS = 5

    # 连接周期重建退避（SDK 重连预算耗尽/异常结束后重建新周期的等待）
    _CYCLE_RETRY_BASE_DELAY_SECONDS = 2.0
    _CYCLE_RETRY_MAX_DELAY_SECONDS = 60.0
    # 乘方前指数封顶：超大周期计数（长期间隔重建）不再触发
    # OverflowError('int too large to convert to float')（r10）
    _CYCLE_EXPONENT_CAP = 20

    def __init__(
        self,
        bot_id: Optional[str] = None,
        secret: Optional[str] = None,
    ):
        if not WECOM_AIBOT_SDK_AVAILABLE:
            raise ImportError(
                "wecom-aibot-python-sdk SDK 未安装。\n"
                "请运行: pip install wecom-aibot-python-sdk"
            )

        config = get_config()

        self._bot_id = bot_id or getattr(config, "wecom_aibot_bot_id", None)
        self._secret = secret or getattr(config, "wecom_aibot_secret", None)

        if not self._bot_id or not self._secret:
            raise ValueError(
                "企微智能机器人长连接模式需要配置 WECOM_AIBOT_BOT_ID 和 WECOM_AIBOT_SECRET"
            )

        self._reply_stream_enabled = bool(
            getattr(config, "wecom_aibot_reply_stream", False)
        )

        self._handler = WecomAibotHandler(reply_stream_enabled=self._reply_stream_enabled)
        self._sdk_client: Optional[Any] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._background_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._running = False
        # 认证就绪门（OR-COR-1de3f759）：默认 None，仅 start_background 创建。
        # None 时 send_to_chat 直接跳过等待——存量「手工 _running=True 直调
        # send_to_chat」的用例与独立使用路径语义完全不变。
        self._auth_ready_event: Optional[threading.Event] = None

        # 认证失败退避状态（SDK 收到 errcode != 0 只上报不重试，重试在本层做）
        self._auth_failed = False
        self._planned_auth_delay: Optional[float] = None
        self._auth_attempts = 0
        self._auth_max_attempts = self._AUTH_RETRY_MAX_ATTEMPTS

        # 连接周期监督状态：SDK 内部重连预算耗尽后结束当前周期，由外层
        # 监督循环指数退避重建（预算随新周期重置），耗尽场景自愈
        self._cycle_failed = False
        self._planned_cycle_delay: Optional[float] = None
        self._cycle_attempts = 0

    # ------------------------------------------------------------------ #
    #  SDK 客户端与事件注册                                               #
    # ------------------------------------------------------------------ #

    def _create_sdk_client(self) -> Any:
        """创建 SDK 客户端（每轮连接新建实例，保证旧连接先被弃用）"""
        sdk_client = WSClient(
            WSClientOptions(
                bot_id=self._bot_id,
                secret=self._secret,
                heartbeat_interval=30000,  # 官方建议 30s 心跳
            )
        )
        self._register_sdk_events(sdk_client)
        return sdk_client

    def _register_sdk_events(self, sdk_client: Any) -> None:
        """注册 SDK 事件处理器（独立方法，便于测试桩复用同一注册路径）"""
        self._handler.sdk_client = sdk_client

        @sdk_client.on("connected")
        def _on_connected():
            logger.info("[WeCom AI Bot] WebSocket connected, waiting for authentication...")

        @sdk_client.on("authenticated")
        def _on_authenticated():
            self._on_authenticated()

        @sdk_client.on("disconnected")
        def _on_disconnected(reason):
            logger.warning("[WeCom AI Bot] Disconnected: %s", reason)
            # SDK 内部断开不触发外层周期 teardown，认证状态自此刻起不可信：
            # 重连窗口内的发送必须重新等待（OR-COR-ed233665）。
            self._clear_auth_ready_gate("disconnected")

        @sdk_client.on("reconnecting")
        def _on_reconnecting(attempt):
            logger.info("[WeCom AI Bot] Reconnecting (attempt %s)...", attempt)
            self._clear_auth_ready_gate("reconnecting")

        @sdk_client.on("error")
        def _on_error(error):
            self._handle_auth_error(error)

        # Phase 1 最小闭环：仅订阅文本消息
        @sdk_client.on("message.text")
        def _on_text(frame):
            self._handler.handle_frame(frame)

    def _register_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """把当前事件循环共享给消息处理器（回复协程调度目标）"""
        self._loop = loop
        self._handler._loop = loop

    # ------------------------------------------------------------------ #
    #  认证失败降级（指数退避）与连接周期监督（预算耗尽自愈）              #
    # ------------------------------------------------------------------ #

    @classmethod
    def _auth_backoff_delay(cls, attempt: int) -> float:
        """指数退避：2s → 4s → 8s → 16s → 30s（封顶）"""
        return min(
            cls._AUTH_RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)),
            cls._AUTH_RETRY_MAX_DELAY_SECONDS,
        )

    def _next_auth_retry_delay(self) -> Optional[float]:
        """消费一次认证重试预算；超出上限返回 None（放弃）"""
        self._auth_attempts += 1
        if self._auth_attempts > self._auth_max_attempts:
            return None
        return self._auth_backoff_delay(self._auth_attempts)

    def _next_cycle_retry_delay(self) -> float:
        """连接周期重建退避（指数递增、封顶、永不放弃——耗尽场景必须自愈）

        乘方前先封顶指数（r10）：无限递增的周期计数若直接参与
        ``2 ** attempt`` 会在第 1025 次触发 OverflowError（int too large
        to convert to float），令监督循环崩溃且永不自愈。"""
        self._cycle_attempts += 1
        exponent = min(self._cycle_attempts - 1, self._CYCLE_EXPONENT_CAP)
        delay = self._CYCLE_RETRY_BASE_DELAY_SECONDS * (2 ** exponent)
        return min(delay, self._CYCLE_RETRY_MAX_DELAY_SECONDS)

    def _clear_auth_ready_gate(self, reason: str) -> None:
        """SDK 内部断开/重连时清零认证就绪门（OR-COR-ed233665/c581b0d8）

        这些事件发生在同一连接周期内（外层 ``_teardown_cycle`` 不会运行），
        上一条连接置位的就绪状态对新连接不成立：清零后，重连窗口内的
        发送者经 ``wait_for_auth_ready`` 重新进入等待——预算内认证完成则
        发送成功、超预算快速失败。``connected`` 不清：它只是 socket 连上、
        订阅认证尚未发生，可到达的序列里它之前必有 disconnected（清零），
        首次连接前事件由 ``start_background`` 创建即清零。
        None 守卫：无后台线程（存量直调路径）时事件不存在，不应凭空创建。
        """
        if self._auth_ready_event is not None:
            self._auth_ready_event.clear()
            logger.info(
                "[WeCom AI Bot] Auth-ready gate closed (%s); senders will "
                "wait for the next successful authentication", reason,
            )

    def _on_authenticated(self) -> None:
        """认证成功：复位认证与连接周期退避预算，并放行认证等待者"""
        self._auth_attempts = 0
        self._auth_failed = False
        self._planned_auth_delay = None
        self._cycle_failed = False
        self._planned_cycle_delay = None
        self._cycle_attempts = 0
        # 认证就绪：唤醒 send_to_chat 的等待者（OR-COR-1de3f759）。
        # None 守卫：无后台线程（存量直调路径）时事件不存在，不应凭空创建。
        if self._auth_ready_event is not None:
            self._auth_ready_event.set()
        logger.info("[WeCom AI Bot] Authentication succeeded (aibot_subscribe errcode=0), listening for messages")

    def _handle_auth_error(self, error: BaseException) -> None:
        """SDK error 事件入口：按错误类别分流（认证失败 / 重连预算耗尽 / 其他）"""
        message = str(error or "")

        # SDK 重连预算耗尽（"Max reconnect attempts exceeded"）：SDK 内部放弃
        # 后 run_forever 会永久空转（线程活着却永不重连）。必须结束当前连接
        # 周期，让外层监督循环在退避后重建全新周期（新 SDK 实例重置其内部
        # 重连预算），实现耗尽自愈，无需人工重启进程（OR-COR-a12b0edd）。
        if "Max reconnect attempts exceeded" in message:
            self._cycle_failed = True
            self._planned_cycle_delay = self._next_cycle_retry_delay()
            logger.warning(
                "[WeCom AI Bot] SDK reconnect budget exhausted (%s), "
                "rebuilding connection cycle in %.1fs (attempt %s)",
                message,
                self._planned_cycle_delay,
                self._cycle_attempts,
            )
            self._request_loop_stop()
            return

        if "Authentication failed" not in message:
            logger.error("[WeCom AI Bot] Runtime error: %s", message)
            return

        self._auth_failed = True
        delay = self._next_auth_retry_delay()
        if delay is None:
            logger.error(
                "[WeCom AI Bot] Authentication failed %s consecutive times, "
                "giving up. Please check WECOM_AIBOT_BOT_ID / WECOM_AIBOT_SECRET.",
                self._auth_attempts,
            )
            self._running = False
            self._planned_auth_delay = None
        else:
            self._planned_auth_delay = delay
            logger.warning(
                "[WeCom AI Bot] Authentication failed (%s), retrying in %.1fs (attempt %s/%s)",
                message,
                delay,
                self._auth_attempts,
                self._auth_max_attempts,
            )
        self._request_loop_stop()

    def _request_loop_stop(self) -> None:
        """请求停止当前事件循环（线程安全）"""
        loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ #
    #  生命周期                                                           #
    # ------------------------------------------------------------------ #

    def start_background(self) -> bool:
        """在后台线程启动客户端；已有存活线程时拒绝（单连接互斥）"""
        if not WECOM_AIBOT_SDK_AVAILABLE:
            logger.warning("[WeCom AI Bot] SDK not installed, cannot start")
            logger.warning("[WeCom AI Bot] Please run: pip install wecom-aibot-python-sdk")
            return False

        if self._background_thread and self._background_thread.is_alive():
            logger.warning(
                "[WeCom AI Bot] Client is already running, rejecting duplicate start (single-bot single-connection)"
            )
            return False

        # 认证就绪门先清零再置 _running=True（OR-COR-1de3f759）：防止上一
        # 周期残留的 set 状态泄漏进新周期——认证完成前发送者必须等待。
        self._auth_ready_event = threading.Event()
        self._auth_ready_event.clear()
        self._running = True
        self._stop_event.clear()
        self._background_thread = threading.Thread(
            target=self._run_background,
            daemon=True,
            name="WecomAibotClient",
        )
        self._background_thread.start()
        logger.info("[WeCom AI Bot] Background client started")
        return True

    def _run_background(self) -> None:
        """后台监督主循环：一轮 = 一个事件循环 + 一个 SDK 客户端实例

        连接周期以任何原因结束（网络断开、SDK 重连预算耗尽、异常、外部
        stop 之外的情况）后，监督循环退避等待并重建全新周期——新 SDK 实例
        自带重置的内部重连预算，耗尽场景自愈，无需人工重启进程
        （OR-COR-a12b0edd）。
        """
        while self._running:
            self._auth_failed = False
            self._planned_auth_delay = None
            self._cycle_failed = False
            self._planned_cycle_delay = None

            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._register_loop(loop)
            self._sdk_client = self._create_sdk_client()

            try:
                loop.run_until_complete(self._sdk_client.connect())
                if not self._auth_failed and not self._cycle_failed:
                    loop.run_forever()
            except Exception as exc:
                logger.error("[WeCom AI Bot] Runtime exception: %s", exc)
            finally:
                self._teardown_cycle(loop)

            if not self._running:
                break

            if self._auth_failed:
                delay = self._planned_auth_delay
                if delay is None:
                    break  # 已在 _handle_auth_error 记录放弃并置 _running=False
                logger.warning(
                    "[WeCom AI Bot] Rebuilding connection and re-authenticating in %.1fs", delay
                )
                if self._stop_event.wait(delay):
                    break
                continue

            # 非认证原因结束的连接周期（SDK 重连预算耗尽、网络断开、异常等）
            delay = (
                self._planned_cycle_delay
                if self._cycle_failed
                else self._next_cycle_retry_delay()
            )
            logger.info(
                "[WeCom AI Bot] Connection cycle ended, rebuilding cycle in %.1fs "
                "(cycle rebuild #%s)",
                delay,
                self._cycle_attempts,
            )
            if self._stop_event.wait(delay):
                break

    def _teardown_cycle(self, loop: asyncio.AbstractEventLoop) -> None:
        """收尾一轮连接：断开 SDK 客户端并关闭事件循环"""
        # 无条件关闭认证就绪门（OR-COR-1de3f759）：连接周期结束（重连、
        # 重建、放弃）后认证状态不再可信，等待者不得带着上一轮的 set 状态
        # 穿过认证闸；下一轮认证成功时由 _on_authenticated 重新置位。
        if self._auth_ready_event is not None:
            self._auth_ready_event.clear()
        try:
            if self._sdk_client is not None:
                self._sdk_client.disconnect()
        except Exception as exc:
            logger.debug("[WeCom AI Bot] Exception disconnecting SDK client: %s", exc)

        try:
            # 给 SDK 内部排队的清理协程一个执行窗口
            loop.run_until_complete(asyncio.sleep(0.1))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        finally:
            try:
                loop.close()
            except Exception:
                pass
            asyncio.set_event_loop(None)
            self._loop = None
            self._handler._loop = None

    def wait_for_auth_ready(self, timeout: float = AUTH_READY_WAIT_SECONDS) -> bool:
        """有界等待认证就绪（OR-COR-1de3f759，对所有发送者生效）

        - ``_auth_ready_event is None``（未走 start_background 的存量直调
          路径）直接放行——等待门只在后台连接生命周期内存在；
        - 轮询实现：每轮 ``_stop_event.wait(0.2)`` 后复查就绪/放弃/停止，
          认证放弃（``_running=False``）与 stop()（``_stop_event`` 置位，
          同步唤醒等待者）都能让等待者快速返回，绝不睡满预算；
        - 入口 ``_running=False`` 立即返 False（零等待）。

        Returns:
            认证是否就绪（True=可发送；False=放弃/停止/预算耗尽，调用方
            应按未发送处理）
        """
        event = self._auth_ready_event
        if event is None:
            return True
        if not self._running:
            return False
        deadline = time.monotonic() + timeout
        while True:
            # 每轮重读事件引用：start_background 重启周期会替换
            # _auth_ready_event（:793），轮询 stale Event 会白等满预算——
            # give-up + restart 竞速下等待者必须感知新周期的事件。
            event = self._auth_ready_event
            if event is None:
                return True
            if event.is_set():
                return True
            if not self._running or self._stop_event.is_set():
                logger.warning(
                    "[WeCom AI Bot] Authentication wait aborted (client stopped or auth given up)"
                )
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "[WeCom AI Bot] Authentication not ready within %.1fs, aborting wait",
                    timeout,
                )
                return False
            self._stop_event.wait(min(0.2, remaining))

    def send_to_chat(self, chatid: str, text: str, timeout_seconds: float = 15.0) -> bool:
        """向指定会话主动推送 markdown 消息（aibot_send_msg，同步等待回执）

        供 source-context 通知链路（分析报告回来源会话）使用。

        - 可用性前置（r4）：客户端运行状态与事件循环可用性在配额临界区内、
          扣量**之前**检查——不可用直接拒绝且零记账（重连期间不空耗额度）。
        - 保守退款（r6/r7，宁可高估不可低估）：发送结果不确定（等待超时、
          ACK 超时、断线清理 pending ACK 的 RuntimeError——帧可能已写出）
          → 一律保留记账并挂完成回调，仅服务端明确拒绝（errcode != 0）时
          按 token 退还。Future 永不完成则维持记账（安全方向的轻微高估）。
          写入前本地失败（loop 不可用等）在记账前即拒绝，零记账。
        - 官方前置条件：目标用户须先与机器人建过会话（先发过消息），否则
          服务端回执 errcode != 0——按失败处理并在日志标注前置条件。

        Returns:
            是否发送成功
        """
        conversation_key = chatid or "unknown"
        handler = self._handler
        total_budget = max(0.0, float(timeout_seconds))
        deadline = time.monotonic() + total_budget

        # 认证就绪前的有界等待（OR-COR-1de3f759）：等待逻辑只此一处、在
        # 配额临界区之前——受调用方总预算 timeout_seconds 封顶，等待者感知
        # 认证完成（放行）、认证放弃/stop()（快速失败）与预算耗尽（放弃本次），
        # 全程零记账。等待期间被拒绝不消耗双窗口额度。
        auth_wait_timeout = min(AUTH_READY_WAIT_SECONDS, total_budget)
        if not self.wait_for_auth_ready(timeout=auth_wait_timeout):
            logger.warning(
                "[WeCom AI Bot] Authentication not ready, proactive push dropped "
                "(zero quota accounting): key=%s",
                conversation_key,
            )
            return False

        # 配额 + 可用性判定 + 调度（同一临界区，r3 原子语义 + r4 可用性前置
        # + r5 token 标识 + r8 调度入区：teardown 无法插到「扣量后、调度前」
        # 关 loop——调度失败在区内按 token 退款并关闭协程，零残留零泄漏）
        with handler._outbound_quota_lock:
            if deadline - time.monotonic() <= 0:
                logger.warning(
                    "[WeCom AI Bot] Proactive push timeout budget (%.2fs) exhausted before dispatch "
                    "(zero quota accounting): key=%s",
                    total_budget,
                    conversation_key,
                )
                return False
            if not handler._outbound_minute_limiter.would_allow(conversation_key):
                logger.warning(
                    "[WeCom AI Bot] Conversation push rate limit exceeded (30/min or 1000/hour quota), "
                    "message dropped: key=%s",
                    conversation_key,
                )
                return False
            if not handler._outbound_hour_limiter.would_allow(conversation_key):
                logger.warning(
                    "[WeCom AI Bot] Conversation push rate limit exceeded (30/min or 1000/hour quota), "
                    "message dropped: key=%s",
                    conversation_key,
                )
                return False
            if not self._running or self._sdk_client is None:
                logger.warning(
                    "[WeCom AI Bot] Long-connection client not running, cannot proactively push: key=%s",
                    conversation_key,
                )
                return False  # 零记账
            loop = self._loop
            if loop is None or loop.is_closed():
                logger.error("[WeCom AI Bot] Cannot proactively push: SDK event loop unavailable")
                return False  # 零记账
            send_token = uuid.uuid4().hex
            handler._outbound_minute_limiter.record(
                conversation_key, token=send_token
            )
            handler._outbound_hour_limiter.record(
                conversation_key, token=send_token
            )

            body = {"msgtype": "markdown", "markdown": {"content": text}}
            send_coro = self._sdk_client.send_message(chatid, body)
            try:
                send_future = asyncio.run_coroutine_threadsafe(send_coro, loop)
            except Exception as exc:
                # 调度失败＝写入前本地失败（如 loop 恰在检查后被关闭）：
                # 确定未写出 → 区内按 token 退款 + 关闭协程防泄漏
                handler._outbound_minute_limiter.refund(
                    conversation_key, token=send_token
                )
                handler._outbound_hour_limiter.refund(
                    conversation_key, token=send_token
                )
                send_coro.close()
                logger.error(
                    "[WeCom AI Bot] Proactive push dispatch failed (quota refunded): key=%s, "
                    "error=%s",
                    conversation_key,
                    exc,
                )
                return False

        try:
            ack_timeout = max(0.0, deadline - time.monotonic())
            ack = send_future.result(ack_timeout)
        except Exception as exc:
            if _is_server_rejection_error(exc):
                # 服务端明确拒绝（errcode≠0 经 _handle_reply_ack 的
                # RuntimeError 形态送达）→ 确定失败，按 token 退款
                handler._refund_outbound_send(conversation_key, send_token)
                logger.warning(
                    "[WeCom AI Bot] Proactive push rejected by server (quota refunded): "
                    "key=%s, error=%s",
                    conversation_key,
                    exc,
                )
                return False
            # 等待超时 / ACK 超时 / 断线清理 pending ACK（RuntimeError）＝
            # 结果不确定——SDK 先写帧后等回执，帧可能已送达。保守保留记账
            # （宁可高估），挂完成回调：服务端明确拒绝（errcode≠0）再按
            # token 退款（r7——此前非 TimeoutError 异常一律退款，低估发送量）。
            send_future.add_done_callback(
                lambda done: handler._on_outbound_send_done(
                    done, conversation_key, send_token
                )
            )
            logger.warning(
                "[WeCom AI Bot] Proactive push result uncertain (quota kept): key=%s, error=%s",
                conversation_key,
                exc,
            )
            return False

        errcode = ack.get("errcode") if isinstance(ack, dict) else None
        if errcode:
            handler._refund_outbound_send(conversation_key, send_token)
            logger.warning(
                "[WeCom AI Bot] Proactive push rejected (quota refunded): key=%s, errcode=%s, "
                "errmsg=%s (official precondition: target user must have an existing session with the bot)",
                conversation_key,
                errcode,
                ack.get("errmsg") if isinstance(ack, dict) else None,
            )
            return False
        return True

    def stop(self) -> None:
        """停止客户端"""
        self._running = False
        self._stop_event.set()
        self._request_loop_stop()
        self._handler.shutdown(wait=False)
        thread = self._background_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
        logger.info("[WeCom AI Bot] Client stopped")

    @property
    def is_running(self) -> bool:
        return self._running


# 全局客户端实例（单例，进一步保证单机器人单连接）
_wecom_aibot_client: Optional[WecomAibotClient] = None
_wecom_aibot_client_lock = threading.Lock()


def _reset_wecom_aibot_client() -> None:
    """重置全局客户端（仅测试用）"""
    global _wecom_aibot_client
    with _wecom_aibot_client_lock:
        _wecom_aibot_client = None


def get_running_wecom_aibot_client() -> Optional[WecomAibotClient]:
    """Return the active in-process singleton client without creating or starting one."""
    with _wecom_aibot_client_lock:
        client = _wecom_aibot_client
    if client is None or not client.is_running:
        return None
    return client


def get_wecom_aibot_client() -> Optional[WecomAibotClient]:
    """获取全局客户端实例（未配置时返回 None，不产生副作用）"""
    global _wecom_aibot_client
    with _wecom_aibot_client_lock:
        if _wecom_aibot_client is None:
            if not WECOM_AIBOT_SDK_AVAILABLE:
                logger.warning(
                    "[WeCom AI Bot] wecom-aibot-python-sdk SDK not installed, long-connection mode unavailable"
                )
                logger.warning(
                    "[WeCom AI Bot] Please run: pip install wecom-aibot-python-sdk"
                )
                return None
            try:
                _wecom_aibot_client = WecomAibotClient()
            except (ImportError, ValueError) as exc:
                logger.warning("[WeCom AI Bot] Failed to create client: %s", exc)
                return None
        return _wecom_aibot_client


def start_wecom_aibot_background() -> bool:
    """在后台启动企微智能机器人长连接客户端

    Returns:
        是否成功启动（未启用 / 缺凭证 / 缺 SDK 均为 False，零副作用）
    """
    if not WECOM_AIBOT_SDK_AVAILABLE:
        logger.warning("[WeCom AI Bot] SDK not installed, cannot start long-connection client")
        logger.warning("[WeCom AI Bot] Please run: pip install wecom-aibot-python-sdk")
        return False

    config = get_config()

    if not getattr(config, "wecom_aibot_enabled", False):
        logger.debug("[WeCom AI Bot] WECOM_AIBOT_ENABLED is not enabled, skipping startup")
        return False

    client = get_wecom_aibot_client()
    if client:
        return client.start_background()
    return False
