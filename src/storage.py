# -*- coding: utf-8 -*-
"""
===================================
A股自选股智能分析系统 - 存储层
===================================

职责：
1. 管理 SQLite 数据库连接（单例模式）
2. 定义 ORM 数据模型
3. 提供数据存取接口
4. 实现智能更新逻辑（断点续传）
"""

import atexit
from concurrent.futures import CancelledError
from contextlib import contextmanager
import hashlib
import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime, date, timedelta, timezone
from typing import Optional, List, Dict, Any, TYPE_CHECKING, Tuple, Callable, TypeVar, Union

import pandas as pd
from sqlalchemy import (
    create_engine,
    Column,
    String,
    Float,
    Boolean,
    Date,
    DateTime,
    Integer,
    ForeignKey,
    Index,
    UniqueConstraint,
    CheckConstraint,
    Text,
    text,
    select,
    and_,
    or_,
    delete,
    desc,
    event,
    func,
    inspect,
    MetaData,
    Table,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import (
    declarative_base,
    sessionmaker,
    Session,
)
from sqlalchemy.exc import IntegrityError, OperationalError

from src.agent.provider_trace import PROVIDER_TRACE_RETENTION_LIMIT
from src.agent.tools.execution import TOOL_CANCEL_EVENT, is_tool_cancellation_requested
from src.config import get_config
from src.core.stock_execution_context import get_current_stock_cancellation, is_current_stock_cancelled
from src.schemas.decision_profile import extract_legacy_decision_profile
from src.utils.data_processing import normalize_non_finite_json_values
from src.utils.sniper_points import extract_sniper_points, parse_sniper_value

logger = logging.getLogger(__name__)
T = TypeVar("T")
CURRENT_SCHEMA_VERSION = "2026-06-05-create-all-baseline"
CHAT_STATE_SCHEMA_VERSION = "2026-10-06-chat-active-stock"
INTELLIGENCE_ITEM_NULL_SCOPE_VALUE = "__dsa_null_scope__"
DATABASE_INSTANCE_META_PRIMARY_KEY = "primary"
MAX_TRACKED_PREVIOUS_LEDGER_SCOPES = 256

# SQLAlchemy ORM 基类
Base = declarative_base()

if TYPE_CHECKING:
    from src.search_service import SearchResponse


def utc_naive_now() -> datetime:
    """Return current UTC time without tzinfo for SQLite DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def to_utc_naive_datetime(value: datetime) -> datetime:
    """Normalize aware datetimes to UTC-naive; treat naive values as UTC-naive."""
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


# === 数据模型定义 ===

class DatabaseSchemaMigration(Base):
    """Applied database schema version marker."""

    __tablename__ = 'schema_migrations'

    version = Column(String(64), primary_key=True)
    description = Column(String(255), nullable=False)
    applied_at = Column(DateTime, default=datetime.now, nullable=False, index=True)


class DatabaseInstanceMeta(Base):
    """Persistent per-database instance identity bound to storage target and ledger lineage."""

    __tablename__ = 'database_instance_meta'

    meta_key = Column(String(64), primary_key=True)
    instance_id = Column(String(64), nullable=False)
    bound_target_hash = Column(String(64), nullable=False)
    ledger_digest = Column(String(64), nullable=True)
    previous_scopes_json = Column(Text, nullable=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)


class StockDailyCloseGap(Base):
    """Explicit missing-close dates, separate from bars consumed by ordinary quote readers."""

    __tablename__ = "stock_daily_close_gap"

    code = Column(String(10), primary_key=True)
    date = Column(Date, primary_key=True)


class StockDaily(Base):
    """
    股票日线数据模型
    
    存储每日行情数据和计算的技术指标
    支持多股票、多日期的唯一约束
    """
    __tablename__ = 'stock_daily'
    
    # 主键
    id = Column(Integer, primary_key=True, autoincrement=True)
    
    # 股票代码（如 600519, 000001）
    code = Column(String(10), nullable=False, index=True)
    
    # 交易日期
    date = Column(Date, nullable=False, index=True)
    
    # OHLC 数据
    open = Column(Float)
    high = Column(Float)
    low = Column(Float)
    close = Column(Float)
    
    # 成交数据
    volume = Column(Float)  # 成交量（股）
    amount = Column(Float)  # 成交额（元）
    pct_chg = Column(Float)  # 涨跌幅（%）
    
    # 技术指标
    ma5 = Column(Float)
    ma10 = Column(Float)
    ma20 = Column(Float)
    volume_ratio = Column(Float)  # 量比
    
    # 数据来源
    data_source = Column(String(50))  # 记录数据来源（如 AkshareFetcher）

    # 成交量与 OHLC 溯源标记（可空；存量历史行保持 NULL，不回填不改写）
    volume_provenance = Column(String(16), nullable=True)  # observed | missing | NULL
    ohlc_provenance = Column(String(16), nullable=True)  # observed | imputed | NULL

    # canonical_id：Phase 1 前缀格式的稳定分析目标键（如 sh000300 / sh600519 / AAPL）。
    # Expand-Contract PR2：仅加列 + 双写，读路径仍用 ``code`` 列；PR3/PR4 再切读路径。
    # 可空：存量行由自愈式迁移 backfill；新写由 ``save_daily_data`` 推导或显式传入。
    # 普通索引（非唯一）：历史别名行可能共享同一 canonical_id + date，唯一索引会撞。
    canonical_id = Column(String(32), nullable=True)

    # 更新时间
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    # 唯一约束：同一股票同一日期只能有一条数据
    __table_args__ = (
        UniqueConstraint('code', 'date', name='uix_code_date'),
        Index('ix_code_date', 'code', 'date'),
        # 普通索引：允许历史别名行（同 canonical_id + date）共存（AC 9）。
        Index('ix_stock_daily_canonical_id', 'canonical_id'),
    )
    
    def __repr__(self):
        return f"<StockDaily(code={self.code}, date={self.date}, close={self.close})>"
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        volume_ratio = self.volume_ratio
        if volume_ratio is not None and not math.isfinite(volume_ratio):
            volume_ratio = None  # 兼容旧日线记录中持久化的无穷量比
        volume = self.volume
        if (
            self.volume_provenance == 'missing'
            or (volume is not None and (not math.isfinite(volume) or volume < 0))
        ):
            volume = None
        return {
            'code': self.code,
            'date': self.date,
            'open': self.open,
            'high': self.high,
            'low': self.low,
            'close': self.close,
            'volume': volume,
            'amount': self.amount,
            'pct_chg': self.pct_chg,
            'ma5': self.ma5,
            'ma10': self.ma10,
            'ma20': self.ma20,
            'volume_ratio': volume_ratio,
            'data_source': self.data_source,
            'canonical_id': self.canonical_id,
        }


class NewsIntel(Base):
    """
    新闻情报数据模型

    存储搜索到的新闻情报条目，用于后续分析与查询
    """
    __tablename__ = 'news_intel'

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 关联用户查询操作
    query_id = Column(String(64), index=True)

    # 股票信息
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))

    # 搜索上下文
    dimension = Column(String(32), index=True)  # latest_news / risk_check / earnings / market_analysis / industry
    query = Column(String(255))
    provider = Column(String(32), index=True)

    # 新闻内容
    title = Column(String(300), nullable=False)
    snippet = Column(Text)
    url = Column(String(1000), nullable=False)
    source = Column(String(100))
    published_date = Column(DateTime, index=True)

    # 入库时间
    fetched_at = Column(DateTime, default=datetime.now, index=True)
    query_source = Column(String(32), index=True)  # bot/web/cli/system
    requester_platform = Column(String(20))
    requester_user_id = Column(String(64))
    requester_user_name = Column(String(64))
    requester_chat_id = Column(String(64))
    requester_message_id = Column(String(64))
    requester_query = Column(String(255))

    __table_args__ = (
        UniqueConstraint('url', name='uix_news_url'),
        Index('ix_news_code_pub', 'code', 'published_date'),
    )

    def __repr__(self) -> str:
        return f"<NewsIntel(code={self.code}, title={self.title[:20]}...)>"


class IntelligenceSource(Base):
    """可配置资讯源。"""

    __tablename__ = 'intelligence_sources'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False, unique=True, index=True)
    source_type = Column(String(32), nullable=False, default='rss', index=True)
    url = Column(String(1000), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, index=True)
    scope_type = Column(String(32), nullable=False, default='market', index=True)
    scope_value = Column(String(64), index=True)
    market = Column(String(32), nullable=False, default='cn', index=True)
    description = Column(Text)
    last_status = Column(String(32))
    last_error = Column(Text)
    last_fetched_at = Column(DateTime, index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        Index('ix_intel_source_scope', 'scope_type', 'scope_value', 'market'),
    )


class IntelligenceItem(Base):
    """沉淀后的资讯 / 情报条目。"""

    __tablename__ = 'intelligence_items'

    id = Column(Integer, primary_key=True, autoincrement=True)
    source_id = Column(Integer, ForeignKey('intelligence_sources.id', ondelete='SET NULL'), nullable=True, index=True)
    source_name = Column(String(100), index=True)
    source_type = Column(String(32), nullable=False, default='rss', index=True)
    title = Column(String(300), nullable=False)
    summary = Column(Text)
    url = Column(String(1000), nullable=False, index=True)
    source = Column(String(100))
    published_at = Column(DateTime, index=True)
    fetched_at = Column(DateTime, default=datetime.now, index=True)
    scope_type = Column(String(32), nullable=False, default='market', index=True)
    scope_value = Column(String(64), nullable=False, default=INTELLIGENCE_ITEM_NULL_SCOPE_VALUE, index=True)
    market = Column(String(32), nullable=False, default='cn', index=True)
    raw_payload = Column(Text)

    __table_args__ = (
        UniqueConstraint(
            'source_id',
            'url',
            'scope_type',
            'scope_value',
            'market',
            name='uix_intel_item_source_scope_url',
        ),
        Index('ix_intel_item_scope_time', 'scope_type', 'scope_value', 'market', 'published_at'),
        Index('ix_intel_item_fetch_time', 'fetched_at'),
    )


class FundamentalSnapshot(Base):
    """
    基本面上下文快照（P0 write-only）。

    仅用于写入，主链路不依赖读取该表，便于后续回测/画像扩展。
    """
    __tablename__ = 'fundamental_snapshot'

    id = Column(Integer, primary_key=True, autoincrement=True)
    query_id = Column(String(64), nullable=False, index=True)
    code = Column(String(10), nullable=False, index=True)
    payload = Column(Text, nullable=False)
    source_chain = Column(Text)
    coverage = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_fundamental_snapshot_query_code', 'query_id', 'code'),
        Index('ix_fundamental_snapshot_created', 'created_at'),
    )

    def __repr__(self) -> str:
        return f"<FundamentalSnapshot(query_id={self.query_id}, code={self.code})>"


class ScreeningRun(Base):
    """A completed built-in screening run persisted by DSA."""

    __tablename__ = 'screening_runs'

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(String(64), nullable=False, unique=True, index=True)
    strategy = Column(String(64), nullable=False, index=True)
    market = Column(String(16), nullable=False, index=True)
    snapshot_source = Column(String(64), index=True)
    snapshot_count = Column(Integer)
    after_filter_count = Column(Integer)
    candidate_count = Column(Integer, nullable=False, default=0)
    llm_ranked = Column(Boolean)
    daily_enriched = Column(Boolean)
    source_errors_json = Column(Text)
    warnings_json = Column(Text)
    result_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=utc_naive_now, nullable=False, index=True)

    __table_args__ = (
        Index('ix_screening_run_strategy_created', 'strategy', 'created_at'),
        Index('ix_screening_run_market_created', 'market', 'created_at'),
    )


class AnalysisHistory(Base):
    """
    分析结果历史记录模型

    保存每次分析结果，支持按 query_id/股票代码检索
    """
    __tablename__ = 'analysis_history'

    id = Column(Integer, primary_key=True, autoincrement=True)

    # 关联查询链路
    query_id = Column(String(64), index=True)

    # 股票信息
    code = Column(String(10), nullable=False, index=True)
    name = Column(String(50))
    report_type = Column(String(16), index=True)

    # 核心结论
    sentiment_score = Column(Integer)
    operation_advice = Column(String(20))
    trend_prediction = Column(String(50))
    analysis_summary = Column(Text)

    # 详细数据
    raw_result = Column(Text)
    news_content = Column(Text)
    context_snapshot = Column(Text)

    # 狙击点位（用于回测）
    ideal_buy = Column(Float)
    secondary_buy = Column(Float)
    stop_loss = Column(Float)
    take_profit = Column(Float)

    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_analysis_code_time', 'code', 'created_at'),
    )

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'id': self.id,
            'query_id': self.query_id,
            'code': self.code,
            'name': self.name,
            'report_type': self.report_type,
            'sentiment_score': self.sentiment_score,
            'operation_advice': self.operation_advice,
            'trend_prediction': self.trend_prediction,
            'analysis_summary': self.analysis_summary,
            'raw_result': self.raw_result,
            'news_content': self.news_content,
            'context_snapshot': self.context_snapshot,
            'ideal_buy': self.ideal_buy,
            'secondary_buy': self.secondary_buy,
            'stop_loss': self.stop_loss,
            'take_profit': self.take_profit,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class MarketSentimentSnapshot(Base):
    """One immutable A-share closing sentiment snapshot per trading session."""

    __tablename__ = "market_sentiment_snapshots"

    market = Column(String(16), primary_key=True)
    trade_date = Column(Date, primary_key=True)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_naive_now)


class MarketSentimentNarrative(Base):
    """Optional LLM narrative for a sentiment snapshot (issue #1939).

    Kept in a dedicated side table so narrative regeneration can never write
    the immutable rule-metric snapshot payload.
    """

    __tablename__ = "market_sentiment_narratives"

    market = Column(String(16), primary_key=True)
    trade_date = Column(Date, primary_key=True)
    payload = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_naive_now, onupdate=utc_naive_now)


class BacktestResult(Base):
    """单条分析记录的回测结果。"""

    __tablename__ = 'backtest_results'

    id = Column(Integer, primary_key=True, autoincrement=True)

    analysis_history_id = Column(
        Integer,
        ForeignKey('analysis_history.id'),
        nullable=False,
        index=True,
    )

    # 冗余字段，便于按股票筛选
    code = Column(String(10), nullable=False, index=True)
    analysis_date = Column(Date, index=True)

    # 回测参数
    eval_window_days = Column(Integer, nullable=False, default=10)
    engine_version = Column(String(16), nullable=False, default='v1')

    # 状态
    eval_status = Column(String(16), nullable=False, default='pending')
    evaluated_at = Column(DateTime, default=datetime.now, index=True)

    # 建议快照（避免未来分析字段变化导致回测不可解释）
    operation_advice = Column(String(20))
    position_recommendation = Column(String(8))  # long/cash

    # 实际评估窗口起止交易日（用于基准对齐，避免分析日期与停牌/盘前错位）
    eval_start_date = Column(Date)
    eval_end_date = Column(Date)

    # 价格与收益
    start_price = Column(Float)
    end_close = Column(Float)
    max_high = Column(Float)
    min_low = Column(Float)
    stock_return_pct = Column(Float)

    # 方向与结果
    direction_expected = Column(String(16))  # up/down/flat/not_down
    direction_correct = Column(Boolean, nullable=True)
    outcome = Column(String(16))  # win/loss/neutral

    # 目标价命中（仅 long 且配置了止盈/止损时有意义）
    stop_loss = Column(Float)
    take_profit = Column(Float)
    hit_stop_loss = Column(Boolean)
    hit_take_profit = Column(Boolean)
    first_hit = Column(String(16))  # take_profit/stop_loss/ambiguous/neither/not_applicable
    first_hit_date = Column(Date)
    first_hit_trading_days = Column(Integer)

    # 模拟执行（long-only）
    simulated_entry_price = Column(Float)
    simulated_exit_price = Column(Float)
    simulated_exit_reason = Column(String(24))  # stop_loss/take_profit/window_end/cash/ambiguous_stop_loss
    simulated_return_pct = Column(Float)

    __table_args__ = (
        UniqueConstraint(
            'analysis_history_id',
            'eval_window_days',
            'engine_version',
            name='uix_backtest_analysis_window_version',
        ),
        Index('ix_backtest_code_date', 'code', 'analysis_date'),
    )


class BacktestSummary(Base):
    """回测汇总指标（按股票或全局）。"""

    __tablename__ = 'backtest_summaries'

    id = Column(Integer, primary_key=True, autoincrement=True)

    scope = Column(String(16), nullable=False, index=True)  # overall/stock
    code = Column(String(16), index=True)

    eval_window_days = Column(Integer, nullable=False, default=10)
    engine_version = Column(String(16), nullable=False, default='v1')
    computed_at = Column(DateTime, default=datetime.now, index=True)

    # 计数
    total_evaluations = Column(Integer, default=0)
    completed_count = Column(Integer, default=0)
    insufficient_count = Column(Integer, default=0)
    long_count = Column(Integer, default=0)
    cash_count = Column(Integer, default=0)

    win_count = Column(Integer, default=0)
    loss_count = Column(Integer, default=0)
    neutral_count = Column(Integer, default=0)

    # 准确率/胜率
    direction_accuracy_pct = Column(Float)
    win_rate_pct = Column(Float)
    neutral_rate_pct = Column(Float)

    # 收益
    avg_stock_return_pct = Column(Float)
    avg_simulated_return_pct = Column(Float)

    # 目标价触发统计（仅 long 且配置止盈/止损时统计）
    stop_loss_trigger_rate = Column(Float)
    take_profit_trigger_rate = Column(Float)
    ambiguous_rate = Column(Float)
    avg_days_to_first_hit = Column(Float)

    # 诊断字段（JSON 字符串）
    advice_breakdown_json = Column(Text)
    diagnostics_json = Column(Text)

    __table_args__ = (
        UniqueConstraint(
            'scope',
            'code',
            'eval_window_days',
            'engine_version',
            name='uix_backtest_summary_scope_code_window_version',
        ),
    )


class PortfolioAccount(Base):
    """Portfolio account metadata."""

    __tablename__ = 'portfolio_accounts'

    id = Column(Integer, primary_key=True, autoincrement=True)
    owner_id = Column(String(64), index=True)
    name = Column(String(64), nullable=False)
    broker = Column(String(64))
    market = Column(String(8), nullable=False, default='cn', index=True)  # cn/hk/us
    base_currency = Column(String(8), nullable=False, default='CNY')
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        Index('ix_portfolio_account_owner_active', 'owner_id', 'is_active'),
    )


class PortfolioTrade(Base):
    """Executed trade events used as the source of truth for replay."""

    __tablename__ = 'portfolio_trades'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    trade_uid = Column(String(128))
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    trade_date = Column(Date, nullable=False, index=True)
    side = Column(String(8), nullable=False)  # buy/sell
    quantity = Column(Float, nullable=False)
    price = Column(Float, nullable=False)
    fee = Column(Float, default=0.0)
    tax = Column(Float, default=0.0)
    note = Column(String(255))
    dedup_hash = Column(String(64), index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        UniqueConstraint('account_id', 'trade_uid', name='uix_portfolio_trade_uid'),
        UniqueConstraint('account_id', 'dedup_hash', name='uix_portfolio_trade_dedup_hash'),
        Index('ix_portfolio_trade_account_date', 'account_id', 'trade_date'),
    )


class PortfolioCashLedger(Base):
    """Cash in/out events."""

    __tablename__ = 'portfolio_cash_ledger'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    event_date = Column(Date, nullable=False, index=True)
    direction = Column(String(8), nullable=False)  # in/out
    amount = Column(Float, nullable=False)
    currency = Column(String(8), nullable=False, default='CNY')
    note = Column(String(255))
    source_uid = Column(String(128))
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_cash_account_date', 'account_id', 'event_date'),
        Index(
            'ix_portfolio_cash_source_uid',
            'account_id',
            'source_uid',
            unique=True,
            sqlite_where=text('source_uid IS NOT NULL'),
        ),
    )


class PortfolioCorporateAction(Base):
    """Corporate actions that impact cash or share quantity."""

    __tablename__ = 'portfolio_corporate_actions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    effective_date = Column(Date, nullable=False, index=True)
    action_type = Column(String(24), nullable=False)  # cash_dividend/split_adjustment
    cash_dividend_per_share = Column(Float)
    split_ratio = Column(Float)
    note = Column(String(255))
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_ca_account_date', 'account_id', 'effective_date'),
    )


def _sqlite_ledger_triggers() -> Dict[str, str]:
    """Track ledger changes even when written by older clients or raw SQLite."""
    triggers = {}
    for model in (PortfolioAccount, PortfolioTrade, PortfolioCashLedger, PortfolioCorporateAction):
        table = model.__tablename__
        # Preserve the existing digest contract: a name/broker edit does not
        # change the account's identity. Updated timestamps alone do not count.
        fields = [column.name for column in model.__table__.columns
                  if column.name not in ("name", "broker", "updated_at")]
        for action in ("INSERT", "UPDATE", "DELETE"):
            name = f"dsa_ledger_{table}_{action.lower()}"
            when = ""
            if action == "UPDATE":
                when = " WHEN " + " OR ".join(f"OLD.{field} IS NOT NEW.{field}" for field in fields)
            # Independent branches of a copied DB can have the same write count.
            # A fresh token distinguishes them and participates in rollback.
            triggers[name] = (
                f"CREATE TRIGGER {name} AFTER {action} ON {table}{when} "
                "BEGIN UPDATE portfolio_ledger_revision SET token = lower(hex(randomblob(32))) "
                "WHERE id = 1; END"
            )
    return triggers


_SQLITE_LEDGER_TRIGGERS = _sqlite_ledger_triggers()


class PortfolioPosition(Base):
    """Latest replayed position snapshot for each symbol in one account."""

    __tablename__ = 'portfolio_positions'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    quantity = Column(Float, nullable=False, default=0.0)
    avg_cost = Column(Float, nullable=False, default=0.0)
    total_cost = Column(Float, nullable=False, default=0.0)
    last_price = Column(Float, nullable=False, default=0.0)
    market_value_base = Column(Float, nullable=False, default=0.0)
    unrealized_pnl_base = Column(Float, nullable=False, default=0.0)
    valuation_currency = Column(String(8), nullable=False, default='CNY')
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        UniqueConstraint(
            'account_id',
            'symbol',
            'market',
            'currency',
            'cost_method',
            name='uix_portfolio_position_account_symbol_market_currency',
        ),
    )


class PortfolioPositionLot(Base):
    """Lot-level remaining quantities used by FIFO replay."""

    __tablename__ = 'portfolio_position_lots'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')
    symbol = Column(String(16), nullable=False, index=True)
    market = Column(String(8), nullable=False, default='cn')
    currency = Column(String(8), nullable=False, default='CNY')
    open_date = Column(Date, nullable=False, index=True)
    remaining_quantity = Column(Float, nullable=False, default=0.0)
    unit_cost = Column(Float, nullable=False, default=0.0)
    source_trade_id = Column(Integer, ForeignKey('portfolio_trades.id'))
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        Index('ix_portfolio_lot_account_symbol', 'account_id', 'symbol'),
    )


class PortfolioDailySnapshot(Base):
    """Daily account snapshot generated by read-time replay."""

    __tablename__ = 'portfolio_daily_snapshots'

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey('portfolio_accounts.id'), nullable=False, index=True)
    snapshot_date = Column(Date, nullable=False, index=True)
    cost_method = Column(String(8), nullable=False, default='fifo')  # fifo/avg
    base_currency = Column(String(8), nullable=False, default='CNY')
    total_cash = Column(Float, nullable=False, default=0.0)
    total_market_value = Column(Float, nullable=False, default=0.0)
    total_equity = Column(Float, nullable=False, default=0.0)
    unrealized_pnl = Column(Float, nullable=False, default=0.0)
    realized_pnl = Column(Float, nullable=False, default=0.0)
    fee_total = Column(Float, nullable=False, default=0.0)
    tax_total = Column(Float, nullable=False, default=0.0)
    fx_stale = Column(Boolean, nullable=False, default=False)
    payload = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint(
            'account_id',
            'snapshot_date',
            'cost_method',
            name='uix_portfolio_snapshot_account_date_method',
        ),
    )


class PortfolioFxRate(Base):
    """Cached FX rates used for cross-currency portfolio conversion."""

    __tablename__ = 'portfolio_fx_rates'

    id = Column(Integer, primary_key=True, autoincrement=True)
    from_currency = Column(String(8), nullable=False, index=True)
    to_currency = Column(String(8), nullable=False, index=True)
    rate_date = Column(Date, nullable=False, index=True)
    rate = Column(Float, nullable=False)
    source = Column(String(32), nullable=False, default='manual')
    is_stale = Column(Boolean, nullable=False, default=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        UniqueConstraint(
            'from_currency',
            'to_currency',
            'rate_date',
            name='uix_portfolio_fx_pair_date',
        ),
    )


class ConversationMessage(Base):
    """
    Agent 对话历史记录表
    """
    __tablename__ = 'conversation_messages'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), index=True, nullable=False)
    role = Column(String(20), nullable=False)  # user, assistant, system
    content = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, index=True)


class ConversationSessionState(Base):
    """Persisted user selections for an Agent chat session."""

    __tablename__ = 'conversation_session_states'

    session_id = Column(String(100), primary_key=True)
    selected_skill_ids_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, nullable=False)
    active_stock_code = Column(String(32), nullable=True)
    active_stock_canonical_id = Column(String(32), nullable=True)
    active_stock_asset_type = Column(String(16), nullable=True)
    active_stock_name = Column(String(255), nullable=True)
    active_stock_source_message_id = Column(Integer, nullable=True)
    active_stock_updated_at = Column(DateTime, nullable=True)
    state_version = Column(Integer, nullable=False, default=0, server_default=text("0"))
    session_generation = Column(String(36), nullable=True)
    # Latest user turn accepted by the state contract: Web acceptance or a
    # non-invalidating current first-party compatibility turn. Not a new stock confirmation.
    last_accepted_user_message_id = Column(Integer, nullable=True)


class ChatSessionStateConflict(Exception):
    """A prepared Chat turn no longer belongs to the current session snapshot."""

    code = "session_state_conflict"

    def __init__(self):
        super().__init__("Conversation changed; refresh the session before retrying.")


class ConversationSummary(Base):
    """Rolling summary for visible Agent chat history."""

    __tablename__ = 'conversation_summaries'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), nullable=False, unique=True, index=True)
    summary = Column(Text, nullable=False)
    covered_message_id = Column(Integer, nullable=False, default=0)
    source_message_count = Column(Integer, nullable=False, default=0)
    estimated_tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)


class AgentProviderTurn(Base):
    """Provider protocol trace required for thinking/tool-call roundtrip."""

    __tablename__ = 'agent_provider_turns'

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), nullable=False, index=True)
    run_id = Column(String(64), nullable=False, index=True)
    provider = Column(String(64), nullable=False, index=True)
    model = Column(String(160), nullable=False, index=True)
    anchor_user_message_id = Column(Integer, nullable=False, index=True)
    anchor_assistant_message_id = Column(Integer, nullable=False, index=True)
    messages_json = Column(Text, nullable=False)
    contains_reasoning = Column(Boolean, nullable=False, default=False)
    contains_tool_calls = Column(Boolean, nullable=False, default=False)
    contains_thinking_blocks = Column(Boolean, nullable=False, default=False)
    must_roundtrip = Column(Boolean, nullable=False, default=False, index=True)
    estimated_tokens = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_agent_provider_turn_bucket', 'session_id', 'provider', 'model', 'must_roundtrip'),
    )


class LLMUsage(Base):
    """One row per litellm.completion() call — token-usage audit log."""

    __tablename__ = 'llm_usage'

    id = Column(Integer, primary_key=True, autoincrement=True)
    # 'analysis' | 'agent' | 'market_review'
    call_type = Column(String(32), nullable=False, index=True)
    model = Column(String(128), nullable=False)
    stock_code = Column(String(16), nullable=True)
    provider = Column(String(64), nullable=True)
    prompt_tokens = Column(Integer, nullable=False, default=0)
    completion_tokens = Column(Integer, nullable=False, default=0)
    total_tokens = Column(Integer, nullable=False, default=0)

    # Sanitized provider usage snapshot; raw prompts, messages, headers, and
    # tokenizer free-text fields are intentionally not persisted here.
    provider_usage_json = Column(Text, nullable=True)
    provider_usage_schema_name = Column(String(64), nullable=True)
    provider_usage_schema_version = Column(String(32), nullable=True)
    provider_usage_observed_at = Column(String(32), nullable=True)

    # Normalized telemetry values are derived from provider usage and may stay
    # NULL when the provider payload is absent or explicitly invalid.
    normalized_prompt_tokens = Column(Integer, nullable=True)
    normalized_completion_tokens = Column(Integer, nullable=True)
    normalized_total_tokens = Column(Integer, nullable=True)
    normalized_cache_read_tokens = Column(Integer, nullable=True)
    normalized_cache_write_tokens = Column(Integer, nullable=True)
    normalized_cache_miss_tokens = Column(Integer, nullable=True)
    normalized_uncached_input_tokens = Column(Integer, nullable=True)
    normalized_cache_eligible_input_tokens = Column(Integer, nullable=True)
    normalized_cache_hit_ratio = Column(Float, nullable=True)
    normalized_cache_write_ratio = Column(Float, nullable=True)
    cache_capability = Column(String(32), nullable=True)
    cache_eligibility = Column(String(32), nullable=True)
    cache_observation = Column(String(32), nullable=True)
    estimated_prefix_tokens = Column(Integer, nullable=True)
    provider_reported_prompt_tokens = Column(Integer, nullable=True)
    provider_reported_cached_tokens = Column(Integer, nullable=True)
    provider_min_cache_tokens = Column(Integer, nullable=True)
    eligibility_confidence = Column(String(32), nullable=True)

    # Kept nullable for schema compatibility; new writes do not store provider
    # or proxy tokenizer free-text values.
    tokenizer_name = Column(String(128), nullable=True)
    tokenizer_version = Column(String(64), nullable=True)

    # HMAC fingerprints let deployments compare message shapes without storing
    # raw prompt/message content.
    messages_hmac = Column(String(64), nullable=True)
    system_message_hmac = Column(String(64), nullable=True)
    user_message_hmac = Column(String(64), nullable=True)
    hmac_key_version = Column(String(64), nullable=True)
    hmac_domain = Column(String(32), nullable=True)
    hash_scope = Column(String(32), nullable=True)

    # P0.5a internal legacy message stability audit. These diagnostics are
    # stored locally only and are not returned by public usage APIs.
    language = Column(String(16), nullable=True)
    market_group = Column(String(16), nullable=True)
    analysis_mode = Column(String(64), nullable=True)
    legacy_prompt_mode = Column(String(32), nullable=True)
    skill_config_hmac = Column(String(64), nullable=True)
    transport = Column(String(64), nullable=True)
    message_count = Column(Integer, nullable=True)
    estimated_total_prompt_tokens = Column(Integer, nullable=True)
    approx_common_prefix_chars = Column(Integer, nullable=True)
    approx_common_prefix_tokens = Column(Integer, nullable=True)
    known_dynamic_marker_positions = Column(Text, nullable=True)
    called_at = Column(DateTime, default=datetime.now, index=True)


_LLM_USAGE_TELEMETRY_COLUMN_SQL: Dict[str, str] = {
    "provider_usage_json": "TEXT",
    "provider": "VARCHAR(64)",
    "provider_usage_schema_name": "VARCHAR(64)",
    "provider_usage_schema_version": "VARCHAR(32)",
    "provider_usage_observed_at": "VARCHAR(32)",
    "normalized_prompt_tokens": "INTEGER",
    "normalized_completion_tokens": "INTEGER",
    "normalized_total_tokens": "INTEGER",
    "normalized_cache_read_tokens": "INTEGER",
    "normalized_cache_write_tokens": "INTEGER",
    "normalized_cache_miss_tokens": "INTEGER",
    "normalized_uncached_input_tokens": "INTEGER",
    "normalized_cache_eligible_input_tokens": "INTEGER",
    "normalized_cache_hit_ratio": "FLOAT",
    "normalized_cache_write_ratio": "FLOAT",
    "cache_capability": "VARCHAR(32)",
    "cache_eligibility": "VARCHAR(32)",
    "cache_observation": "VARCHAR(32)",
    "estimated_prefix_tokens": "INTEGER",
    "provider_reported_prompt_tokens": "INTEGER",
    "provider_reported_cached_tokens": "INTEGER",
    "provider_min_cache_tokens": "INTEGER",
    "eligibility_confidence": "VARCHAR(32)",
    "tokenizer_name": "VARCHAR(128)",
    "tokenizer_version": "VARCHAR(64)",
    "messages_hmac": "VARCHAR(64)",
    "system_message_hmac": "VARCHAR(64)",
    "user_message_hmac": "VARCHAR(64)",
    "hmac_key_version": "VARCHAR(64)",
    "hmac_domain": "VARCHAR(32)",
    "hash_scope": "VARCHAR(32)",
    "language": "VARCHAR(16)",
    "market_group": "VARCHAR(16)",
    "analysis_mode": "VARCHAR(64)",
    "legacy_prompt_mode": "VARCHAR(32)",
    "skill_config_hmac": "VARCHAR(64)",
    "transport": "VARCHAR(64)",
    "message_count": "INTEGER",
    "estimated_total_prompt_tokens": "INTEGER",
    "approx_common_prefix_chars": "INTEGER",
    "approx_common_prefix_tokens": "INTEGER",
    "known_dynamic_marker_positions": "TEXT",
}
_LLM_USAGE_INTEGER_TELEMETRY_COLUMNS = {
    column
    for column, column_type in _LLM_USAGE_TELEMETRY_COLUMN_SQL.items()
    if column_type == "INTEGER"
}
_LLM_USAGE_DROPPED_FREE_TEXT_COLUMNS = {"tokenizer_name", "tokenizer_version"}
_LLM_PROMPT_CACHE_TELEMETRY_DISABLED_ATTR = "prompt_cache_telemetry_disabled"
_LLM_PROMPT_CACHE_TELEMETRY_COLUMNS = {
    "provider_usage_json",
    "provider_usage_schema_name",
    "provider_usage_schema_version",
    "provider_usage_observed_at",
    "normalized_cache_read_tokens",
    "normalized_cache_write_tokens",
    "normalized_cache_miss_tokens",
    "normalized_uncached_input_tokens",
    "normalized_cache_eligible_input_tokens",
    "normalized_cache_hit_ratio",
    "normalized_cache_write_ratio",
    "cache_capability",
    "cache_eligibility",
    "cache_observation",
    "estimated_prefix_tokens",
    "provider_reported_cached_tokens",
    "provider_min_cache_tokens",
    "eligibility_confidence",
}


class AlertRuleRecord(Base):
    """Persisted alert rule managed through the Alert API."""

    __tablename__ = 'alert_rules'

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False)
    target_scope = Column(String(32), nullable=False, default='single_symbol', index=True)
    target = Column(String(64), nullable=False, index=True)
    alert_type = Column(String(32), nullable=False, index=True)
    parameters = Column(Text, nullable=False, default='{}')
    severity = Column(String(16), nullable=False, default='warning', index=True)
    enabled = Column(Boolean, nullable=False, default=True, index=True)
    source = Column(String(16), nullable=False, default='api', index=True)
    cooldown_policy = Column(Text)
    notification_policy = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        Index('ix_alert_rule_type_target', 'alert_type', 'target'),
    )


class AlertTriggerRecord(Base):
    """Alert trigger history row.

    P1 exposes read APIs and table shape; runtime writer integration lands in
    later phases.
    """

    __tablename__ = 'alert_triggers'

    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_id = Column(Integer, index=True)
    target = Column(String(64), nullable=False, index=True)
    observed_value = Column(Float)
    threshold = Column(Float)
    reason = Column(Text)
    data_source = Column(String(64))
    data_timestamp = Column(DateTime, index=True)
    triggered_at = Column(DateTime, default=datetime.now, index=True)
    status = Column(String(16), nullable=False, default='triggered', index=True)
    diagnostics = Column(Text)

    __table_args__ = (
        Index('ix_alert_trigger_rule_time', 'rule_id', 'triggered_at'),
    )


class AlertNotificationRecord(Base):
    """Notification attempt row for alert triggers.

    P1 exposes read APIs and table shape; runtime writer integration lands in
    later phases.
    """

    __tablename__ = 'alert_notifications'

    id = Column(Integer, primary_key=True, autoincrement=True)
    trigger_id = Column(Integer, index=True)
    channel = Column(String(32), nullable=False, index=True)
    attempt = Column(Integer, nullable=False, default=1)
    success = Column(Boolean, nullable=False, default=False, index=True)
    error_code = Column(String(64))
    retryable = Column(Boolean, nullable=False, default=False)
    latency_ms = Column(Integer)
    diagnostics = Column(Text)
    created_at = Column(DateTime, default=datetime.now, index=True)

    __table_args__ = (
        Index('ix_alert_notification_trigger_channel', 'trigger_id', 'channel'),
    )


class AlertCooldownRecord(Base):
    """Persisted alert cooldown state for DB-managed alert rules."""

    __tablename__ = 'alert_cooldowns'

    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_id = Column(Integer, index=True)
    # Reserved for future non-DB/expanded-scope rules; P4 queries by rule_id.
    rule_key = Column(String(255), index=True)
    target = Column(String(64), nullable=False, index=True)
    severity = Column(String(16), nullable=False, default='warning', index=True)
    last_triggered_at = Column(DateTime, index=True)
    cooldown_until = Column(DateTime, index=True)
    reason = Column(Text)
    state = Column(String(16), nullable=False, default='active', index=True)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now, index=True)

    __table_args__ = (
        UniqueConstraint('rule_id', 'target', 'severity', name='uix_alert_cooldown_rule_target_severity'),
    )


class DecisionSignalRecord(Base):
    """Persisted AI decision signal asset for Issue #1390 P1."""

    __tablename__ = 'decision_signals'

    id = Column(Integer, primary_key=True, autoincrement=True)
    stock_code = Column(String(16), nullable=False, index=True)
    stock_name = Column(String(64))
    market = Column(String(8), nullable=False, index=True)
    source_type = Column(String(32), nullable=False, index=True)
    source_agent = Column(String(64))
    source_report_id = Column(Integer, index=True)
    trace_id = Column(String(64), index=True)
    decision_profile = Column(String(16), index=True)
    market_phase = Column(String(24), index=True)
    trigger_source = Column(String(64), nullable=False, index=True)
    action = Column(String(16), nullable=False, index=True)
    action_label = Column(String(32))
    confidence = Column(Float)
    score = Column(Integer)
    horizon = Column(String(16), index=True)
    entry_low = Column(Float)
    entry_high = Column(Float)
    stop_loss = Column(Float)
    target_price = Column(Float)
    invalidation = Column(Text)
    watch_conditions = Column(Text)
    reason = Column(Text)
    risk_summary = Column(Text)
    catalyst_summary = Column(Text)
    evidence_json = Column(Text)
    data_quality_summary_json = Column(Text)
    plan_quality = Column(String(16), nullable=False, default='unknown', index=True)
    status = Column(String(16), nullable=False, default='active', index=True)
    expires_at = Column(DateTime, index=True)
    created_at = Column(DateTime, default=utc_naive_now, index=True)
    updated_at = Column(DateTime, default=utc_naive_now, onupdate=utc_naive_now, index=True)
    metadata_json = Column(Text)

    __table_args__ = (
        Index('ix_decision_signal_stock_status_time', 'stock_code', 'status', 'created_at'),
        Index('ix_decision_signal_market_status_time', 'market', 'status', 'created_at'),
        Index(
            'ix_decision_signal_report_type_market_stock_action_horizon_phase',
            'source_report_id',
            'source_type',
            'market',
            'stock_code',
            'action',
            'horizon',
            'market_phase',
        ),
        Index(
            'ix_decision_signal_trace_type_market_stock_action_horizon_phase',
            'trace_id',
            'source_type',
            'market',
            'stock_code',
            'action',
            'horizon',
            'market_phase',
        ),
        Index(
            'ix_decision_signal_report_type_market_stock_profile_action_horizon_phase',
            'source_report_id',
            'source_type',
            'market',
            'stock_code',
            'decision_profile',
            'action',
            'horizon',
            'market_phase',
        ),
        Index(
            'ix_decision_signal_trace_type_market_stock_profile_action_horizon_phase',
            'trace_id',
            'source_type',
            'market',
            'stock_code',
            'decision_profile',
            'action',
            'horizon',
            'market_phase',
        ),
        Index(
            'ix_decision_signal_market_stock_profile_created',
            'market',
            'stock_code',
            'decision_profile',
            'created_at',
        ),
    )


class DecisionSignalOutcomeRecord(Base):
    """Signal-level forward outcome for Issue #1390 P5."""

    __tablename__ = 'decision_signal_outcomes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, nullable=False, index=True)
    horizon = Column(String(16), nullable=False, index=True)
    engine_version = Column(String(32), nullable=False, index=True)
    eval_status = Column(String(24), nullable=False, default='unable', index=True)
    outcome = Column(String(16), index=True)
    direction_expected = Column(String(16), index=True)
    direction_correct = Column(Boolean)
    unable_reason = Column(String(64), index=True)
    anchor_date = Column(Date, index=True)
    eval_window_days = Column(Integer)
    start_price = Column(Float)
    end_close = Column(Float)
    max_high = Column(Float)
    min_low = Column(Float)
    stock_return_pct = Column(Float)

    action = Column(String(16), index=True)
    market = Column(String(8), index=True)
    market_phase = Column(String(24), index=True)
    source_type = Column(String(32), index=True)
    source_agent = Column(String(64), index=True)
    plan_quality = Column(String(16), index=True)
    data_quality_level = Column(String(24), index=True)
    holding_state = Column(String(16), nullable=False, default='unknown', index=True)

    created_at = Column(DateTime, default=utc_naive_now, index=True)
    updated_at = Column(DateTime, default=utc_naive_now, onupdate=utc_naive_now, index=True)

    __table_args__ = (
        UniqueConstraint('signal_id', 'horizon', 'engine_version', name='uix_decision_signal_outcome_key'),
        Index('ix_decision_signal_outcome_stats_action', 'engine_version', 'action', 'horizon'),
        Index('ix_decision_signal_outcome_stats_market', 'engine_version', 'market', 'horizon'),
    )


class DecisionSignalFeedbackRecord(Base):
    """Latest user feedback for a decision signal."""

    __tablename__ = 'decision_signal_feedback'

    id = Column(Integer, primary_key=True, autoincrement=True)
    signal_id = Column(Integer, nullable=False, unique=True, index=True)
    feedback_value = Column(String(16), nullable=False, index=True)
    reason_code = Column(String(64), index=True)
    note = Column(Text)
    source = Column(String(16), nullable=False, default='api', index=True)
    created_at = Column(DateTime, default=utc_naive_now, index=True)
    updated_at = Column(DateTime, default=utc_naive_now, onupdate=utc_naive_now, index=True)


class SkillOpinionSampleRecord(Base):
    """Immutable, low-sensitivity skill opinion sample for Issue #1904 P2 PR1."""

    __tablename__ = 'skill_opinion_samples'

    id = Column(Integer, primary_key=True, autoincrement=True)
    analysis_history_id = Column(
        Integer,
        ForeignKey('analysis_history.id'),
        nullable=False,
        index=True,
    )
    stock_code = Column(String(16), nullable=False, index=True)
    skill_id = Column(String(128), nullable=False, index=True)
    skill_version = Column(String(64), index=True)
    signal = Column(String(16), nullable=False, index=True)
    confidence = Column(Float, nullable=False)
    horizon = Column(String(16), index=True)
    data_quality_level = Column(String(24), index=True)
    opinion_created_at = Column(DateTime, index=True)
    sample_schema_version = Column(String(32), nullable=False, index=True)
    created_at = Column(DateTime, default=utc_naive_now, index=True)

    __table_args__ = (
        UniqueConstraint(
            'analysis_history_id',
            'skill_id',
            'sample_schema_version',
            name='uix_skill_opinion_sample_key',
        ),
        Index(
            'ix_skill_opinion_sample_skill_horizon_created',
            'skill_id',
            'horizon',
            'created_at',
        ),
        Index(
            'ix_skill_opinion_sample_stock_created',
            'stock_code',
            'created_at',
        ),
    )


class SkillOpinionOutcomeRecord(Base):
    """Forward outcome for one immutable skill opinion sample and horizon."""

    __tablename__ = 'skill_opinion_outcomes'

    id = Column(Integer, primary_key=True, autoincrement=True)
    skill_opinion_sample_id = Column(
        Integer,
        ForeignKey('skill_opinion_samples.id', ondelete='CASCADE'),
        nullable=False,
        index=True,
    )
    horizon = Column(String(16), nullable=False, index=True)
    engine_version = Column(String(32), nullable=False, index=True)
    eval_status = Column(String(24), nullable=False, default='pending', index=True)
    outcome = Column(String(16), index=True)
    direction_correct = Column(Boolean)
    unable_reason = Column(String(64), index=True)
    analysis_date = Column(Date, index=True)
    start_trade_date = Column(Date, index=True)
    end_trade_date = Column(Date, index=True)
    start_price = Column(Float)
    end_close = Column(Float)
    stock_return_pct = Column(Float)
    directional_return_pct = Column(Float)
    created_at = Column(DateTime, default=utc_naive_now, index=True)
    updated_at = Column(DateTime, default=utc_naive_now, onupdate=utc_naive_now, index=True)

    __table_args__ = (
        UniqueConstraint(
            'skill_opinion_sample_id',
            'horizon',
            'engine_version',
            name='uix_skill_opinion_outcome_key',
        ),
        CheckConstraint(
            "horizon IN ('1d', '3d', '5d', '10d')",
            name='ck_skill_opinion_outcome_horizon',
        ),
        CheckConstraint(
            "eval_status IN ('pending', 'evaluated', 'observational', 'unable')",
            name='ck_skill_opinion_outcome_eval_status',
        ),
        CheckConstraint(
            "outcome IS NULL OR outcome IN ('hit', 'miss', 'observational')",
            name='ck_skill_opinion_outcome_value',
        ),
        CheckConstraint(
            "(eval_status IN ('pending', 'unable') "
            "AND outcome IS NULL "
            "AND direction_correct IS NULL "
            "AND directional_return_pct IS NULL) "
            "OR (eval_status = 'observational' "
            "AND outcome = 'observational' "
            "AND direction_correct IS NULL "
            "AND directional_return_pct IS NULL) "
            "OR (eval_status = 'evaluated' "
            "AND outcome IN ('hit', 'miss') "
            "AND direction_correct IS NOT NULL "
            "AND directional_return_pct IS NOT NULL)",
            name='ck_skill_opinion_outcome_state_fields',
        ),
        Index(
            'ix_skill_opinion_outcome_candidate',
            'engine_version',
            'eval_status',
            'updated_at',
        ),
        Index(
            'ix_skill_opinion_outcome_horizon_status',
            'engine_version',
            'horizon',
            'eval_status',
        ),
    )


class _DatabaseManagerMeta(type):
    """Serialize DatabaseManager construction across __new__ and __init__."""

    def __call__(cls, *args, **kwargs):
        with cls._init_lock:
            return super().__call__(*args, **kwargs)


class DatabaseManager(metaclass=_DatabaseManagerMeta):
    """
    数据库管理器 - 单例模式
    
    职责：
    1. 管理数据库连接池
    2. 提供 Session 上下文管理
    3. 封装数据存取操作
    """
    
    _instance: Optional['DatabaseManager'] = None
    _init_lock = threading.RLock()
    _initialized: bool = False
    
    def __new__(cls, *args, **kwargs):
        """单例模式实现"""
        instance = cls._instance
        if instance is None:
            instance = super().__new__(cls)
            instance._initialized = False
            cls._instance = instance
            return instance

        if getattr(instance, '_initialized', False):
            # 单例已初始化：仅当请求的 db_url 与当前绑定的 db_url 不同时才
            # 切换绑定，否则维持现有实例。此前任何新的 db_url 都会被忽略，
            # 导致测试/多库场景下实例仍指向旧库（issue #2436）。
            requested_db_url = kwargs.get('db_url')
            if requested_db_url is None and args:
                requested_db_url = args[0]
            if requested_db_url is None:
                requested_db_url = get_config().get_db_url()
            if requested_db_url == getattr(instance, '_db_url', None):
                return instance

            logger.info(
                "DatabaseManager detected different db_url, switching binding: %r -> %r",
                getattr(instance, '_db_url', None),
                requested_db_url,
            )
            # 候选绑定模式：先在全新的实例上完整初始化目标库（校验 URL →
            # 建引擎 → 建 Session 工厂 → 建表/迁移），全部成功后才原子发布
            # 为类级单例并返回候选；任一步失败则丢弃候选，现有健康单例与
            # 消费者已缓存的引用原封不动，并抛出原异常。
            # （此前的"先破坏后建设"实现会在目标库初始化成功前置
            # _initialized=False 并 dispose 旧引擎，失败后所有已缓存引用
            # 永久失效——评审 OR-COR-1cde6a8d / OR-COR-4d62400a 的返工要求。）
            candidate = super().__new__(cls)
            candidate._initialized = False
            candidate._initialize_database(requested_db_url, is_candidate=True)
            # 发布：单赋值原子生效；本方法运行在 _DatabaseManagerMeta.__call__
            # 持有的 _init_lock（RLock）内，与 get_instance()/reset_instance()
            # 互斥，无需额外加锁。
            # 旧实例不主动 dispose：其他消费者可能仍持有其引用并正在使用旧
            # 引擎（dispose 会让其会话立即失效）；旧引擎已在各自初始化时注册
            # atexit 清理钩子，进程退出时统一回收。
            cls._instance = candidate
            return candidate

        return instance

    def __init__(self, db_url: Optional[str] = None):
        """
        初始化数据库管理器

        Args:
            db_url: 数据库连接 URL（可选，默认从配置读取）
        """
        if getattr(self, '_initialized', False):
            # 已完成初始化（含 __new__ 中刚完成候选绑定并发布的新实例）：
            # 不重复执行初始化流程。
            return
        self._initialize_database(db_url)

    def _initialize_database(self, db_url: Optional[str], *, is_candidate: bool = False) -> None:
        """执行完整初始化流程：建引擎、建 Session 工厂、建表与迁移。

        Args:
            db_url: 数据库连接 URL（None 时从配置读取）
            is_candidate: True 表示这是尚未发布的候选实例——失败时仅清理
                自身，绝不清空类级单例（是否发布由 __new__ 决定）。
        """
        created_engine = None

        try:
            config = get_config()
            if db_url is None:
                db_url = config.get_db_url()

            self._db_url = db_url
            self._runtime_instance_id = uuid.uuid4().hex
            self._database_fingerprint: Optional[str] = None
            self._sqlite_wal_enabled = config.sqlite_wal_enabled
            self._sqlite_busy_timeout_ms = config.sqlite_busy_timeout_ms
            self._sqlite_write_retry_max = config.sqlite_write_retry_max
            self._sqlite_write_retry_base_delay = config.sqlite_write_retry_base_delay

            engine_kwargs = {
                "echo": False,
                "pool_pre_ping": True,
            }
            if str(db_url).startswith("sqlite:") and self._sqlite_busy_timeout_ms > 0:
                engine_kwargs["connect_args"] = {
                    "timeout": self._sqlite_busy_timeout_ms / 1000,
                }

            # 创建数据库引擎
            created_engine = create_engine(
                db_url,
                **engine_kwargs,
            )
            self._engine = created_engine
            self._is_sqlite_engine = self._engine.url.get_backend_name() == 'sqlite'
            self._sqlite_file_db = self._is_sqlite_engine and self._is_file_sqlite_database()
            self._install_sqlite_pragma_handler()

            # 创建 Session 工厂
            self._SessionLocal = sessionmaker(
                bind=self._engine,
                autocommit=False,
                autoflush=False,
            )

            # 创建所有表
            Base.metadata.create_all(self._engine)
            self._ensure_llm_usage_telemetry_columns()
            self._ensure_decision_signal_profile_schema()
            self._ensure_backtest_result_eval_date_columns()
            self._ensure_stock_daily_canonical_id()
            self._ensure_stock_daily_provenance_columns()
            self._ensure_portfolio_cash_source_uid()
            self._ensure_intelligence_item_scope_values()
            self._ensure_schema_migration_record()
            self._ensure_intelligence_items_unique_index()
            self._ensure_chat_session_schema()
            self._ensure_database_instance_meta_schema()
            self._ensure_database_instance_identity()

            self._initialized = True
            logger.info(f"Database initialization completed: {db_url}")

            # 注册退出钩子，确保程序退出时关闭数据库连接
            atexit.register(DatabaseManager._cleanup_engine, self._engine)
        except Exception:
            self._initialized = False
            try:
                if created_engine is not None:
                    created_engine.dispose()
            except Exception as cleanup_exc:
                logger.warning(
                    "Engine cleanup after database initialization failure also failed: %s",
                    cleanup_exc,
                )
            self._engine = None
            self._SessionLocal = None
            self._database_fingerprint = None
            if not is_candidate:
                # 冷启动失败：沿用既有语义清空类级单例，下次调用重新构建。
                self.__class__._instance = None
            # 候选实例失败：仅丢弃候选自身；类级单例与已发布的健康实例
            # 保持原样（是否发布由 __new__ 决定）。
            raise

    def _compute_storage_target_hash(self) -> str:
        """Return an opaque hash identifying the logical storage target (invariant across atomic file replacement)."""
        if self._is_sqlite_engine:
            if self._sqlite_file_db:
                db_file = (self._engine.url.database or "").strip()
                real_path = os.path.normcase(os.path.realpath(db_file))
                raw = f"sqlite-file:{real_path}"
            else:
                raw = f"sqlite-memory:{self._runtime_instance_id}"
        else:
            url = self._engine.url
            raw = (
                f"db-url:{url.drivername}://{url.username or ''}@"
                f"{url.host or ''}:{url.port or ''}/{url.database or ''}"
            )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _iso_or_str(value: Any) -> Optional[str]:
        if value is None:
            return None
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    @classmethod
    def _compute_portfolio_ledger_digest(cls, session: Session) -> str:
        """Compute a deterministic SHA-256 digest of portfolio ledger state."""
        hasher = hashlib.sha256()

        account_rows = session.execute(
            select(
                PortfolioAccount.id,
                PortfolioAccount.owner_id,
                PortfolioAccount.market,
                PortfolioAccount.base_currency,
                PortfolioAccount.is_active,
                PortfolioAccount.created_at,
            ).order_by(PortfolioAccount.id.asc())
        ).all()
        hasher.update(b"accounts:")
        for acc in account_rows:
            payload = json.dumps(
                [
                    int(acc[0]),
                    acc[1],
                    acc[2],
                    acc[3],
                    bool(acc[4]),
                    cls._iso_or_str(acc[5]),
                ],
                separators=(",", ":"),
                ensure_ascii=False,
            )
            hasher.update(payload.encode("utf-8"))
            hasher.update(b"\n")

        trade_rows = session.execute(
            select(
                PortfolioTrade.id,
                PortfolioTrade.account_id,
                PortfolioTrade.trade_uid,
                PortfolioTrade.symbol,
                PortfolioTrade.market,
                PortfolioTrade.currency,
                PortfolioTrade.trade_date,
                PortfolioTrade.side,
                PortfolioTrade.quantity,
                PortfolioTrade.price,
                PortfolioTrade.fee,
                PortfolioTrade.tax,
                PortfolioTrade.note,
                PortfolioTrade.dedup_hash,
                PortfolioTrade.created_at,
            ).order_by(PortfolioTrade.id.asc())
        ).all()
        hasher.update(b"trades:")
        for tr in trade_rows:
            payload = json.dumps(
                [
                    int(tr[0]),
                    int(tr[1]),
                    tr[2],
                    tr[3],
                    tr[4],
                    tr[5],
                    cls._iso_or_str(tr[6]),
                    tr[7],
                    repr(float(tr[8])),
                    repr(float(tr[9])),
                    repr(float(tr[10] or 0.0)),
                    repr(float(tr[11] or 0.0)),
                    tr[12],
                    tr[13],
                    cls._iso_or_str(tr[14]),
                ],
                separators=(",", ":"),
                ensure_ascii=False,
            )
            hasher.update(payload.encode("utf-8"))
            hasher.update(b"\n")

        cash_rows = session.execute(
            select(
                PortfolioCashLedger.id,
                PortfolioCashLedger.account_id,
                PortfolioCashLedger.event_date,
                PortfolioCashLedger.direction,
                PortfolioCashLedger.amount,
                PortfolioCashLedger.currency,
                PortfolioCashLedger.note,
                PortfolioCashLedger.source_uid,
                PortfolioCashLedger.created_at,
            ).order_by(PortfolioCashLedger.id.asc())
        ).all()
        hasher.update(b"cash:")
        for ca in cash_rows:
            payload = json.dumps(
                [
                    int(ca[0]),
                    int(ca[1]),
                    cls._iso_or_str(ca[2]),
                    ca[3],
                    repr(float(ca[4])),
                    ca[5],
                    ca[6],
                    ca[7],
                    cls._iso_or_str(ca[8]),
                ],
                separators=(",", ":"),
                ensure_ascii=False,
            )
            hasher.update(payload.encode("utf-8"))
            hasher.update(b"\n")

        corp_rows = session.execute(
            select(
                PortfolioCorporateAction.id,
                PortfolioCorporateAction.account_id,
                PortfolioCorporateAction.symbol,
                PortfolioCorporateAction.market,
                PortfolioCorporateAction.currency,
                PortfolioCorporateAction.effective_date,
                PortfolioCorporateAction.action_type,
                PortfolioCorporateAction.cash_dividend_per_share,
                PortfolioCorporateAction.split_ratio,
                PortfolioCorporateAction.note,
                PortfolioCorporateAction.created_at,
            ).order_by(PortfolioCorporateAction.id.asc())
        ).all()
        hasher.update(b"corp:")
        for co in corp_rows:
            payload = json.dumps(
                [
                    int(co[0]),
                    int(co[1]),
                    co[2],
                    co[3],
                    co[4],
                    cls._iso_or_str(co[5]),
                    co[6],
                    repr(float(co[7])) if co[7] is not None else None,
                    repr(float(co[8])) if co[8] is not None else None,
                    co[9],
                    cls._iso_or_str(co[10]),
                ],
                separators=(",", ":"),
                ensure_ascii=False,
            )
            hasher.update(payload.encode("utf-8"))
            hasher.update(b"\n")

        return hasher.hexdigest()

    @staticmethod
    def _format_ledger_scope(instance_id: str, target_hash: str, ledger_digest: str) -> str:
        return hashlib.sha256(
            f"{instance_id}:{target_hash}:{ledger_digest}".encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _parse_previous_scopes(raw_json: Optional[str]) -> List[str]:
        if not raw_json:
            return []
        try:
            parsed = json.loads(raw_json)
        except Exception:
            return []
        if not isinstance(parsed, list):
            return []
        cleaned: List[str] = []
        for item in parsed:
            if isinstance(item, str):
                token = item.strip()
                if token and (not cleaned or cleaned[-1] != token):
                    cleaned.append(token)
        return cleaned[-MAX_TRACKED_PREVIOUS_LEDGER_SCOPES:]

    def _ensure_database_instance_meta_schema(self) -> None:
        """Self-healing migration adding ledger_digest and previous_scopes_json columns."""
        if not self._is_sqlite_engine:
            return
        inspector = inspect(self._engine)
        if not inspector.has_table(DatabaseInstanceMeta.__tablename__):
            return
        existing = {
            column["name"]
            for column in inspector.get_columns(DatabaseInstanceMeta.__tablename__)
        }
        column_ddl = (
            ("ledger_digest", "VARCHAR(64)"),
            ("previous_scopes_json", "TEXT"),
        )
        for col_name, col_type in column_ddl:
            if col_name in existing:
                continue
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {DatabaseInstanceMeta.__tablename__} "
                        f"ADD COLUMN {col_name} {col_type}"
                    )
            except OperationalError as exc:
                if not self._is_sqlite_duplicate_column_error(exc, col_name):
                    raise

    @staticmethod
    def _sqlite_ledger_revision(session: Session) -> Optional[str]:
        """Trust a revision only with intact tracking triggers and its physical row marker."""
        connection = session.connection()
        schema = dict(connection.exec_driver_sql(
            "SELECT name, sql FROM sqlite_master WHERE name = 'portfolio_ledger_revision' "
            "OR (type = 'trigger' AND name GLOB 'dsa_ledger_*')"
        ).all())
        if "portfolio_ledger_revision" not in schema or any(
            schema.get(name) != ddl for name, ddl in _SQLITE_LEDGER_TRIGGERS.items()
        ):
            return None
        # SQLite backup() preserves rowids. iterdump() copies only declared
        # columns and recreates triggers *after* loading potentially edited rows.
        return connection.exec_driver_sql(
            "SELECT token FROM portfolio_ledger_revision WHERE id = 1 AND rowid = -1"
        ).scalar()

    def _rebuild_sqlite_ledger_revision(self, session: Session) -> str:
        """Rebuild the derived tracker once inside the caller's BEGIN IMMEDIATE."""
        digest = self._compute_portfolio_ledger_digest(session)
        connection = session.connection()
        for name in _SQLITE_LEDGER_TRIGGERS:
            connection.exec_driver_sql(f"DROP TRIGGER IF EXISTS {name}")
        # INT (not INTEGER) keeps the key independent of SQLite's hidden rowid.
        # Rebuild the single-row cache to upgrade old INTEGER PRIMARY KEY tables.
        # A tool that renumbers rowids simply forces another full check.
        connection.exec_driver_sql("DROP TABLE IF EXISTS portfolio_ledger_revision")
        connection.exec_driver_sql(
            "CREATE TABLE portfolio_ledger_revision "
            "(id INT NOT NULL PRIMARY KEY CHECK(id = 1), token TEXT NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO portfolio_ledger_revision (rowid, id, token) VALUES (-1, 1, ?)", (digest,)
        )
        for ddl in _SQLITE_LEDGER_TRIGGERS.values():
            connection.exec_driver_sql(ddl)
        return digest

    def _portfolio_ledger_revision(self, session: Session, *, repair: bool = False) -> str:
        """Use the transactional revision on SQLite, with the original full check as fallback."""
        if self._is_sqlite_engine:
            token = self._sqlite_ledger_revision(session)
            if token:
                return token
            if repair:
                return self._rebuild_sqlite_ledger_revision(session)
        return self._compute_portfolio_ledger_digest(session)

    def begin_portfolio_ledger_mutation_in_session(
        self, session: Session
    ) -> Tuple[Optional[str], List[str], str]:
        """Verify pre-mutation ledger lineage inside an active write transaction."""
        target_hash = self._compute_storage_target_hash()
        pre_digest = self._portfolio_ledger_revision(session, repair=True)
        row = session.get(DatabaseInstanceMeta, DATABASE_INSTANCE_META_PRIMARY_KEY)
        if (
            row is not None
            and row.instance_id
            and row.bound_target_hash == target_hash
            and row.ledger_digest == pre_digest
        ):
            prior_scope = self._format_ledger_scope(row.instance_id, target_hash, pre_digest)
            ancestors = self._parse_previous_scopes(row.previous_scopes_json)
            return prior_scope, ancestors, pre_digest
        return None, [], pre_digest

    def finish_portfolio_ledger_mutation_in_session(
        self,
        session: Session,
        pre_state: Tuple[Optional[str], List[str], str],
    ) -> str:
        """Advance or rotate ledger lineage after portfolio rows are flushed in session."""
        prior_scope, ancestors, pre_digest = pre_state
        target_hash = self._compute_storage_target_hash()
        post_digest = self._portfolio_ledger_revision(session)
        row = session.get(DatabaseInstanceMeta, DATABASE_INSTANCE_META_PRIMARY_KEY)

        if prior_scope is None or row is None:
            new_id = uuid.uuid4().hex
            if row is None:
                session.add(
                    DatabaseInstanceMeta(
                        meta_key=DATABASE_INSTANCE_META_PRIMARY_KEY,
                        instance_id=new_id,
                        bound_target_hash=target_hash,
                        ledger_digest=post_digest,
                        previous_scopes_json="[]",
                    )
                )
            else:
                row.instance_id = new_id
                row.bound_target_hash = target_hash
                row.ledger_digest = post_digest
                row.previous_scopes_json = "[]"
                row.updated_at = datetime.now()
            self._database_fingerprint = self._format_ledger_scope(new_id, target_hash, post_digest)
            return self._database_fingerprint

        if post_digest == pre_digest:
            self._database_fingerprint = prior_scope
            return self._database_fingerprint

        next_ancestors = [item for item in ancestors if item != prior_scope]
        next_ancestors.append(prior_scope)
        next_ancestors = next_ancestors[-MAX_TRACKED_PREVIOUS_LEDGER_SCOPES:]
        new_id = uuid.uuid4().hex
        row.instance_id = new_id
        row.bound_target_hash = target_hash
        row.ledger_digest = post_digest
        row.previous_scopes_json = json.dumps(next_ancestors, separators=(",", ":"))
        row.updated_at = datetime.now()
        self._database_fingerprint = self._format_ledger_scope(new_id, target_hash, post_digest)
        return self._database_fingerprint

    def get_ledger_scope_info(self) -> Tuple[str, List[str]]:
        """Return (current_ledger_scope, verified_ancestor_scopes) for live ledger state."""
        target_hash = self._compute_storage_target_hash()

        with self._SessionLocal() as read_session:
            if self._is_sqlite_engine:
                # The token and metadata must come from one consistent SQLite snapshot.
                read_session.connection().exec_driver_sql("BEGIN")
                # Defer a missing or untrusted tracker to the writer transaction below.
                actual_digest = self._sqlite_ledger_revision(read_session)
            else:
                actual_digest = self._portfolio_ledger_revision(read_session)
            row = read_session.get(DatabaseInstanceMeta, DATABASE_INSTANCE_META_PRIMARY_KEY)
            if (
                actual_digest
                and row is not None
                and row.instance_id
                and row.bound_target_hash == target_hash
                and row.ledger_digest == actual_digest
            ):
                current_scope = self._format_ledger_scope(
                    row.instance_id, target_hash, actual_digest
                )
                ancestors = self._parse_previous_scopes(row.previous_scopes_json)
                self._database_fingerprint = current_scope
                return current_scope, ancestors

        instance_id: Optional[str] = None
        actual_digest = ""
        ancestors: List[str] = []
        session = self._SessionLocal()
        try:
            if self._is_sqlite_engine:
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            actual_digest = self._portfolio_ledger_revision(session, repair=True)
            row = session.get(DatabaseInstanceMeta, DATABASE_INSTANCE_META_PRIMARY_KEY)
            if row is None:
                new_id = uuid.uuid4().hex
                session.add(
                    DatabaseInstanceMeta(
                        meta_key=DATABASE_INSTANCE_META_PRIMARY_KEY,
                        instance_id=new_id,
                        bound_target_hash=target_hash,
                        ledger_digest=actual_digest,
                        previous_scopes_json="[]",
                    )
                )
                session.commit()
                instance_id = new_id
                ancestors = []
            elif (
                not row.instance_id
                or row.bound_target_hash != target_hash
                or row.ledger_digest != actual_digest
            ):
                new_id = uuid.uuid4().hex
                row.instance_id = new_id
                row.bound_target_hash = target_hash
                row.ledger_digest = actual_digest
                row.previous_scopes_json = "[]"
                row.updated_at = datetime.now()
                session.commit()
                instance_id = new_id
                ancestors = []
            else:
                instance_id = row.instance_id
                ancestors = self._parse_previous_scopes(row.previous_scopes_json)
                # The metadata can already match a freshly repaired tracker.
                session.commit()
        except IntegrityError:
            session.rollback()
            with self._SessionLocal() as verify_session:
                actual_digest = self._portfolio_ledger_revision(verify_session)
                existing = verify_session.get(
                    DatabaseInstanceMeta, DATABASE_INSTANCE_META_PRIMARY_KEY
                )
                if (
                    existing is not None
                    and existing.instance_id
                    and existing.bound_target_hash == target_hash
                    and existing.ledger_digest == actual_digest
                ):
                    instance_id = existing.instance_id
                    ancestors = self._parse_previous_scopes(existing.previous_scopes_json)
                else:
                    instance_id = self._runtime_instance_id
                    ancestors = []
        except OperationalError as exc:
            session.rollback()
            logger.warning(
                "Could not persist database instance identity; falling back to runtime fingerprint: %s",
                exc,
            )
            if not actual_digest:
                with self._SessionLocal() as ro_session:
                    actual_digest = self._portfolio_ledger_revision(ro_session)
            instance_id = self._runtime_instance_id
            ancestors = []
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        current_scope = self._format_ledger_scope(instance_id, target_hash, actual_digest)
        self._database_fingerprint = current_scope
        return current_scope, ancestors

    def _ensure_database_instance_identity(self) -> str:
        """Ensure a stable per-database fingerprint that rotates when cloned or externally diverged."""
        scope, _ = self.get_ledger_scope_info()
        return scope

    def get_database_fingerprint(self) -> str:
        """Return an opaque per-database identity fingerprint for client scope binding."""
        scope, _ = self.get_ledger_scope_info()
        return scope

    def _ensure_schema_migration_record(
        self,
        version: str = CURRENT_SCHEMA_VERSION,
        description: str = "Baseline schema created through SQLAlchemy metadata.create_all",
    ) -> None:
        session = self._SessionLocal()
        values = {
            "version": version,
            "description": description,
        }
        try:
            if self._is_sqlite_engine:
                statement = sqlite_insert(DatabaseSchemaMigration).values(**values)
                statement = statement.on_conflict_do_nothing(index_elements=["version"])
                session.execute(statement)
            else:
                session.execute(DatabaseSchemaMigration.__table__.insert().values(**values))
            session.commit()
        except IntegrityError:
            session.rollback()
            with self._SessionLocal() as verify_session:
                existing = verify_session.get(DatabaseSchemaMigration, version)
            if existing is None:
                raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def _ensure_chat_session_schema(self) -> None:
        """Additive Chat state migration; old writers may omit every new column."""
        if self._is_sqlite_engine:
            column_sql = {
                "active_stock_code": "VARCHAR(32)",
                "active_stock_canonical_id": "VARCHAR(32)",
                "active_stock_asset_type": "VARCHAR(16)",
                "active_stock_name": "VARCHAR(255)",
                "active_stock_source_message_id": "INTEGER",
                "active_stock_updated_at": "DATETIME",
                "state_version": "INTEGER NOT NULL DEFAULT 0",
                "session_generation": "VARCHAR(36)",
                "last_accepted_user_message_id": "INTEGER",
            }
            existing = {
                column["name"] for column in inspect(self._engine).get_columns(
                    ConversationSessionState.__tablename__
                )
            }
            for name, sql_type in column_sql.items():
                if name in existing:
                    continue
                for attempt in range(self._sqlite_write_retry_max + 1):
                    try:
                        with self._engine.begin() as connection:
                            connection.exec_driver_sql(
                                f"ALTER TABLE conversation_session_states ADD COLUMN {name} {sql_type}"
                            )
                        break
                    except OperationalError as exc:
                        if self._is_sqlite_duplicate_column_error(exc, name):
                            break
                        if self._is_sqlite_locked_error(exc) and attempt < self._sqlite_write_retry_max:
                            time.sleep(self._sqlite_write_retry_base_delay * (2 ** attempt))
                            continue
                        raise
            version_column = next(
                column for column in inspect(self._engine).get_columns(
                    ConversationSessionState.__tablename__
                ) if column["name"] == "state_version"
            )
            if version_column["nullable"] or str(version_column["default"]).strip("'\"()") != "0":
                raise RuntimeError("Chat state_version requires database NOT NULL DEFAULT 0")

        # Initialization precedes get_session() availability. Identity metadata
        # uses its own short transaction, never an accepted turn or a model call.
        for attempt in range(self._sqlite_write_retry_max + 1):
            session = self._SessionLocal()
            try:
                if self._is_sqlite_engine:
                    session.connection().exec_driver_sql("BEGIN IMMEDIATE")
                states = {row.session_id: row for row in session.execute(
                    select(ConversationSessionState)
                ).scalars()}
                visible_ids = session.execute(select(ConversationMessage.session_id).where(
                    ConversationMessage.role.in_(["user", "assistant"])
                ).distinct()).scalars().all()
                for session_id in visible_ids:
                    if session_id not in states:
                        state = ConversationSessionState(
                            session_id=session_id, selected_skill_ids_json="null",
                            session_generation=str(uuid.uuid4()),
                        )
                        session.add(state)
                        states[session_id] = state
                for state in states.values():
                    if state.session_generation is None:
                        session.execute(ConversationSessionState.__table__.update().where(
                            ConversationSessionState.session_id == state.session_id
                        ).values(session_generation=str(uuid.uuid4()),
                                 updated_at=ConversationSessionState.updated_at))
                session.commit()
                break
            except OperationalError as exc:
                session.rollback()
                if self._is_sqlite_engine and self._is_sqlite_locked_error(exc) and attempt < self._sqlite_write_retry_max:
                    time.sleep(self._sqlite_write_retry_base_delay * (2 ** attempt))
                    continue
                raise
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        self._ensure_schema_migration_record(
            CHAT_STATE_SCHEMA_VERSION,
            "Additive Chat identity, acceptance version and active-stock state",
        )

    def _ensure_decision_signal_profile_schema(self) -> None:
        """Add and backfill nullable decision_profile for existing SQLite DBs."""

        if not self._is_sqlite_engine:
            return
        inspector = inspect(self._engine)
        if not inspector.has_table(DecisionSignalRecord.__tablename__):
            return

        try:
            existing = {
                column["name"]
                for column in inspector.get_columns(DecisionSignalRecord.__tablename__)
            }
        except Exception as exc:
            logger.error(
                "[DecisionSignal] failed to inspect decision_profile column; "
                "profile migration cannot continue safely: %s",
                exc,
            )
            raise

        if "decision_profile" not in existing:
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {DecisionSignalRecord.__tablename__} "
                        "ADD COLUMN decision_profile VARCHAR(16)"
                    )
            except OperationalError as exc:
                if not self._is_sqlite_duplicate_column_error(exc, "decision_profile"):
                    raise

        self._ensure_decision_signal_profile_indexes()
        self._backfill_decision_signal_profile_from_metadata()

    def _ensure_decision_signal_profile_indexes(self) -> None:
        """Create profile-aware indexes without dropping legacy indexes."""

        expected_indexes = {
            "ix_decision_signals_decision_profile": ["decision_profile"],
            "ix_decision_signal_market_stock_profile_created": [
                "market", "stock_code", "decision_profile", "created_at",
            ],
            "ix_decision_signal_report_type_market_stock_profile_action_horizon_phase": [
                "source_report_id", "source_type", "market", "stock_code",
                "decision_profile", "action", "horizon", "market_phase",
            ],
            "ix_decision_signal_trace_type_market_stock_profile_action_horizon_phase": [
                "trace_id", "source_type", "market", "stock_code",
                "decision_profile", "action", "horizon", "market_phase",
            ],
        }
        with self._engine.begin() as connection:
            for index_name, columns in expected_indexes.items():
                connection.exec_driver_sql(
                    f"CREATE INDEX IF NOT EXISTS {index_name} "
                    f"ON decision_signals ({', '.join(columns)})"
                )

        actual_indexes = {
            index["name"]: index["column_names"]
            for index in inspect(self._engine).get_indexes(
                DecisionSignalRecord.__tablename__
            )
        }
        for index_name, expected_columns in expected_indexes.items():
            if actual_indexes.get(index_name) != expected_columns:
                raise RuntimeError(
                    "decision_profile index verification failed: "
                    f"index={index_name} expected={expected_columns} "
                    f"actual={actual_indexes.get(index_name)}"
                )

    def _backfill_decision_signal_profile_from_metadata(self) -> None:
        stats = {
            "candidate_count": 0,
            "backfilled_count": 0,
            "guard_skipped_count": 0,
            "missing_metadata_count": 0,
            "missing_profile_count": 0,
            "invalid_json_count": 0,
            "non_object_count": 0,
            "invalid_profile_count": 0,
            "skipped_existing_profile_count": 0,
        }
        with self._engine.begin() as connection:
            stats["skipped_existing_profile_count"] = connection.execute(
                text(
                    "SELECT COUNT(*) FROM decision_signals "
                    "WHERE decision_profile IS NOT NULL"
                )
            ).scalar_one()
            candidate_rows = [
                (row["id"], row["metadata_json"])
                for row in connection.execute(
                    text(
                        "SELECT id, metadata_json FROM decision_signals "
                        "WHERE decision_profile IS NULL ORDER BY id"
                    )
                ).mappings()
            ]
            stats["candidate_count"] = len(candidate_rows)

            for signal_id, metadata_json in candidate_rows:
                if metadata_json is None:
                    stats["missing_metadata_count"] += 1
                    continue
                try:
                    metadata = json.loads(metadata_json)
                except (TypeError, ValueError, RecursionError):
                    stats["invalid_json_count"] += 1
                    continue
                if not isinstance(metadata, dict):
                    stats["non_object_count"] += 1
                    continue

                raw_profile = metadata.get("decision_profile")
                if raw_profile is None or (
                    isinstance(raw_profile, str) and not raw_profile.strip()
                ):
                    stats["missing_profile_count"] += 1
                    continue
                profile = extract_legacy_decision_profile(metadata)
                if profile is None:
                    stats["invalid_profile_count"] += 1
                    continue

                result = connection.execute(
                    text(
                        "UPDATE decision_signals "
                        "SET decision_profile = :decision_profile "
                        "WHERE id = :signal_id AND decision_profile IS NULL"
                    ),
                    {"decision_profile": profile, "signal_id": signal_id},
                )
                if result.rowcount == 1:
                    stats["backfilled_count"] += 1
                elif result.rowcount == 0:
                    stats["guard_skipped_count"] += 1
                else:
                    raise RuntimeError(
                        "decision_profile backfill updated an unexpected number "
                        f"of rows for signal_id={signal_id}: {result.rowcount}"
                    )

            classified_count = sum(
                stats[key]
                for key in (
                    "backfilled_count",
                    "guard_skipped_count",
                    "missing_metadata_count",
                    "missing_profile_count",
                    "invalid_json_count",
                    "non_object_count",
                    "invalid_profile_count",
                )
            )
            if classified_count != stats["candidate_count"]:
                raise RuntimeError(
                    "decision_profile migration stats did not classify every "
                    f"candidate: candidates={stats['candidate_count']} "
                    f"classified={classified_count}"
                )
        logger.info(
            "[DecisionSignal] decision_profile migration stats: "
            "candidate_count=%s backfilled_count=%s guard_skipped_count=%s "
            "missing_metadata_count=%s missing_profile_count=%s "
            "invalid_json_count=%s non_object_count=%s invalid_profile_count=%s "
            "skipped_existing_profile_count=%s",
            stats["candidate_count"],
            stats["backfilled_count"],
            stats["guard_skipped_count"],
            stats["missing_metadata_count"],
            stats["missing_profile_count"],
            stats["invalid_json_count"],
            stats["non_object_count"],
            stats["invalid_profile_count"],
            stats["skipped_existing_profile_count"],
        )

    def _ensure_portfolio_cash_source_uid(self) -> None:
        """Self-healing migration: add ``source_uid`` to portfolio_cash_ledger.

        Enables idempotent broker-sync imports (e.g. IBKR Flex deposits) by
        carrying the broker's stable transaction id on cash events, mirroring
        the existing ``trade_uid`` dedup on trades. A partial UNIQUE index on
        ``(account_id, source_uid)`` makes the dedup atomic, so concurrent syncs
        cannot double-record the same deposit.
        """
        if not self._is_sqlite_engine:
            return
        try:
            existing = {
                column["name"]
                for column in inspect(self._engine).get_columns(
                    PortfolioCashLedger.__tablename__
                )
            }
        except Exception as exc:
            logger.error(
                "[PortfolioCashLedger] failed to inspect source_uid column; "
                "migration cannot continue safely: %s",
                exc,
            )
            raise
        if "source_uid" not in existing:
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {PortfolioCashLedger.__tablename__} "
                        "ADD COLUMN source_uid VARCHAR(128)"
                    )
            except OperationalError as exc:
                if not self._is_sqlite_duplicate_column_error(exc, "source_uid"):
                    raise

        # Replace the plain index with a partial UNIQUE index, so a concurrent
        # insert cannot pass the pre-insert existence check. Skip all DDL when
        # the correct unique index is already in place (the common case on every
        # later startup), and only rebuild an older non-unique index once.
        try:
            indexes = {
                index["name"]: index
                for index in inspect(self._engine).get_indexes(
                    PortfolioCashLedger.__tablename__
                )
            }
        except Exception as exc:
            logger.error(
                "[PortfolioCashLedger] failed to inspect source_uid index; "
                "migration cannot continue safely: %s",
                exc,
            )
            raise
        existing_index = indexes.get("ix_portfolio_cash_source_uid")
        if existing_index is not None and existing_index.get("unique"):
            return

        with self._engine.begin() as connection:
            connection.exec_driver_sql(
                "DROP INDEX IF EXISTS ix_portfolio_cash_source_uid"
            )
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_portfolio_cash_source_uid "
                f"ON {PortfolioCashLedger.__tablename__} (account_id, source_uid) "
                "WHERE source_uid IS NOT NULL"
            )

    def _ensure_stock_daily_canonical_id(self) -> None:
        """Self-healing migration: add + backfill the ``canonical_id`` column.

        Expand-Contract PR2 (issue #2207). Mirrors the
        ``_ensure_decision_signal_profile_schema`` 6-step pattern:

        1. SQLite-only (non-SQLite engines rely on ``Base.metadata.create_all``).
        2. inspect() whether the ``stock_daily`` table exists at all.
        3. inspect() whether the ``canonical_id`` column already exists (idempotent).
        4. ``ALTER TABLE ... ADD COLUMN canonical_id VARCHAR(32)`` (nullable —
           SQLite can't add NOT NULL/UNIQUE columns via ALTER).
         5. Backfill existing rows with ``_derive_canonical_id(code)`` in
            id-batched chunks (5000/batch), using ``WHERE canonical_id IS NULL``
            so re-runs are safe. ``_derive_canonical_id`` mirrors the parser
            contract: a bare code always derives the stock-path
            canonical_id (e.g. ``000300`` -> ``sz000300``), while only explicit
            index forms (``sh000300`` / ``930955.CSI``) derive an index
            canonical_id. Historical bare rows whose current canonical_id was
            mis-written as an index identity (e.g. ``sh000300``) are not fixed
            here — the idempotent ``_backfill_canonical_ids()`` repair corrects
            that bucket in a separate pass.
            Function-level lazy import keeps the storage layer free of a
            circular import on ``src.services.stock_list_parser``.
        6. Create a plain (non-unique) index ``ix_stock_daily_canonical_id`` so
           historical alias rows sharing one canonical_id + date can coexist (AC 9).

        The ``(code, date)`` unique constraint ``uix_code_date`` is untouched —
        read paths keep using the ``code`` column (AC 4).
        """

        if not self._is_sqlite_engine:
            return
        inspector = inspect(self._engine)
        if not inspector.has_table(StockDaily.__tablename__):
            return

        try:
            existing = {
                column["name"]
                for column in inspector.get_columns(StockDaily.__tablename__)
            }
        except Exception as exc:
            logger.error(
                "[StockDaily] failed to inspect canonical_id column; "
                "canonical_id migration cannot continue safely: %s",
                exc,
            )
            raise

        if "canonical_id" not in existing:
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {StockDaily.__tablename__} "
                        "ADD COLUMN canonical_id VARCHAR(32)"
                    )
            except OperationalError as exc:
                if not self._is_sqlite_duplicate_column_error(exc, "canonical_id"):
                    raise

        self._backfill_stock_daily_canonical_id()
        self._backfill_canonical_ids()
        self._ensure_stock_daily_canonical_id_index()

    def _ensure_stock_daily_provenance_columns(self) -> None:
        """Self-healing SQLite migration: add nullable provenance columns without rewriting legacy rows."""
        if not self._is_sqlite_engine:
            return
        inspector = inspect(self._engine)
        if not inspector.has_table(StockDaily.__tablename__):
            return

        try:
            existing = {
                column["name"]
                for column in inspector.get_columns(StockDaily.__tablename__)
            }
        except Exception as exc:
            logger.error(
                "[StockDaily] failed to inspect provenance columns; "
                "provenance migration cannot continue safely: %s",
                exc,
            )
            raise

        for col_name in ("volume_provenance", "ohlc_provenance"):
            if col_name in existing:
                continue
            try:
                with self._engine.begin() as connection:
                    connection.exec_driver_sql(
                        f"ALTER TABLE {StockDaily.__tablename__} "
                        f"ADD COLUMN {col_name} VARCHAR(16)"
                    )
            except OperationalError as exc:
                if not self._is_sqlite_duplicate_column_error(exc, col_name):
                    raise

    def _ensure_stock_daily_canonical_id_index(self) -> None:
        """Create the plain ``ix_stock_daily_canonical_id`` index (idempotent)."""

        with self._engine.begin() as connection:
            connection.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_stock_daily_canonical_id "
                f"ON {StockDaily.__tablename__} (canonical_id)"
            )

        try:
            actual_indexes = {
                index["name"]: index["column_names"]
                for index in inspect(self._engine).get_indexes(
                    StockDaily.__tablename__
                )
            }
        except Exception as exc:
            logger.error(
                "[StockDaily] failed to inspect canonical_id index; "
                "canonical_id migration cannot verify index safely: %s",
                exc,
            )
            raise
        if actual_indexes.get("ix_stock_daily_canonical_id") != ["canonical_id"]:
            raise RuntimeError(
                "canonical_id index verification failed: "
                f"index=ix_stock_daily_canonical_id "
                f"expected=['canonical_id'] "
                f"actual={actual_indexes.get('ix_stock_daily_canonical_id')}"
            )

    def _derive_canonical_id(self, code: str) -> Optional[str]:
        """Derive a Phase 1 ``canonical_id`` for ``code``.

        This method returns ``parse_analysis_target(code).canonical_id`` (or
        ``None``) and never reads ``matched_index.canonical_id`` to override
        the result. Bare codes always resolve to the stock-path canonical_id
        (e.g. bare ``000300`` -> ``sz000300``), while explicit index forms
        (``sh000300`` / ``930955.CSI``) resolve to their index canonical_id.
        This keeps the storage derivation consistent with the parser contract
        (bare = stock, explicit index = index).

        Lazy-imports ``parse_analysis_target`` inside the method (the parser
        module transitively touches the storage layer) and degrades to
        ``None`` on import failure or empty canonical_id so callers can
        persist NULL (D1) without raising.
        """
        try:
            from src.services.stock_list_parser import (
                ParseStatus,
                parse_analysis_target,
            )
        except Exception as exc:
            logger.warning(
                "_derive_canonical_id: cannot import parse_analysis_target "
                "for code=%r: %s — returning None",
                code, exc,
            )
            return None
        target = parse_analysis_target(code)
        if target.asset_type == ParseStatus.UNSUPPORTED:
            # An unsupported identity (e.g. an unregistered ``csi930956`` /
            # ``930956.CSI``) must not enter a persistent canonical bucket.
            # Return None so the caller persists NULL instead.
            return None
        return target.canonical_id or None

    def _backfill_stock_daily_canonical_id(self) -> None:
        """Backfill ``canonical_id`` for existing rows using the Phase 1 parser.

        Idempotent: only rows with ``canonical_id IS NULL`` are considered, and
        each UPDATE is guarded by the same null condition. Backfilled in
        id-ordered batches of 5000 so large legacy tables stay within SQLite's
        per-statement limits.

        The batch scan advances a monotonic ``id`` cursor (not "re-select NULL
        rows") so a row whose derivation fails can never trap this loop: it is
        skipped past in this run and naturally retried on next startup while
        its ``canonical_id`` is still NULL.

        Derivation follows the parser contract: a bare code that collides with
        an index identity (e.g. ``000300``) backfills to the stock-path
        canonical_id (``sz000300``); only explicit index forms
        (``sh000300`` / ``930955.CSI``) derive to an index canonical_id.
        """

        _BATCH_SIZE = 5000
        total_backfilled = 0
        total_skipped = 0
        last_id = 0

        while True:
            with self._engine.begin() as connection:
                rows = connection.execute(
                    text(
                        f"SELECT id, code FROM {StockDaily.__tablename__} "
                        "WHERE canonical_id IS NULL AND id > :last_id "
                        f"ORDER BY id LIMIT {_BATCH_SIZE}"
                    ),
                    {"last_id": last_id},
                ).fetchall()

            if not rows:
                break

            with self._engine.begin() as connection:
                for row_id, code in rows:
                    # Always advance the cursor — even when this row's
                    # derivation fails below — so the batch scan terminates.
                    last_id = row_id
                    derived = None
                    try:
                        derived = self._derive_canonical_id(code)
                    except Exception as exc:
                        # D1 decision: parser failure degrades to NULL rather
                        # than crashing the whole migration. The row keeps
                        # ``canonical_id IS NULL`` and will be retried on the
                        # next startup; we don't raise and don't re-loop here.
                        logger.warning(
                            "[StockDaily] canonical_id derivation failed for "
                            "code=%r (id=%s): %s — leaving NULL",
                            code, row_id, exc,
                        )
                        total_skipped += 1
                        continue

                    if not derived:
                        # Parser returned an empty canonical_id (None / '')
                        # without raising — nothing meaningful to write. Skip
                        # so the row is not falsely counted as backfilled and
                        # no empty string is persisted as a stable key.
                        total_skipped += 1
                        continue

                    result = connection.execute(
                        text(
                            f"UPDATE {StockDaily.__tablename__} "
                            "SET canonical_id = :canonical_id "
                            "WHERE id = :row_id AND canonical_id IS NULL"
                        ),
                        {"canonical_id": derived, "row_id": row_id},
                    )
                    if result.rowcount == 1:
                        total_backfilled += 1
                    elif result.rowcount == 0:
                        # Lost the race with a concurrent writer — safe to skip,
                        # the row is now non-null.
                        total_skipped += 1
                    else:
                        raise RuntimeError(
                            "canonical_id backfill updated an unexpected number "
                            f"of rows for id={row_id}: {result.rowcount}"
                        )

        logger.info(
            "[StockDaily] canonical_id backfill stats: backfilled_count=%s "
            "skipped_count=%s",
            total_backfilled,
            total_skipped,
        )

    def _backfill_canonical_ids(self) -> None:
        """Idempotent, batched repair of historical bare-code canonical_id buckets.

        The previous ``_derive_canonical_id`` behavior preferred
        ``matched_index.canonical_id``, so a bare six-digit code that collided
        with an index identity (e.g. ``000001`` / ``000016`` / ``000688`` /
        ``930955``) was written with the *index* canonical_id (``sh000001`` /
        ``csi930955``) instead of the stock-path canonical_id (``sz000001`` /
        ``bj930955``). This method repairs those rows.

        Only rows matching ALL of the following are touched:
          * ``code`` is a bare 6-digit numeric string (no explicit prefix/suffix)
          * current ``canonical_id`` is non-NULL and hits an active index identity
          * the parser's stock canonical_id differs from the current value

        Explicit ``sh``/``sz``/``csi`` prefix and ``.SH``/``.SZ``/``.CSI``
        suffix rows are never modified. The repair uses a monotonic ``id``
        cursor and a conditional UPDATE (guarded by the current value) so it is
        idempotent and safe under concurrent writers. When the registry is
        empty the repair is a no-op and logs a WARNING.
        """
        if not self._is_sqlite_engine:
            return
        if not inspect(self._engine).has_table(StockDaily.__tablename__):
            return

        try:
            from src.services.stock_list_parser import parse_analysis_target
            from src.data.stock_index_loader import _load_active_index_rows
        except Exception as exc:
            logger.warning(
                "[StockDaily] canonical_id repair cannot import parser/loader: %s — skipping",
                exc,
            )
            return

        active_rows = _load_active_index_rows()
        if not active_rows:
            logger.warning("[StockDaily] canonical_id repair skipped: index registry is empty")
            return

        # Build the set of active index canonical_ids to detect mis-bucketed rows.
        active_index_canonicals = {
            str(row[0]).strip() for row in active_rows if row and str(row[0]).strip()
        }
        if not active_index_canonicals:
            logger.warning("[StockDaily] canonical_id repair skipped: no active index canonicals")
            return

        _BATCH_SIZE = 5000
        total_repaired = 0
        total_skipped = 0
        last_id = 0

        # Only rows whose current canonical_id hits an active index identity are
        # candidates for repair. Push this filter into the SQL so repeated
        # startup repairs do not scan the full table.
        canonical_placeholders = ", ".join(f":c{i}" for i in range(len(active_index_canonicals)))
        canonical_params = {f"c{i}": c for i, c in enumerate(sorted(active_index_canonicals))}

        while True:
            with self._engine.begin() as connection:
                rows = connection.execute(
                    text(
                        f"SELECT id, code, canonical_id FROM {StockDaily.__tablename__} "
                        "WHERE id > :last_id "
                        f"AND canonical_id IN ({canonical_placeholders}) "
                        "AND length(code) = 6 "
                        "AND code NOT GLOB '*[^0-9]*' "
                        f"ORDER BY id LIMIT {_BATCH_SIZE}"
                    ),
                    {"last_id": last_id, **canonical_params},
                ).fetchall()

            if not rows:
                break

            with self._engine.begin() as connection:
                for row_id, code, current_canonical in rows:
                    last_id = row_id
                    code_str = str(code or "").strip()
                    current = str(current_canonical or "").strip()

                    # Only bare 6-digit numeric codes are candidates for repair.
                    if not (code_str.isdigit() and len(code_str) == 6):
                        total_skipped += 1
                        continue

                    try:
                        target = parse_analysis_target(code_str)
                    except Exception as exc:
                        logger.warning(
                            "[StockDaily] canonical_id repair derivation failed for "
                            "code=%r (id=%s): %s — skipping",
                            code_str, row_id, exc,
                        )
                        total_skipped += 1
                        continue

                    derived = target.canonical_id or None
                    if not derived or derived == current:
                        total_skipped += 1
                        continue

                    result = connection.execute(
                        text(
                            f"UPDATE {StockDaily.__tablename__} "
                            "SET canonical_id = :derived "
                            "WHERE id = :row_id AND canonical_id = :current"
                        ),
                        {"derived": derived, "row_id": row_id, "current": current},
                    )
                    if result.rowcount == 1:
                        total_repaired += 1
                    elif result.rowcount == 0:
                        # Lost the race with a concurrent writer — safe to skip.
                        total_skipped += 1
                    else:
                        raise RuntimeError(
                            "canonical_id repair updated an unexpected number "
                            f"of rows for id={row_id}: {result.rowcount}"
                        )

        logger.info(
            "[StockDaily] canonical_id repair stats: repaired_count=%s skipped_count=%s",
            total_repaired,
            total_skipped,
        )

    def _ensure_intelligence_items_unique_index(self) -> None:
        if not self._is_sqlite_engine:
            return

        if not inspect(self._engine).has_table("intelligence_items"):
            return

        try:
            unique_indexes = self._list_sqlite_unique_indexes("intelligence_items")
        except Exception as exc:
            logger.warning(
                "[Intelligence items] failed to inspect unique indexes; "
                "skip migration/repair: %s",
                exc,
            )
            return

        target_columns = ("source_id", "url", "scope_type", "scope_value", "market")
        has_target_index = any(tuple(cols) == target_columns for cols in unique_indexes)
        has_legacy_url_unique = any(tuple(cols) == ("url",) for cols in unique_indexes)

        if has_target_index:
            return
        if unique_indexes and not has_legacy_url_unique:
            # Table has other unique index shapes; avoid aggressive changes and add
            # the expected scoped uniqueness directly.
            self._ensure_intelligence_items_scoped_unique_index_once()
            return

        self._rebuild_intelligence_items_table()

    def _rebuild_intelligence_items_table(self) -> None:
        temporary_table = f"intelligence_items_recreate_tmp_{int(time.time() * 1_000_000_000)}"
        columns = [column.name for column in IntelligenceItem.__table__.columns]
        select_clause = ", ".join(f'"{column}"' for column in columns)
        scoped_index_columns = ", ".join(["source_id", "url", "scope_type", "scope_value", "market"])
        scoped_index_name = "uix_intel_item_scope"

        tmp_metadata = MetaData()
        tmp_table = Table(
            temporary_table,
            tmp_metadata,
            *(column.copy() for column in IntelligenceItem.__table__.columns),
        )
        logger.info("Rebuilding intelligence_items table to align composite uniqueness constraints.")
        with self._engine.begin() as connection:
            connection.execute(text(f'DROP TABLE IF EXISTS "{temporary_table}"'))
            tmp_table.create(connection)
            connection.execute(
                text(
                    f"INSERT INTO \"{temporary_table}\" ({select_clause}) "
                    f"SELECT {select_clause} FROM intelligence_items"
                )
            )
            connection.execute(text('DROP TABLE "intelligence_items"'))
            connection.execute(
                text(f'ALTER TABLE "{temporary_table}" RENAME TO intelligence_items')
            )
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {scoped_index_name} ON "
                    f"intelligence_items ({scoped_index_columns})"
                )
            )

    def _ensure_intelligence_items_scoped_unique_index_once(self) -> None:
        target_index_name = "uix_intel_item_scope"
        with self._engine.begin() as connection:
            rows = connection.execute(
                text("PRAGMA index_list(intelligence_items)")
            ).fetchall()
            for row in rows:
                if row[1] == target_index_name:
                    return
            index_columns = ", ".join(["source_id", "url", "scope_type", "scope_value", "market"])
            connection.execute(
                text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {target_index_name} ON "
                    f"intelligence_items ({index_columns})"
                )
            )

    def _list_sqlite_unique_indexes(self, table_name: str):
        with self._engine.connect() as connection:
            rows = connection.execute(
                text(f"PRAGMA index_list({table_name})")
            ).fetchall()
            unique_indexes = []
            for row in rows:
                # row: (seq, name, unique, origin, partial)
                if int(row[2]) != 1:
                    continue
                index_name = row[1]
                index_columns = []
                for index_info in connection.execute(
                    text(f"PRAGMA index_xinfo({index_name})")
                ).fetchall():
                    # index_xinfo: (seqno, cid, name, desc, coll, key, ... )
                    column_name = index_info[2]
                    if column_name is None:
                        continue
                    index_columns.append(column_name)
                unique_indexes.append(index_columns)
            return unique_indexes

    def _ensure_backtest_result_eval_date_columns(self) -> None:
        """Add nullable eval window dates to existing SQLite backtest tables."""
        if not self._is_sqlite_engine:
            return
        try:
            inspector = inspect(self._engine)
            if not inspector.has_table(BacktestResult.__tablename__):
                return
            existing = {
                column["name"]
                for column in inspector.get_columns(BacktestResult.__tablename__)
            }
        except Exception as exc:
            logger.warning(
                "[BacktestResult] failed to inspect eval date columns; "
                "skipping best-effort SQLite column backfill: %s",
                exc,
            )
            return

        max_retries = self._sqlite_write_retry_max
        for column in ("eval_start_date", "eval_end_date"):
            if column in existing:
                continue
            for attempt in range(max_retries + 1):
                try:
                    with self._engine.begin() as connection:
                        connection.exec_driver_sql(
                            f"ALTER TABLE {BacktestResult.__tablename__} "
                            f"ADD COLUMN {column} DATE"
                        )
                    existing.add(column)
                    break
                except OperationalError as exc:
                    if self._is_sqlite_duplicate_column_error(exc, column):
                        existing.add(column)
                        break
                    if self._is_sqlite_locked_error(exc) and attempt < max_retries:
                        delay = self._sqlite_write_retry_base_delay * (2 ** attempt)
                        logger.warning(
                            "[BacktestResult] SQLite eval date column backfill locked, "
                            "retrying: %s (%s/%s, %.2fs)",
                            column,
                            attempt + 1,
                            max_retries,
                            delay,
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise

    def _ensure_llm_usage_telemetry_columns(self) -> None:
        """Add nullable P0a usage telemetry columns to existing SQLite DBs."""
        if not self._is_sqlite_engine:
            return
        try:
            existing = {
                column["name"]
                for column in inspect(self._engine).get_columns(LLMUsage.__tablename__)
            }
        except Exception as exc:
            logger.warning(
                "[LLM usage] failed to inspect telemetry columns; "
                "skipping best-effort SQLite telemetry column backfill: %s",
                exc,
            )
            return

        max_retries = self._sqlite_write_retry_max
        for column, column_type in _LLM_USAGE_TELEMETRY_COLUMN_SQL.items():
            if column in existing:
                continue
            for attempt in range(max_retries + 1):
                try:
                    with self._engine.begin() as connection:
                        connection.exec_driver_sql(
                            f"ALTER TABLE {LLMUsage.__tablename__} "
                            f"ADD COLUMN {column} {column_type}"
                        )
                    existing.add(column)
                    break
                except OperationalError as exc:
                    if self._is_sqlite_duplicate_column_error(exc, column):
                        existing.add(column)
                        break
                    if self._is_sqlite_locked_error(exc) and attempt < max_retries:
                        delay = self._sqlite_write_retry_base_delay * (2 ** attempt)
                        logger.warning(
                            "[LLM usage] SQLite telemetry column backfill locked, "
                            "retrying: %s (%s/%s, %.2fs)",
                            column,
                            attempt + 1,
                            max_retries,
                            delay,
                        )
                        if delay > 0:
                            time.sleep(delay)
                        continue
                    raise

    def _ensure_intelligence_item_scope_values(self) -> None:
        """Backfill nullable intelligence item scopes so SQLite unique keys work."""
        if not self._is_sqlite_engine:
            return
        try:
            existing = {
                column["name"]
                for column in inspect(self._engine).get_columns(IntelligenceItem.__tablename__)
            }
        except Exception as exc:
            logger.warning("Intelligence pool scope_value backfill check failed; skipped: %s", exc)
            return
        if "scope_value" not in existing:
            return
        try:
            with self._engine.begin() as connection:
                connection.exec_driver_sql(
                    f"UPDATE {IntelligenceItem.__tablename__} "
                    "SET scope_value = ? "
                    "WHERE scope_value IS NULL OR scope_value = ''",
                    (INTELLIGENCE_ITEM_NULL_SCOPE_VALUE,),
                )
        except Exception as exc:
            logger.warning("Intelligence pool scope_value backfill failed; skipped: %s", exc)

    @classmethod
    def get_instance(cls) -> 'DatabaseManager':
        """获取单例实例"""
        with cls._init_lock:
            if cls._instance is None:
                cls()
            return cls._instance
    
    @classmethod
    def reset_instance(cls) -> None:
        """重置单例（用于测试）"""
        with cls._init_lock:
            if cls._instance is not None:
                if hasattr(cls._instance, '_engine') and cls._instance._engine is not None:
                    cls._instance._engine.dispose()
                cls._instance._initialized = False
                cls._instance = None

    @classmethod
    def _cleanup_engine(cls, engine) -> None:
        """
        清理数据库引擎（atexit 钩子）

        确保程序退出时关闭所有数据库连接，避免 ResourceWarning

        Args:
            engine: SQLAlchemy 引擎对象
        """
        try:
            if engine is not None:
                engine.dispose()
                logger.debug("Database engine disposed")
        except Exception as e:
            logger.warning(f"Error disposing database engine: {e}")

    def _install_sqlite_pragma_handler(self) -> None:
        """为 SQLite 连接安装竞争保护参数。"""
        if not self._is_sqlite_engine:
            return

        @event.listens_for(self._engine, "connect")
        def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"PRAGMA busy_timeout={int(self._sqlite_busy_timeout_ms)}")
                if self._sqlite_file_db and self._sqlite_wal_enabled:
                    cursor.execute("PRAGMA journal_mode=WAL")
            except Exception as exc:
                logger.warning("Failed to initialize SQLite PRAGMA: %s", exc)
            finally:
                cursor.close()

    def _is_file_sqlite_database(self) -> bool:
        database = (self._engine.url.database or "").strip()
        return bool(database) and database.lower() != ":memory:"

    def _run_write_transaction(
        self,
        operation_name: str,
        write_operation: Callable[[Session], T],
        *,
        is_cancelled: Optional[Callable[[], bool]] = None,
    ) -> T:
        max_retries = self._sqlite_write_retry_max if self._is_sqlite_engine else 0

        def check_cancelled() -> None:
            if is_cancelled is not None and is_cancelled():
                raise CancelledError(operation_name)

        for attempt in range(max_retries + 1):
            check_cancelled()
            session = self.get_session()
            try:
                if self._is_sqlite_engine:
                    # Acquire the SQLite writer lock before any reads inside
                    # `write_operation()` so pre-write existence checks and the
                    # later upsert share one consistent write window.
                    # For cancellable writes, also acquire any reader-blocked
                    # lock here so COMMIT cannot wait and publish stale data.
                    begin = "BEGIN EXCLUSIVE" if is_cancelled is not None else "BEGIN IMMEDIATE"
                    session.connection().exec_driver_sql(begin)
                check_cancelled()
                result = write_operation(session)
                if is_cancelled is not None:
                    session.flush()
                    check_cancelled()
                session.commit()
                return result
            except OperationalError as exc:
                session.rollback()
                check_cancelled()
                if (
                    self._is_sqlite_engine
                    and self._is_sqlite_locked_error(exc)
                    and attempt < max_retries
                ):
                    delay = self._sqlite_write_retry_base_delay * (2 ** attempt)
                    logger.warning(
                        "SQLite write lock conflict, retrying: %s (%s/%s, %.2fs)",
                        operation_name,
                        attempt + 1,
                        max_retries,
                        delay,
                    )
                    if delay > 0:
                        time.sleep(delay)
                    continue
                raise
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

    @staticmethod
    def _is_sqlite_locked_error(exc: OperationalError) -> bool:
        err_text = str(getattr(exc, "orig", exc)).lower()
        return any(
            token in err_text
            for token in (
                "database is locked",
                "database schema is locked",
                "database table is locked",
            )
        )

    @staticmethod
    def _is_sqlite_duplicate_column_error(exc: OperationalError, column: str) -> bool:
        err_text = str(getattr(exc, "orig", exc)).lower()
        return "duplicate column name" in err_text and column.lower() in err_text

    @staticmethod
    def _normalize_daily_date(value: Any) -> Any:
        if isinstance(value, str):
            return datetime.strptime(value, '%Y-%m-%d').date()
        if isinstance(value, pd.Timestamp):
            return value.date()
        if isinstance(value, datetime):
            return value.date()
        return value

    @staticmethod
    def _normalize_sql_value(value: Any) -> Any:
        if pd.isna(value) or (isinstance(value, float) and not math.isfinite(value)):
            return None
        return value
    
    def get_session(self) -> Session:
        """
        获取数据库 Session
        
        使用示例:
            with db.get_session() as session:
                # 执行查询
                session.commit()  # 如果需要
        """
        if not getattr(self, '_initialized', False) or not hasattr(self, '_SessionLocal'):
            raise RuntimeError(
                "DatabaseManager 未正确初始化。"
                "请确保通过 DatabaseManager.get_instance() 获取实例。"
            )
        session = self._SessionLocal()
        try:
            return session
        except Exception:
            session.close()
            raise

    @contextmanager
    def session_scope(self):
        """Provide a transactional scope around a series of operations."""
        session = self.get_session()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
    
    def has_today_data(self, code: str, target_date: Optional[date] = None) -> bool:
        """
        检查是否已有指定日期的数据
        
        用于断点续传逻辑：如果已有数据则跳过网络请求
        
        Args:
            code: 股票代码
            target_date: 目标日期（默认今天）
            
        Returns:
            是否存在数据
        """
        if target_date is None:
            target_date = date.today()
        # 注意：这里的 target_date 语义是“自然日”，而不是“最新交易日”。
        # 在周末/节假日/非交易日运行时，即使数据库已有最新交易日数据，这里也会返回 False。
        # 该行为目前保留（按需求不改逻辑）。
        
        with self.get_session() as session:
            result = session.execute(
                select(StockDaily).where(
                    and_(
                        StockDaily.code == code,
                        StockDaily.date == target_date
                    )
                )
            ).scalar_one_or_none()
            
            if result is None:
                return False
            from src.core.trading_calendar import was_cached_before_close
            return not was_cached_before_close(code, target_date, result.updated_at)

    def get_latest_data(
        self, 
        code: str, 
        days: int = 2
    ) -> List[StockDaily]:
        """
        获取最近 N 天的数据
        
        用于计算"相比昨日"的变化
        
        Args:
            code: 股票代码
            days: 获取天数
            
        Returns:
            StockDaily 对象列表（按日期降序）
        """
        with self.get_session() as session:
            results = session.execute(
                select(StockDaily)
                .where(StockDaily.code == code)
                .order_by(desc(StockDaily.date))
                .limit(days)
            ).scalars().all()
            
            return list(results)

    def save_news_intel(
        self,
        code: str,
        name: str,
        dimension: str,
        query: str,
        response: 'SearchResponse',
        query_context: Optional[Dict[str, str]] = None
    ) -> int:
        """
        保存新闻情报到数据库

        去重策略：
        - 优先按 URL 去重（唯一约束）
        - URL 缺失时按 title + source + published_date 进行软去重

        关联策略：
        - query_context 记录用户查询信息（平台、用户、会话、原始指令等）
        """
        if not response or not response.results:
            return 0

        saved_count = 0
        query_ctx = query_context or {}
        current_query_id = (query_ctx.get("query_id") or "").strip()

        def _write(session: Session) -> int:
            local_saved_count = 0

            for item in response.results:
                title = (item.title or '').strip()
                url = (item.url or '').strip()
                source = (item.source or '').strip()
                snippet = (item.snippet or '').strip()
                published_date = self._parse_published_date(item.published_date)

                if not title and not url:
                    continue

                url_key = url or self._build_fallback_url_key(
                    code=code,
                    title=title,
                    source=source,
                    published_date=published_date
                )

                existing = session.execute(
                    select(NewsIntel).where(NewsIntel.url == url_key)
                ).scalar_one_or_none()

                if existing:
                    existing.name = name or existing.name
                    existing.dimension = dimension or existing.dimension
                    existing.query = query or existing.query
                    existing.provider = response.provider or existing.provider
                    existing.snippet = snippet or existing.snippet
                    existing.source = source or existing.source
                    existing.published_date = published_date or existing.published_date
                    existing.fetched_at = datetime.now()

                    if query_context:
                        if not existing.query_id and current_query_id:
                            existing.query_id = current_query_id
                        existing.query_source = (
                            query_context.get("query_source") or existing.query_source
                        )
                        existing.requester_platform = (
                            query_context.get("requester_platform") or existing.requester_platform
                        )
                        existing.requester_user_id = (
                            query_context.get("requester_user_id") or existing.requester_user_id
                        )
                        existing.requester_user_name = (
                            query_context.get("requester_user_name") or existing.requester_user_name
                        )
                        existing.requester_chat_id = (
                            query_context.get("requester_chat_id") or existing.requester_chat_id
                        )
                        existing.requester_message_id = (
                            query_context.get("requester_message_id") or existing.requester_message_id
                        )
                        existing.requester_query = (
                            query_context.get("requester_query") or existing.requester_query
                        )
                    continue

                try:
                    with session.begin_nested():
                        record = NewsIntel(
                            code=code,
                            name=name,
                            dimension=dimension,
                            query=query,
                            provider=response.provider,
                            title=title,
                            snippet=snippet,
                            url=url_key,
                            source=source,
                            published_date=published_date,
                            fetched_at=datetime.now(),
                            query_id=current_query_id or None,
                            query_source=query_ctx.get("query_source"),
                            requester_platform=query_ctx.get("requester_platform"),
                            requester_user_id=query_ctx.get("requester_user_id"),
                            requester_user_name=query_ctx.get("requester_user_name"),
                            requester_chat_id=query_ctx.get("requester_chat_id"),
                            requester_message_id=query_ctx.get("requester_message_id"),
                            requester_query=query_ctx.get("requester_query"),
                        )
                        session.add(record)
                        session.flush()
                    local_saved_count += 1
                except IntegrityError:
                    logger.debug("Duplicate news intelligence (skipped): %s %s", code, url_key)

            return local_saved_count

        try:
            is_cancelled = None
            if TOOL_CANCEL_EVENT.get() is not None:
                is_cancelled = lambda: is_tool_cancellation_requested() or is_current_stock_cancelled()
            elif get_current_stock_cancellation() is not None:
                is_cancelled = is_current_stock_cancelled
            saved_count = self._run_write_transaction(
                f"save_news_intel[{code}]",
                _write,
                is_cancelled=is_cancelled,
            )
            logger.info(f"Saved news intelligence: {code}, added {saved_count} record(s)")
        except CancelledError:
            return 0
        except Exception as e:
            logger.error(f"Failed to save news intelligence: {e}")
            raise

        return saved_count

    def save_fundamental_snapshot(
        self,
        query_id: str,
        code: str,
        payload: Optional[Dict[str, Any]],
        source_chain: Optional[Any] = None,
        coverage: Optional[Any] = None,
    ) -> int:
        """
        保存基本面快照（P0 write-only）。失败不抛异常，返回写入条数 0/1。
        """
        if not query_id or not code or payload is None:
            return 0

        try:
            def _write(session: Session) -> int:
                session.add(
                    FundamentalSnapshot(
                        query_id=query_id,
                        code=code,
                        payload=self._safe_json_dumps(payload),
                        source_chain=self._safe_json_dumps(source_chain or []),
                        coverage=self._safe_json_dumps(coverage or {}),
                    )
                )
                return 1
            return self._run_write_transaction(
                f"save_fundamental_snapshot[{query_id}:{code}]",
                _write,
            )
        except Exception as e:
            logger.debug(
                "Fundamental snapshot write failed (fail-open): query_id=%s code=%s err=%s",
                query_id,
                code,
                e,
            )
            return 0

    def get_latest_fundamental_snapshot(
        self,
        query_id: str,
        code: str,
    ) -> Optional[Dict[str, Any]]:
        """
        获取指定 query_id + code 的最新基本面快照 payload。

        读取失败或不存在时返回 None（fail-open）。
        """
        if not query_id or not code:
            return None

        with self.get_session() as session:
            try:
                row = session.execute(
                    select(FundamentalSnapshot)
                    .where(
                        and_(
                            FundamentalSnapshot.query_id == query_id,
                            FundamentalSnapshot.code == code,
                        )
                    )
                    .order_by(desc(FundamentalSnapshot.created_at))
                    .limit(1)
                ).scalar_one_or_none()
            except Exception as e:
                logger.debug(
                    "Fundamental snapshot read failed (fail-open): query_id=%s code=%s err=%s",
                    query_id,
                    code,
                    e,
                )
                return None

            if row is None:
                return None
            try:
                payload = json.loads(row.payload or "{}")
                return payload if isinstance(payload, dict) else None
            except Exception:
                return None

    def save_screening_run(self, payload: Dict[str, Any]) -> int:
        """Persist one completed screening response without blocking screening on DB errors."""
        run_id = str(payload.get("run_id") or "").strip()
        if not run_id:
            return 0
        normalized_payload = dict(payload)
        warnings = self._screening_warning_values(normalized_payload)
        normalized_payload["warnings"] = warnings

        values = {
            "strategy": str(normalized_payload.get("strategy") or "").strip() or "unknown",
            "market": str(normalized_payload.get("market") or "").strip() or "cn",
            "snapshot_source": str(normalized_payload.get("snapshot_source") or "").strip() or None,
            "snapshot_count": self._optional_int(normalized_payload.get("snapshot_count")),
            "after_filter_count": self._optional_int(normalized_payload.get("after_filter_count")),
            "candidate_count": self._optional_int(normalized_payload.get("candidate_count")) or 0,
            "llm_ranked": self._optional_bool(normalized_payload.get("llm_ranked")),
            "daily_enriched": self._optional_bool(normalized_payload.get("daily_enriched")),
            "source_errors_json": self._safe_json_dumps(normalized_payload.get("source_errors") or []),
            "warnings_json": self._safe_json_dumps(warnings),
            "result_json": self._safe_json_dumps(normalized_payload),
        }

        try:
            def _write(session: Session) -> int:
                row = session.execute(
                    select(ScreeningRun).where(ScreeningRun.run_id == run_id)
                ).scalar_one_or_none()
                if row is None:
                    session.add(ScreeningRun(run_id=run_id, **values))
                else:
                    for key, value in values.items():
                        setattr(row, key, value)
                return 1

            return self._run_write_transaction(
                f"save_screening_run[{run_id}]",
                _write,
            )
        except Exception as exc:
            logger.warning(
                "Screening run history write failed (fail-open): run_id=%s err=%s",
                run_id,
                exc,
            )
            return 0

    def list_screening_runs(
        self,
        *,
        limit: int = 20,
        strategy: Optional[str] = None,
        market: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """List recent screening runs as compact summaries."""
        normalized_limit = max(0, min(int(limit), 100))
        if normalized_limit <= 0:
            return []

        with self.get_session() as session:
            statement = select(ScreeningRun)
            if strategy:
                statement = statement.where(ScreeningRun.strategy == str(strategy).strip())
            if market:
                statement = statement.where(ScreeningRun.market == str(market).strip())
            rows = session.execute(
                statement.order_by(desc(ScreeningRun.created_at), desc(ScreeningRun.id)).limit(normalized_limit)
            ).scalars().all()
            return [self._screening_run_to_dict(row, include_result=False) for row in rows]

    def get_screening_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        """Load a completed screening run by its stable run id."""
        normalized_run_id = str(run_id or "").strip()
        if not normalized_run_id:
            return None
        with self.get_session() as session:
            row = session.execute(
                select(ScreeningRun).where(ScreeningRun.run_id == normalized_run_id)
            ).scalar_one_or_none()
            if row is None:
                return None
            return self._screening_run_to_dict(row, include_result=True)

    @staticmethod
    def _optional_int(value: Any) -> Optional[int]:
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _optional_bool(value: Any) -> Optional[bool]:
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes", "on"}:
                return True
            if normalized in {"false", "0", "no", "off"}:
                return False
            return None
        return bool(value)

    @staticmethod
    def _screening_json_list(value: Optional[str]) -> List[Any]:
        try:
            decoded = json.loads(value or "[]")
        except (TypeError, ValueError):
            return []
        return decoded if isinstance(decoded, list) else []

    @staticmethod
    def _screening_text_list(value: Any) -> List[str]:
        if isinstance(value, list):
            result = []
            for item in value:
                text = str(item or "").strip()
                if text:
                    result.append(text)
            return result
        text = str(value or "").strip()
        return [text] if text else []

    @classmethod
    def _screening_warning_values(cls, payload: Dict[str, Any]) -> List[str]:
        warnings: List[str] = []
        seen: set[str] = set()
        for key in ("warnings", "degradation"):
            for item in cls._screening_text_list(payload.get(key)):
                if item in seen:
                    continue
                seen.add(item)
                warnings.append(item)
        return warnings

    @classmethod
    def _screening_run_to_dict(
        cls,
        row: ScreeningRun,
        *,
        include_result: bool,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "run_id": row.run_id,
            "strategy": row.strategy,
            "market": row.market,
            "snapshot_source": row.snapshot_source or "",
            "snapshot_count": row.snapshot_count,
            "after_filter_count": row.after_filter_count,
            "candidate_count": row.candidate_count,
            "llm_ranked": row.llm_ranked,
            "daily_enriched": row.daily_enriched,
            "source_errors": cls._screening_json_list(row.source_errors_json),
            "warnings": cls._screening_json_list(row.warnings_json),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        if include_result:
            try:
                result = json.loads(row.result_json or "{}")
            except (TypeError, ValueError):
                result = {}
            payload["result"] = result if isinstance(result, dict) else {}
        return payload

    def get_recent_news(self, code: str, days: int = 7, limit: int = 20) -> List[NewsIntel]:
        """
        获取指定股票最近 N 天的新闻情报
        """
        cutoff_date = datetime.now() - timedelta(days=days)

        with self.get_session() as session:
            results = session.execute(
                select(NewsIntel)
                .where(
                    and_(
                        NewsIntel.code == code,
                        NewsIntel.fetched_at >= cutoff_date
                    )
                )
                .order_by(desc(NewsIntel.fetched_at))
                .limit(limit)
            ).scalars().all()

            return list(results)

    def get_news_intel_by_query_id(self, query_id: str, limit: int = 20) -> List[NewsIntel]:
        """
        根据 query_id 获取新闻情报列表

        Args:
            query_id: 分析记录唯一标识
            limit: 返回数量限制

        Returns:
            NewsIntel 列表（按发布时间或抓取时间倒序）
        """
        from sqlalchemy import func

        with self.get_session() as session:
            results = session.execute(
                select(NewsIntel)
                .where(NewsIntel.query_id == query_id)
                .order_by(
                    desc(func.coalesce(NewsIntel.published_date, NewsIntel.fetched_at)),
                    desc(NewsIntel.fetched_at)
                )
                .limit(limit)
            ).scalars().all()

            return list(results)

    def save_analysis_history(
        self,
        result: Any,
        query_id: str,
        report_type: str,
        news_content: Optional[str],
        context_snapshot: Optional[Dict[str, Any]] = None,
        save_snapshot: bool = True
    ) -> int:
        """
        保存分析结果历史记录。

        Returns:
            新保存的 AnalysisHistory.id；保存失败返回 0。
        """
        if result is None:
            return 0

        sniper_points = self._extract_sniper_points(result)
        raw_result = self._build_raw_result(result)
        context_text = None
        if save_snapshot and context_snapshot is not None:
            context_text = self._safe_json_dumps(context_snapshot)

        try:
            def _write(session: Session) -> int:
                history = AnalysisHistory(
                    query_id=query_id,
                    code=result.code,
                    name=result.name,
                    report_type=report_type,
                    sentiment_score=result.sentiment_score,
                    operation_advice=result.operation_advice,
                    trend_prediction=result.trend_prediction,
                    analysis_summary=result.analysis_summary,
                    raw_result=self._safe_json_dumps(raw_result),
                    news_content=news_content,
                    context_snapshot=context_text,
                    ideal_buy=sniper_points.get("ideal_buy"),
                    secondary_buy=sniper_points.get("secondary_buy"),
                    stop_loss=sniper_points.get("stop_loss"),
                    take_profit=sniper_points.get("take_profit"),
                    created_at=datetime.now(),
                )
                session.add(history)
                session.flush()
                return int(history.id or 0)
            return self._run_write_transaction(
                f"save_analysis_history[{result.code}]",
                _write,
                is_cancelled=is_current_stock_cancelled if get_current_stock_cancellation() is not None else None,
            )
        except CancelledError:
            return 0
        except Exception as e:
            logger.error(f"Failed to save analysis history: {e}")
            return 0

    def update_analysis_history_diagnostics(
        self,
        *,
        query_id: str,
        code: Optional[str] = None,
        diagnostics: Optional[Dict[str, Any]] = None,
        notification_runs: Optional[List[Dict[str, Any]]] = None,
    ) -> int:
        """
        更新已保存分析历史的运行诊断快照。

        通知结果通常在分析历史落库后才产生，因此这里仅补写
        context_snapshot.diagnostics，不改变报告正文或其它历史字段。
        """
        if not query_id or (diagnostics is None and not notification_runs):
            return 0

        try:
            def _write(session: Session) -> int:
                conditions = [AnalysisHistory.query_id == query_id]
                if code:
                    conditions.append(AnalysisHistory.code == code)

                row = session.execute(
                    select(AnalysisHistory)
                    .where(and_(*conditions))
                    .order_by(desc(AnalysisHistory.created_at))
                    .limit(1)
                ).scalars().first()
                if row is None:
                    return 0

                context_snapshot: Dict[str, Any] = {}
                if row.context_snapshot:
                    try:
                        parsed = json.loads(row.context_snapshot)
                        if isinstance(parsed, dict):
                            context_snapshot = parsed
                    except Exception:
                        context_snapshot = {}

                if diagnostics is not None:
                    context_snapshot["diagnostics"] = diagnostics
                else:
                    existing_diagnostics = context_snapshot.get("diagnostics")
                    if not isinstance(existing_diagnostics, dict):
                        existing_diagnostics = {
                            "query_id": query_id,
                            "stock_code": code,
                            "notification_runs": [],
                        }
                    runs = existing_diagnostics.get("notification_runs")
                    if not isinstance(runs, list):
                        runs = []
                    trace_id = existing_diagnostics.get("trace_id")
                    for run in notification_runs or []:
                        if isinstance(run, dict):
                            run_payload = dict(run)
                            if trace_id and not run_payload.get("trace_id"):
                                run_payload["trace_id"] = trace_id
                            runs.append(run_payload)
                    existing_diagnostics["notification_runs"] = runs
                    context_snapshot["diagnostics"] = existing_diagnostics
                row.context_snapshot = self._safe_json_dumps(context_snapshot)
                return 1

            return self._run_write_transaction(
                f"update_analysis_history_diagnostics[{query_id}:{code or '*'}]",
                _write,
            )
        except Exception as e:
            logger.warning(
                "Failed to update analysis history diagnostic snapshot "
                "(fail-open): query_id=%s code=%s err=%s",
                query_id,
                code,
                e,
            )
            return 0

    def get_analysis_history(
        self,
        code: Optional[Union[str, List[str]]] = None,
        query_id: Optional[str] = None,
        days: int = 30,
        limit: int = 50,
        exclude_query_id: Optional[str] = None,
    ) -> List[AnalysisHistory]:
        """
        Query analysis history records.

        Notes:
        - If query_id is provided, perform exact lookup and ignore days window.
        - If query_id is not provided, apply days-based time filtering.
        - exclude_query_id: exclude records with this query_id (for history comparison).
        """
        cutoff_date = datetime.now() - timedelta(days=days)

        with self.get_session() as session:
            conditions = []

            if query_id:
                conditions.append(AnalysisHistory.query_id == query_id)
            else:
                conditions.append(AnalysisHistory.created_at >= cutoff_date)

            if code is not None:
                if isinstance(code, (list, tuple, set)):
                    codes = list(dict.fromkeys(str(c) for c in code if c))
                    if not codes:
                        return []
                    conditions.append(AnalysisHistory.code.in_(codes))
                elif code:
                    conditions.append(AnalysisHistory.code == code)

            # exclude_query_id only applies when not doing exact lookup (query_id is None)
            if exclude_query_id and not query_id:
                conditions.append(
                    or_(
                        AnalysisHistory.query_id.is_(None),
                        AnalysisHistory.query_id != exclude_query_id,
                    )
                )

            results = session.execute(
                select(AnalysisHistory)
                .where(and_(*conditions))
                .order_by(desc(AnalysisHistory.created_at), desc(AnalysisHistory.id))
                .limit(limit)
            ).scalars().all()

            return list(results)

    def get_latest_analysis_history_id(
        self,
        *,
        query_id: str,
        code: str,
        report_type: str,
    ) -> Optional[int]:
        """Return the latest matching history id for read-only lookups.

        P2 automatic DecisionSignal extraction receives the freshly saved id
        directly from ``save_analysis_history()`` and does not use this helper.
        """

        if not query_id or not code or not report_type:
            return None

        with self.get_session() as session:
            return session.execute(
                select(AnalysisHistory.id)
                .where(
                    AnalysisHistory.query_id == query_id,
                    AnalysisHistory.code == code,
                    AnalysisHistory.report_type == report_type,
                )
                .order_by(desc(AnalysisHistory.created_at), desc(AnalysisHistory.id))
                .limit(1)
            ).scalar_one_or_none()
    
    def get_analysis_history_paginated(
        self,
        code: Optional[Union[str, List[str]]] = None,
        report_type: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        offset: int = 0,
        limit: int = 20
    ) -> Tuple[List[AnalysisHistory], int]:
        """
        分页查询分析历史记录（带总数）
        
        Args:
            code: 股票代码筛选
            report_type: 报告类型筛选
            start_date: 开始日期（含）
            end_date: 结束日期（含）
            offset: 偏移量（跳过前 N 条）
            limit: 每页数量
            
        Returns:
            Tuple[List[AnalysisHistory], int]: (记录列表, 总数)
        """
        from sqlalchemy import func
        
        with self.get_session() as session:
            conditions = []
            
            if code is not None:
                if isinstance(code, (list, tuple, set)):
                    codes = list(dict.fromkeys(str(c) for c in code if c))
                    if not codes:
                        return [], 0
                    conditions.append(AnalysisHistory.code.in_(codes))
                elif code:
                    conditions.append(AnalysisHistory.code == code)
            if report_type:
                conditions.append(AnalysisHistory.report_type == report_type)
            if start_date:
                # created_at >= start_date 00:00:00
                conditions.append(AnalysisHistory.created_at >= datetime.combine(start_date, datetime.min.time()))
            if end_date:
                # created_at < end_date+1 00:00:00 (即 <= end_date 23:59:59)
                conditions.append(AnalysisHistory.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time()))
            
            # 构建 where 子句
            where_clause = and_(*conditions) if conditions else True
            
            # 查询总数
            total_query = select(func.count(AnalysisHistory.id)).where(where_clause)
            total = session.execute(total_query).scalar() or 0
            
            # 查询分页数据
            data_query = (
                select(AnalysisHistory)
                .where(where_clause)
                .order_by(desc(AnalysisHistory.created_at), desc(AnalysisHistory.id))
                .offset(offset)
                .limit(limit)
            )
            results = session.execute(data_query).scalars().all()
            
            return list(results), total
    
    def get_analysis_history_by_id(self, record_id: int) -> Optional[AnalysisHistory]:
        """
        根据数据库主键 ID 查询单条分析历史记录
        
        由于 query_id 可能重复（批量分析时多条记录共享同一 query_id），
        使用主键 ID 确保精确查询唯一记录。
        
        Args:
            record_id: 分析历史记录的主键 ID
            
        Returns:
            AnalysisHistory 对象，不存在返回 None
        """
        with self.get_session() as session:
            result = session.execute(
                select(AnalysisHistory).where(AnalysisHistory.id == record_id)
            ).scalars().first()
            return result

    def delete_analysis_history_records(self, record_ids: List[int]) -> int:
        """
        删除指定的分析历史记录。

        同时清理依赖这些历史记录的回测结果和分析来源决策信号，避免
        依赖历史记录的派生数据残留。DecisionSignal 的 source_report_id
        允许弱引用，因此这里只清理 source_type=analysis 的真实历史绑定信号。

        Args:
            record_ids: 要删除的历史记录主键 ID 列表

        Returns:
            实际删除的历史记录数量
        """
        ids = sorted({int(record_id) for record_id in record_ids if record_id is not None})
        if not ids:
            return 0

        def _write(session: Session) -> int:
            existing_ids = sorted(
                session.execute(
                    select(AnalysisHistory.id).where(AnalysisHistory.id.in_(ids))
                ).scalars().all()
            )
            if not existing_ids:
                return 0

            linked_signal_ids = sorted(
                session.execute(
                    select(DecisionSignalRecord.id).where(
                        and_(
                            DecisionSignalRecord.source_type == "analysis",
                            DecisionSignalRecord.source_report_id.in_(existing_ids),
                        )
                    )
                ).scalars().all()
            )
            if linked_signal_ids:
                session.execute(
                    delete(DecisionSignalOutcomeRecord).where(
                        DecisionSignalOutcomeRecord.signal_id.in_(linked_signal_ids)
                    )
                )
                session.execute(
                    delete(DecisionSignalFeedbackRecord).where(
                        DecisionSignalFeedbackRecord.signal_id.in_(linked_signal_ids)
                    )
                )
                session.execute(
                    delete(DecisionSignalRecord).where(DecisionSignalRecord.id.in_(linked_signal_ids))
                )
            session.execute(
                delete(BacktestResult).where(BacktestResult.analysis_history_id.in_(existing_ids))
            )
            linked_skill_sample_ids = sorted(
                session.execute(
                    select(SkillOpinionSampleRecord.id).where(
                        SkillOpinionSampleRecord.analysis_history_id.in_(existing_ids)
                    )
                ).scalars().all()
            )
            if linked_skill_sample_ids:
                session.execute(
                    delete(SkillOpinionOutcomeRecord).where(
                        SkillOpinionOutcomeRecord.skill_opinion_sample_id.in_(
                            linked_skill_sample_ids
                        )
                    )
                )
            session.execute(
                delete(SkillOpinionSampleRecord).where(
                    SkillOpinionSampleRecord.analysis_history_id.in_(existing_ids)
                )
            )
            result = session.execute(
                delete(AnalysisHistory).where(AnalysisHistory.id.in_(existing_ids))
            )
            return result.rowcount or 0

        return self._run_write_transaction(
            "delete analysis history records",
            _write,
        )

    def get_analysis_history_counts(
        self, code_groups: Dict[str, List[str]],
    ) -> Dict[str, int]:
        """Count lifetime reports per displayed code, including its persisted aliases."""
        if not code_groups:
            return {}

        grouped = select(AnalysisHistory.code, func.count()).group_by(AnalysisHistory.code)
        counts_by_code: Dict[str, int] = {}
        with self.get_session() as session:
            if all(code_groups.values()):
                codes = sorted({str(code) for aliases in code_groups.values() for code in aliases if code})
                # Include legacy SQLite builds with a 999-variable limit.
                batch_size = 900
                for offset in range(0, len(codes), batch_size):
                    batch = codes[offset:offset + batch_size]
                    rows = session.execute(grouped.where(AnalysisHistory.code.in_(batch)))
                    counts_by_code.update(rows.tuples().all())
            else:
                # An empty history filter (possible for old blank codes) counts all rows.
                counts_by_code.update(session.execute(grouped).tuples().all())

        total = sum(counts_by_code.values())
        return {
            display_code: sum(counts_by_code.get(code, 0) for code in set(aliases)) if aliases else total
            for display_code, aliases in code_groups.items()
        }

    def get_distinct_stocks_from_history(
        self,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        limit: int = 200,
        include_market_review: bool = False,
    ) -> List[AnalysisHistory]:
        """
        获取历史记录中的不重复股票列表，每只股票取最新一条记录。

        使用子查询按 code 分组取 MAX(id)，再 JOIN 回查完整记录。
        默认排除大盘复盘，避免混入普通个股栏。

        Args:
            start_date: 开始日期
            end_date: 结束日期
            limit: 最大返回数量
            include_market_review: 是否包含大盘复盘记录

        Returns:
            每条股票最新一条 AnalysisHistory 记录列表
        """
        with self.get_session() as session:
            subq = (
                select(
                    AnalysisHistory.code,
                    func.max(AnalysisHistory.id).label("max_id"),
                )
            )
            if start_date:
                subq = subq.where(
                    AnalysisHistory.created_at >= datetime.combine(start_date, datetime.min.time())
                )
            if end_date:
                subq = subq.where(
                    AnalysisHistory.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time())
                )
            if not include_market_review:
                subq = subq.where(
                    and_(
                        AnalysisHistory.code != "MARKET",
                        or_(
                            AnalysisHistory.report_type.is_(None),
                            AnalysisHistory.report_type != "market_review",
                        ),
                    )
                )
            subq = subq.group_by(AnalysisHistory.code).subquery()

            results = (
                session.execute(
                    select(AnalysisHistory)
                    .join(subq, AnalysisHistory.id == subq.c.max_id)
                    .order_by(
                        desc(AnalysisHistory.created_at),
                    )
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return list(results)

    def get_daily_history_snapshot(
        self,
        day_start: datetime,
        day_end: datetime,
    ) -> Tuple[List[Tuple[AnalysisHistory, int]], Dict[str, int]]:
        """Read daily representatives and latest IDs in one SQLite snapshot."""
        history = AnalysisHistory.__table__
        eligible = or_(history.c.report_type.is_(None), history.c.report_type != "market_review")
        daily = (
            select(
                history.c.code,
                func.max(history.c.id).label("day_max_id"),
                func.count().label("day_count"),
            )
            .where(
                eligible,
                history.c.code != "MARKET",
                history.c.created_at >= day_start,
                history.c.created_at < day_end,
            )
            .group_by(history.c.code)
            .cte("daily_history")
        )

        # SQLite can advance from one raw code to the next using its code index.
        # Keep all raw codes available for service-level alias normalization,
        # including aliases with reports only outside the requested day.
        code_scan = history.alias("history_codes")
        codes = select(func.min(code_scan.c.code).label("code")).cte("raw_codes", recursive=True)
        next_code = (
            select(func.min(code_scan.c.code))
            .where(code_scan.c.code > codes.c.code)
            .correlate(codes)
            .scalar_subquery()
        )
        codes = codes.union_all(select(next_code).where(codes.c.code.is_not(None)))

        latest = (
            select(history.c.id)
            .where(history.c.code == codes.c.code, eligible)
            .order_by(history.c.id.desc())
            .limit(1)
            .correlate(codes)
            .scalar_subquery()
        )
        snapshot = (
            select(AnalysisHistory, codes.c.code, latest, daily.c.day_count)
            .select_from(codes.outerjoin(daily, daily.c.code == codes.c.code)
                         .outerjoin(history, history.c.id == daily.c.day_max_id))
            .where(codes.c.code.is_not(None), codes.c.code.not_in(("", "MARKET")))
        )

        rows: List[Tuple[AnalysisHistory, int]] = []
        global_latest: Dict[str, int] = {}
        with self.get_session() as session:
            for record, code, last_id, count in session.execute(snapshot):
                if last_id is not None:
                    global_latest[code] = last_id
                if record is not None:
                    rows.append((record, count))

        rows.sort(key=lambda item: (item[0].created_at, item[0].id), reverse=True)
        return rows, global_latest

    def get_daily_history_all_snapshot(
        self,
        offset: int = 0,
        limit: int = 20,
    ) -> Tuple[List[AnalysisHistory], int, Dict[str, int]]:
        """Read one page plus the latest ID for every raw code in one statement.

        The service normalizes aliases such as 002460 and 002460.SZ. A code
        absent from this page may own the newest report for an alias on it.
        Keep the per-code aggregate narrow and load full reports only for page IDs.
        """
        history = AnalysisHistory.__table__
        eligible = and_(
            or_(history.c.report_type.is_(None), history.c.report_type != "market_review"),
            history.c.code.not_in(("", "MARKET")),
        )
        stats = (
            select(
                history.c.code, func.max(history.c.id).label("last_id"),
                func.count().label("code_count"),
            )
            .where(eligible)
            .group_by(history.c.code)
            .cte("history_by_code")
        )
        page = (
            select(history.c.id, history.c.code)
            .where(eligible)
            .order_by(history.c.created_at.desc(), history.c.id.desc())
            .offset(offset)
            .limit(limit)
            .cte("history_page")
        )
        snapshot = (
            select(AnalysisHistory, stats.c.code, stats.c.last_id, stats.c.code_count)
            .select_from(stats.outerjoin(page, stats.c.code == page.c.code)
                         .outerjoin(history, history.c.id == page.c.id))
        )
        records: List[AnalysisHistory] = []
        global_latest: Dict[str, int] = {}
        total = 0
        with self.get_session() as session:
            for record, code, last_id, count in session.execute(snapshot):
                if code not in global_latest:
                    global_latest[code] = last_id
                    total += count
                if record is not None:
                    records.append(record)
        # Only the page needs ordering. Avoid sorting the global alias map and report payloads in SQLite.
        records.sort(key=lambda record: (record.created_at or datetime.min, record.id), reverse=True)
        return records, total, global_latest

    def get_latest_analysis_by_query_id(
        self,
        query_id: str,
        *,
        code: Optional[str] = None,
        report_type: Optional[str] = None,
    ) -> Optional[AnalysisHistory]:
        """
        根据 query_id 查询最新一条分析历史记录

        query_id 在批量分析时可能重复，故返回最近创建的一条。

        Args:
            query_id: 分析记录关联的 query_id
            code: 可选股票代码过滤，用于区分同一 query_id 下的 MARKET 与个股记录
            report_type: 可选报告类型过滤

        Returns:
            AnalysisHistory 对象，不存在返回 None
        """
        with self.get_session() as session:
            conditions = [AnalysisHistory.query_id == query_id]
            if code:
                conditions.append(AnalysisHistory.code == code)
            if report_type:
                conditions.append(AnalysisHistory.report_type == report_type)

            result = session.execute(
                select(AnalysisHistory)
                .where(and_(*conditions))
                .order_by(desc(AnalysisHistory.created_at))
                .limit(1)
            ).scalars().first()
            return result
    
    def get_data_range(
        self, 
        code: str, 
        start_date: date, 
        end_date: date
    ) -> List[StockDaily]:
        """
        获取指定日期范围的数据
        
        Args:
            code: 股票代码
            start_date: 开始日期
            end_date: 结束日期
            
        Returns:
            StockDaily 对象列表
        """
        with self.get_session() as session:
            results = session.execute(
                select(StockDaily)
                .where(
                    and_(
                        StockDaily.code == code,
                        StockDaily.date >= start_date,
                        StockDaily.date <= end_date
                    )
                )
                .order_by(StockDaily.date)
            ).scalars().all()
            
            return list(results)
    
    def get_daily_close_gaps(self, code: str, start: date, end: date) -> frozenset:
        with self.get_session() as session:
            return frozenset(session.execute(
                select(StockDailyCloseGap.date).where(
                    StockDailyCloseGap.code == code, StockDailyCloseGap.date.between(start, end),
                )
            ).scalars())

    def get_data_range_with_close_gaps(
        self,
        code: str,
        start_date: date,
        end_date: date,
    ) -> Tuple[List[StockDaily], frozenset]:
        """Read daily bars and missing-close gap markers from one consistent snapshot."""
        with self.get_session() as session:
            if self._is_sqlite_engine:
                # SQLite's legacy autocommit SELECTs can span concurrent commits.
                # Explicit BEGIN pins both queries to the same SQLite snapshot.
                session.connection().exec_driver_sql("BEGIN")
            bars = list(
                session.execute(
                    select(StockDaily)
                    .where(
                        and_(
                            StockDaily.code == code,
                            StockDaily.date >= start_date,
                            StockDaily.date <= end_date,
                        )
                    )
                    .order_by(StockDaily.date)
                ).scalars().all()
            )
            gaps = frozenset(
                session.execute(
                    select(StockDailyCloseGap.date).where(
                        StockDailyCloseGap.code == code,
                        StockDailyCloseGap.date.between(start_date, end_date),
                    )
                ).scalars()
            )
            return bars, gaps

    def save_daily_data(
        self, 
        df: pd.DataFrame, 
        code: str,
        data_source: str = "Unknown",
        canonical_id: Optional[str] = None,
    ) -> int:
        """
        保存日线数据到数据库
        
        策略：
        - 按 `(code, date)` 做批量 UPSERT，已存在记录会覆盖更新
        - 同一批次内若存在重复日期，以最后一条记录为准
        - SQLite 分支按 chunk 写入以避免绑定参数上限
        - ``canonical_id``（Expand-Contract PR2）：显式传入则双写；
          未传（``None``）时用 ``_derive_canonical_id(code)`` 延迟推导
          （裸码恒为 stock canonical，如 ``000300`` -> ``sz000300``；
          仅显式指数形式如 ``sh000300`` / ``930955.CSI`` 推导为指数
          canonical_id；历史被错误写成指数桶的裸码行由
          ``_backfill_canonical_ids()`` 幂等修复），推导失败写 NULL 降级（D1）。
        
        Args:
            df: 包含日线数据的 DataFrame
            code: 股票代码
            data_source: 数据来源名称
            canonical_id: Phase 1 前缀格式稳定键（如 ``sh000300``）；为 ``None``
                时自动推导。
            
        Returns:
            本次实际新增的记录数（不含更新）
        """
        if df is None or df.empty:
            logger.warning(f"Empty data to save, skipping {code}")
            return 0

        # D1: canonical_id=None → derive via the Phase 1 parser; on failure
        # degrade to NULL (do NOT raise — read path still uses ``code``).
        # Empty string is treated like None (never persisted as a key).
        # Parser contract (OR-COR-4f9ffc38): a bare code always derives the
        # stock canonical_id (e.g. ``000300`` -> ``sz000300``); only explicit
        # index forms (``sh000300`` / ``930955.CSI``) derive an index canonical_id.
        # Historical bare rows mis-written as an index identity are repaired
        # separately by the idempotent ``_backfill_canonical_ids()``.
        if not canonical_id:
            try:
                canonical_id = self._derive_canonical_id(code)
            except Exception as exc:
                logger.warning(
                    "save_daily_data: canonical_id derivation failed for "
                    "code=%r: %s — writing NULL",
                    code, exc,
                )
                canonical_id = None

        now = datetime.now()
        records_by_date: Dict[date, Dict[str, Any]] = {}
        from data_provider.base import (
            VOLUME_PROVENANCE_MISSING,
            extract_daily_provenance_attrs,
            resolve_daily_row_provenance,
        )
        from src.core.candlestick_patterns import _is_explicitly_unclosed_row
        provenance_attrs = extract_daily_provenance_attrs(df)
        for row in df.to_dict(orient='records'):
            if _is_explicitly_unclosed_row(row, df.columns):
                continue
            row_date = self._normalize_daily_date(row.get('date'))
            row_date_iso = row_date.isoformat()
            volume_prov, ohlc_prov = resolve_daily_row_provenance(
                df,
                row,
                row_date_iso,
                provenance_attrs=provenance_attrs,
            )
            volume_val = (
                None
                if volume_prov == VOLUME_PROVENANCE_MISSING
                else self._normalize_sql_value(row.get('volume'))
            )
            if volume_val is not None and volume_val < 0:
                volume_val = None
                volume_prov = VOLUME_PROVENANCE_MISSING
            amount_val = (
                None
                if (
                    provenance_attrs["amount_unavailable"]
                    or row_date_iso in provenance_attrs["amount_missing_dates"]
                )
                else self._normalize_sql_value(row.get('amount'))
            )
            records_by_date[row_date] = {
                'code': code,
                'date': row_date,
                'open': self._normalize_sql_value(row.get('open')),
                'high': self._normalize_sql_value(row.get('high')),
                'low': self._normalize_sql_value(row.get('low')),
                'close': self._normalize_sql_value(row.get('close')),
                'volume': volume_val,
                'amount': amount_val,
                'pct_chg': self._normalize_sql_value(row.get('pct_chg')),
                'ma5': self._normalize_sql_value(row.get('ma5')),
                'ma10': self._normalize_sql_value(row.get('ma10')),
                'ma20': self._normalize_sql_value(row.get('ma20')),
                'volume_ratio': self._normalize_sql_value(row.get('volume_ratio')),
                'data_source': data_source,
                'volume_provenance': volume_prov,
                'ohlc_provenance': ohlc_prov,
                'canonical_id': canonical_id,
                'created_at': now,
                'updated_at': now,
            }

        if not records_by_date:
            return 0

        records = list(records_by_date.values())
        batch_dates = list(records_by_date.keys())
        valid_close_dates = {
            row_date
            for row_date, record in records_by_date.items()
            if isinstance(record.get('close'), (int, float))
            and not isinstance(record.get('close'), bool)
            and math.isfinite(record['close'])
            and record['close'] > 0
        }
        normalized_gaps = {
            self._normalize_daily_date(day)
            for day in df.attrs.get("missing_close_dates", ())
            if day is not None
        }
        gaps = normalized_gaps.difference(valid_close_dates)

        def _write(session: Session) -> int:
            if data_source == "HiThinkFetcher":
                mixed_adjustment = session.execute(
                    select(StockDaily.date).where(
                        and_(
                            StockDaily.code == code,
                            or_(
                                StockDaily.data_source.is_(None),
                                StockDaily.data_source != "HiThinkFetcher",
                            ),
                        )
                    ).limit(1)
                ).first()
                if mixed_adjustment is not None:
                    logger.info(
                        "skip HiThink daily overwrite for %s: existing bars use another source",
                        code,
                    )
                    return 0
            # Keep gap metadata and bars in one transaction. A later real bar heals its date.
            known_gaps = session.execute(
                select(StockDailyCloseGap).where(StockDailyCloseGap.code == code)
            ).scalars().all()
            new_gaps = gaps.difference(gap.date for gap in known_gaps)
            for gap in known_gaps:
                if gap.date in valid_close_dates:
                    session.delete(gap)
            session.add_all(StockDailyCloseGap(code=code, date=day) for day in new_gaps)

            if self._is_sqlite_engine:
                # SQLite has a per-statement bind-parameter limit (commonly 999).
                # Each record has 19 columns, so chunk upserts to stay within bounds.
                _SQLITE_CHUNK = 45
                # `_run_write_transaction()` opens SQLite writes with
                # `BEGIN IMMEDIATE`, so existence checks and upsert execute
                # within one stable write window.
                existing_dates = set()
                _COUNT_CHUNK = 500
                for j in range(0, len(batch_dates), _COUNT_CHUNK):
                    chunk_dates = batch_dates[j : j + _COUNT_CHUNK]
                    if not chunk_dates:
                        continue
                    existing_dates.update(
                        session.execute(
                            select(StockDaily.date).where(
                                and_(
                                    StockDaily.code == code,
                                    StockDaily.date.in_(chunk_dates),
                                )
                            )
                        ).scalars().all()
                    )
                new_records = [
                    record for record in records if record['date'] not in existing_dates
                ]
                for i in range(0, len(records), _SQLITE_CHUNK):
                    chunk = records[i : i + _SQLITE_CHUNK]
                    stmt = sqlite_insert(StockDaily).values(chunk)
                    excluded = stmt.excluded
                    session.execute(
                        stmt.on_conflict_do_update(
                            index_elements=['code', 'date'],
                            set_={
                                'open': excluded.open,
                                'high': excluded.high,
                                'low': excluded.low,
                                'close': excluded.close,
                                'volume': excluded.volume,
                                'amount': excluded.amount,
                                'pct_chg': excluded.pct_chg,
                                'ma5': excluded.ma5,
                                'ma10': excluded.ma10,
                                'ma20': excluded.ma20,
                                'volume_ratio': excluded.volume_ratio,
                                'data_source': excluded.data_source,
                                # Unknown provenance (NULL) must overwrite stale provenance on refresh.
                                'volume_provenance': excluded.volume_provenance,
                                'ohlc_provenance': excluded.ohlc_provenance,
                                # D1 degrade: never overwrite a previously
                                # backfilled non-NULL canonical_id with NULL.
                                'canonical_id': func.coalesce(
                                    excluded.canonical_id,
                                    StockDaily.canonical_id,
                                ),
                                'updated_at': excluded.updated_at,
                            },
                        )
                    )
                return len(new_records)
            else:
                existing_rows = {
                    row.date: row
                    for row in session.execute(
                        select(StockDaily).where(
                            and_(
                                StockDaily.code == code,
                                StockDaily.date.in_(batch_dates),
                            )
                        )
                    ).scalars().all()
                }
                new_count = 0
                for record in records:
                    existing = existing_rows.get(record['date'])
                    if existing is None:
                        session.add(StockDaily(**record))
                        new_count += 1
                        continue
                    existing.open = record['open']
                    existing.high = record['high']
                    existing.low = record['low']
                    existing.close = record['close']
                    existing.volume = record['volume']
                    existing.amount = record['amount']
                    existing.pct_chg = record['pct_chg']
                    existing.ma5 = record['ma5']
                    existing.ma10 = record['ma10']
                    existing.ma20 = record['ma20']
                    existing.volume_ratio = record['volume_ratio']
                    existing.data_source = record['data_source']
                    existing.volume_provenance = record['volume_provenance']
                    existing.ohlc_provenance = record['ohlc_provenance']
                    if record['canonical_id'] is not None:
                        existing.canonical_id = record['canonical_id']
                    existing.updated_at = record['updated_at']
                return new_count

        try:
            saved_count = self._run_write_transaction(
                f"save_daily_data[{code}]",
                _write,
            )
            logger.info(f"Saved daily data for {code}: added {saved_count} record(s)")
            return saved_count
        except Exception as e:
            logger.error(f"Failed to save daily data for {code}: {e}")
            raise
    
    def get_analysis_context(
        self, 
        code: str,
        target_date: Optional[date] = None
    ) -> Optional[Dict[str, Any]]:
        """
        获取分析所需的上下文数据
        
        返回今日数据 + 昨日数据的对比信息
        
        Args:
            code: 股票代码
            target_date: 目标日期（默认今天）
            
        Returns:
            包含今日数据、昨日对比等信息的字典
        """
        if target_date is None:
            target_date = date.today()
        # 注意：尽管入参提供了 target_date，但当前实现实际使用的是“最新两天数据”（get_latest_data），
        # 并不会按 target_date 精确取当日/前一交易日的上下文。
        # 因此若未来需要支持“按历史某天复盘/重算”的可解释性，这里需要调整。
        # 该行为目前保留（按需求不改逻辑）。
        
        # 获取最近2天数据
        recent_data = self.get_latest_data(code, days=2)
        
        if not recent_data:
            logger.warning(f"No data found for {code}")
            return None
        
        today_data = recent_data[0]
        yesterday_data = recent_data[1] if len(recent_data) > 1 else None
        
        context = {
            'code': code,
            'date': today_data.date.isoformat(),
            'today': today_data.to_dict(),
        }
        
        if yesterday_data:
            yesterday_dict = yesterday_data.to_dict()
            today_dict = context['today']
            context['yesterday'] = yesterday_dict
            
            # 计算相比昨日的变化（今日或昨日成交量缺失时不计算）
            today_vol = today_dict.get('volume')
            yesterday_vol = yesterday_dict.get('volume')
            if (
                today_vol is not None
                and yesterday_vol is not None
                and math.isfinite(today_vol)
                and math.isfinite(yesterday_vol)
                and yesterday_vol > 0
                and today_vol >= 0
            ):
                context['volume_change_ratio'] = round(
                    today_vol / yesterday_vol, 2
                )
            
            today_close = today_dict.get('close')
            yesterday_close = yesterday_dict.get('close')
            if (
                today_close is not None
                and yesterday_close is not None
                and math.isfinite(today_close)
                and math.isfinite(yesterday_close)
                and yesterday_close > 0
            ):
                context['price_change_ratio'] = round(
                    (today_close - yesterday_close) / yesterday_close * 100, 2
                )
            
            # 均线形态判断
            context['ma_status'] = self._analyze_ma_status(today_data)
        
        return context
    
    def _analyze_ma_status(self, data: StockDaily) -> str:
        """
        分析均线形态
        
        判断条件：
        - 多头排列：close > ma5 > ma10 > ma20
        - 空头排列：close < ma5 < ma10 < ma20
        - 震荡整理：其他情况
        """
        # 注意：这里的均线形态判断基于“close/ma5/ma10/ma20”静态比较，
        # 未考虑均线拐点、斜率、或不同数据源复权口径差异。
        # 该行为目前保留（按需求不改逻辑）。
        close = data.close or 0
        ma5 = data.ma5 or 0
        ma10 = data.ma10 or 0
        ma20 = data.ma20 or 0
        
        if close > ma5 > ma10 > ma20 > 0:
            return "多头排列 📈"
        elif close < ma5 < ma10 < ma20 and ma20 > 0:
            return "空头排列 📉"
        elif close > ma5 and ma5 > ma10:
            return "短期向好 🔼"
        elif close < ma5 and ma5 < ma10:
            return "短期走弱 🔽"
        else:
            return "震荡整理 ↔️"

    @staticmethod
    def _parse_published_date(value: Optional[str]) -> Optional[datetime]:
        """
        解析发布时间字符串（失败返回 None）
        """
        if not value:
            return None

        if isinstance(value, datetime):
            return value

        text = str(value).strip()
        if not text:
            return None

        # 优先尝试 ISO 格式
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass

        for fmt in (
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
            "%Y-%m-%d",
            "%Y/%m/%d %H:%M:%S",
            "%Y/%m/%d %H:%M",
            "%Y/%m/%d",
        ):
            try:
                return datetime.strptime(text, fmt)
            except ValueError:
                continue

        return None

    @staticmethod
    def _safe_json_dumps(data: Any) -> str:
        """
        安全序列化为 JSON 字符串
        """
        try:
            return json.dumps(
                normalize_non_finite_json_values(data),
                ensure_ascii=False,
                default=str,
                allow_nan=False,
            )
        except Exception:
            return json.dumps(str(data), ensure_ascii=False)

    @staticmethod
    def _build_raw_result(result: Any) -> Dict[str, Any]:
        """
        生成完整分析结果字典
        """
        data = result.to_dict() if hasattr(result, "to_dict") else {}
        data.update({
            'data_sources': getattr(result, 'data_sources', ''),
            'raw_response': getattr(result, 'raw_response', None),
        })
        return data

    @staticmethod
    def _parse_sniper_value(value: Any) -> Optional[float]:
        return parse_sniper_value(value)

    def _extract_sniper_points(self, result: Any) -> Dict[str, Optional[float]]:
        """Extract normalized sniper point values from an AnalysisResult."""

        return extract_sniper_points(result)

    @staticmethod
    def _build_fallback_url_key(
        code: str,
        title: str,
        source: str,
        published_date: Optional[datetime]
    ) -> str:
        """
        生成无 URL 时的去重键（确保稳定且较短）
        """
        date_str = published_date.isoformat() if published_date else ""
        raw_key = f"{code}|{title}|{source}|{date_str}"
        digest = hashlib.md5(raw_key.encode("utf-8")).hexdigest()
        return f"no-url:{code}:{digest}"

    @staticmethod
    def _chat_message_anchor(message: Optional[ConversationMessage]) -> Optional[Tuple[int, str, str]]:
        if message is None:
            return None
        return (int(message.id), message.role, message.created_at.isoformat())

    @staticmethod
    def _latest_chat_user(session: Session, session_id: str) -> Optional[ConversationMessage]:
        return session.execute(select(ConversationMessage).where(
            ConversationMessage.session_id == session_id,
            ConversationMessage.role == "user",
        ).order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc()).limit(1)).scalar_one_or_none()

    @staticmethod
    def _chat_stock_from_state(state: Optional[ConversationSessionState]) -> Optional[Dict[str, Any]]:
        if state is None or state.active_stock_code is None:
            return None
        return {
            "stock_code": state.active_stock_code,
            "canonical_id": state.active_stock_canonical_id,
            "asset_type": state.active_stock_asset_type,
            "stock_name": state.active_stock_name,
            "source_message_id": state.active_stock_source_message_id,
            "updated_at": state.active_stock_updated_at.isoformat() if state.active_stock_updated_at else None,
        }

    def ensure_chat_session_generation(
        self, session_id: str, *, expected_generation: Optional[str] = None,
    ) -> str:
        """Bind an instance before preparation, without accepting any business state."""
        def write(session: Session) -> str:
            state = session.get(ConversationSessionState, session_id)
            if expected_generation is not None and (
                state is None or state.session_generation != expected_generation
            ):
                raise ChatSessionStateConflict()
            if state is None:
                state = ConversationSessionState(
                    session_id=session_id, selected_skill_ids_json="null",
                    session_generation=str(uuid.uuid4()),
                )
                session.add(state)
            elif state.session_generation is None:
                generation = str(uuid.uuid4())
                session.execute(ConversationSessionState.__table__.update().where(
                    ConversationSessionState.session_id == session_id
                ).values(session_generation=generation, updated_at=ConversationSessionState.updated_at))
                return generation
            return state.session_generation

        return self._run_write_transaction("ensure_chat_session_generation", write)

    def read_chat_session_snapshot(self, session_id: str) -> Dict[str, Any]:
        """Read state, Skill, visible history, source anchors and summary together.

        SQLite's legacy SELECT mode does not start a database transaction merely
        because SQLAlchemy created a Session. Explicit BEGIN gives all reads the
        same snapshot, released before compression or analysis preparation.
        """
        with self.session_scope() as session:
            if self._is_sqlite_engine:
                session.connection().exec_driver_sql("BEGIN")
            state = session.get(ConversationSessionState, session_id)
            messages = session.execute(select(ConversationMessage).where(
                ConversationMessage.session_id == session_id,
            ).order_by(ConversationMessage.created_at, ConversationMessage.id)).scalars().all()
            users = [message for message in messages if message.role == "user"]
            last_accepted = next((message for message in users if state is not None and
                                  message.id == state.last_accepted_user_message_id), None)
            summary = session.execute(select(ConversationSummary).where(
                ConversationSummary.session_id == session_id
            )).scalar_one_or_none()
            return {
                "session_id": session_id,
                "session_generation": state.session_generation if state else None,
                "session_state_version": state.state_version if state else 0,
                "selected_skill_ids": json.loads(state.selected_skill_ids_json) if state else None,
                "active_stock_context": self._chat_stock_from_state(state),
                "latest_user_anchor": self._chat_message_anchor(users[-1] if users else None),
                "last_accepted_user_anchor": self._chat_message_anchor(last_accepted),
                "messages": [
                    {"id": int(message.id), "role": message.role, "content": message.content,
                     "created_at": message.created_at.isoformat()}
                    for message in messages
                ],
                "summary": {
                    "id": summary.id, "session_id": summary.session_id,
                    "summary": summary.summary, "covered_message_id": summary.covered_message_id,
                    "source_message_count": summary.source_message_count,
                    "estimated_tokens": summary.estimated_tokens,
                    "created_at": summary.created_at, "updated_at": summary.updated_at,
                } if summary else None,
                "provider_turns": self._read_agent_provider_turns(session, session_id),
            }

    def commit_chat_user_turn(
        self,
        snapshot: Dict[str, Any],
        content: str,
        *,
        selected_skill_ids: Optional[List[str]] = None,
        active_stock_context: Optional[Dict[str, Any]] = None,
        confirm_stock: bool = False,
    ) -> Dict[str, Any]:
        """Accept message + explicit Skill + stock exactly once with snapshot CAS.

        Caller resolution happens outside this transaction. No conflict retries
        or silent re-resolution: only the existing SQLite busy-lock retry applies.
        """
        session_id = snapshot["session_id"]

        def write(session: Session) -> Dict[str, Any]:
            state = session.get(ConversationSessionState, session_id)
            if (
                state is None or not snapshot["session_generation"]
                or state.session_generation != snapshot["session_generation"]
                or state.state_version != snapshot["session_state_version"]
                or self._chat_message_anchor(self._latest_chat_user(session, session_id))
                != snapshot["latest_user_anchor"]
            ):
                raise ChatSessionStateConflict()

            now = datetime.now()
            message = ConversationMessage(session_id=session_id, role="user", content=content, created_at=now)
            session.add(message)
            session.flush()
            if selected_skill_ids is not None:
                state.selected_skill_ids_json = json.dumps(selected_skill_ids, ensure_ascii=False)

            if active_stock_context is None:
                state.active_stock_code = None
                state.active_stock_canonical_id = None
                state.active_stock_asset_type = None
                state.active_stock_name = None
                state.active_stock_source_message_id = None
                state.active_stock_updated_at = None
            else:
                for key in ("stock_code", "canonical_id", "asset_type"):
                    if not isinstance(active_stock_context.get(key), str) or not active_stock_context[key]:
                        raise ValueError(f"Chat stock identity is missing {key}")
                if active_stock_context["asset_type"] not in ("stock", "index"):
                    raise ValueError("Unsupported Chat stock identity type")
                if confirm_stock:
                    source_id, source_time = int(message.id), now
                else:
                    source_id = active_stock_context.get("source_message_id")
                    source_time = active_stock_context.get("updated_at")
                    expected_source = next((item for item in snapshot["messages"] if
                                            item["id"] == source_id and item["role"] == "user"), None)
                    source = session.get(ConversationMessage, source_id) if source_id is not None else None
                    if expected_source is None or source is None or source.session_id != session_id or (
                        self._chat_message_anchor(source)
                        != (expected_source["id"], "user", expected_source["created_at"])
                    ):
                        raise ChatSessionStateConflict()
                    if not isinstance(source_time, str):
                        raise ValueError("Chat stock confirmation time is missing")
                    source_time = datetime.fromisoformat(source_time)
                state.active_stock_code = active_stock_context["stock_code"]
                state.active_stock_canonical_id = active_stock_context["canonical_id"]
                state.active_stock_asset_type = active_stock_context["asset_type"]
                state.active_stock_name = active_stock_context.get("stock_name")
                state.active_stock_source_message_id = source_id
                state.active_stock_updated_at = source_time
            state.state_version += 1
            state.last_accepted_user_message_id = int(message.id)
            state.updated_at = now
            session.flush()
            return {
                "session_id": session_id, "session_generation": state.session_generation,
                "session_state_version": state.state_version,
                "selected_skill_ids": json.loads(state.selected_skill_ids_json),
                "active_stock_context": self._chat_stock_from_state(state),
                "user_message_id": int(message.id),
                "user_message_anchor": self._chat_message_anchor(message),
            }

        return self._run_write_transaction("commit_chat_user_turn", write)

    def _chat_accepted_source_matches(
        self, session: Session, session_id: str, accepted_turn: Dict[str, Any],
    ) -> bool:
        state = session.get(ConversationSessionState, session_id)
        if (accepted_turn["session_id"] != session_id or state is None
                or not accepted_turn["session_generation"]
                or state.session_generation != accepted_turn["session_generation"]):
            return False
        source = session.get(ConversationMessage, accepted_turn["user_message_id"])
        return (source is not None and source.session_id == session_id and source.role == "user"
                and self._chat_message_anchor(source) == accepted_turn["user_message_anchor"])

    @staticmethod
    def _check_legacy_chat_write(session: Session, session_id: str) -> None:
        state = session.get(ConversationSessionState, session_id)
        if state is not None and state.state_version > 0:
            # An old/default writer cannot silently bypass the accepted Chat
            # instance contract. Legacy version-zero callers keep their behavior.
            raise ChatSessionStateConflict()

    def save_conversation_message(
        self, session_id: str, role: str, content: str,
        *, accepted_turn: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """
        保存 Agent 对话消息
        """
        def write(session: Session) -> Optional[int]:
            if accepted_turn is not None:
                if not self._chat_accepted_source_matches(session, session_id, accepted_turn):
                    return None
            elif role == "assistant":
                self._check_legacy_chat_write(session, session_id)
            msg = ConversationMessage(
                session_id=session_id,
                role=role,
                content=content
            )
            session.add(msg)
            session.flush()
            return int(msg.id)

        return self._run_write_transaction("save_conversation_message", write)

    def save_conversation_user_turn(
        self,
        session_id: str,
        content: str,
        selected_skill_ids: Optional[List[str]] = None,
    ) -> int:
        """Persist a user message and an optional session Skill selection atomically."""
        def write(session: Session) -> int:
            return int(self._insert_conversation_user_turn(session, session_id, content, selected_skill_ids).id)
        return self._run_write_transaction("save_conversation_user_turn", write)

    @staticmethod
    def _insert_conversation_user_turn(
        session: Session, session_id: str, content: str, selected_skill_ids: Optional[List[str]],
    ) -> ConversationMessage:
        msg = ConversationMessage(session_id=session_id, role="user", content=content)
        session.add(msg)
        session.flush()
        if selected_skill_ids is not None:
            now = datetime.now()
            values = {"session_id": session_id,
                      "selected_skill_ids_json": json.dumps(selected_skill_ids, ensure_ascii=False),
                      "created_at": now, "updated_at": now}
            session.execute(sqlite_insert(ConversationSessionState).values(**values).on_conflict_do_update(
                index_elements=["session_id"],
                set_={"selected_skill_ids_json": values["selected_skill_ids_json"], "updated_at": now},
            ))
        return msg

    def commit_legacy_chat_user_turn(
        self, snapshot: Dict[str, Any], content: str, selected_skill_ids: Optional[List[str]] = None,
        *, state_disposition: str = "legacy-unaware",
    ) -> Dict[str, Any]:
        """Bind a compatibility request without confirming stock or advancing version.

        Current state-aware writers use full snapshot CAS. Only an explicitly
        non-invalidating turn advances the trusted user anchor. Truly unaware
        legacy callers retain their old instance-only/conservative semantics.
        """
        if state_disposition not in {"preserve", "invalidate", "legacy-unaware"}:
            raise ValueError("Unknown Chat compatibility state disposition")
        session_id = snapshot["session_id"]

        def write(session: Session) -> Dict[str, Any]:
            state = session.get(ConversationSessionState, session_id)
            if (state is None or not snapshot["session_generation"]
                    or state.session_generation != snapshot["session_generation"]):
                raise ChatSessionStateConflict()
            if state_disposition != "legacy-unaware" and (
                state.state_version != snapshot["session_state_version"]
                or self._chat_message_anchor(self._latest_chat_user(session, session_id))
                != snapshot["latest_user_anchor"]
            ):
                raise ChatSessionStateConflict()
            message = self._insert_conversation_user_turn(session, session_id, content, selected_skill_ids)
            if state_disposition == "preserve":
                state.last_accepted_user_message_id = int(message.id)
            return {"session_id": session_id, "session_generation": state.session_generation,
                    "user_message_id": int(message.id), "user_message_anchor": self._chat_message_anchor(message)}

        return self._run_write_transaction("commit_legacy_chat_user_turn", write)

    def get_conversation_session_selected_skill_ids(
        self,
        session_id: str,
    ) -> Optional[List[str]]:
        """Return the saved Skill selection, or None when the session has no state row."""
        with self.session_scope() as session:
            state = session.get(ConversationSessionState, session_id)
            if state is None:
                return None
            return json.loads(state.selected_skill_ids_json)

    def get_conversation_history(self, session_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """
        获取 Agent 对话历史
        """
        with self.session_scope() as session:
            stmt = select(ConversationMessage).filter(
                ConversationMessage.session_id == session_id
            ).order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc()).limit(limit)
            messages = session.execute(stmt).scalars().all()

            # 倒序返回，保证时间顺序
            return [{"role": msg.role, "content": msg.content} for msg in reversed(messages)]

    def get_visible_conversation_messages(self, session_id: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Return visible user/assistant conversation messages in chronological order."""
        with self.session_scope() as session:
            stmt = (
                select(ConversationMessage)
                .where(
                    and_(
                        ConversationMessage.session_id == session_id,
                        ConversationMessage.role.in_(["user", "assistant"]),
                    )
                )
                .order_by(ConversationMessage.created_at, ConversationMessage.id)
            )
            if limit is not None:
                stmt = (
                    stmt.order_by(None)
                    .order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc())
                    .limit(limit)
                )
            messages = session.execute(stmt).scalars().all()
            if limit is not None:
                messages = list(reversed(messages))
            return [
                {
                    "id": msg.id,
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": msg.created_at,
                }
                for msg in messages
                if msg.content
            ]

    def get_conversation_summary(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Return the rolling summary for a conversation session, if present."""
        with self.session_scope() as session:
            stmt = select(ConversationSummary).where(
                ConversationSummary.session_id == session_id
            )
            row = session.execute(stmt).scalar_one_or_none()
            if row is None:
                return None
            return {
                "id": row.id,
                "session_id": row.session_id,
                "summary": row.summary,
                "covered_message_id": row.covered_message_id,
                "source_message_count": row.source_message_count,
                "estimated_tokens": row.estimated_tokens,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
            }

    def save_agent_provider_turn(
        self,
        *,
        session_id: str,
        run_id: str,
        provider: str,
        model: str,
        anchor_user_message_id: int,
        anchor_assistant_message_id: int,
        messages: List[Dict[str, Any]],
        contains_reasoning: bool,
        contains_tool_calls: bool,
        contains_thinking_blocks: bool,
        must_roundtrip: bool,
        estimated_tokens: int,
        accepted_turn: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        """Persist one provider protocol trace and enforce per-model retention."""
        def write(session: Session) -> Optional[int]:
            if accepted_turn is not None:
                if (not self._chat_accepted_source_matches(session, session_id, accepted_turn)
                        or anchor_user_message_id != accepted_turn["user_message_id"]):
                    return None
                if anchor_assistant_message_id:
                    assistant = session.get(ConversationMessage, anchor_assistant_message_id)
                    if assistant is None or assistant.session_id != session_id or assistant.role != "assistant":
                        return None
            else:
                self._check_legacy_chat_write(session, session_id)
            row = AgentProviderTurn(
                session_id=session_id,
                run_id=run_id,
                provider=provider,
                model=model,
                anchor_user_message_id=int(anchor_user_message_id or 0),
                anchor_assistant_message_id=int(anchor_assistant_message_id or 0),
                messages_json=json.dumps(messages or [], ensure_ascii=False, default=str),
                contains_reasoning=bool(contains_reasoning),
                contains_tool_calls=bool(contains_tool_calls),
                contains_thinking_blocks=bool(contains_thinking_blocks),
                must_roundtrip=bool(must_roundtrip),
                estimated_tokens=int(estimated_tokens or 0),
            )
            session.add(row)
            session.flush()
            row_id = int(row.id)
            if row.must_roundtrip:
                self._trim_agent_provider_turns(
                    session=session,
                    session_id=session_id,
                    provider=provider,
                    model=model,
                    keep=PROVIDER_TRACE_RETENTION_LIMIT,
                )
            return row_id

        return self._run_write_transaction("save_agent_provider_turn", write)

    def get_agent_provider_turns(
        self,
        session_id: str,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        must_roundtrip_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """Return provider trace turns in chronological order."""
        with self.session_scope() as session:
            return self._read_agent_provider_turns(
                session, session_id, provider=provider, model=model,
                must_roundtrip_only=must_roundtrip_only,
            )

    @staticmethod
    def _read_agent_provider_turns(
        session: Session, session_id: str, *, provider: Optional[str] = None,
        model: Optional[str] = None, must_roundtrip_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """Use the caller's read transaction for history/trace instance binding."""
        conditions = [AgentProviderTurn.session_id == session_id]
        if provider:
            conditions.append(AgentProviderTurn.provider == provider)
        if model:
            conditions.append(AgentProviderTurn.model == model)
        if must_roundtrip_only:
            conditions.append(AgentProviderTurn.must_roundtrip.is_(True))
        rows = session.execute(select(AgentProviderTurn).where(and_(*conditions)).order_by(
            AgentProviderTurn.created_at, AgentProviderTurn.id,
        )).scalars().all()
        result = []
        for row in rows:
            try:
                messages = json.loads(row.messages_json or "[]")
            except json.JSONDecodeError as exc:
                logger.warning(
                    "Invalid provider trace messages_json skipped for session %s turn %s: %s",
                    row.session_id, row.id, exc,
                )
                messages = []
            result.append({
                "id": row.id,
                "session_id": row.session_id,
                "run_id": row.run_id,
                "provider": row.provider,
                "model": row.model,
                "anchor_user_message_id": row.anchor_user_message_id,
                "anchor_assistant_message_id": row.anchor_assistant_message_id,
                "messages": messages if isinstance(messages, list) else [],
                "messages_json": row.messages_json,
                "contains_reasoning": row.contains_reasoning,
                "contains_tool_calls": row.contains_tool_calls,
                "contains_thinking_blocks": row.contains_thinking_blocks,
                "must_roundtrip": row.must_roundtrip,
                "estimated_tokens": row.estimated_tokens,
                "created_at": row.created_at,
            })
        return result

    def _trim_agent_provider_turns(
        self,
        *,
        session: Session,
        session_id: str,
        provider: str,
        model: str,
        keep: int,
    ) -> int:
        old_ids_stmt = (
            select(AgentProviderTurn.id)
            .where(
                and_(
                    AgentProviderTurn.session_id == session_id,
                    AgentProviderTurn.provider == provider,
                    AgentProviderTurn.model == model,
                    AgentProviderTurn.must_roundtrip.is_(True),
                )
            )
            .order_by(AgentProviderTurn.created_at.desc(), AgentProviderTurn.id.desc())
            .offset(max(0, int(keep)))
        )
        old_ids = list(session.execute(old_ids_stmt).scalars().all())
        if not old_ids:
            return 0
        result = session.execute(
            delete(AgentProviderTurn).where(AgentProviderTurn.id.in_(old_ids))
        )
        return int(result.rowcount or 0)

    def upsert_conversation_summary(
        self,
        session_id: str,
        summary: str,
        covered_message_id: int,
        source_message_count: int,
        estimated_tokens: int,
        *, source_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Optional[bool]:
        """Create or update the rolling summary for a conversation session."""
        def write(session: Session) -> Optional[bool]:
            if source_snapshot is not None:
                state = session.get(ConversationSessionState, session_id)
                if (source_snapshot["session_id"] != session_id or state is None
                        or not source_snapshot["session_generation"]
                        or state.session_generation != source_snapshot["session_generation"]):
                    return False
                current = session.execute(select(ConversationSummary).where(
                    ConversationSummary.session_id == session_id
                )).scalar_one_or_none()
                previous = source_snapshot["summary"]
                if (current is None) != (previous is None):
                    return False
                previous_covered = int(previous["covered_message_id"]) if previous else 0
                if current is not None and current.covered_message_id != previous_covered:
                    return False
                if covered_message_id <= previous_covered:
                    return False
                sources = [item for item in source_snapshot["messages"]
                           if previous_covered < item["id"] <= covered_message_id]
                if not sources or not any(item["id"] == covered_message_id for item in sources):
                    return False
                for item in sources:
                    source = session.get(ConversationMessage, item["id"])
                    if source is None or source.session_id != session_id or self._chat_message_anchor(source) != (
                        item["id"], item["role"], item["created_at"]
                    ):
                        return False
            else:
                self._check_legacy_chat_write(session, session_id)
            now = datetime.now()
            values = {
                "session_id": session_id,
                "summary": summary,
                "covered_message_id": int(covered_message_id or 0),
                "source_message_count": int(source_message_count or 0),
                "estimated_tokens": int(estimated_tokens or 0),
                "updated_at": now,
            }
            stmt = sqlite_insert(ConversationSummary).values(**values)
            session.execute(
                stmt.on_conflict_do_update(
                    index_elements=["session_id"],
                    set_=values,
                )
            )
            return True if source_snapshot is not None else None

        return self._run_write_transaction("upsert_conversation_summary", write)

    def conversation_session_exists(self, session_id: str) -> bool:
        """Return True when at least one message exists for the given session."""
        with self.session_scope() as session:
            stmt = (
                select(ConversationMessage.id)
                .where(ConversationMessage.session_id == session_id)
                .limit(1)
            )
            return session.execute(stmt).scalar() is not None

    def get_chat_sessions(
        self,
        limit: int = 50,
        session_prefix: Optional[str] = None,
        extra_session_ids: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """
        获取聊天会话列表（从 conversation_messages 聚合）

        Args:
            limit: Maximum number of sessions to return.
            session_prefix: If provided, only return sessions whose session_id
                starts with this prefix.  Used for per-user isolation (e.g.
                ``"telegram_12345"``).
            extra_session_ids: Optional exact session ids to include in
                addition to the scoped prefix.

        Returns:
            按最近活跃时间倒序的会话列表，每条包含 session_id, title, message_count, last_active
        """
        from sqlalchemy import func

        with self.session_scope() as session:
            normalized_prefix = None
            if session_prefix:
                normalized_prefix = session_prefix if session_prefix.endswith(":") else f"{session_prefix}:"
            exact_ids = [sid for sid in (extra_session_ids or []) if sid]

            # 聚合每个 session 的消息数和最后活跃时间
            base = (
                select(
                    ConversationMessage.session_id,
                    func.count(ConversationMessage.id).label("message_count"),
                    func.min(ConversationMessage.created_at).label("created_at"),
                    func.max(ConversationMessage.created_at).label("last_active"),
                )
            )
            conditions = []
            if normalized_prefix:
                conditions.append(ConversationMessage.session_id.startswith(normalized_prefix))
            if exact_ids:
                conditions.append(ConversationMessage.session_id.in_(exact_ids))
            if conditions:
                base = base.where(or_(*conditions))
            stmt = (
                base
                .group_by(ConversationMessage.session_id)
                .order_by(desc(func.max(ConversationMessage.created_at)))
                .limit(limit)
            )
            rows = session.execute(stmt).all()

            results = []
            for row in rows:
                sid = row.session_id
                # 取该会话第一条 user 消息作为标题
                first_user_msg = session.execute(
                    select(ConversationMessage.content)
                    .where(
                        and_(
                            ConversationMessage.session_id == sid,
                            ConversationMessage.role == "user",
                        )
                    )
                    .order_by(ConversationMessage.created_at, ConversationMessage.id)
                    .limit(1)
                ).scalar()
                title = (first_user_msg or "新对话")[:60]

                results.append({
                    "session_id": sid,
                    "title": title,
                    "message_count": row.message_count,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "last_active": row.last_active.isoformat() if row.last_active else None,
                })
            return results

    def get_conversation_messages(self, session_id: str, limit: int = 100) -> List[Dict[str, Any]]:
        """
        获取单个会话的完整消息列表（用于前端恢复历史）
        """
        with self.session_scope() as session:
            stmt = (
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session_id)
                .order_by(ConversationMessage.created_at, ConversationMessage.id)
                .limit(limit)
            )
            messages = session.execute(stmt).scalars().all()
            return [
                {
                    "id": str(msg.id),
                    "role": msg.role,
                    "content": msg.content,
                    "created_at": msg.created_at.isoformat() if msg.created_at else None,
                }
                for msg in messages
            ]

    def delete_conversation_session(self, session_id: str) -> int:
        """
        删除指定会话的所有消息

        Returns:
            删除的消息数
        """
        def write(session: Session) -> int:
            session.execute(
                delete(ConversationSessionState).where(
                    ConversationSessionState.session_id == session_id
                )
            )
            session.execute(
                delete(AgentProviderTurn).where(
                    AgentProviderTurn.session_id == session_id
                )
            )
            session.execute(
                delete(ConversationSummary).where(
                    ConversationSummary.session_id == session_id
                )
            )
            result = session.execute(
                delete(ConversationMessage).where(
                    ConversationMessage.session_id == session_id
                )
            )
            return result.rowcount

        return self._run_write_transaction("delete_conversation_session", write)

    # ------------------------------------------------------------------
    # LLM usage tracking
    # ------------------------------------------------------------------

    def record_llm_usage(
        self,
        call_type: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        stock_code: Optional[str] = None,
        **telemetry: Any,
    ) -> None:
        """Append one LLM call record to llm_usage."""
        row_values: Dict[str, Any] = {
            "call_type": call_type,
            "model": model or "unknown",
            "stock_code": stock_code,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        }
        for column in _LLM_USAGE_TELEMETRY_COLUMN_SQL:
            row_values[column] = None if column in _LLM_USAGE_DROPPED_FREE_TEXT_COLUMNS else telemetry.get(column)
        row = LLMUsage(**row_values)
        with self.session_scope() as session:
            session.add(row)

    def get_llm_usage_summary(
        self,
        from_dt: datetime,
        to_dt: datetime,
    ) -> Dict[str, Any]:
        """Return aggregated token usage between from_dt and to_dt.

        Returns a dict with keys:
          total_calls, total_prompt_tokens, total_completion_tokens, total_tokens,
          by_call_type: list of {call_type, calls, prompt_tokens,
            completion_tokens, total_tokens},
          by_model: list of {model, calls, prompt_tokens, completion_tokens,
            total_tokens, max_total_tokens}
        """
        with self.session_scope() as session:
            base_filter = and_(
                LLMUsage.called_at >= from_dt,
                LLMUsage.called_at <= to_dt,
            )

            # Overall totals
            totals = session.execute(
                select(
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.prompt_tokens), 0).label("prompt_tokens"),
                    func.coalesce(func.sum(LLMUsage.completion_tokens), 0).label("completion_tokens"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                ).where(base_filter)
            ).one()

            # Breakdown by call_type
            by_type_rows = session.execute(
                select(
                    LLMUsage.call_type,
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.prompt_tokens), 0).label("prompt_tokens"),
                    func.coalesce(func.sum(LLMUsage.completion_tokens), 0).label("completion_tokens"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                )
                .where(base_filter)
                .group_by(LLMUsage.call_type)
                .order_by(desc(func.sum(LLMUsage.total_tokens)))
            ).all()

            # Breakdown by model
            by_model_rows = session.execute(
                select(
                    LLMUsage.model,
                    func.count(LLMUsage.id).label("calls"),
                    func.coalesce(func.sum(LLMUsage.prompt_tokens), 0).label("prompt_tokens"),
                    func.coalesce(func.sum(LLMUsage.completion_tokens), 0).label("completion_tokens"),
                    func.coalesce(func.sum(LLMUsage.total_tokens), 0).label("tokens"),
                    func.coalesce(func.max(LLMUsage.total_tokens), 0).label("max_total_tokens"),
                )
                .where(base_filter)
                .group_by(LLMUsage.model)
                .order_by(desc(func.sum(LLMUsage.total_tokens)))
            ).all()

        return {
            "total_calls": totals.calls,
            "total_prompt_tokens": totals.prompt_tokens,
            "total_completion_tokens": totals.completion_tokens,
            "total_tokens": totals.tokens,
            "by_call_type": [
                {
                    "call_type": r.call_type,
                    "calls": r.calls,
                    "prompt_tokens": r.prompt_tokens,
                    "completion_tokens": r.completion_tokens,
                    "total_tokens": r.tokens,
                }
                for r in by_type_rows
            ],
            "by_model": [
                {
                    "model": r.model,
                    "calls": r.calls,
                    "prompt_tokens": r.prompt_tokens,
                    "completion_tokens": r.completion_tokens,
                    "total_tokens": r.tokens,
                    "max_total_tokens": r.max_total_tokens,
                }
                for r in by_model_rows
            ],
        }

    def get_llm_usage_records(
        self,
        from_dt: datetime,
        to_dt: datetime,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return recent LLM usage audit rows between from_dt and to_dt.

        Each row contains id, call_type, model, stock_code, prompt_tokens,
        completion_tokens, total_tokens, and called_at. Results are ordered by
        newest call first, and limit is clamped to the public API range.
        """
        normalized_limit = max(1, min(int(limit or 50), 200))
        with self.session_scope() as session:
            rows = session.execute(
                select(
                    LLMUsage.id,
                    LLMUsage.call_type,
                    LLMUsage.model,
                    LLMUsage.stock_code,
                    LLMUsage.prompt_tokens,
                    LLMUsage.completion_tokens,
                    LLMUsage.total_tokens,
                    LLMUsage.called_at,
                )
                .where(
                    and_(
                        LLMUsage.called_at >= from_dt,
                        LLMUsage.called_at <= to_dt,
                    )
                )
                .order_by(desc(LLMUsage.called_at), desc(LLMUsage.id))
                .limit(normalized_limit)
            ).all()

        return [
            {
                "id": r.id,
                "call_type": r.call_type,
                "model": r.model,
                "stock_code": r.stock_code,
                "prompt_tokens": r.prompt_tokens,
                "completion_tokens": r.completion_tokens,
                "total_tokens": r.total_tokens,
                "called_at": r.called_at,
            }
            for r in rows
        ]


# 便捷函数
def get_db() -> DatabaseManager:
    """获取数据库管理器实例的快捷方式"""
    return DatabaseManager.get_instance()


def persist_llm_usage(
    usage: Dict[str, Any],
    model: str,
    call_type: str,
    stock_code: Optional[str] = None,
) -> None:
    """Fire-and-forget: write one LLM call record to llm_usage. Never raises."""
    try:
        if usage is None:
            usage = {}
        prompt_cache_telemetry_disabled = bool(
            getattr(usage, _LLM_PROMPT_CACHE_TELEMETRY_DISABLED_ATTR, False)
        )
        prompt_tokens = _coerce_llm_usage_non_negative_int(usage.get("prompt_tokens")) or 0
        completion_tokens = _coerce_llm_usage_non_negative_int(usage.get("completion_tokens")) or 0
        total_tokens = _coerce_llm_usage_non_negative_int(usage.get("total_tokens")) or 0
        telemetry = {
            column: usage.get(column)
            for column in _LLM_USAGE_TELEMETRY_COLUMN_SQL
        }
        if prompt_cache_telemetry_disabled:
            for column in _LLM_PROMPT_CACHE_TELEMETRY_COLUMNS:
                telemetry[column] = None
        for column in _LLM_USAGE_INTEGER_TELEMETRY_COLUMNS:
            telemetry[column] = _coerce_llm_usage_non_negative_int(telemetry.get(column))
        telemetry["normalized_prompt_tokens"] = (
            telemetry.get("normalized_prompt_tokens")
            if telemetry.get("normalized_prompt_tokens") is not None
            else prompt_tokens
        )
        telemetry["normalized_completion_tokens"] = (
            telemetry.get("normalized_completion_tokens")
            if telemetry.get("normalized_completion_tokens") is not None
            else completion_tokens
        )
        telemetry["normalized_total_tokens"] = (
            telemetry.get("normalized_total_tokens")
            if telemetry.get("normalized_total_tokens") is not None
            else total_tokens
        )
        has_usage_payload = bool(usage.get("provider_usage_json")) or any(
            key in usage
            for key in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "normalized_prompt_tokens",
                "normalized_completion_tokens",
                "normalized_total_tokens",
            )
        )
        if not prompt_cache_telemetry_disabled:
            telemetry["cache_capability"] = usage.get("cache_capability") or "unknown"
            telemetry["cache_eligibility"] = usage.get("cache_eligibility") or "unknown"
            telemetry["cache_observation"] = usage.get("cache_observation") or (
                "no_usage" if not has_usage_payload else "unknown"
            )
        db = DatabaseManager.get_instance()
        db.record_llm_usage(
            call_type=call_type,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            stock_code=stock_code,
            **telemetry,
        )
    except Exception as exc:
        logging.getLogger(__name__).warning("[LLM usage] failed to persist usage record: %s", exc)


def _coerce_llm_usage_non_negative_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value < 0 or not value.is_integer():
            return None
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text or not text.isdigit():
            return None
        return int(text)
    return None


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.DEBUG)
    
    db = get_db()
    
    print("=== 数据库测试 ===")
    print(f"数据库初始化成功")
    
    # 测试检查今日数据
    has_data = db.has_today_data('600519')
    print(f"茅台今日是否有数据: {has_data}")
    
    # 测试保存数据
    test_df = pd.DataFrame({
        'date': [date.today()],
        'open': [1800.0],
        'high': [1850.0],
        'low': [1780.0],
        'close': [1820.0],
        'volume': [10000000],
        'amount': [18200000000],
        'pct_chg': [1.5],
        'ma5': [1810.0],
        'ma10': [1800.0],
        'ma20': [1790.0],
        'volume_ratio': [1.2],
    })
    
    saved = db.save_daily_data(test_df, '600519', 'TestSource')
    print(f"保存测试数据: {saved} 条")
    
    # 测试获取上下文
    context = db.get_analysis_context('600519')
    print(f"分析上下文: {context}")
