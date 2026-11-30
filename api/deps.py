# -*- coding: utf-8 -*-
"""
===================================
API 依赖注入模块
===================================

职责：
1. 提供数据库 Session 依赖
2. 提供配置依赖
3. 提供服务层依赖
"""

from typing import Generator

from fastapi import Request
from sqlalchemy.orm import Session

from src.storage import DatabaseManager
from src.config import get_config, Config
from src.services.system_config_service import SystemConfigService
from src.services.runtime_scheduler import RuntimeSchedulerService
from src.services.agent_chat_session_service import AgentChatSessionService


def get_db() -> Generator[Session, None, None]:
    """
    获取数据库 Session 依赖
    
    使用 FastAPI 依赖注入机制，确保请求结束后自动关闭 Session
    
    Yields:
        Session: SQLAlchemy Session 对象
        
    Example:
        @router.get("/items")
        async def get_items(db: Session = Depends(get_db)):
            ...
    """
    db_manager = DatabaseManager.get_instance()
    session = db_manager.get_session()
    try:
        yield session
    finally:
        session.close()


def get_config_dep() -> Config:
    """
    获取配置依赖
    
    Returns:
        Config: 配置单例对象
    """
    return get_config()


def get_database_manager() -> DatabaseManager:
    """
    获取数据库管理器依赖
    
    Returns:
        DatabaseManager: 数据库管理器单例对象
    """
    return DatabaseManager.get_instance()


def get_agent_chat_session_service() -> AgentChatSessionService:
    """Build an Agent Chat session service for the current database manager."""
    return AgentChatSessionService(DatabaseManager.get_instance())


def get_system_config_service(request: Request) -> SystemConfigService:
    """Get app-lifecycle shared SystemConfigService instance."""
    service = getattr(request.app.state, "system_config_service", None)
    if service is None:
        service = SystemConfigService()
        request.app.state.system_config_service = service
    return service


def get_runtime_scheduler_service(request: Request) -> RuntimeSchedulerService:
    """Get app-lifecycle shared RuntimeSchedulerService instance."""
    service = getattr(request.app.state, "runtime_scheduler_service", None)
    if service is None:
        service = RuntimeSchedulerService()
        request.app.state.runtime_scheduler_service = service
    return service


CHATGPT_RESTART_REQUIRED = "chatgpt_restart_required"


def chatgpt_unavailable_reason(request: Request):
    from src.auth import is_auth_enabled

    if not getattr(request.app.state, "chatgpt_origin", None):
        return "chatgpt_deployment_unsupported"
    if not is_auth_enabled():
        return "chatgpt_admin_auth_required"
    return getattr(request.app.state, "chatgpt_start_error", None)


def require_chatgpt_access(request: Request):
    from fastapi import HTTPException
    from src.auth import COOKIE_NAME, verify_session

    reason = chatgpt_unavailable_reason(request)
    if reason:
        disabled = reason in {"chatgpt_deployment_unsupported", "chatgpt_admin_auth_required"}
        status = 403 if disabled else chatgpt_inference_http_status(reason)
        raise HTTPException(status, detail={"error": reason, "message": "ChatGPT authorization is unavailable"})
    origin = request.app.state.chatgpt_origin
    if request.headers.get("host") != origin.removeprefix("http://"):
        raise HTTPException(403, detail={"error": "chatgpt_host_invalid", "message": "Use the local DSA server address"})
    if request.method != "GET" and request.headers.get("origin") != origin:
        raise HTTPException(403, detail={"error": "chatgpt_origin_invalid", "message": "Use the same-origin DSA Web UI"})
    if not verify_session(request.cookies.get(COOKIE_NAME, "")):
        raise HTTPException(401, detail={"error": "unauthorized", "message": "Login required"})


def chatgpt_inference_http_status(code: str) -> int:
    from src.services.chatgpt_oauth_service import DEPENDENCY_MISSING, REFRESH_UNAVAILABLE, STORE_UNAVAILABLE, USAGE_LIMIT_PAUSED

    if code in {DEPENDENCY_MISSING, REFRESH_UNAVAILABLE, STORE_UNAVAILABLE, CHATGPT_RESTART_REQUIRED}:
        return 503
    if code in {"chatgpt_connection_busy", "chatgpt_target_changed"}:
        return 409
    return 429 if code == USAGE_LIMIT_PAUSED else 400


def validate_chatgpt_source(request: Request, source):
    from fastapi import HTTPException
    from src.services.chatgpt_oauth_service import ChatGPTError, get_chatgpt_service

    require_chatgpt_access(request)
    try:
        get_chatgpt_service().validate(source)
    except ChatGPTError as exc:
        raise HTTPException(chatgpt_inference_http_status(exc.code), detail={"error": exc.code, "message": str(exc)}) from None
