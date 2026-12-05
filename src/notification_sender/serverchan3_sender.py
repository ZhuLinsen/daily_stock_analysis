# -*- coding: utf-8 -*-
"""
Server酱3 发送提醒服务

职责：
1. 通过 Server酱3 API 发送 Server酱3 消息
"""
import logging
from typing import Optional
import requests
from datetime import datetime
import re

from src.config import Config
from src.formatters import markdown_to_plain_text, strip_hidden_markdown_metadata


logger = logging.getLogger(__name__)


class Serverchan3Sender:
    
    def __init__(self, config: Config):
        """
        初始化 Server酱3 配置

        Args:
            config: 配置对象
        """
        self._serverchan3_sendkey = getattr(config, 'serverchan3_sendkey', None)
        
    def send_to_serverchan3(
        self,
        content: str,
        title: Optional[str] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> bool:
        """
        推送消息到 Server酱3

        Server酱3 API 格式：
        POST https://sctapi.ftqq.com/{sendkey}.send
        或
        POST https://{num}.push.ft07.com/send/{sendkey}.send
        {
            "title": "消息标题",
            "desp": "消息内容",
            "options": {}
        }

        Server酱3 特点：
        - 国内推送服务，支持多家国产系统推送通道，可无后台推送
        - 简单易用的 API 接口

        Args:
            content: 消息内容（Markdown 格式）
            title: 消息标题（可选）

        Returns:
            是否发送成功
        """
        if not self._serverchan3_sendkey:
            logger.warning("ServerChan3 SendKey not configured, skipping notification")
            return False

        # 处理消息标题
        if title is None:
            date_str = datetime.now().strftime('%Y-%m-%d')
            title = f"📈 股票分析报告 - {date_str}"
        sanitized_content = strip_hidden_markdown_metadata(content).strip()

        try:
            # 根据 sendkey 格式构造 URL
            sendkey = self._serverchan3_sendkey
            if sendkey.startswith('sctp'):
                match = re.match(r'sctp(\d+)t', sendkey)
                if match:
                    num = match.group(1)
                    url = f"https://{num}.push.ft07.com/send/{sendkey}.send"
                else:
                    logger.error("Invalid sendkey format for sctp")
                    return False
            else:
                url = f"https://sctapi.ftqq.com/{sendkey}.send"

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
                    logger.error("ServerChan3 returned unexpected JSON format: %s", type(result).__name__)
                    return False
                code = result.get("code")
                errno = result.get("errno")
                if (code is not None and code != 0) or (errno is not None and errno != 0):
                    logger.error("ServerChan3 API error: %s", result)
                    return False
                logger.info(f"ServerChan3 message sent successfully: {result}")
                return True
            else:
                logger.error(f"ServerChan3 request failed: HTTP {response.status_code}")
                logger.error(f"Response body: {response.text}")
                return False

        except Exception as e:
            logger.error(f"Failed to send ServerChan3 message: {e}")
            import traceback
            logger.debug(traceback.format_exc())
            return False
