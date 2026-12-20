# -*- coding: utf-8 -*-
"""
AstrBot 发送提醒服务

职责：
1. 通过 Astrbot API 发送 AstrBot 消息
"""
import logging
import json
import hmac
import hashlib
from typing import Optional

import requests

from src.config import Config
from src.formatters import markdown_to_html_document, strip_hidden_markdown_metadata
from src.utils.sanitize import sanitize_notification_error


logger = logging.getLogger(__name__)


class AstrbotSender:
    
    def __init__(self, config: Config):
        """
        初始化 AstrBot 配置

        Args:
            config: 配置对象
        """
        self._astrbot_config = {
            'astrbot_url': getattr(config, 'astrbot_url', None),
            'astrbot_token': getattr(config, 'astrbot_token', None),
        }
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)
        
    def _is_astrbot_configured(self) -> bool:
        """检查 AstrBot 配置是否完整（支持 Bot 或 Webhook）"""
        # 只要配置了 URL，即视为可用
        url_ok = bool(self._astrbot_config['astrbot_url'])
        return url_ok

    def send_to_astrbot(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        """
        推送消息到 AstrBot（通过适配器支持）

        Args:
            content: Markdown 格式的消息内容

        Returns:
            是否发送成功
        """
        if self._astrbot_config['astrbot_url']:
            return self._send_astrbot(content, timeout_seconds=timeout_seconds)

        logger.warning("AstrBot configuration incomplete, skipping notification")
        return False


    def _send_astrbot(self, content: str, *, timeout_seconds: Optional[float] = None) -> bool:
        import time
        """
        使用 Bot API 发送消息到 AstrBot

        Args:
            content: Markdown 格式的消息内容

        Returns:
            是否发送成功
        """

        sanitized_content = strip_hidden_markdown_metadata(content).strip()
        html_content = markdown_to_html_document(sanitized_content)

        try:
            payload = {
                'content': html_content
            }
            signature =  ""
            timestamp = str(int(time.time()))
            if self._astrbot_config['astrbot_token']:
                """计算请求签名"""
                payload_json = json.dumps(payload, sort_keys=True)
                sign_data = f"{timestamp}.{payload_json}".encode('utf-8')
                key = self._astrbot_config['astrbot_token']
                signature = hmac.new(
                    key.encode('utf-8'),
                    sign_data,
                    hashlib.sha256
                ).hexdigest()
            url = self._astrbot_config['astrbot_url']
            response = requests.post(
                url, json=payload, timeout=timeout_seconds or 10,
                headers={
                    "Content-Type": "application/json",
                    "X-Signature": signature,
                    "X-Timestamp": timestamp
                },
                verify=self._webhook_verify_ssl
            )

            if response.status_code == 200:
                logger.info("AstrBot message sent successfully")
                return True
            else:
                logger.error(
                    "AstrBot send failed: %s %s",
                    response.status_code,
                    sanitize_notification_error(
                        response.text[:200],
                        self._astrbot_config.get('astrbot_url'),
                        self._astrbot_config.get('astrbot_token'),
                        max_length=200,
                    ),
                )
                return False
        except Exception as e:
            logger.error(
                "AstrBot send error: %s",
                sanitize_notification_error(
                    e,
                    self._astrbot_config.get('astrbot_url'),
                    self._astrbot_config.get('astrbot_token'),
                ),
            )
            return False
