# -*- coding: utf-8 -*-
"""
===================================
自选股列表命令
===================================

在对话内查看与管理自选股列表（STOCK_LIST），供 #755 验收 ③ 使用：

- 复用 Web API 同一校验入口（``watchlist_service.validate_watchlist_code``）
  与同一保存入口（``watchlist_service.edit_watchlist``：乐观并发 +
  冲突重试），不开平行写入链路；
- ``list`` 公开；``add`` / ``remove`` 逐子命令校验管理员
  （``dispatcher.is_admin``，即 ``BOT_ADMIN_USERS``）——``BOT_ADMIN_USERS``
  为空时拒绝并提示配置方法；
- 校验失败 / 配置冲突 / 保存失败均如实报错，绝不虚报成功、不破坏原列表。
"""

import logging
from typing import List, Optional

from bot.commands.base import BotCommand
from bot.models import BotMessage, BotResponse

logger = logging.getLogger(__name__)


class WatchlistCommand(BotCommand):
    """
    自选股列表命令

    用法：
        /watchlist              - 查看当前自选列表
        /watchlist list         - 同上
        /watchlist add 600519   - 加入自选（管理员）
        /watchlist remove 600519 - 移出自选（管理员）
    """

    def __init__(self, service=None, dispatcher=None):
        """依赖注入（测试用）；缺省走运行时真实入口。

        Args:
            service: SystemConfigService 实例（缺省懒构造，等价于 Web API
                ``get_system_config_service`` 的回退形态 ``SystemConfigService()``）
            dispatcher: CommandDispatcher 实例（缺省 ``get_dispatcher()``）
        """
        self._service = service
        self._dispatcher = dispatcher

    @property
    def name(self) -> str:
        return "watchlist"

    @property
    def aliases(self) -> List[str]:
        return ["wl", "自选"]

    @property
    def description(self) -> str:
        return "查看/管理自选股列表（add/remove 需管理员）"

    @property
    def usage(self) -> str:
        return "/watchlist [list | add <代码> | remove <代码>]"

    # ------------------------------------------------------------------ #
    #  子命令分发                                                         #
    # ------------------------------------------------------------------ #

    def execute(self, message: BotMessage, args: List[str]) -> BotResponse:
        sub = (args[0].strip().lower() if args else "list")
        if sub in ("list", "查看"):
            return self._list()
        if sub in ("add", "添加", "加入"):
            return self._mutate(message, args[1:], mode="add")
        if sub in ("remove", "移除", "删除", "rm"):
            return self._mutate(message, args[1:], mode="remove")
        return BotResponse.error_response(
            f"未知子命令: {sub}\n用法: `{self.usage}`"
        )

    # ------------------------------------------------------------------ #
    #  list（公开）                                                       #
    # ------------------------------------------------------------------ #

    def _list(self) -> BotResponse:
        from src.services.system_config_service import (
            ConfigConflictError,
            SystemConfigService,
        )

        try:
            codes, _ = self._service_or_default().get_watchlist_snapshot()
        except ConfigConflictError as exc:
            return BotResponse.error_response(f"配置冲突，请稍后重试: {exc}")
        except Exception as exc:
            logger.error("[WatchlistCommand] Failed to read watchlist: %s", exc)
            return BotResponse.error_response(f"读取自选列表失败: {str(exc)[:100]}")

        if not codes:
            return BotResponse.markdown_response(
                "📋 **当前自选（0 只）**\n列表为空。管理员可用 "
                "`/watchlist add <代码>` 添加。"
            )
        return BotResponse.markdown_response(
            f"📋 **当前自选（{len(codes)} 只）**\n{', '.join(codes)}"
        )

    # ------------------------------------------------------------------ #
    #  add / remove（逐子命令管理员校验）                                  #
    # ------------------------------------------------------------------ #

    def _mutate(self, message: BotMessage, args: List[str], *, mode: str) -> BotResponse:
        dispatcher = self._dispatcher_or_default()
        if not dispatcher.admin_users:
            return BotResponse.error_response(
                "修改自选列表需要管理员权限，但 BOT_ADMIN_USERS 未配置。\n"
                "请在 .env 中配置 `BOT_ADMIN_USERS=<你的用户ID>`（企微为消息 "
                "userid，多个用逗号分隔）后重试。"
            )
        if not dispatcher.is_admin(message.user_id):
            return BotResponse.error_response("此操作需要管理员权限")

        sub_label = "add" if mode == "add" else "remove"
        if not args or not (args[0] or "").strip():
            return BotResponse.error_response(
                f"请提供股票代码。用法: `/watchlist {sub_label} <代码>`"
            )
        # 严格单参数（OR-COR-56359ba5）：真实聊天入口按空白 split，多余参数
        # 此前被静默截断——`/watchlist add HELLO WORLD` 会把恰配美股正则的
        # HELLO 写入 STOCK_LIST、WORLD 丢弃。add/remove 拒绝任何非单参数
        # 形态，绝不部分写入；list（只读）保持宽松不受影响。
        if len(args) != 1:
            return BotResponse.error_response(
                f"参数数量错误：`{sub_label}` 只接受 1 个股票代码参数"
                f"（收到 {len(args)} 个，本次未执行）。\n"
                f"用法: `/watchlist {sub_label} <代码>`"
            )

        from src.services.system_config_service import (
            ConfigConflictError,
            SystemConfigService,
        )
        from src.services.watchlist_service import (
            edit_watchlist,
            validate_watchlist_code,
            watchlist_match_key,
        )

        # 校验：与 Web API 完全同一入口；无效代码在此拒绝，不触达保存。
        try:
            code = validate_watchlist_code(args[0], allow_watchlist_aliases=True)
        except ValueError as exc:
            return BotResponse.error_response(str(exc))

        requested_key = watchlist_match_key(code)
        changed = {"hit": False}

        def apply(codes: list) -> None:
            # 每次尝试都从零判定本次是否命中（OR-COR-34281f49）：乐观并发
            # 重试会重建副本再进回调（watchlist_service.edit_watchlist）。
            # 首次尝试在内存副本上的置位若跨尝试泄漏，冲突后重读时目标
            # 已被其他入口移除的 no-op 重试会虚报「已移除」。最终回复以
            # 最后一次尝试（即 edit_watchlist 实际保存的那次）为准。
            changed["hit"] = False
            if mode == "add":
                if not any(
                    watchlist_match_key(existing) == requested_key
                    for existing in codes
                ):
                    codes.append(code)
                    changed["hit"] = True
            else:
                for index, existing in enumerate(codes):
                    if watchlist_match_key(existing) == requested_key:
                        codes.pop(index)
                        changed["hit"] = True
                        break

        try:
            codes, _ = edit_watchlist(self._service_or_default(), apply)
        except ConfigConflictError as exc:
            # 冲突如实报错：edit_watchlist 已做 4 次乐观并发重试，仍冲突
            # 说明其他入口高频写入——不静默重写、不虚报成功。
            logger.warning("[WatchlistCommand] Config conflict after retries: %s", exc)
            return BotResponse.error_response(
                f"保存失败：自选列表正被其他入口修改（配置冲突），本次未保存，请稍后重试"
            )
        except Exception as exc:
            logger.error("[WatchlistCommand] Failed to save watchlist: %s", exc)
            return BotResponse.error_response(f"保存自选列表失败: {str(exc)[:100]}")

        # remove 无命中（列表里本就没有该代码）是 no-op：没有任何写入，
        # 如实告知而不是虚报「已移除」（r1 评审 finding 5）。
        if mode == "remove" and not changed["hit"]:
            listing = ", ".join(codes) if codes else "（空）"
            return BotResponse.markdown_response(
                f"❌ `{code}` 不在自选股列表中，无需移除\n"
                f"📋 **当前自选（{len(codes)} 只）**\n{listing}"
            )

        verb = "已加入" if mode == "add" else "已移除"
        listing = ", ".join(codes) if codes else "（空）"
        return BotResponse.markdown_response(
            f"✅ {verb} `{code}`\n📋 **当前自选（{len(codes)} 只）**\n{listing}"
        )

    # ------------------------------------------------------------------ #
    #  依赖入口                                                           #
    # ------------------------------------------------------------------ #

    def _service_or_default(self):
        if self._service is not None:
            return self._service
        from src.services.system_config_service import SystemConfigService

        return SystemConfigService()

    def _dispatcher_or_default(self):
        if self._dispatcher is not None:
            return self._dispatcher
        from bot.dispatcher import get_dispatcher

        return get_dispatcher()
