# -*- coding: utf-8 -*-
"""
Slack 发送提醒服务

职责：
1. 通过 Slack Bot API 或 Incoming Webhook 发送 Slack 消息
   （同时配置时优先使用 Bot API，确保文本与图片发送到同一频道）
"""
import logging
import json
from typing import Optional

import requests

from src.config import Config
from src.formatters import (
    chunk_content_by_max_bytes,
    format_slack_mrkdwn,
    strip_hidden_markdown_metadata,
)
from src.notification_sender.custom_webhook_sender import sanitize_webhook_log_text

logger = logging.getLogger(__name__)

# Slack Block Kit 中单个 section block 的 text 字段上限为 3000 字符
_BLOCK_TEXT_LIMIT = 3000
# Slack 单条消息 blocks 数量硬上限为 50
_MAX_BLOCKS_PER_MESSAGE = 50
# Slack chat.postMessage / Webhook 的 text 字段上限约 40000 字符，保守取 39000
_TEXT_LIMIT = 39000


class SlackSender:

    def __init__(self, config: Config):
        """
        初始化 Slack 配置

        Args:
            config: 配置对象
        """
        self._slack_webhook_url = getattr(config, 'slack_webhook_url', None)
        self._slack_bot_token = getattr(config, 'slack_bot_token', None)
        self._slack_channel_id = getattr(config, 'slack_channel_id', None)
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)

    @property
    def _use_bot(self) -> bool:
        """Bot 配置完整时优先走 Bot API，保证文本和图片使用同一传输通道。"""
        return bool(self._slack_bot_token and self._slack_channel_id)

    def _is_slack_configured(self) -> bool:
        """检查 Slack 配置是否完整（支持 Webhook 或 Bot API）"""
        return self._use_bot or bool(self._slack_webhook_url)

    def send_to_slack(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        推送消息到 Slack（支持 Webhook 和 Bot API）

        传输优先级与 _send_slack_image() 保持一致：Bot > Webhook，
        避免文本走 Webhook、图片走 Bot 导致消息落入不同频道。

        Args:
            content: Markdown 格式的消息内容

        Returns:
            是否发送成功
        """
        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        if not sanitized_content:
            logger.warning("Slack message content is empty, skipping notification")
            return False

        # 先整篇转为 Slack mrkdwn，避免分片切在表格/链接/代码块中间
        formatted_full = format_slack_mrkdwn(sanitized_content) or sanitized_content
        if len(sanitized_content.encode("utf-8")) <= _TEXT_LIMIT and len(formatted_full.encode("utf-8")) <= _TEXT_LIMIT:
            all_blocks = self._build_blocks(formatted_full, already_formatted=True)
            messages = [
                (
                    sanitized_content if idx == 0 else formatted_full,
                    all_blocks[idx:idx + _MAX_BLOCKS_PER_MESSAGE],
                )
                for idx in range(0, max(1, len(all_blocks)), _MAX_BLOCKS_PER_MESSAGE)
            ]
        else:
            try:
                formatted_chunks = chunk_content_by_max_bytes(formatted_full, _TEXT_LIMIT, add_page_marker=True)
            except Exception as e:
                logger.error(f"Failed to split Slack message: {e}; attempting to send as a single message.")
                formatted_chunks = [formatted_full]
            messages = []
            for chunk in formatted_chunks:
                chunk_blocks = self._build_blocks(chunk, already_formatted=True)
                for idx in range(0, max(1, len(chunk_blocks)), _MAX_BLOCKS_PER_MESSAGE):
                    messages.append((chunk, chunk_blocks[idx:idx + _MAX_BLOCKS_PER_MESSAGE]))

        # 优先使用 Bot API（与 _send_slack_image 保持一致）
        if self._use_bot:
            return all(
                self._send_slack_bot(text_part, blocks=block_batch, timeout_seconds=timeout_seconds)
                for text_part, block_batch in messages
            )

        # 其次使用 Webhook
        if self._slack_webhook_url:
            return all(
                self._send_slack_webhook(text_part, blocks=block_batch, timeout_seconds=timeout_seconds)
                for text_part, block_batch in messages
            )

        logger.warning("Slack configuration incomplete, skipping notification")
        return False

    def _build_blocks(self, content: str, *, already_formatted: bool = False) -> list:
        """
        将内容转换为 Slack mrkdwn 并构建为 Block Kit 格式。

        如果内容超过单个 section block 限制，优先按换行边界拆分为多个 block，
        并过滤纯空白 block。
        """
        formatted = content if already_formatted else (format_slack_mrkdwn(content) or content)
        blocks = []
        pos = 0
        total_len = len(formatted)
        while pos < total_len:
            end = min(pos + _BLOCK_TEXT_LIMIT, total_len)
            if end < total_len:
                newline_pos = formatted.rfind("\n", pos, end)
                if newline_pos > pos:
                    end = newline_pos + 1
            segment = formatted[pos:end]
            if segment.strip():
                blocks.append({
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": segment
                    }
                })
            pos = end
        return blocks

    def _send_slack_webhook(
        self,
        content: str,
        *,
        blocks: Optional[list] = None,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """
        使用 Incoming Webhook 发送消息到 Slack

        Args:
            content: 消息内容

        Returns:
            是否发送成功
        """
        try:
            block_list = blocks if blocks is not None else self._build_blocks(content)
            payload = {
                "text": content,
                "blocks": block_list[:_MAX_BLOCKS_PER_MESSAGE],
            }
            response = requests.post(
                self._slack_webhook_url,
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers={'Content-Type': 'application/json; charset=utf-8'},
                timeout=timeout_seconds or 15,
                verify=self._webhook_verify_ssl,
            )
            if response.status_code == 200 and response.text == "ok":
                logger.info("Slack Webhook message sent successfully")
                return True
            logger.error(
                "Slack Webhook send failed: HTTP %s %s",
                response.status_code,
                sanitize_webhook_log_text(self._slack_webhook_url, response.text, response=response),
            )
            return False
        except Exception as e:
            logger.error(
                "Slack Webhook send error: %s",
                sanitize_webhook_log_text(self._slack_webhook_url, e, exc=e, max_len=300),
            )
            return False

    def _send_slack_bot(
        self,
        content: str,
        *,
        blocks: Optional[list] = None,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """
        使用 Bot API (chat.postMessage) 发送消息到 Slack

        Args:
            content: 消息内容

        Returns:
            是否发送成功
        """
        try:
            headers = {
                'Authorization': f'Bearer {self._slack_bot_token}',
                'Content-Type': 'application/json; charset=utf-8',
            }
            block_list = blocks if blocks is not None else self._build_blocks(content)
            payload = {
                "channel": self._slack_channel_id,
                "text": content,
                "blocks": block_list[:_MAX_BLOCKS_PER_MESSAGE],
            }
            response = requests.post(
                'https://slack.com/api/chat.postMessage',
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers=headers,
                timeout=timeout_seconds or 15,
            )
            result = response.json()
            if result.get("ok"):
                logger.info("Slack Bot message sent successfully")
                return True
            logger.error(
                "Slack Bot send failed: %s",
                sanitize_webhook_log_text(
                    'https://slack.com/api/chat.postMessage',
                    result.get('error', 'unknown'),
                    response=response,
                    extra_secrets=(self._slack_bot_token, self._slack_webhook_url),
                    max_len=300,
                ),
            )
            return False
        except Exception as e:
            logger.error(
                "Slack Bot send error: %s",
                sanitize_webhook_log_text(
                    'https://slack.com/api/chat.postMessage',
                    e,
                    exc=e,
                    extra_secrets=(self._slack_bot_token, self._slack_webhook_url),
                    max_len=300,
                ),
            )
            return False

    def _send_slack_image(self, image_bytes: bytes, fallback_content: str = "") -> bool:
        """
        发送图片到 Slack

        Bot 模式下使用 files.getUploadURLExternal + files.completeUploadExternal
        (Slack 新版文件上传 API)；Webhook 模式下回退为文本。

        Args:
            image_bytes: PNG 图片字节
            fallback_content: 图片发送失败时的回退文本

        Returns:
            是否发送成功
        """
        # Bot 模式：使用新版文件上传 API
        if self._use_bot:
            headers = {'Authorization': f'Bearer {self._slack_bot_token}'}
            try:
                # Step 1: 获取上传 URL
                resp1 = requests.post(
                    'https://slack.com/api/files.getUploadURLExternal',
                    headers=headers,
                    data={
                        'filename': 'report.png',
                        'length': len(image_bytes),
                    },
                    timeout=30,
                )
                result1 = resp1.json()
                if not result1.get("ok"):
                    raw_err1 = result1.get('error', 'unknown')
                    logger.error(
                        "Slack failed to get upload URL: %s",
                        sanitize_webhook_log_text(
                            'https://slack.com/api/files.getUploadURLExternal',
                            raw_err1,
                            response=resp1,
                            extra_secrets=(self._slack_bot_token, self._slack_webhook_url),
                            max_len=300,
                        ),
                    )
                    raise RuntimeError(raw_err1)

                upload_url = result1['upload_url']
                file_id = result1['file_id']

                # Step 2: 上传文件内容（raw body，不能用 multipart）
                resp2 = requests.post(
                    upload_url,
                    data=image_bytes,
                    headers={'Content-Type': 'application/octet-stream'},
                    timeout=30,
                )
                if resp2.status_code != 200:
                    logger.error("Slack file upload failed: HTTP %s", resp2.status_code)
                    raise RuntimeError(f"HTTP {resp2.status_code}")

                # Step 3: 完成上传并分享到频道
                resp3 = requests.post(
                    'https://slack.com/api/files.completeUploadExternal',
                    headers={**headers, 'Content-Type': 'application/json'},
                    json={
                        'files': [{'id': file_id, 'title': '股票分析报告'}],
                        'channel_id': self._slack_channel_id,
                    },
                    timeout=30,
                )
                result3 = resp3.json()
                if result3.get("ok"):
                    logger.info("Slack Bot image sent successfully")
                    return True
                logger.error(
                    "Slack failed to complete upload: %s",
                    sanitize_webhook_log_text(
                        upload_url,
                        result3.get('error', 'unknown'),
                        response=resp3,
                        extra_secrets=(self._slack_bot_token, self._slack_webhook_url),
                        max_len=300,
                    ),
                )
            except Exception as e:
                logger.error(
                    "Slack Bot image send error: %s",
                    sanitize_webhook_log_text(
                        self._slack_webhook_url,
                        e,
                        exc=e,
                        extra_secrets=(self._slack_bot_token,),
                        max_len=300,
                    ),
                )

        # Webhook 模式或 Bot 上传失败：回退为文本
        if fallback_content:
            logger.info("Slack image unsupported or failed, falling back to text")
            return self.send_to_slack(fallback_content)

        logger.warning("Slack image send failed with no fallback content")
        return False
