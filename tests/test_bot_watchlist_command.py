# -*- coding: utf-8 -*-
"""Bot ``/watchlist`` conversation command regressions (#755 acceptance ③).

Covers:
- shared validation (``watchlist_service.validate_watchlist_code``) rejects
  non-codes ("HELLO WORLD") and accepts the same alias family as the Web API;
- ``list`` is public; ``add``/``remove`` are admin-gated per sub-command and
  refuse with configuration guidance when ``BOT_ADMIN_USERS`` is empty;
- writes reuse ``edit_watchlist`` (optimistic concurrency + conflict retries)
  with ``watchlist_match_key`` dedup; conflicts / save failures are reported
  honestly (never a fake success, original list untouched);
- end-to-end #755-③: after ``add``, ``get_watchlist_snapshot`` reflects the
  change and the batch-analysis read path (``config.refresh_stock_list()``,
  the exact read ``bot/commands/batch.py`` performs) sees the latest list.
"""

import os
import sys
import unittest.mock as mock
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from bot.commands.watchlist import WatchlistCommand
from bot.dispatcher import CommandDispatcher
from bot.models import BotMessage, ChatType
from src.services.stock_list_parser import split_stock_list
from src.services.system_config_service import ConfigConflictError
from src.services.watchlist_service import validate_watchlist_code


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


class FakeSystemConfigService:
    """In-memory stand-in mirroring the snapshot/update contract."""

    def __init__(self, stock_list: str = "") -> None:
        self.stock_list = stock_list
        self.config_version = "cfg-v1"
        self.update_calls: list = []

    def get_watchlist_snapshot(self):
        return split_stock_list(self.stock_list), self.config_version

    def update(self, **kwargs) -> None:
        items = kwargs["items"]
        self.stock_list = items[0]["value"]
        self.update_calls.append(self.stock_list)


class ConflictingSystemConfigService(FakeSystemConfigService):
    """Every write conflicts (simulates a concurrent writer winning)."""

    def update(self, **kwargs) -> None:
        self.update_calls.append(kwargs["items"][0]["value"])
        raise ConfigConflictError(current_version="cfg-v2")


class ConflictThenTargetGoneService(FakeSystemConfigService):
    """First write conflicts because a concurrent Web remove won the
    version race AND already deleted the target; the optimistic-retry
    re-read then finds the target gone, so the retry is a no-op with zero
    successful writes (edit_watchlist rebuilds the copy per attempt,
    watchlist_service.py:100-119)."""

    def __init__(self, stock_list: str) -> None:
        super().__init__(stock_list)
        self.update_attempts = 0

    def update(self, **kwargs) -> None:
        self.update_attempts += 1
        if self.update_attempts == 1:
            # The concurrent Web writer removed AAPL and committed first.
            self.stock_list = "00700"
            raise ConfigConflictError(current_version="cfg-v2")
        self.stock_list = kwargs["items"][0]["value"]
        self.update_calls.append(self.stock_list)


def _message(user_id="user-1", content="/watchlist"):
    return BotMessage(
        platform="wecom",
        message_id="msg-1",
        user_id=user_id,
        user_name=user_id,
        chat_id=user_id,
        chat_type=ChatType.PRIVATE,
        content=content,
    )


def _command(service=None, admin_users=None):
    dispatcher = CommandDispatcher(admin_users=admin_users or [])
    return WatchlistCommand(service=service, dispatcher=dispatcher), dispatcher


# ---------------------------------------------------------------------------
# Shared validation (anti-drift contract with the Web API)
# ---------------------------------------------------------------------------


def test_validate_watchlist_code_rejects_non_code() -> None:
    with pytest.raises(ValueError) as exc:
        validate_watchlist_code("HELLO WORLD", allow_watchlist_aliases=True)
    assert "不是合法的股票代码格式" in str(exc.value)


def test_validate_watchlist_code_rejects_empty() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        validate_watchlist_code("   ")
    with pytest.raises(ValueError, match="不能为空"):
        validate_watchlist_code("")


def test_validate_watchlist_code_accepts_core_shapes() -> None:
    assert validate_watchlist_code("600519") == "600519"
    assert validate_watchlist_code("BRK-B") == "BRK.B"          # US hyphen alias
    assert validate_watchlist_code("BHP.AX") == "BHP.AX"        # AU suffix market
    # Exchange-prefixed A-share codes match the base regex (case-insensitive),
    # in both modes — mirrors the Web API behaviour exactly.
    assert validate_watchlist_code("sh000016", allow_watchlist_aliases=False) == "sh000016"
    # Registered-index CSI aliases pass only in watchlist-alias mode — the
    # same gate the Web API applies to its /watchlist endpoints.
    with pytest.raises(ValueError):
        validate_watchlist_code("930955.CSI", allow_watchlist_aliases=False)
    assert validate_watchlist_code("930955.CSI", allow_watchlist_aliases=True) == "930955.CSI"


# ---------------------------------------------------------------------------
# list — public
# ---------------------------------------------------------------------------


def test_list_is_public_and_reflects_snapshot() -> None:
    service = FakeSystemConfigService("600519, 300750，AAPL")
    command, _ = _command(service=service, admin_users=[])  # no admins configured

    response = command.execute(_message(), [])

    assert response.markdown is True
    assert "2 只" in response.text or "3 只" in response.text
    assert "600519" in response.text
    assert "管理员" not in response.text


def test_list_reports_empty_state() -> None:
    command, _ = _command(service=FakeSystemConfigService(""))

    response = command.execute(_message(), ["list"])

    assert "0 只" in response.text
    assert "为空" in response.text


# ---------------------------------------------------------------------------
# Permission model: add/remove admin-gated per sub-command
# ---------------------------------------------------------------------------


def test_add_requires_admin_per_subcommand() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="plain-user"), ["add", "AAPL"])

    assert "需要管理员权限" in response.text
    assert service.update_calls == []              # no write
    assert service.stock_list == "600519"          # original list untouched


def test_mutate_refuses_when_bot_admin_users_unconfigured() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=[])  # BOT_ADMIN_USERS empty

    response = command.execute(_message(user_id="anyone"), ["remove", "600519"])

    assert "需要管理员权限" in response.text
    assert "BOT_ADMIN_USERS" in response.text      # configuration guidance
    assert service.update_calls == []


def test_unknown_subcommand_is_rejected() -> None:
    command, _ = _command(service=FakeSystemConfigService(""))

    response = command.execute(_message(), ["explode"])

    assert "未知子命令" in response.text


# ---------------------------------------------------------------------------
# Writes: reuse edit_watchlist + watchlist_match_key dedup
# ---------------------------------------------------------------------------


def test_add_success_persists_and_dedupes_by_match_key() -> None:
    service = FakeSystemConfigService("00700")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["add", "HK00700"])

    # HK prefix form matches the raw stored variant: no duplicate write.
    assert "已加入" in response.text
    assert service.update_calls == []              # unchanged list -> no write
    assert split_stock_list(service.stock_list) == ["00700"]

    response = command.execute(_message(user_id="admin-1"), ["add", "AAPL"])
    assert "已加入" in response.text
    assert service.update_calls == ["00700,AAPL"]
    assert split_stock_list(service.stock_list) == ["00700", "AAPL"]


def test_remove_success_and_missing_code_mirrors_api_semantics() -> None:
    service = FakeSystemConfigService("00700,AAPL")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["remove", "HK00700"])
    assert "已移除" in response.text
    assert service.update_calls == ["AAPL"]        # single write with the shortened list
    assert split_stock_list(service.stock_list) == ["AAPL"]

    # Removing an absent code changes nothing and performs no write
    # (mirrors the Web API's remove semantics — never a fake mutation).
    # r1 review finding 5: the reply must be honest — no "已移除" on a no-op.
    response = command.execute(_message(user_id="admin-1"), ["remove", "TSLA"])
    assert "不在自选股列表" in response.text
    assert "已移除" not in response.text
    assert service.update_calls == ["AAPL"]        # still only the first write


def test_invalid_code_is_rejected_before_any_write() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["add", "HELLO WORLD"])

    assert "不是合法的股票代码格式" in response.text
    assert "已加入" not in response.text           # never a fake success
    assert service.update_calls == []
    assert service.stock_list == "600519"


def test_missing_code_argument_is_rejected() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["add"])

    assert "请提供股票代码" in response.text
    assert service.update_calls == []


# ---------------------------------------------------------------------------
# OR-COR-56359ba5: multi-argument mutations must be REJECTED, not silently
# truncated. The real chat entry splits on whitespace (bot/models.py
# get_command_and_args), so `/watchlist add HELLO WORLD` reaches the command
# as ['add', 'HELLO', 'WORLD']; the pre-fix command validated and persisted
# only args[0] ('HELLO' matches the US-code regex) and dropped 'WORLD'.
# These tests go through the REAL parse path instead of hand-built arg lists.
# ---------------------------------------------------------------------------


def test_multi_arg_add_from_real_message_parsing_is_rejected() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])
    message = _message(user_id="admin-1", content="/watchlist add HELLO WORLD")

    cmd, args = message.get_command_and_args("/")
    assert cmd == "watchlist"
    assert args == ["add", "HELLO", "WORLD"]   # real split() output

    response = command.execute(message, args)

    assert "已加入" not in response.text        # HELLO must not be persisted
    assert "用法" in response.text              # correct usage is shown
    assert service.update_calls == []
    assert split_stock_list(service.stock_list) == ["600519"]


def test_multi_arg_remove_from_real_message_parsing_is_rejected() -> None:
    service = FakeSystemConfigService("600519,00700")
    command, _ = _command(service=service, admin_users=["admin-1"])
    message = _message(
        user_id="admin-1", content="/watchlist remove 600519 00700"
    )

    cmd, args = message.get_command_and_args("/")
    assert args == ["remove", "600519", "00700"]

    response = command.execute(message, args)

    assert "已移除" not in response.text        # nothing may be removed
    assert "用法" in response.text
    assert service.update_calls == []
    assert split_stock_list(service.stock_list) == ["600519", "00700"]


def test_list_tolerates_extra_arguments() -> None:
    """list stays lenient (read-only): extra args are ignored, not an error."""
    command, _ = _command(service=FakeSystemConfigService("600519"))
    message = _message(content="/watchlist list extra args")

    cmd, args = message.get_command_and_args("/")

    response = command.execute(message, args)
    assert response.markdown is True
    assert "600519" in response.text


# ---------------------------------------------------------------------------
# Honest failure paths: conflict / save failure never fake success
# ---------------------------------------------------------------------------


def test_config_conflict_is_reported_honestly_not_faked() -> None:
    service = ConflictingSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["add", "AAPL"])

    assert "已加入" not in response.text
    assert "保存失败" in response.text
    assert "冲突" in response.text
    # edit_watchlist exhausted its 4 optimistic retries before surfacing.
    assert len(service.update_calls) == 4
    assert split_stock_list(service.stock_list) == ["600519"]  # original intact


def test_remove_conflict_then_target_already_gone_reports_honestly() -> None:
    """OR-COR-34281f49 / OR-COR-442fe25e (same root cause): the per-attempt
    change flag must not leak across optimistic retries.

    Sequence: the bot's first remove of AAPL conflicts because the Web
    already removed it and won the version race; the retry re-read finds
    AAPL gone, so the retry performs no write at all. The reply must be the
    honest "不在自选股列表" — NOT a fake "已移除" inherited from the
    first (failed) attempt's in-memory mutation.
    """
    service = ConflictThenTargetGoneService("00700,AAPL")
    command, _ = _command(service=service, admin_users=["admin-1"])

    response = command.execute(_message(user_id="admin-1"), ["remove", "AAPL"])

    assert "已移除" not in response.text, (
        "a retry that wrote nothing (target already removed by another "
        "entry) must not report its own removal"
    )
    assert "不在自选股列表" in response.text
    # No successful write landed from the bot; the retry found nothing to
    # change so it never called update a second time.
    assert service.update_calls == []
    assert service.update_attempts == 1
    assert split_stock_list(service.stock_list) == ["00700"]


def test_save_failure_is_reported_honestly_not_faked() -> None:
    service = FakeSystemConfigService("600519")
    command, _ = _command(service=service, admin_users=["admin-1"])

    with mock.patch.object(service, "update", side_effect=OSError("disk full")):
        response = command.execute(_message(user_id="admin-1"), ["add", "AAPL"])

    assert "已加入" not in response.text
    assert "保存自选列表失败" in response.text


# ---------------------------------------------------------------------------
# #755-③ end-to-end: snapshot reflects add + batch pipeline reads latest list
# ---------------------------------------------------------------------------


def test_watchlist_add_reflects_in_snapshot_and_batch_read(tmp_path) -> None:
    from src.config import Config, get_config, setup_env
    from src.services.system_config_service import SystemConfigService

    env_path = tmp_path / ".env"
    env_path.write_text(
        "STOCK_LIST=600519\n"
        "LLM_CHANNELS=primary\n"
        "LLM_PRIMARY_PROTOCOL=openai\n"
        "LLM_PRIMARY_API_KEY=test-secret\n"
        "LLM_PRIMARY_MODELS=gpt-test\n"
        "WEBUI_HOST=127.0.0.1\n"
        "STRATEGIES_DIR=/local/strategies\n",
        encoding="utf-8",
    )
    with patch.dict(os.environ, {"ENV_FILE": str(env_path)}):
        Config.reset_instance()
        try:
            setup_env()
            service = SystemConfigService()  # default manager resolves ENV_FILE
            command, _ = _command(service=service, admin_users=["admin-1"])

            response = command.execute(_message(user_id="admin-1"), ["add", "AAPL"])

            assert "已加入" in response.text
            # 1) get_watchlist_snapshot reflects the conversation-driven add.
            codes, _ = service.get_watchlist_snapshot()
            assert codes == ["600519", "AAPL"]
            # 2) The batch-analysis read path (bot/commands/batch.py:
            #    refresh_stock_list() + config.stock_list) sees the latest list.
            runtime_config = get_config()
            runtime_config.refresh_stock_list()
            assert runtime_config.stock_list == ["600519", "AAPL"]
        finally:
            Config.reset_instance()
