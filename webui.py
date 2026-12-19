# -*- coding: utf-8 -*-
"""
===================================
WebUI 启动脚本
===================================

独立前台 ASGI 兼容入口。
直接运行 `python webui.py` 将启动 Web 后端服务。

注意：本入口与 `python main.py --serve-only` 不是 1:1 等价替代，保留以下独立行为：
  1. 未设置 WEBUI_HOST/WEBUI_PORT 时回退读取 API_HOST/API_PORT
  2. 不覆盖 SCHEDULE_RUN_IMMEDIATELY（`main.py --serve-only` 在启用调度时会将其置为 false）
  3. 主线程前台运行 uvicorn.run，SIGTERM 可触发应用 lifespan 停机清理
  4. GITHUB_ACTIONS=true 时仍正常绑定监听（`main.py` 会跳过 Web 服务启动）

Usage:
  python webui.py
  WEBUI_HOST=0.0.0.0 WEBUI_PORT=8000 python webui.py
"""

from __future__ import annotations

import os
import logging

logger = logging.getLogger(__name__)


def main() -> int:
    """
    启动 Web 服务
    """
    # 兼容旧版环境变量名
    host = os.getenv("WEBUI_HOST", os.getenv("API_HOST", "127.0.0.1"))
    port = int(os.getenv("WEBUI_PORT", os.getenv("API_PORT", "8000")))

    print(f"正在启动 Web 服务: http://{host}:{port}")
    print(f"API 文档: http://{host}:{port}/docs")
    print("说明：webui.py 为独立前台 ASGI 兼容入口（与 python main.py --serve-only 非 1:1 等价）：")
    print("  - 未设置 WEBUI_HOST/WEBUI_PORT 时回退读取 API_HOST/API_PORT")
    print("  - 不覆盖 SCHEDULE_RUN_IMMEDIATELY")
    print("  - 前台运行 Uvicorn，SIGTERM 触发 lifespan 停机清理")
    print("  - GITHUB_ACTIONS=true 时仍正常监听")
    print()

    try:
        import uvicorn
        from src.config import setup_env
        from src.logging_config import setup_logging

        setup_env()
        setup_logging(log_prefix="web_server")
        logger.info(
            "Running standalone foreground ASGI compatibility entrypoint webui.py "
            "(not 1:1 equivalent to main.py --serve-only: falls back to "
            "API_HOST/API_PORT, does not override SCHEDULE_RUN_IMMEDIATELY, "
            "handles SIGTERM via foreground Uvicorn lifespan shutdown cleanup, "
            "and still listens when GITHUB_ACTIONS=true)."
        )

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
