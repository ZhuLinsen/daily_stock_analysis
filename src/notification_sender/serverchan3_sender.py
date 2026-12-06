# -*- coding: utf-8 -*-
"""
Server酱 发送提醒服务（支持 Server酱 Max / Server酱³ / Turbo）

职责：
1. 根据 SendKey 前缀路由到 Server酱 Max (`scx-`)、Server酱³ (`sctp`) 或 Turbo (`SCT`) API 发送消息
"""
from datetime import datetime
import logging
import re
from typing import Any, Optional
import requests

from src.config import Config
from src.formatters import markdown_to_plain_text, strip_hidden_markdown_metadata
from src.utils.sanitize import redact_sensitive_mapping, sanitize_diagnostic_text


logger = logging.getLogger(__name__)

_SCX_SENDKEY_PATTERN = re.compile(r"^scx-([1-9][0-9]{0,19})-(.+)$")
_SCTP_SENDKEY_PATTERN = re.compile(r"^sctp(\d+)t")


def build_serverchan_url(sendkey: str) -> str:
    """Resolve the ServerChan API endpoint from a SendKey.

    Routing rules match ``serverchan-sdk`` 1.2.0:
    - ``scx-<uid>-<token>`` (case-sensitive): ``https://<uid>.max.ft07.com/<sendkey>.send``
    - ``sctp<uid>t...``: ``https://<uid>.push.ft07.com/send/<sendkey>.send``
    - Other (e.g. Turbo ``SCT...``): ``https://sctapi.ftqq.com/<sendkey>.send``

    Raises:
        ValueError: If the SendKey is empty or has an invalid ``scx-`` / ``sctp`` format.
    """
    normalized_key = sendkey.strip() if isinstance(sendkey, str) else ""
    if not normalized_key:
        raise ValueError("ServerChan SendKey cannot be empty")

    if normalized_key.startswith("scx-"):
        match = _SCX_SENDKEY_PATTERN.fullmatch(normalized_key)
        if not match:
            raise ValueError("Invalid ServerChan Max SendKey format")
        uid = match.group(1)
        return f"https://{uid}.max.ft07.com/{normalized_key}.send"

    if normalized_key.startswith("sctp"):
        match = _SCTP_SENDKEY_PATTERN.match(normalized_key)
        if not match:
            raise ValueError("Invalid ServerChan3 SendKey format")
        uid = match.group(1)
        return f"https://{uid}.push.ft07.com/send/{normalized_key}.send"

    return f"https://sctapi.ftqq.com/{normalized_key}.send"


class Serverchan3Sender:

    def __init__(self, config: Config):
        """
        初始化 Server酱 配置（兼容 Max / Server酱³ / Turbo）

        Args:
            config: 配置对象
        """
        self._serverchan3_sendkey = getattr(config, 'serverchan3_sendkey', None)

    @staticmethod
    def _redact_secret(text: str, sendkey: str) -> str:
        redacted = text.replace(sendkey, "[REDACTED]") if sendkey else text
        return sanitize_diagnostic_text(redacted)

    @classmethod
    def _redact_response_payload(cls, payload: Any, sendkey: str) -> Any:
        redacted = redact_sensitive_mapping(payload)
        return cls._redact_payload_values(redacted, sendkey)

    @classmethod
    def _redact_payload_values(cls, obj: Any, sendkey: str) -> Any:
        if isinstance(obj, dict):
            return {k: cls._redact_payload_values(v, sendkey) for k, v in obj.items()}
        if isinstance(obj, list):
            return [cls._redact_payload_values(item, sendkey) for item in obj]
        if isinstance(obj, str):
            return cls._redact_secret(obj, sendkey)
        return obj

    def send_to_serverchan3(
        self,
        content: str,
        title: Optional[str] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """
        推送消息到 Server酱（兼容 Max / Server酱³ / Turbo）

        API 格式：
        - Server酱 Max (`scx-`): POST https://{uid}.max.ft07.com/{sendkey}.send
        - Server酱³ (`sctp`): POST https://{uid}.push.ft07.com/send/{sendkey}.send
        - Server酱 Turbo (`SCT`): POST https://sctapi.ftqq.com/{sendkey}.send
        {
            "title": "消息标题",
            "desp": "消息内容",
            "options": {}
        }

        Args:
            content: 消息内容（Markdown 格式）
            title: 消息标题（可选）

        Returns:
            是否发送成功
        """
        sendkey = self._serverchan3_sendkey.strip() if isinstance(self._serverchan3_sendkey, str) else ""
        if not sendkey:
            logger.warning("ServerChan3 SendKey not configured, skipping notification")
            return False

        # 处理消息标题
        if title is None:
            date_str = datetime.now().strftime('%Y-%m-%d')
            title = f"📈 股票分析报告 - {date_str}"
        sanitized_content = strip_hidden_markdown_metadata(content).strip()

        try:
            url = build_serverchan_url(sendkey)
        except ValueError as e:
            logger.error(f"Invalid ServerChan SendKey: {e}")
            return False

        try:
            # 提取紧凑 short 摘要（取首行可读纯文本，限 64 字符）
            plain_preview = markdown_to_plain_text(sanitized_content)
            first_line = next((ln.strip() for ln in plain_preview.splitlines() if ln.strip()), "")
            short_summary = first_line[:64]
            # 构建请求参数
            params = {
                'title': title,
                'desp': sanitized_content,
                'options': {}
            }
            if short_summary:
                params['short'] = short_summary

            # 发送请求
            headers = {
                'Content-Type': 'application/json;charset=utf-8'
            }
            response = requests.post(url, json=params, headers=headers, timeout=timeout_seconds or 10)

            if response.status_code == 200:
                result = response.json()
                if not isinstance(result, dict):
                    logger.error("ServerChan returned unexpected JSON format: %s", type(result).__name__)
                    return False
                safe_result = self._redact_response_payload(result, sendkey)
                code = result.get("code")
                errno = result.get("errno")
                if (code is not None and code != 0) or (errno is not None and errno != 0):
                    logger.error("ServerChan API error: %s", safe_result)
                    return False
                logger.info(f"ServerChan message sent successfully: {safe_result}")
                return True
            else:
                logger.error(f"ServerChan request failed: HTTP {response.status_code}")
                logger.error(f"Response body: {self._redact_secret(response.text, sendkey)}")
                return False

        except Exception as e:
            logger.error(f"Failed to send ServerChan message: {self._redact_secret(str(e), sendkey)}")
            return False
