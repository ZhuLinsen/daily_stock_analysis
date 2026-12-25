# -*- coding: utf-8 -*-
"""
===================================
WebUI 启动脚本
===================================

用于启动 Web 服务界面。
直接运行 `python webui.py` 将启动 Web 后端服务。

等效命令：
    python main.py --webui-only

Usage:
  python webui.py
  WEBUI_HOST=0.0.0.0 WEBUI_PORT=8000 python webui.py  # API_PORT, if set, takes precedence
"""

from __future__ import annotations

import os
import logging

logger = logging.getLogger(__name__)


def main() -> int:
    """
    启动 Web 服务
    """
    try:
        import uvicorn
        from src.config import setup_env
        from src.logging_config import setup_logging

        # Explicit process settings, including legacy aliases, precede template defaults.
        env_host = (os.getenv("WEBUI_HOST") or "").strip() or (os.getenv("API_HOST") or "").strip()
        env_port = (os.getenv("API_PORT") or "").strip() or (os.getenv("WEBUI_PORT") or "").strip()
        setup_env()
        setup_logging(log_prefix="web_server")

        # 兼容旧版环境变量名（在 setup_env 加载 .env 之后再读取）
        host = (
            env_host
            or (os.getenv("API_HOST") or "").strip()
            or (os.getenv("WEBUI_HOST") or "").strip()
            or "127.0.0.1"
        )
        port = int(
            env_port
            or (os.getenv("API_PORT") or "").strip()
            or (os.getenv("WEBUI_PORT") or "").strip()
            or "8000"
        )

        print(f"正在启动 Web 服务: http://{host}:{port}")
        print(f"API 文档: http://{host}:{port}/docs")
        print()

        from api.middlewares.security_guard import uvicorn_proxy_kwargs

        uvicorn.run(
            "api.app:app",
            host=host,
            port=port,
            log_level="info",
            **uvicorn_proxy_kwargs(),
        )
    except KeyboardInterrupt:
        pass

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
