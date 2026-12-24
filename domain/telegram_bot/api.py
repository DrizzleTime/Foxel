from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request

from api.response import success
from domain.audit import AuditAction, audit
from domain.auth import User, get_current_active_user
from domain.permission import require_system_permission
from domain.permission.types import SystemPermission

from .service import telegram_bot_service
from .types import (
    TelegramBotConfig,
    TelegramBotTestRequest,
    UserSessionSendCodeRequest,
    UserSessionVerifyRequest,
)

router = APIRouter(prefix="/api/telegram-bot", tags=["telegram-bot"])


@router.get("/status")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def get_telegram_bot_status(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    await telegram_bot_service.get_config()
    return success(telegram_bot_service.get_status().model_dump())


@router.get("/config")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def get_telegram_bot_config(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    cfg = await telegram_bot_service.get_config()
    return success(cfg.model_dump())


@router.put("/config")
@audit(action=AuditAction.UPDATE, description="更新 Telegram Bot 配置")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def update_telegram_bot_config(
    request: Request,
    payload: TelegramBotConfig,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    try:
        status = await telegram_bot_service.save_config(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return success(status.model_dump())


@router.post("/start")
@audit(action=AuditAction.UPDATE, description="启动 Telegram Bot")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def start_telegram_bot(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    status = await telegram_bot_service.start(force=True)
    return success(status.model_dump())


@router.post("/stop")
@audit(action=AuditAction.UPDATE, description="停止 Telegram Bot")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def stop_telegram_bot(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    status = await telegram_bot_service.stop()
    return success(status.model_dump())


@router.post("/restart")
@audit(action=AuditAction.UPDATE, description="重启 Telegram Bot")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def restart_telegram_bot(
    request: Request,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    status = await telegram_bot_service.reload()
    return success(status.model_dump())


@router.post("/test")
@audit(action=AuditAction.READ, description="测试 Telegram Bot 连接")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def test_telegram_bot(
    request: Request,
    payload: TelegramBotTestRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    try:
        result = await telegram_bot_service.test_connection(payload.config)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or type(exc).__name__) from exc
    return success(result.model_dump())


@router.post("/user-session/send-code")
@audit(action=AuditAction.CREATE, description="发送 Telegram 用户会话验证码")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def send_telegram_user_code(
    request: Request,
    payload: UserSessionSendCodeRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    try:
        result = await telegram_bot_service.send_user_session_code(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or type(exc).__name__) from exc
    return success(result.model_dump())


@router.post("/user-session/verify")
@audit(action=AuditAction.CREATE, description="验证 Telegram 用户会话登录")
@require_system_permission(SystemPermission.CONFIG_EDIT)
async def verify_telegram_user_code(
    request: Request,
    payload: UserSessionVerifyRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
):
    try:
        result = await telegram_bot_service.verify_user_session_code(payload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc) or type(exc).__name__) from exc
    return success(result.model_dump())
