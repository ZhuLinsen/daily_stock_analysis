# -*- coding: utf-8 -*-
"""
===================================
Daily Stock Analysis - FastAPI 后端服务入口
===================================

职责：
1. 提供 RESTful API 服务
2. 配置 CORS 跨域支持
3. 健康检查接口
4. 托管前端静态文件（生产模式）

启动方式：
    uvicorn server:app --reload --host 0.0.0.0 --port 8000
    （启用 GUARD_ENABLED 时请加 --no-proxy-headers，或让 FORWARDED_ALLOW_IPS 与 GUARD_TRUSTED_PROXIES 一致）

    或使用 main.py:
    python main.py --serve-only      # 仅启动 API 服务
    python main.py --serve           # API 服务 + 执行分析
"""

import logging
import os

from src.config import setup_env, get_config
from src.logging_config import setup_logging

# Preserve the standalone server bind defaults when an old Web UI template is present.
if __name__ == "__main__":
    host = os.getenv("WEBUI_HOST") or os.getenv("API_HOST") or "0.0.0.0"
    port = int(os.getenv("WEBUI_PORT") or os.getenv("API_PORT") or "8000")

# 初始化环境变量与日志
setup_env()

config = get_config()
level_name = (config.log_level or "INFO").upper()
level = getattr(logging, level_name, logging.INFO)

setup_logging(
    log_prefix="api_server",
    console_level=level,
    extra_quiet_loggers=['uvicorn', 'fastapi'],
)

# 从 api.app 导入应用实例
from api.app import app  # noqa: E402

# 导出 app 供 uvicorn 使用
__all__ = ['app']


if __name__ == "__main__":
    import uvicorn

    from api.middlewares.security_guard import uvicorn_proxy_kwargs

    uvicorn.run(
        "server:app",
        host=host,
        port=port,
        reload=True,
        **uvicorn_proxy_kwargs(),
    )
