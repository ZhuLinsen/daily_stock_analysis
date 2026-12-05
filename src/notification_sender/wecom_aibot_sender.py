# -*- coding: utf-8 -*-
"""
企业微信智能机器人（AI Bot）主动推送渠道 sender（Issue #755 Phase 2）
====================================================================

把分析报告（个股/日报/大盘复盘等）经现有通知体系
（``NotificationChannel.WECOM_AIBOT`` → ``ChannelDetector`` /
``_send_to_static_channel``）推送到指定企微会话。

设计要点（对齐 Wave 2 计划默认值）：

- **默认关**：``WECOM_AIBOT_PUSH_ENABLED=false``（默认）时本 sender 零副作用
  ——先查开关与 chat_id，不满足直接 ``False``，**不会**构造长连接客户端。
- **贴主链路**：复用 Phase 1 长连接客户端
  （``bot.platforms.wecom_aibot.get_wecom_aibot_client()``），不开平行入口；
  需 ``WECOM_AIBOT_ENABLED=true`` 且凭据齐备（客户端构造的既有前置）。
- **惰性启动**（critic 修订：修复「CLI/定时模式推送必死」缺口）：
  ``main.start_bot_stream_clients`` 只在 API server 启动后被调用，
  CLI/定时任务模式下后台客户端从未启动，``send_to_chat`` 会因
  ``_running=False`` 直接拒绝。本 sender 在首次推送时用模块级
  ``threading.Lock`` + 双检（进锁后再查 ``is_running``）按需拉起
  ``start_background()``，并发发送恰好一次启动；不触碰 main.py。
- **不重复等待**：认证就绪的有界等待（``wait_for_auth_ready``，Wave 1）
  是 ``send_to_chat`` 内部的唯一等待点，本 sender 不再等待。
- **spawn 子进程禁启 + 报告转交**（OR-COR-84d93ecb + OR-COR-a35bdd10）：
  runtime_scheduler 的 spawn 分析子进程无法复用父进程单例，惰性启动会以
  同一 Bot ID 的新连接认证并踢掉父进程的对话连接；``DSA_RUNTIME_SCHEDULER_
  CHILD`` 标记的子进程内**不启动、不本机发送**，但报告转记入 runtime_
  scheduler 的待发收集器（``record_pending_wecom_report``），随 worker
  结果协议交回父进程代发，本 sender 返回 ``True``（语义=已转交父进程投递）；
  CLI 直跑与 Web/API 主进程语义不变。
- **不虚报**：未启用 / 未配置 chat_id / 客户端不可用 / 发送失败 / 异常
  一律显式 ``False``（子进程内的 ``True`` 仅表示已转交父进程，父进程代发
  结果由 runtime_scheduler 逐条记录日志）。
- **分块**（OR-COR-1f63b4e7）：超能力表声明上限（``max_text_bytes=4096``）
  的长报告在 sender 层按块依次发送（共享 ``chunk_content_by_max_bytes``，
  对齐 wechat sender 先例；UTF-8 字节安全、不劈围栏代码块、块间加页标记），
  任一块失败即显式 ``False`` 并记录已发送进度；client 层单发语义零改动。
- 旁路互斥（既有语义，零改动）：来源会话上下文命中时通知体系已跳过全部
  静态渠道，本 sender 只会在静态广播路径被调用，不会造成重复推送。

官方前置条件：``aibot_send_msg`` 只能推送到已存在的会话——目标用户须先给
机器人发过消息（单聊 chatid=用户 userid，群聊 chatid=群 ID），否则服务端
按 errcode != 0 拒绝，``send_to_chat`` 按失败处理（保守退款）。
"""

import logging
import threading
from typing import Any, List, Optional

from src.config import Config
from src.formatters import (
    chunk_content_by_max_bytes,
    format_wechat_markdown,
    strip_hidden_markdown_metadata,
)
from src.notification_capabilities import get_channel_profile
from src.services.wecom_markdown_renderer import render_wecom_markdown_chunks


logger = logging.getLogger(__name__)


# 单条 aibot_send_msg markdown body 的字节上限（OR-COR-1f63b4e7）：与能力表
# ``notification_capabilities`` 对 wecom_aibot 渠道声明的 max_text_bytes 对齐，
# 不在 sender 里私设魔法数。超限报告在 sender 层分块（对齐 wechat sender 先例：
# 共享 ``chunk_content_by_max_bytes``——UTF-8 字节安全切分、优先按 markdown
# 分隔线/标题/围栏代码块边界切块、页标记预留字节），client 层 ``send_to_chat``
# 签名与单发语义零改动。
WECOM_AIBOT_MAX_TEXT_BYTES = (
    get_channel_profile("wecom_aibot").max_text_bytes or 4096
)


# 惰性启动互斥：防止并发首推双启（start_background 自身对存活线程拒绝二次
# 启动，但「两个发送者同时看到未运行 → 两次 start 调用」会有一方拿到 False
# 而虚报失败；锁 + 双检让第二个等待者直接复用已启动的客户端）。
_wecom_aibot_push_start_lock = threading.Lock()


class WecomAibotSender:
    """企微智能机器人主动推送 sender（NotificationService mixin 之一）。"""

    def __init__(self, config: Config):
        """
        初始化企微智能机器人推送配置

        Args:
            config: 配置对象
        """
        self._wecom_aibot_push_enabled = bool(
            getattr(config, 'wecom_aibot_push_enabled', False)
        )
        self._wecom_aibot_push_chat_id = (
            getattr(config, 'wecom_aibot_push_chat_id', None) or None
        )
        self._wecom_aibot_enabled = bool(getattr(config, 'wecom_aibot_enabled', False))

    def send_to_wecom_aibot_chat(self, content: str, *, viewmodel: Optional[Any] = None) -> bool:
        """
        推送消息到企微智能机器人指定会话（aibot_send_msg）

        顺序：开关/chat_id 检查（零副作用前置）→ 内容清洗/ViewModel 语义渲染 → 惰性启动 →
        ``client.send_to_chat``（内部单点等待认证就绪 + 双窗口配额 + 回执）。

        Args:
            content: Markdown 格式的消息内容
            viewmodel: 可选结构化报告 ViewModel；提供时优先复用企微语义配色分片

        Returns:
            是否发送成功（未启用/未配置/不可用/失败/异常一律显式 False）
        """
        if not self._wecom_aibot_push_enabled:
            logger.debug(
                "[WeCom Aibot Push] WECOM_AIBOT_PUSH_ENABLED is not enabled, "
                "skipping push notification"
            )
            return False
        chat_id = self._wecom_aibot_push_chat_id
        if not chat_id or not str(chat_id).strip():
            logger.warning(
                "[WeCom Aibot Push] WECOM_AIBOT_PUSH_CHAT_ID is not configured, "
                "skipping push notification"
            )
            return False

        vm_chunks: List[str] = []
        if viewmodel is not None:
            try:
                vm_chunks = render_wecom_markdown_chunks(
                    viewmodel, max_bytes=WECOM_AIBOT_MAX_TEXT_BYTES
                )
            except Exception as exc:
                logger.warning(
                    "[WeCom Aibot Push] semantic markdown render failed, falling back to legacy markdown: %s",
                    exc,
                )
                vm_chunks = []

        sanitized_content = strip_hidden_markdown_metadata(content or "").strip()
        if not vm_chunks and not sanitized_content:
            logger.warning(
                "[WeCom Aibot Push] message content is empty, skipping push notification"
            )
            return False

        formatted_content = (
            format_wechat_markdown(sanitized_content) if sanitized_content else ""
        )

        # spawn 子进程守卫（OR-COR-84d93ecb + OR-COR-a35bdd10）
        from src.services.runtime_scheduler import (
            is_runtime_scheduler_child_process,
            record_pending_wecom_report,
        )

        if is_runtime_scheduler_child_process():
            deferred_payload = "\n\n".join(vm_chunks) if vm_chunks else formatted_content
            record_pending_wecom_report(str(chat_id).strip(), deferred_payload)
            logger.info(
                "[WeCom Aibot Push] runtime-scheduler spawn child cannot share "
                "the parent long connection (starting a second connection for "
                "the same bot id would kick the conversation client off); "
                "report deferred to the parent process for delivery"
            )
            return True

        client = self._ensure_push_client_started()
        if client is None:
            return False

        chat_id = str(chat_id).strip()
        try:
            if vm_chunks:
                if len(vm_chunks) == 1:
                    return bool(client.send_to_chat(chat_id, vm_chunks[0]))
                return self._send_chunks_list(client, chat_id, vm_chunks)

            content_bytes = len(formatted_content.encode("utf-8"))
            if content_bytes > WECOM_AIBOT_MAX_TEXT_BYTES:
                logger.info(
                    "[WeCom Aibot Push] message exceeds the declared limit "
                    "(%d bytes > %d), sending in chunks",
                    content_bytes,
                    WECOM_AIBOT_MAX_TEXT_BYTES,
                )
                return self._send_chunked(client, chat_id, formatted_content)
            return bool(client.send_to_chat(chat_id, formatted_content))
        except Exception as exc:
            logger.error("[WeCom Aibot Push] push to chat failed: %s", exc)
            return False

    def _send_chunks_list(self, client: object, chat_id: str, chunks: List[str]) -> bool:
        total_chunks = len(chunks)
        delivered = 0
        for index, chunk in enumerate(chunks):
            try:
                ok = bool(client.send_to_chat(chat_id, chunk))
            except Exception as exc:
                logger.error(
                    "[WeCom Aibot Push] chunk %d/%d raised (%s); %d/%d "
                    "chunk(s) delivered before failure",
                    index + 1,
                    total_chunks,
                    exc,
                    delivered,
                    total_chunks,
                )
                return False
            if not ok:
                logger.error(
                    "[WeCom Aibot Push] chunk %d/%d send failed; %d/%d "
                    "chunk(s) delivered before failure",
                    index + 1,
                    total_chunks,
                    delivered,
                    total_chunks,
                )
                return False
            delivered += 1
        return delivered == total_chunks

    def _send_chunked(self, client: object, chat_id: str, content: str) -> bool:
        """按声明字节上限分块依次发送（wechat sender 同款范式）。"""
        chunks = chunk_content_by_max_bytes(
            content, WECOM_AIBOT_MAX_TEXT_BYTES, add_page_marker=True
        )
        return self._send_chunks_list(client, chat_id, chunks)

    def _ensure_push_client_started(self) -> Optional[object]:
        """确保长连接客户端已启动（惰性启动：锁 + 双检，恰好一次启动）。

        客户端工厂（``get_wecom_aibot_client``）未配置凭据/缺 SDK 时返回
        None（零线程副作用）；总开关 ``WECOM_AIBOT_ENABLED`` 关闭时不代启
        （避免 push 误配置拉起对话机器人），返回 None 由调用方按失败处理。
        """
        try:
            return self._ensure_push_client_started_locked()
        except Exception as exc:
            # 工厂/start_background 异常不得逃逸：文档承诺显式失败（None），
            # 由调用方按未发送处理，而不是让 CLI/定时任务整趟崩溃。
            logger.error(
                "[WeCom Aibot Push] failed to ensure the long-connection "
                "client is started: %s",
                exc,
            )
            return None

    def _ensure_push_client_started_locked(self) -> Optional[object]:
        """惰性启动主体（锁 + 双检，恰好一次启动）；异常安全由外层保证。"""
        # 延迟导入：bot 层反向依赖 src 通知层会成环，方法内导入保持无环
        from bot.platforms.wecom_aibot import get_wecom_aibot_client

        if not self._wecom_aibot_enabled:
            logger.warning(
                "[WeCom Aibot Push] WECOM_AIBOT_ENABLED is off; cannot ensure "
                "the long-connection client, skipping push notification"
            )
            return None

        client = get_wecom_aibot_client()
        if client is None:
            logger.warning(
                "[WeCom Aibot Push] long-connection client unavailable "
                "(SDK missing or credentials not configured), skipping push"
            )
            return None
        if client.is_running:
            return client

        # spawn 子进程守卫（OR-COR-84d93ecb，纵深防御）：正常路径上 send_to_
        # wecom_aibot_chat 已在子进程内把报告转交父进程收集器（OR-COR-a35bdd10），
        # 不会走到这里；若未来新增调用路径绕过前置检查直接进入本方法，子进程内
        # 客户端未运行时仍显式拒绝（不启动、不发送），绝不以同一 Bot ID 拉起
        # 第二条连接踢掉父进程对话连接。
        from src.services.runtime_scheduler import (
            is_runtime_scheduler_child_process,
        )

        if is_runtime_scheduler_child_process():
            logger.warning(
                "[WeCom Aibot Push] runtime-scheduler spawn child cannot share "
                "the parent long connection; starting a second connection for "
                "the same bot id would kick the conversation client off, "
                "refusing to lazy-start (push skipped)"
            )
            return None

        with _wecom_aibot_push_start_lock:
            # 双检：等待锁期间其他发送者可能已完成启动
            if not client.is_running:
                logger.info(
                    "[WeCom Aibot Push] background client not running "
                    "(CLI/scheduler mode), lazy-starting it for push"
                )
                client.start_background()
        return client
