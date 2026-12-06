# -*- coding: utf-8 -*-
"""
===================================
平台适配器模块
===================================

包含各平台的 Webhook 处理和消息解析逻辑。

支持两种接入模式：
1. Webhook 模式：需要公网 IP，配置回调 URL
2. Stream 模式：无需公网 IP，通过 WebSocket 长连接（钉钉、飞书支持）
"""

from bot.platforms.base import BotPlatform
from bot.platforms.dingtalk import DingtalkPlatform

# 所有可用平台（Webhook 模式）
ALL_PLATFORMS = {
    'dingtalk': DingtalkPlatform,
}

# 钉钉 Stream 模式（可选）
try:
    from bot.platforms.dingtalk_stream import (
        DingtalkStreamClient,
        DingtalkStreamHandler,
        get_dingtalk_stream_client,
        start_dingtalk_stream_background,
        DINGTALK_STREAM_AVAILABLE,
    )
except ImportError:
    DINGTALK_STREAM_AVAILABLE = False
    DingtalkStreamClient = None
    DingtalkStreamHandler = None
    get_dingtalk_stream_client = lambda: None
    start_dingtalk_stream_background = lambda: False

# 飞书 Stream 模式（可选）
_feishu_stream_module = None
try:
    from bot.platforms import feishu_stream as _feishu_stream_module
    from bot.platforms.feishu_stream import (
        FeishuStreamClient,
        FeishuStreamHandler,
        FeishuReplyClient,
        get_feishu_stream_client,
        start_feishu_stream_background,
    )
except ImportError:
    FeishuStreamClient = None
    FeishuStreamHandler = None
    FeishuReplyClient = None
    get_feishu_stream_client = lambda: None
    start_feishu_stream_background = lambda: False

# 企微智能机器人长连接模式（可选，Issue #755 Phase 1）
try:
    from bot.platforms.wecom_aibot import (
        WecomAibotClient,
        WecomAibotHandler,
        get_wecom_aibot_client,
        start_wecom_aibot_background,
        WECOM_AIBOT_SDK_AVAILABLE,
    )
except ImportError:
    WECOM_AIBOT_SDK_AVAILABLE = False
    WecomAibotClient = None
    WecomAibotHandler = None
    get_wecom_aibot_client = lambda: None
    start_wecom_aibot_background = lambda: False

__all__ = [
    'BotPlatform',
    'DingtalkPlatform',
    'ALL_PLATFORMS',
    # 钉钉 Stream 模式
    'DingtalkStreamClient',
    'DingtalkStreamHandler',
    'get_dingtalk_stream_client',
    'start_dingtalk_stream_background',
    'DINGTALK_STREAM_AVAILABLE',
    # 飞书 Stream 模式
    'FeishuStreamClient',
    'FeishuStreamHandler',
    'FeishuReplyClient',
    'get_feishu_stream_client',
    'start_feishu_stream_background',
    'FEISHU_SDK_AVAILABLE',
    # 企微智能机器人长连接模式
    'WecomAibotClient',
    'WecomAibotHandler',
    'get_wecom_aibot_client',
    'start_wecom_aibot_background',
    'WECOM_AIBOT_SDK_AVAILABLE',
]


def __getattr__(name: str):
    """Dynamically forward FEISHU_SDK_AVAILABLE to avoid stale cached booleans."""
    if name == "FEISHU_SDK_AVAILABLE":
        if _feishu_stream_module is None:
            return False
        return _feishu_stream_module.FEISHU_SDK_AVAILABLE
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
