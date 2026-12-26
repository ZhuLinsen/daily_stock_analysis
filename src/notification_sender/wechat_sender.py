# -*- coding: utf-8 -*-
"""
Wechat 发送提醒服务

职责：
1. 通过企业微信 Webhook 发送文本消息
2. 通过企业微信 Webhook 发送图片消息
"""
import logging
import base64
import hashlib
import requests
import time
from typing import Any, Optional

from src.config import Config
from src.formatters import (
    chunk_content_by_max_bytes,
    format_wechat_markdown,
    strip_hidden_markdown_metadata,
)
from src.services.wecom_markdown_renderer import (
    WECOM_MARKDOWN_MAX_BYTES,
    render_wecom_markdown_chunks,
)
from src.notification_sender.custom_webhook_sender import sanitize_webhook_log_text


logger = logging.getLogger(__name__)


# WeChat Work image msgtype limit ~2MB (base64 payload)
WECHAT_IMAGE_MAX_BYTES = 2 * 1024 * 1024

class WechatSender:
    
    def __init__(self, config: Config):
        """
        初始化企业微信配置

        Args:
            config: 配置对象
        """
        self._wechat_url = config.wechat_webhook_url
        self._wechat_max_bytes = getattr(config, 'wechat_max_bytes', 4000)
        self._wechat_msg_type = getattr(config, 'wechat_msg_type', 'markdown')
        self._webhook_verify_ssl = getattr(config, 'webhook_verify_ssl', True)
        
    def send_to_wechat(
        self,
        content: str,
        *,
        timeout_seconds: Optional[float] = None,
        viewmodel: Optional[Any] = None,
    ) -> bool:
        """
        推送消息到企业微信机器人
        
        企业微信 Webhook 消息格式：
        支持 markdown 类型以及 text 类型, markdown 类型在微信中无法展示，可以使用 text 类型,
        markdown 类型会解析 markdown 格式,text 类型会直接发送纯文本。

        markdown 类型示例：
        {
            "msgtype": "markdown",
            "markdown": {
                "content": "## 标题\n\n内容"
            }
        }
        
        text 类型示例：
        {
            "msgtype": "text",
            "text": {
                "content": "内容"
            }
        }

        注意：企业微信 Markdown 限制 4096 字节（非字符）, Text 类型限制 2048 字节，超长内容会自动分批发送
        可通过环境变量 WECHAT_MAX_BYTES 调整限制值
        
        Args:
            content: Markdown 格式的消息内容
            viewmodel: 可选结构化报告 ViewModel；仅在 markdown 模式下优先使用语义配色卡片渲染
            
        Returns:
            是否发送成功
        """
        if not self._wechat_url:
            logger.warning("WeChat Work Webhook not configured, skipping notification")
            return False

        # Markdown 模式且提供 ViewModel 时，优先使用原生语义配色版式并按大盘/个股模块分片
        if viewmodel is not None and self._wechat_msg_type == 'markdown':
            try:
                vm_budget = min(self._wechat_max_bytes, WECOM_MARKDOWN_MAX_BYTES)
                vm_chunks = render_wecom_markdown_chunks(viewmodel, max_bytes=vm_budget)
            except Exception as e:
                logger.warning("WeCom semantic markdown render failed, falling back to legacy markdown: %s", e)
                vm_chunks = []
            if vm_chunks:
                all_ok = True
                for i, chunk in enumerate(vm_chunks):
                    try:
                        if not self._send_wechat_message(
                            chunk,
                            timeout_seconds=timeout_seconds,
                            already_formatted=True,
                        ):
                            all_ok = False
                    except Exception as e:
                        logger.error(
                            "Failed to send WeChat Work semantic chunk %d/%d: %s",
                            i + 1,
                            len(vm_chunks),
                            sanitize_webhook_log_text(self._wechat_url, e, exc=e, max_len=300),
                        )
                        all_ok = False
                    if i < len(vm_chunks) - 1:
                        time.sleep(1)
                return all_ok

        sanitized_content = strip_hidden_markdown_metadata(content or "").strip()
        if not sanitized_content:
            logger.warning("WeChat Work message content is empty, skipping notification")
            return False

        # 根据消息类型动态限制上限，避免 text 类型超过企业微信 2048 字节限制
        if self._wechat_msg_type == 'text':
            max_bytes = min(self._wechat_max_bytes, 2000)  # 预留一定字节给系统/分页标记
            prepared_content = sanitized_content
        else:
            max_bytes = self._wechat_max_bytes  # markdown 默认 4000 字节
            prepared_content = format_wechat_markdown(sanitized_content)

        # 检查字节长度，超长则分批发送（已格式化，后续不再重复转换）
        content_bytes = len(prepared_content.encode('utf-8'))
        if content_bytes > max_bytes:
            logger.info(f"Message exceeds limit ({content_bytes} bytes/{len(prepared_content)} chars), sending in chunks")
            return self._send_wechat_chunked(prepared_content, max_bytes, already_formatted=True)
        
        try:
            return self._send_wechat_message(
                prepared_content,
                timeout_seconds=timeout_seconds,
                already_formatted=True,
            )
        except Exception as e:
            logger.error(
                "Failed to send WeChat Work message: %s",
                sanitize_webhook_log_text(self._wechat_url, e, exc=e, max_len=300),
            )
            return False

    def _send_wechat_image(self, image_bytes: bytes) -> bool:
        """Send image via WeChat Work webhook msgtype image (Issue #289)."""
        if not self._wechat_url:
            return False
        if len(image_bytes) > WECHAT_IMAGE_MAX_BYTES:
            logger.warning(
                "WeChat Work image exceeds limit (%d > %d bytes); refusing to send, caller should fall back to text",
                len(image_bytes), WECHAT_IMAGE_MAX_BYTES,
            )
            return False
        try:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            md5_hash = hashlib.md5(image_bytes).hexdigest()
            payload = {
                "msgtype": "image",
                "image": {"base64": b64, "md5": md5_hash},
            }
            response = requests.post(
                self._wechat_url, json=payload, timeout=30, verify=self._webhook_verify_ssl
            )
            if response.status_code == 200:
                result = response.json()
                if result.get("errcode") == 0:
                    logger.info("WeChat Work image sent successfully")
                    return True
                logger.error(
                    "WeChat Work image send failed: %s",
                    sanitize_webhook_log_text(
                        self._wechat_url, result.get("errmsg", ""), response=response, max_len=300
                    ),
                )
            else:
                logger.error("WeChat Work request failed: HTTP %s", response.status_code)
            return False
        except Exception as e:
            logger.error(
                "WeChat Work image send error: %s",
                sanitize_webhook_log_text(self._wechat_url, e, exc=e, max_len=300),
            )
            return False
    
    def _send_wechat_message(
        self,
        content: str,
        *,
        timeout_seconds: Optional[float] = None,
        already_formatted: bool = False,
    ) -> bool:
        """发送企业微信消息"""
        payload = self._gen_wechat_payload(content, already_formatted=already_formatted)
        
        response = requests.post(
            self._wechat_url,
            json=payload,
            timeout=timeout_seconds or 10,
            verify=self._webhook_verify_ssl
        )
        
        if response.status_code == 200:
            result = response.json()
            if result.get('errcode') == 0:
                logger.info("WeChat Work message sent successfully")
                return True
            else:
                logger.error(
                    "WeChat Work returned error: %s",
                    sanitize_webhook_log_text(self._wechat_url, result, response=response, max_len=300),
                )
                return False
        else:
            logger.error(f"WeChat Work request failed: {response.status_code}")
            return False
        
    def _send_wechat_chunked(
        self,
        content: str,
        max_bytes: int,
        *,
        already_formatted: bool = False,
    ) -> bool:
        """
        分批发送长消息到企业微信
        
        按股票分析块（以 --- 或 ### 分隔）智能分割，确保每批不超过限制
        
        Args:
            content: 完整消息内容
            max_bytes: 单条消息最大字节数
            already_formatted: 内容是否已做过 format_wechat_markdown，避免分片后二次展开代码块
            
        Returns:
            是否全部发送成功
        """
        chunks = chunk_content_by_max_bytes(content, max_bytes, add_page_marker=True)
        total_chunks = len(chunks)
        success_count = 0
        for i, chunk in enumerate(chunks):
            if self._send_wechat_message(chunk, already_formatted=already_formatted):
                success_count += 1
            else:
                logger.error(f"WeChat Work chunk {i+1}/{total_chunks} send failed")
            if i < total_chunks - 1:
                time.sleep(1)
        return success_count == len(chunks)

    def _gen_wechat_payload(self, content: str, *, already_formatted: bool = False) -> dict:
        """生成企业微信消息 payload"""
        sanitized_content = content if already_formatted else strip_hidden_markdown_metadata(content).strip()
        if self._wechat_msg_type == 'text':
            return {
                "msgtype": "text",
                "text": {
                    "content": sanitized_content
                }
            }
        else:
            formatted_content = sanitized_content if already_formatted else format_wechat_markdown(sanitized_content)
            return {
                "msgtype": "markdown",
                "markdown": {
                    "content": formatted_content
                }
            }
