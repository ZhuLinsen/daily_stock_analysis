# -*- coding: utf-8 -*-
"""
Telegram 发送提醒服务

职责：
1. 通过 Telegram Bot API 发送 文本消息
2. 通过 Telegram Bot API 发送 图片消息
"""
import logging
from typing import Any, Optional
import requests
import time
import re

from src.config import Config
from src.notification_sender.custom_webhook_sender import sanitize_webhook_log_text
from src.formatters import (
    _custom_unit_to_index,
    escape_telegram_non_link_markdown_chars,
    markdown_tables_to_key_value_rows,
    strip_hidden_markdown_metadata,
    utf16_len,
)
from src.services.telegram_html_renderer import (
    render_telegram_html_chunks,
    strip_telegram_html_tags,
)


logger = logging.getLogger(__name__)


class TelegramSender:

    def __init__(self, config: Config):
        """
        初始化 Telegram 配置

        Args:
            config: 配置对象
        """
        self._telegram_config = {
            'bot_token': getattr(config, 'telegram_bot_token', None),
            'chat_id': getattr(config, 'telegram_chat_id', None),
            'message_thread_id': getattr(config, 'telegram_message_thread_id', None),
        }

    def _is_telegram_configured(self) -> bool:
        """检查 Telegram 配置是否完整"""
        return bool(self._telegram_config['bot_token'] and self._telegram_config['chat_id'])

    def send_to_telegram(
        self,
        content: str,
        *,
        chat_id: Optional[str] = None,
        message_thread_id: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        viewmodel: Optional[Any] = None,
    ) -> bool:
        """
        推送消息到 Telegram 机器人

        Telegram Bot API 格式：
        POST https://api.telegram.org/bot<token>/sendMessage
        {
            "chat_id": "xxx",
            "text": "消息内容",
            "parse_mode": "HTML" | "Markdown"
        }

        Args:
            content: 消息内容（Markdown 格式）
            viewmodel: 可选结构化报告 ViewModel；提供时优先以 Telegram HTML 模式发送

        Returns:
            是否发送成功
        """
        target_chat_id = chat_id if chat_id is not None else self._telegram_config.get("chat_id")
        target_message_thread_id = (
            message_thread_id
            if message_thread_id is not None
            else self._telegram_config.get("message_thread_id")
        )

        if not (self._telegram_config["bot_token"] and target_chat_id):
            logger.warning("Telegram configuration incomplete, skipping")
            return False

        bot_token = self._telegram_config['bot_token']
        chat_id = target_chat_id
        message_thread_id = target_message_thread_id

        try:
            # Telegram API 端点
            api_url = f"https://api.telegram.org/bot{bot_token}/sendMessage"

            # Telegram 消息最大长度 4096（按 UTF-16 code unit 计）
            max_length = 4096

            # 优先使用结构化 ViewModel 渲染 Telegram HTML（支持 <blockquote expandable> 等原生能力）
            if viewmodel is not None:
                try:
                    html_chunks = render_telegram_html_chunks(viewmodel, max_utf16=max_length)
                except Exception as exc:
                    logger.warning("Telegram HTML render failed, falling back to Markdown: %s", exc)
                    html_chunks = []
                if html_chunks:
                    all_ok = True
                    for idx, chunk in enumerate(html_chunks):
                        ok = self._send_telegram_message(
                            api_url,
                            chat_id,
                            chunk,
                            message_thread_id,
                            timeout_seconds=timeout_seconds,
                            markdown_converted=True,
                            parse_mode="HTML",
                            plain_fallback_text=strip_telegram_html_tags(chunk),
                        )
                        if not ok:
                            all_ok = False
                        if idx < len(html_chunks) - 1:
                            time.sleep(0.5)
                    return all_ok

            sanitized_content = strip_hidden_markdown_metadata(content or "").strip()
            if not sanitized_content:
                logger.warning("Telegram message content is empty, skipping")
                return False

            telegram_content = self._convert_to_telegram_markdown(sanitized_content)

            if utf16_len(telegram_content) <= max_length:
                # 单条消息发送
                return self._send_telegram_message(
                    api_url,
                    chat_id,
                    sanitized_content,
                    message_thread_id,
                    timeout_seconds=timeout_seconds,
                )
            else:
                # 按 Markdown 转义后的最终 payload 分段，避免转义字符使请求超限
                return self._send_telegram_chunked(
                    api_url,
                    chat_id,
                    telegram_content,
                    max_length,
                    message_thread_id,
                    timeout_seconds=timeout_seconds,
                )

        except Exception as e:
            bot_token = self._telegram_config.get('bot_token')
            logger.error(
                "Failed to send Telegram message: %s",
                sanitize_webhook_log_text(None, e, exc=e, extra_secrets=(bot_token,), max_len=300),
            )
            import traceback
            logger.debug(
                sanitize_webhook_log_text(
                    None,
                    traceback.format_exc(),
                    extra_secrets=(bot_token,),
                    max_len=1000,
                )
            )
            return False

    def _send_telegram_message(
        self,
        api_url: str,
        chat_id: str,
        text: str,
        message_thread_id: Optional[str] = None,
        *,
        timeout_seconds: Optional[float] = None,
        markdown_converted: bool = False,
        parse_mode: str = "Markdown",
        plain_fallback_text: Optional[str] = None,
    ) -> bool:
        """Send a single Telegram message with exponential backoff retry (Fixes #287)"""
        # Convert Markdown to Telegram-compatible format unless pre-formatted or HTML mode
        telegram_text = (
            text
            if (markdown_converted or parse_mode == "HTML")
            else self._convert_to_telegram_markdown(text)
        )
        fallback_text = plain_fallback_text if plain_fallback_text is not None else text

        payload = {
            "chat_id": chat_id,
            "text": telegram_text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True
        }

        if message_thread_id:
            payload['message_thread_id'] = message_thread_id

        max_retries = 3
        for attempt in range(1, max_retries + 1):
            try:
                response = requests.post(api_url, json=payload, timeout=timeout_seconds or 10)
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
                safe_err = sanitize_webhook_log_text(
                    api_url,
                    e,
                    exc=e,
                    extra_secrets=(self._telegram_config.get('bot_token'),),
                    max_len=300,
                )
                if attempt < max_retries:
                    delay = 2 ** attempt  # 2s, 4s
                    logger.warning(
                        "Telegram request failed (attempt %d/%d): %s, retrying in %ss...",
                        attempt,
                        max_retries,
                        safe_err,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                else:
                    logger.error(
                        "Telegram request failed after %d attempts: %s",
                        max_retries,
                        safe_err,
                    )
                    return False

            if response.status_code == 200:
                result = response.json()
                if result.get('ok'):
                    logger.info("Telegram message sent successfully")
                    return True
                else:
                    error_desc = result.get('description', 'unknown error')
                    logger.error(
                        "Telegram returned error: %s",
                        sanitize_webhook_log_text(
                            api_url,
                            error_desc,
                            response=response,
                            extra_secrets=(self._telegram_config.get('bot_token'),),
                            max_len=300,
                        ),
                    )

                    # If entity parsing failed, fall back to plain text
                    if self._should_fallback_to_plain_text(error_desc=error_desc):
                        if self._send_plain_text_fallback(
                            api_url, payload, fallback_text, timeout_seconds=timeout_seconds
                        ):
                            return True

                    return False
            elif response.status_code == 429:
                if attempt < max_retries:
                    retry_after = self._get_telegram_retry_after_seconds(response, attempt)
                    logger.warning(f"Telegram rate limited, retrying in {retry_after}s "
                                   f"(attempt {attempt}/{max_retries})...")
                    time.sleep(retry_after)
                    continue
                else:
                    logger.error(f"Telegram rate limited after {max_retries} attempts")
                    return False
            else:
                if attempt < max_retries and response.status_code >= 500:
                    delay = 2 ** attempt
                    logger.warning(f"Telegram server error HTTP {response.status_code} "
                                   f"(attempt {attempt}/{max_retries}), retrying in {delay}s...")
                    time.sleep(delay)
                    continue
                if self._should_fallback_to_plain_text(response_text=response.text):
                    if self._send_plain_text_fallback(
                        api_url, payload, fallback_text, timeout_seconds=timeout_seconds
                    ):
                        return True
                logger.error("Telegram request failed: HTTP %s", response.status_code)
                logger.error(
                    "Response body: %s",
                    sanitize_webhook_log_text(
                        api_url,
                        response.text,
                        response=response,
                        extra_secrets=(self._telegram_config.get('bot_token'),),
                        max_len=500,
                    ),
                )
                return False

        return False

    @staticmethod
    def _get_telegram_retry_after_seconds(response: requests.Response, attempt: int) -> int:
        try:
            retry_after = response.json().get("parameters", {}).get("retry_after")
        except (AttributeError, ValueError):
            retry_after = None

        for value in (retry_after, response.headers.get("Retry-After")):
            try:
                delay = int(value)
            except (TypeError, ValueError, OverflowError):
                continue
            if delay >= 0:
                return delay

        return 2 ** attempt

    @staticmethod
    def _should_fallback_to_plain_text(error_desc: str = "", response_text: str = "") -> bool:
        """Detect Telegram Markdown/HTML parsing failures that should retry as plain text."""
        haystack = f"{error_desc}\n{response_text}".lower()
        markers = (
            "can't parse entities",
            "can't parse entity",
            "can't find end of the entity",
            "parse entities",
            "parse_mode",
            "markdown",
            "unsupported start tag",
            "unexpected end tag",
        )
        return any(marker in haystack for marker in markers)

    def _send_plain_text_fallback(
        self,
        api_url: str,
        payload: dict,
        text: str,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """Retry Telegram send without parse_mode when Markdown parsing fails."""
        logger.info("Telegram Markdown parsing failed, retrying in plain text...")
        plain_payload = dict(payload)
        plain_payload.pop('parse_mode', None)
        plain_payload['text'] = text

        try:
            response = requests.post(api_url, json=plain_payload, timeout=timeout_seconds or 10)
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            logger.error(
                "Telegram plain-text fallback failed: %s",
                sanitize_webhook_log_text(
                    api_url,
                    e,
                    exc=e,
                    extra_secrets=(self._telegram_config.get('bot_token'),),
                    max_len=300,
                ),
            )
            return False

        if response.status_code == 200:
            try:
                result = response.json()
            except ValueError:
                logger.error("Telegram plain-text fallback failed: response is not valid JSON")
                logger.error(
                    "Response body: %s",
                    sanitize_webhook_log_text(
                        api_url,
                        response.text,
                        response=response,
                        extra_secrets=(self._telegram_config.get('bot_token'),),
                        max_len=500,
                    ),
                )
                return False

            if result.get('ok'):
                logger.info("Telegram message sent successfully (plain text)")
                return True

            logger.error("Telegram plain-text fallback failed: Telegram API returned ok=false")
            logger.error(
                "Response body: %s",
                sanitize_webhook_log_text(
                    api_url,
                    response.text,
                    response=response,
                    extra_secrets=(self._telegram_config.get('bot_token'),),
                    max_len=500,
                ),
            )
            return False

        logger.error("Telegram plain-text fallback failed: HTTP %s", response.status_code)
        logger.error(
            "Response body: %s",
            sanitize_webhook_log_text(
                api_url,
                response.text,
                response=response,
                extra_secrets=(self._telegram_config.get('bot_token'),),
                max_len=500,
            ),
        )
        return False

    def _send_telegram_chunked(
        self,
        api_url: str,
        chat_id: str,
        content: str,
        max_length: int,
        message_thread_id: Optional[str] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """按已转换的 Telegram Markdown payload 分段发送长消息。"""
        # 按段落分割
        sections = content.split("\n---\n")
        delimiter = "\n---\n"
        delimiter_length = len(delimiter)

        current_chunk = []
        current_length = 0
        all_success = True
        chunk_index = 1

        def _flush_chunk() -> bool:
            nonlocal current_chunk, current_length, chunk_index, all_success
            if not current_chunk:
                return all_success

            chunk_content = "\n---\n".join(current_chunk)
            logger.info(f"Sending Telegram message chunk {chunk_index}...")
            chunk_index += 1
            current_chunk = []
            current_length = 0
            if not self._send_telegram_message(
                api_url,
                chat_id,
                chunk_content,
                message_thread_id,
                timeout_seconds=timeout_seconds,
                markdown_converted=True,
            ):
                all_success = False
            return all_success

        def _split_long_section(section: str, limit: int) -> list[str]:
            chunks: list[str] = []
            while utf16_len(section) > limit:
                cut = max(1, _custom_unit_to_index(section, limit, utf16_len))
                chunks.append(section[:cut])
                section = section[cut:]
            chunks.append(section)
            return chunks

        for section in sections:
            if utf16_len(section) > max_length:
                # 单段超限时强制切片，避免依赖“\\n---\\n”边界导致的整段超长发送
                if not _flush_chunk():
                    return False
                for long_chunk in _split_long_section(section, max_length):
                    logger.info(f"Sending Telegram message chunk {chunk_index}...")
                    chunk_index += 1
                    if not self._send_telegram_message(
                        api_url,
                        chat_id,
                        long_chunk,
                        message_thread_id,
                        timeout_seconds=timeout_seconds,
                        markdown_converted=True,
                    ):
                        all_success = False
                continue

            additional_length = utf16_len(section)
            if current_chunk:
                additional_length += delimiter_length

            if current_length + additional_length > max_length:
                _flush_chunk()
                current_chunk = [section]
                current_length = utf16_len(section)
                continue

            current_chunk.append(section)
            current_length += additional_length

        # 发送最后一块
        if not _flush_chunk():
            return False

        return all_success

    def _send_telegram_photo(self, image_bytes: bytes) -> bool:
        """Send image via Telegram sendPhoto API (Issue #289)."""
        if not self._is_telegram_configured():
            return False
        bot_token = self._telegram_config['bot_token']
        chat_id = self._telegram_config['chat_id']
        message_thread_id = self._telegram_config.get('message_thread_id')
        api_url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
        try:
            data = {"chat_id": chat_id}
            if message_thread_id:
                data['message_thread_id'] = message_thread_id
            files = {"photo": ("report.png", image_bytes, "image/png")}
            response = requests.post(api_url, data=data, files=files, timeout=30)
            if response.status_code == 200 and response.json().get('ok'):
                logger.info("Telegram image sent successfully")
                return True
            logger.error(
                "Telegram image send failed: %s",
                sanitize_webhook_log_text(
                    api_url,
                    response.text,
                    response=response,
                    extra_secrets=(bot_token,),
                ),
            )
            return False
        except Exception as e:
            logger.error(
                "Telegram image send exception: %s",
                sanitize_webhook_log_text(
                    api_url,
                    e,
                    exc=e,
                    extra_secrets=(bot_token,),
                    max_len=300,
                ),
            )
            return False

    def _convert_to_telegram_markdown(self, text: str) -> str:
        """
        将标准 Markdown 转换为 Telegram 支持的格式

        Telegram Markdown 限制：
        - 不支持 # 标题或管道表格
        - 使用 *bold* 而非 **bold**
        - 使用 _italic_
        """
        result = strip_hidden_markdown_metadata(text)

        # 压平 Markdown 管道表格为键值列表，同时保留 \n---\n 分段边界与代码块原文
        if re.search(r'(?m)^\s*\|', result):
            result = markdown_tables_to_key_value_rows(result, bullet="•")

        # 移除 # 标题标记（Telegram 不支持）
        result = re.sub(r'^#{1,6}\s+', '', result, flags=re.MULTILINE)

        # 转换 **bold** 为 *bold*
        result = re.sub(r'\*\*(.+?)\*\*', r'*\1*', result)

        return escape_telegram_non_link_markdown_chars(result)
