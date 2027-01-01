# -*- coding: utf-8 -*-
"""Portfolio service for P0 account/events/snapshot workflow."""

from __future__ import annotations

import json
import logging
import math
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from numbers import Real
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import pandas as pd
from sqlalchemy.exc import IntegrityError

from data_provider.base import canonical_stock_code, normalize_stock_code
from src.config import get_config
from src.core.trading_calendar import get_completed_trading_date
from src.repositories.portfolio_repo import (
    DuplicateTradeDedupHashError,
    DuplicateTradeUidError,
    FxQuoteChanged,
    PortfolioBusyError as RepoPortfolioBusyError,
    PortfolioRepository,
    SnapshotBasis,
)

logger = logging.getLogger(__name__)

PortfolioBusyError = RepoPortfolioBusyError

try:
    import yfinance as yf
except Exception:  # pragma: no cover - optional dependency path
    yf = None

EPS = 1e-8
SHORTFALL_REL_TOL = 1e-12
_QUANTITY_EPS = Fraction(str(EPS))
VALID_MARKETS = {"cn", "hk", "us", "jp", "kr", "tw", "au"}
PARTIAL_VALUATION_MARKETS = {"jp", "kr", "tw", "au"}
VALID_COST_METHODS = {"fifo", "avg"}
VALID_SIDES = {"buy", "sell"}
VALID_CASH_DIRECTIONS = {"in", "out"}
VALID_CORPORATE_ACTIONS = {"cash_dividend", "split_adjustment"}
AGGREGATE_CURRENCY = "CNY"
LEGACY_CNY_DEFAULT_MARKETS = frozenset({"jp", "kr", "tw"})
PORTFOLIO_FX_REFRESH_DISABLED_REASON = "portfolio_fx_update_disabled"
PORTFOLIO_REALTIME_QUOTE_MAX_WORKERS = 4


def _portfolio_limitations_for_market(market: str) -> List[str]:
    """Return explicit snapshot limitations for markets with partial valuation semantics."""

    if market not in PARTIAL_VALUATION_MARKETS:
        return []
    return [
        "realtime_quote_best_effort",
        "fx_and_cost_basis_partial",
        "sector_and_risk_metrics_limited",
    ]


def _shortfall_not_expanded(
    current: float,
    baseline_oversold: bool,
    baseline: float,
) -> bool:
    """Allow an oversell only when the same sell was already oversold and did not expand."""
    if not baseline_oversold:
        return False
    return current <= baseline * (1.0 + SHORTFALL_REL_TOL)


def _merge_portfolio_limitations(*groups: Iterable[str]) -> List[str]:
    merged: List[str] = []
    seen: Set[str] = set()
    for group in groups:
        for item in group:
            if item and item not in seen:
                seen.add(item)
                merged.append(item)
    return merged


class PortfolioConflictError(Exception):
    """Raised when request conflicts with existing portfolio state."""


class PortfolioOversellError(ValueError):
    """Raised when a sell would exceed the available position quantity."""

    def __init__(
        self,
        *,
        symbol: str,
        trade_date: Optional[date],
        requested_quantity: float,
        available_quantity: float,
    ) -> None:
        self.symbol = symbol
        self.trade_date = trade_date
        self.requested_quantity = float(requested_quantity)
        self.available_quantity = max(0.0, float(available_quantity))
        date_hint = f" on {trade_date.isoformat()}" if trade_date is not None else ""
        super().__init__(
            "Oversell detected for "
            f"{symbol}{date_hint}: requested={round(self.requested_quantity, 8)}, "
            f"available={round(self.available_quantity, 8)}"
        )


@dataclass
class FxQuality:
    """Track unreliable conversions separately from normal quote carry-forward."""

    used_fallback: bool = False
    quotes: Dict[Tuple[str, str, date], Optional[Tuple[float, bool, str, date]]] = field(default_factory=dict)

    def inputs(self) -> list:
        return [
            [base, target, day.isoformat(), self.signature(quote)]
            for (base, target, day), quote in self.quotes.items()
        ]

    @staticmethod
    def signature(quote: Optional[Tuple[float, bool, str, date]]) -> Optional[list]:
        if quote is None:
            return None
        rate, stale, method, day = quote
        return [rate, stale, method, day.isoformat()]


@dataclass
class _AvgState:
    quantity: Fraction = Fraction(0)
    total_cost: Fraction = Fraction(0)
    legacy_quantity: float = 0.0

    def buy(self, quantity: float, cost: Fraction = Fraction(0)) -> None:
        self.quantity += Fraction(str(quantity))
        self.legacy_quantity += quantity
        self.total_cost += cost

    def split(self, ratio: float) -> None:
        self.quantity *= Fraction(str(ratio))
        self.legacy_quantity *= ratio


@dataclass(frozen=True)
class _ResolvedPositionPrice:
    price: float
    source: str
    price_date: Optional[date]
    is_stale: bool
    is_available: bool
    provider: Optional[str] = None


_CloseLookup = Callable[[str, str], _ResolvedPositionPrice]


def make_close_lookup(
    repo: PortfolioRepository, as_of: date, *, current_time: datetime, server_day: Optional[date] = None,
) -> _CloseLookup:
    """Use one market clock for price selection and freshness across all quote keys."""

    @lru_cache(maxsize=None)
    def completed_session(market: str) -> Optional[date]:
        # A batch can target a session already completed ahead of its reference
        # timezone. Only explicit historical valuations cap the exchange clock.
        if server_day is not None and as_of > server_day:
            return None
        cutoff = as_of if server_day is not None and as_of < server_day else None
        return get_completed_trading_date(market, current_time=current_time, as_of=cutoff)

    def lookup_close(market: str, symbol: str) -> _ResolvedPositionPrice:
        completed = completed_session(market)
        # Only a verified close may extend the current price lookup past the
        # server day. Ledger events and FX remain bounded by the snapshot date.
        through = max(as_of, completed) if completed is not None else as_of
        close = repo.get_latest_close_with_date(
            symbol=symbol, as_of=through, market=market, completed=completed,
        )
        if close is not None:
            close_price, close_date = close
            if close_price > 0:
                return _ResolvedPositionPrice(
                    price=float(close_price),
                    source="history_close",
                    price_date=close_date,
                    # The server may be a day ahead while the exchange is still trading.
                    is_stale=close_date < (completed or as_of),
                    is_available=True,
                )

        return _ResolvedPositionPrice(
            price=0.0,
            source="missing",
            price_date=None,
            is_stale=True,
            is_available=False,
        )

    return lookup_close


class PortfolioService:
    """Business logic for account CRUD, event writes, and snapshot replay."""

    def __init__(self, repo: Optional[PortfolioRepository] = None):
        self.repo = repo or PortfolioRepository()

    def _get_ledger_scope_info(self) -> Tuple[Optional[str], List[str]]:
        info_getter = getattr(self.repo, "get_ledger_scope_info", None)
        if callable(info_getter):
            raw = info_getter()
            if isinstance(raw, tuple) and len(raw) == 2:
                scope, ancestors = raw
                clean_scope = scope.strip() if isinstance(scope, str) and scope.strip() else None
                clean_ancestors = (
                    [item.strip() for item in ancestors if isinstance(item, str) and item.strip()]
                    if isinstance(ancestors, list)
                    else []
                )
                return clean_scope, clean_ancestors
        getter = getattr(self.repo, "get_ledger_scope", None)
        if callable(getter):
            value = getter()
            if isinstance(value, str) and value.strip():
                return value.strip(), []
        return None, []

    def _scope_info_after_commit(self) -> Tuple[Optional[str], List[str]]:
        """Only enrich an already committed response. Never use this for identity checks."""
        try:
            return self._get_ledger_scope_info()
        except Exception as exc:
            # The write is durable. Reporting failure could prompt a duplicate trade.
            logger.warning("Optional ledger scope unavailable for portfolio response (%s)", type(exc).__name__)
            return None, []

    def get_ledger_scope(self) -> Optional[str]:
        """Return optional scope metadata for a completed write, delete or import."""
        scope, _ = self._scope_info_after_commit()
        return scope

    def _with_committed_scope(self, result: Dict[str, Any]) -> Dict[str, Any]:
        scope = self.get_ledger_scope()
        if scope:
            result["ledger_scope"] = scope
        return result

    # ------------------------------------------------------------------
    # Account CRUD
    # ------------------------------------------------------------------
    def create_account(
        self,
        *,
        name: str,
        broker: Optional[str],
        market: str,
        base_currency: str,
        owner_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        name_norm = (name or "").strip()
        if not name_norm:
            raise ValueError("name is required")
        market_norm = self._normalize_market(market)
        base_currency_norm = self._normalize_currency(base_currency)
        row = self.repo.create_account(
            name=name_norm,
            broker=(broker or "").strip() or None,
            market=market_norm,
            base_currency=base_currency_norm,
            owner_id=(owner_id or "").strip() or None,
        )
        ledger_scope, previous_scopes = self._scope_info_after_commit()
        return self._account_to_dict(
            row,
            ledger_scope=ledger_scope,
            previous_ledger_scopes=previous_scopes,
        )

    def list_accounts(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        rows = self.repo.list_accounts(include_inactive=include_inactive)
        ledger_scope, previous_scopes = self._get_ledger_scope_info()
        return [
            self._account_to_dict(
                r,
                ledger_scope=ledger_scope,
                previous_ledger_scopes=previous_scopes,
            )
            for r in rows
        ]

    def update_account(
        self,
        account_id: int,
        *,
        name: Optional[str] = None,
        broker: Optional[str] = None,
        market: Optional[str] = None,
        base_currency: Optional[str] = None,
        owner_id: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        fields: Dict[str, Any] = {}
        if name is not None:
            name_norm = name.strip()
            if not name_norm:
                raise ValueError("name is required")
            fields["name"] = name_norm
        if broker is not None:
            fields["broker"] = broker.strip() or None
        if market is not None:
            fields["market"] = self._normalize_market(market)
        if base_currency is not None:
            fields["base_currency"] = self._normalize_currency(base_currency)
        if owner_id is not None:
            fields["owner_id"] = owner_id.strip() or None
        if is_active is not None:
            fields["is_active"] = bool(is_active)
        if not fields:
            raise ValueError("No fields provided for update")

        row = self.repo.update_account(account_id, fields)
        if row is None:
            return None
        ledger_scope, previous_scopes = self._scope_info_after_commit()
        return self._account_to_dict(
            row,
            ledger_scope=ledger_scope,
            previous_ledger_scopes=previous_scopes,
        )

    def deactivate_account(self, account_id: int) -> bool:
        return self.repo.deactivate_account(account_id)

    # ------------------------------------------------------------------
    # Event writes
    # ------------------------------------------------------------------
    def portfolio_write_session(self):
        """Yield a write transaction the caller owns and must exit.

        A batch import holds this across its conflict check and every insert, so
        a concurrent writer (e.g. the Portfolio API) cannot interleave between
        them: SQLite serializes writers at ``BEGIN IMMEDIATE``.
        """
        return self.repo.portfolio_write_session()

    def record_trade(
        self,
        *,
        account_id: int,
        symbol: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        fee: float = 0.0,
        tax: float = 0.0,
        market: Optional[str] = None,
        currency: Optional[str] = None,
        trade_uid: Optional[str] = None,
        dedup_hash: Optional[str] = None,
        note: Optional[str] = None,
        include_ledger_scope: bool = True,
    ) -> Dict[str, Any]:
        with self.repo.portfolio_write_session() as session:
            result = self._record_trade_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol,
                trade_date=trade_date,
                side=side,
                quantity=quantity,
                price=price,
                fee=fee,
                tax=tax,
                market=market,
                currency=currency,
                trade_uid=trade_uid,
                dedup_hash=dedup_hash,
                note=note,
            )
        return self._with_committed_scope(result) if include_ledger_scope else result

    def record_trade_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        fee: float = 0.0,
        tax: float = 0.0,
        market: Optional[str] = None,
        currency: Optional[str] = None,
        trade_uid: Optional[str] = None,
        dedup_hash: Optional[str] = None,
        note: Optional[str] = None,
        defer_future_validation: bool = False,
    ) -> Dict[str, Any]:
        """Insert one trade into an already-open write transaction.

        A batch may defer validation of later sales until all of a symbol's
        trades have been staged. It must then validate the affected position
        timelines before releasing its savepoint.
        """
        with session.begin_nested():
            return self._record_trade_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol,
                trade_date=trade_date,
                side=side,
                quantity=quantity,
                price=price,
                fee=fee,
                tax=tax,
                market=market,
                currency=currency,
                trade_uid=trade_uid,
                dedup_hash=dedup_hash,
                note=note,
                defer_future_validation=defer_future_validation,
            )

    def _record_trade_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        fee: float = 0.0,
        tax: float = 0.0,
        market: Optional[str] = None,
        currency: Optional[str] = None,
        trade_uid: Optional[str] = None,
        dedup_hash: Optional[str] = None,
        note: Optional[str] = None,
        defer_future_validation: bool = False,
    ) -> Dict[str, Any]:
        side_norm = (side or "").strip().lower()
        if side_norm not in VALID_SIDES:
            raise ValueError("side must be buy or sell")
        for field, value in (("quantity", quantity), ("price", price), ("fee", fee), ("tax", tax)):
            if not math.isfinite(value):
                raise ValueError(f"{field} must be finite")
        if quantity <= 0 or price <= 0:
            raise ValueError("quantity and price must be > 0")
        if fee < 0 or tax < 0:
            raise ValueError("fee and tax must be >= 0")
        symbol_norm = self._normalize_symbol_for_storage(symbol)
        if not symbol_norm:
            raise ValueError("symbol is required")
        trade_uid_norm = (trade_uid or "").strip() or None
        dedup_hash_norm = (dedup_hash or "").strip() or None
        try:
            account = self._require_active_account_in_session(session=session, account_id=account_id)
            market_norm = self._normalize_market(market or account.market)
            self._validate_trade_identity(
                account_id=account_id,
                trade_uid=trade_uid_norm,
                dedup_hash=dedup_hash_norm,
                session=session,
            )
            if side_norm == "sell":
                self._normalize_symbol_for_position(symbol, strict=True)
            currency_norm = self._resolve_event_currency_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol,
                market=market_norm,
                currency=currency,
                event_date=trade_date,
                event_kind=side_norm,
                required_quantity=float(quantity),
            )
            if side_norm == "sell" and defer_future_validation:
                self._validate_sell_quantity(
                    account_id=account_id,
                    symbol=symbol,
                    market=market_norm,
                    currency=currency_norm,
                    trade_date=trade_date,
                    quantity=float(quantity),
                    session=session,
                )
            baseline_shortfalls = (
                self._collect_position_oversell_shortfalls(
                    session=session,
                    account_id=account_id,
                    symbol=symbol_norm,
                    market=market_norm,
                    currency=currency_norm,
                )
                if (side_norm == "sell" and not defer_future_validation)
                else None
            )
            row = self.repo.add_trade_in_session(
                session=session,
                account_id=account_id,
                trade_uid=trade_uid_norm,
                symbol=symbol_norm,
                market=market_norm,
                currency=currency_norm,
                trade_date=trade_date,
                side=side_norm,
                quantity=float(quantity),
                price=float(price),
                fee=float(fee),
                tax=float(tax),
                note=(note or "").strip() or None,
                dedup_hash=dedup_hash_norm,
            )
            if side_norm == "sell" and not defer_future_validation:
                self.validate_position_timeline_in_session(
                    session=session, account_id=account_id, symbol=symbol_norm,
                    market=market_norm, currency=currency_norm,
                    baseline_shortfalls=baseline_shortfalls,
                )
            return {"id": int(row.id)}
        except (DuplicateTradeUidError, DuplicateTradeDedupHashError) as exc:
            raise PortfolioConflictError(str(exc)) from exc

    def record_cash_ledger(
        self,
        *,
        account_id: int,
        event_date: date,
        direction: str,
        amount: float,
        currency: Optional[str] = None,
        note: Optional[str] = None,
        source_uid: Optional[str] = None,
    ) -> Dict[str, Any]:
        direction_norm = (direction or "").strip().lower()
        if direction_norm not in VALID_CASH_DIRECTIONS:
            raise ValueError("direction must be in or out")
        if not math.isfinite(amount):
            raise ValueError("amount must be finite")
        if amount <= 0:
            raise ValueError("amount must be > 0")
        source_uid_norm = (source_uid or "").strip() or None
        try:
            with self.repo.portfolio_write_session() as session:
                account = self._require_active_account_in_session(session=session, account_id=account_id)
                if source_uid_norm and self.repo.has_cash_source_uid_in_session(
                    session=session, account_id=account_id, source_uid=source_uid_norm
                ):
                    raise PortfolioConflictError(
                        f"Duplicate cash source_uid for account_id={account_id}: {source_uid_norm}"
                    )
                currency_norm = self._normalize_currency(currency or account.base_currency)
                row = self.repo.add_cash_ledger_in_session(
                    session=session,
                    account_id=account_id,
                    event_date=event_date,
                    direction=direction_norm,
                    amount=float(amount),
                    currency=currency_norm,
                    note=(note or "").strip() or None,
                    source_uid=source_uid_norm,
                )
                created_id = int(row.id)
        except IntegrityError as exc:
            # The partial UNIQUE index on (account_id, source_uid) is the
            # authoritative guard: a concurrent sync can pass the pre-insert
            # check and then collide at flush/commit time. Only that collision may
            # be reported as a duplicate — unrelated integrity failures (FK/NOT
            # NULL/CHECK from the same block) must surface unchanged.
            err_text = str(getattr(exc, "orig", exc)).lower()
            if source_uid_norm and (
                "ix_portfolio_cash_source_uid" in err_text or "unique" in err_text
            ):
                raise PortfolioConflictError(
                    f"Duplicate cash source_uid for account_id={account_id}: {source_uid_norm}"
                ) from exc
            raise
        return self._with_committed_scope({"id": created_id})

    def record_corporate_action(
        self,
        *,
        account_id: int,
        symbol: str,
        effective_date: date,
        action_type: str,
        market: Optional[str] = None,
        currency: Optional[str] = None,
        cash_dividend_per_share: Optional[float] = None,
        split_ratio: Optional[float] = None,
        note: Optional[str] = None,
    ) -> Dict[str, Any]:
        action_type_norm = (action_type or "").strip().lower()
        if action_type_norm not in VALID_CORPORATE_ACTIONS:
            raise ValueError("action_type must be cash_dividend or split_adjustment")

        for field, value in (("cash_dividend_per_share", cash_dividend_per_share), ("split_ratio", split_ratio)):
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{field} must be finite")

        if action_type_norm == "cash_dividend":
            if cash_dividend_per_share is None or cash_dividend_per_share < 0:
                raise ValueError("cash_dividend_per_share must be >= 0 for cash_dividend")
        if action_type_norm == "split_adjustment":
            if split_ratio is None or split_ratio <= 0:
                raise ValueError("split_ratio must be > 0 for split_adjustment")
        with self.repo.portfolio_write_session() as session:
            account = self._require_active_account_in_session(session=session, account_id=account_id)
            market_norm = self._normalize_market(market or account.market)
            symbol_norm = self._normalize_symbol_for_storage(symbol)
            if not symbol_norm:
                raise ValueError("symbol is required")
            currency_norm = self._resolve_event_currency_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol_norm,
                market=market_norm,
                currency=currency,
                event_date=effective_date,
                event_kind="corporate_action",
            )
            should_validate_split = (
                action_type_norm == "split_adjustment"
                and split_ratio is not None
                and self._is_effective_split_ratio(float(split_ratio))
                and float(split_ratio) < 1.0
            )
            baseline_shortfalls = (
                self._collect_position_oversell_shortfalls(
                    session=session,
                    account_id=account_id,
                    symbol=symbol_norm,
                    market=market_norm,
                    currency=currency_norm,
                    strict=False,
                )
                if should_validate_split
                else None
            )
            row = self.repo.add_corporate_action_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol_norm,
                market=market_norm,
                currency=currency_norm,
                effective_date=effective_date,
                action_type=action_type_norm,
                cash_dividend_per_share=cash_dividend_per_share,
                split_ratio=split_ratio,
                note=(note or "").strip() or None,
            )
            if should_validate_split:
                self.validate_position_timeline_in_session(
                    session=session,
                    account_id=account_id,
                    symbol=symbol_norm,
                    market=market_norm,
                    currency=currency_norm,
                    strict=False,
                    validate_from_key=(effective_date, 1, int(row.id)),
                    baseline_shortfalls=baseline_shortfalls,
                )
            created_id = int(row.id)
        return self._with_committed_scope({"id": created_id})

    def delete_trade_event(self, trade_id: int) -> bool:
        with self.repo.portfolio_write_session() as session:
            row = self.repo.get_trade_in_session(session=session, trade_id=trade_id)
            if row is None:
                return False
            account_id = int(row.account_id)
            symbol = row.symbol
            market = row.market
            currency = row.currency
            trade_date = row.trade_date
            side = (row.side or "").strip().lower()
            baseline_shortfalls = (
                self._collect_position_oversell_shortfalls(
                    session=session,
                    account_id=account_id,
                    symbol=symbol,
                    market=market,
                    currency=currency,
                    strict=False,
                )
                if side == "buy"
                else None
            )
            deleted = self.repo.delete_trade_in_session(session=session, trade_id=trade_id)
            if deleted and side == "buy":
                self.validate_position_timeline_in_session(
                    session=session,
                    account_id=account_id,
                    symbol=symbol,
                    market=market,
                    currency=currency,
                    strict=False,
                    validate_from_key=(trade_date, 2, int(trade_id)),
                    baseline_shortfalls=baseline_shortfalls,
                )
            return deleted

    def delete_cash_ledger_event(self, entry_id: int) -> bool:
        with self.repo.portfolio_write_session() as session:
            return self.repo.delete_cash_ledger_in_session(session=session, entry_id=entry_id)

    def delete_corporate_action_event(self, action_id: int) -> bool:
        with self.repo.portfolio_write_session() as session:
            row = self.repo.get_corporate_action_in_session(session=session, action_id=action_id)
            if row is None:
                return False
            account_id = int(row.account_id)
            symbol = row.symbol
            market = row.market
            currency = row.currency
            effective_date = row.effective_date
            action_type = (row.action_type or "").strip().lower()
            split_ratio = float(row.split_ratio or 0.0)
            should_validate_split = (
                action_type == "split_adjustment"
                and self._is_effective_split_ratio(split_ratio)
                and split_ratio > 1.0
            )
            baseline_shortfalls = (
                self._collect_position_oversell_shortfalls(
                    session=session,
                    account_id=account_id,
                    symbol=symbol,
                    market=market,
                    currency=currency,
                    strict=False,
                )
                if should_validate_split
                else None
            )
            deleted = self.repo.delete_corporate_action_in_session(session=session, action_id=action_id)
            if deleted and should_validate_split:
                self.validate_position_timeline_in_session(
                    session=session,
                    account_id=account_id,
                    symbol=symbol,
                    market=market,
                    currency=currency,
                    strict=False,
                    validate_from_key=(effective_date, 1, int(action_id)),
                    baseline_shortfalls=baseline_shortfalls,
                )
            return deleted

    def list_trade_events(
        self,
        *,
        account_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        symbol: Optional[str] = None,
        side: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        if account_id is not None:
            self._require_active_account(account_id)
        page, page_size = self._validate_paging(page=page, page_size=page_size)
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("date_from must be <= date_to")

        symbol_filters: Optional[List[str]] = None
        if symbol is not None and symbol.strip():
            symbol_filters = self._build_symbol_filter_values(symbol)
            if not symbol_filters:
                raise ValueError("symbol is invalid")

        side_norm: Optional[str] = None
        if side is not None and side.strip():
            side_norm = side.strip().lower()
            if side_norm not in VALID_SIDES:
                raise ValueError("side must be buy or sell")

        rows, total = self.repo.query_trades(
            account_id=account_id,
            date_from=date_from,
            date_to=date_to,
            symbols=symbol_filters,
            side=side_norm,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._trade_row_to_dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def list_cash_ledger_events(
        self,
        *,
        account_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        direction: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        if account_id is not None:
            self._require_active_account(account_id)
        page, page_size = self._validate_paging(page=page, page_size=page_size)
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("date_from must be <= date_to")

        direction_norm: Optional[str] = None
        if direction is not None and direction.strip():
            direction_norm = direction.strip().lower()
            if direction_norm not in VALID_CASH_DIRECTIONS:
                raise ValueError("direction must be in or out")

        rows, total = self.repo.query_cash_ledger(
            account_id=account_id,
            date_from=date_from,
            date_to=date_to,
            direction=direction_norm,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._cash_ledger_row_to_dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def list_corporate_action_events(
        self,
        *,
        account_id: Optional[int] = None,
        date_from: Optional[date] = None,
        date_to: Optional[date] = None,
        symbol: Optional[str] = None,
        action_type: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        if account_id is not None:
            self._require_active_account(account_id)
        page, page_size = self._validate_paging(page=page, page_size=page_size)
        if date_from is not None and date_to is not None and date_from > date_to:
            raise ValueError("date_from must be <= date_to")

        symbol_filters: Optional[List[str]] = None
        if symbol is not None and symbol.strip():
            symbol_filters = self._build_symbol_filter_values(symbol)
            if not symbol_filters:
                raise ValueError("symbol is invalid")

        action_norm: Optional[str] = None
        if action_type is not None and action_type.strip():
            action_norm = action_type.strip().lower()
            if action_norm not in VALID_CORPORATE_ACTIONS:
                raise ValueError("action_type must be cash_dividend or split_adjustment")

        rows, total = self.repo.query_corporate_actions(
            account_id=account_id,
            date_from=date_from,
            date_to=date_to,
            symbols=symbol_filters,
            action_type=action_norm,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._corporate_action_row_to_dict(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    # ------------------------------------------------------------------
    # Snapshot replay
    # ------------------------------------------------------------------
    def get_portfolio_snapshot(
        self,
        *,
        account_id: Optional[int] = None,
        as_of: Optional[date] = None,
        cost_method: str = "fifo",
        include_realtime: bool = True,
        read_only: bool = False,
        snapshot_only: bool = False,
        expected_snapshot: Optional[SnapshotBasis] = None,
        saved_prices: Optional[dict] = None,
        lookup_close: Optional[_CloseLookup] = None,
        unrounded_prices: bool = False,
    ) -> Dict[str, Any]:
        """Replay holdings; read-only callers skip live quotes and snapshot writes."""
        today = date.today()
        as_of_date = as_of or today
        if lookup_close is None:
            lookup_close = make_close_lookup(
                self.repo, as_of_date, current_time=datetime.now(timezone.utc), server_day=today,
            )
        method = self._normalize_cost_method(cost_method)

        if account_id is not None:
            account = self._require_active_account(account_id)
            account_rows = [account]
        else:
            account_rows = self.repo.list_accounts(include_inactive=False)

        accounts_payload: List[Dict[str, Any]] = []
        aggregate_currency = AGGREGATE_CURRENCY
        aggregate = {
            "total_cash": 0.0,
            "total_market_value": 0.0,
            "total_equity": 0.0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "fee_total": 0.0,
            "tax_total": 0.0,
            "fx_stale": False,
            "limitations": [],
        }

        for account in account_rows:
            replay_prices = saved_prices
            for attempt in range(2):
                account_snapshot = self._replay_account(
                    account=account,
                    as_of_date=as_of_date,
                    cost_method=method,
                    include_realtime=include_realtime and not read_only,
                    saved_prices=replay_prices,
                    lookup_close=lookup_close,
                )

                if read_only:
                    break
                try:
                    daily_snapshot = dict(
                        account_id=account.id,
                        snapshot_date=as_of_date,
                        cost_method=method,
                        base_currency=account.base_currency,
                        total_cash=account_snapshot["total_cash"],
                        total_market_value=account_snapshot["total_market_value"],
                        total_equity=account_snapshot["total_equity"],
                        unrealized_pnl=account_snapshot["unrealized_pnl"],
                        realized_pnl=account_snapshot["realized_pnl"],
                        fee_total=account_snapshot["fee_total"],
                        tax_total=account_snapshot["tax_total"],
                        fx_stale=account_snapshot["fx_stale"],
                        fx_quotes=account_snapshot["fx_quotes"],
                        payload=json.dumps(account_snapshot["payload"], ensure_ascii=False),
                    )
                    if snapshot_only:
                        self.repo.upsert_daily_snapshot(**daily_snapshot, expected_snapshot=expected_snapshot)
                    else:
                        self.repo.replace_positions_lots_and_snapshot(
                            **daily_snapshot,
                            positions=account_snapshot["positions_cache"],
                            lots=account_snapshot["lots_cache"],
                            valuation_currency=account.base_currency,
                        )
                    break
                except FxQuoteChanged:
                    if attempt:
                        raise
                    # Retry once with fresh rates and the same observed stock prices.
                    replay_prices = self.snapshot_prices({"positions": account_snapshot["raw_positions"]})
            aggregate["limitations"] = _merge_portfolio_limitations(
                aggregate["limitations"],
                account_snapshot["public"].get("limitations", []),
            )

            cash_cny, stale_cash, _ = self._convert_amount(
                amount=account_snapshot["total_cash"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            mv_cny, stale_mv, _ = self._convert_amount(
                amount=account_snapshot["total_market_value"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            account_snapshot["public"]["total_market_value_aggregate"] = round(mv_cny, 6)
            # Only risk calculations need prices before public snapshot and cache rounding.
            payload = account_snapshot["public"]
            if unrounded_prices:
                payload = {**payload, "positions": account_snapshot["raw_positions"]}
            accounts_payload.append(payload)
            eq_cny, stale_eq, _ = self._convert_amount(
                amount=account_snapshot["total_equity"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            realized_cny, stale_realized, _ = self._convert_amount(
                amount=account_snapshot["realized_pnl"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            unrealized_cny, stale_unrealized, _ = self._convert_amount(
                amount=account_snapshot["unrealized_pnl"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            fee_cny, stale_fee, _ = self._convert_amount(
                amount=account_snapshot["fee_total"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )
            tax_cny, stale_tax, _ = self._convert_amount(
                amount=account_snapshot["tax_total"],
                from_currency=account.base_currency,
                to_currency=aggregate_currency,
                as_of_date=as_of_date,
            )

            aggregate["total_cash"] += cash_cny
            aggregate["total_market_value"] += mv_cny
            aggregate["total_equity"] += eq_cny
            aggregate["realized_pnl"] += realized_cny
            aggregate["unrealized_pnl"] += unrealized_cny
            aggregate["fee_total"] += fee_cny
            aggregate["tax_total"] += tax_cny
            aggregate["fx_stale"] = aggregate["fx_stale"] or any(
                [
                    account_snapshot["fx_stale"],
                    stale_cash,
                    stale_mv,
                    stale_eq,
                    stale_realized,
                    stale_unrealized,
                    stale_fee,
                    stale_tax,
                ]
            )

        return {
            "as_of": as_of_date.isoformat(),
            "cost_method": method,
            "currency": aggregate_currency,
            "account_count": len(account_rows),
            "total_cash": round(aggregate["total_cash"], 6),
            "total_market_value": round(aggregate["total_market_value"], 6),
            "total_equity": round(aggregate["total_equity"], 6),
            "realized_pnl": round(aggregate["realized_pnl"], 6),
            "unrealized_pnl": round(aggregate["unrealized_pnl"], 6),
            "fee_total": round(aggregate["fee_total"], 6),
            "tax_total": round(aggregate["tax_total"], 6),
            "fx_stale": aggregate["fx_stale"],
            "data_quality": "partial" if aggregate["limitations"] else "ok",
            "limitations": aggregate["limitations"],
            "accounts": accounts_payload,
        }

    def refresh_fx_rates(
        self,
        *,
        account_id: Optional[int] = None,
        as_of: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Refresh account FX pairs online with stale fallback when fetch fails."""
        as_of_date = as_of or date.today()
        config = get_config()
        refresh_enabled = bool(getattr(config, "portfolio_fx_update_enabled", True))
        if account_id is not None:
            account_rows = [self._require_active_account(account_id)]
        else:
            account_rows = self.repo.list_accounts(include_inactive=False)

        summary = {
            "as_of": as_of_date.isoformat(),
            "account_count": len(account_rows),
            "refresh_enabled": refresh_enabled,
            "disabled_reason": None if refresh_enabled else PORTFOLIO_FX_REFRESH_DISABLED_REASON,
            "pair_count": 0,
            "updated_count": 0,
            "stale_count": 0,
            "error_count": 0,
        }
        seen_pairs: Set[Tuple[str, str]] = set()
        for account in account_rows:
            item = self._refresh_account_fx_rates(
                account=account,
                as_of_date=as_of_date,
                refresh_enabled=refresh_enabled,
                seen_pairs=seen_pairs,
            )
            summary["pair_count"] += item["pair_count"]
            summary["updated_count"] += item["updated_count"]
            summary["stale_count"] += item["stale_count"]
            summary["error_count"] += item["error_count"]
        return summary

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _validate_trade_identity(
        self,
        *,
        account_id: int,
        trade_uid: Optional[str],
        dedup_hash: Optional[str],
        session: Optional[Any] = None,
    ) -> None:
        if trade_uid and self._has_trade_uid(account_id=account_id, trade_uid=trade_uid, session=session):
            raise PortfolioConflictError(f"Duplicate trade_uid for account_id={account_id}: {trade_uid}")
        if dedup_hash and self._has_trade_dedup_hash(account_id=account_id, dedup_hash=dedup_hash, session=session):
            raise PortfolioConflictError(f"Duplicate dedup_hash for account_id={account_id}: {dedup_hash}")

    def _held_quantity_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        market: str,
        currency: str,
        as_of_date: date,
        strict_symbol: bool = False,
    ) -> Fraction:
        key = self._position_key(symbol, market, currency, strict=strict_symbol)
        _, avg_state = self._replay_position_quantities(
            account_id=account_id,
            key=key,
            as_of_date=as_of_date,
            session=session,
        )
        return avg_state.quantity

    def _resolve_event_currency_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        market: str,
        currency: Optional[str],
        event_date: date,
        event_kind: str,
        required_quantity: float = 0.0,
    ) -> str:
        """Resolve event currency while keeping legacy jp/kr/tw CNY holdings coherent.

        Prior versions defaulted jp/kr/tw events with omitted currency to ``CNY``.
        When callers omit ``currency`` on an account that holds an open legacy
        ``CNY`` position (and no native-currency position for that symbol),
        subsequent omitted-currency buys, sells, and corporate actions stay in
        ``CNY`` so the holding is never split across two currency buckets. Once
        the legacy ``CNY`` position is closed, new omitted-currency events use
        the native market default currency (``JPY``/``KRW``/``TWD``).
        """
        explicit_currency = (currency or "").strip()
        if explicit_currency:
            return self._normalize_currency(explicit_currency)

        default_currency = self._default_currency_for_market(market)
        if (
            market not in LEGACY_CNY_DEFAULT_MARKETS
            or default_currency == AGGREGATE_CURRENCY
            or event_kind not in ("buy", "sell", "corporate_action")
        ):
            return default_currency

        strict_symbol = event_kind == "sell"
        required = Fraction(str(required_quantity))
        default_qty = self._held_quantity_in_session(
            session=session,
            account_id=account_id,
            symbol=symbol,
            market=market,
            currency=default_currency,
            as_of_date=event_date,
            strict_symbol=strict_symbol,
        )
        if event_kind == "sell":
            if default_qty > 0 and default_qty + _QUANTITY_EPS >= required:
                return default_currency
        elif default_qty > 0:
            return default_currency

        legacy_qty = self._held_quantity_in_session(
            session=session,
            account_id=account_id,
            symbol=symbol,
            market=market,
            currency=AGGREGATE_CURRENCY,
            as_of_date=event_date,
            strict_symbol=strict_symbol,
        )
        if event_kind == "sell":
            if legacy_qty > 0 and (default_qty <= 0 or legacy_qty + _QUANTITY_EPS >= required):
                return AGGREGATE_CURRENCY
        elif legacy_qty > 0:
            return AGGREGATE_CURRENCY

        return default_currency

    def _validate_sell_quantity(
        self,
        *,
        account_id: int,
        symbol: str,
        market: str,
        currency: str,
        trade_date: date,
        quantity: float,
        session: Optional[Any] = None,
    ) -> None:
        key = self._position_key(symbol, market, currency, strict=True)
        fifo_lots, avg_state = self._replay_position_quantities(
            account_id=account_id,
            key=key,
            as_of_date=trade_date,
            session=session,
        )
        self._consume_fifo_lots(fifo_lots, quantity, key[0], trade_date)
        self._consume_avg_position(avg_state, quantity, key[0], trade_date)

    @staticmethod
    def _is_effective_split_ratio(split_ratio: float) -> bool:
        return abs(split_ratio - 1.0) > EPS

    def _collect_position_oversell_shortfalls(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        market: str,
        currency: str,
        strict: bool = True,
    ) -> Dict[int, Tuple[bool, float, bool, float]]:
        shortfalls: Dict[int, Tuple[bool, float, bool, float]] = {}
        self._replay_position_quantities(
            account_id=account_id,
            key=self._position_key(symbol, market, currency, strict=strict),
            as_of_date=date.max,
            session=session,
            shortfalls_out=shortfalls,
        )
        return shortfalls

    def validate_position_timeline_in_session(
        self, *, session: Any, account_id: int, symbol: str, market: str, currency: str,
        strict: bool = True,
        validate_from_key: Optional[Tuple[date, int, int]] = None,
        baseline_shortfalls: Optional[Dict[int, Tuple[bool, float, bool, float]]] = None,
    ) -> None:
        """Check the staged position and all later sales under both FIFO and avg replay."""
        self._replay_position_quantities(
            account_id=account_id,
            key=self._position_key(symbol, market, currency, strict=strict),
            as_of_date=date.max,
            session=session,
            validate_from_key=validate_from_key,
            baseline_shortfalls=baseline_shortfalls,
        )

    @classmethod
    def _position_key(
        cls,
        symbol: str,
        market: str,
        currency: str,
        *,
        strict: bool = False,
    ) -> Tuple[str, str, str]:
        return (
            cls._normalize_symbol_for_position(symbol, strict=strict),
            cls._normalize_market(market),
            cls._normalize_currency(currency),
        )

    def _replay_position_quantities(
        self,
        *,
        account_id: int,
        key: Tuple[str, str, str],
        as_of_date: date,
        session: Optional[Any] = None,
        validate_from_key: Optional[Tuple[date, int, int]] = None,
        baseline_shortfalls: Optional[Dict[int, Tuple[bool, float, bool, float]]] = None,
        shortfalls_out: Optional[Dict[int, Tuple[bool, float, bool, float]]] = None,
    ) -> Tuple[List[Dict[str, Any]], _AvgState]:
        if session is None:
            trades = self.repo.list_trades(account_id, as_of=as_of_date)
            corporate_actions = self.repo.list_corporate_actions(account_id, as_of=as_of_date)
        else:
            trades = self.repo.list_trades_in_session(session=session, account_id=account_id, as_of=as_of_date)
            corporate_actions = self.repo.list_corporate_actions_in_session(
                session=session,
                account_id=account_id,
                as_of=as_of_date,
            )

        target_symbol, target_market, target_currency = key
        events = []
        for row in corporate_actions:
            if (
                (row.market or "").strip().lower() == target_market
                and (row.currency or "").strip().upper() == target_currency
                and self._normalize_symbol_for_position(row.symbol) == target_symbol
            ):
                events.append(("corp", row.effective_date, row.id, row))
        for row in trades:
            if (
                (row.market or "").strip().lower() == target_market
                and (row.currency or "").strip().upper() == target_currency
                and self._normalize_symbol_for_position(row.symbol) == target_symbol
            ):
                events.append(("trade", row.trade_date, row.id, row))

        # Quantity validation only depends on position-changing events for one position.
        # Cash ledger entries do not affect shares held, so we keep the same corp->trade
        # ordering as full replay without pulling unrelated cash events into this path.
        event_priority = {"corp": 1, "trade": 2}
        events.sort(key=lambda item: (item[1], event_priority[item[0]], item[2]))

        fifo_lots: List[Dict[str, Any]] = []
        avg_state = _AvgState()
        for event_type, event_date, event_id, event in events:
            event_key = (event_date, event_priority[event_type], int(event_id or 0))
            if event_type == "corp":
                action_type = (event.action_type or "").strip().lower()
                if action_type != "split_adjustment":
                    continue
                split_ratio = float(event.split_ratio or 0.0)
                if split_ratio <= 0:
                    raise ValueError(f"Invalid split_ratio for {key[0]}")
                if not self._is_effective_split_ratio(split_ratio):
                    continue
                self._split_fifo_lots(fifo_lots, split_ratio)
                avg_state.split(split_ratio)
                continue

            qty = float(event.quantity or 0.0)
            if qty <= 0:
                raise ValueError(f"Invalid trade quantity for {key[0]}")
            side = (event.side or "").strip().lower()
            if side == "buy":
                fifo_lots.append({
                    "remaining_quantity": Fraction(str(qty)), "legacy_quantity": qty, "unit_cost": Fraction(0),
                })
                avg_state.buy(qty)
                continue
            if side != "sell":
                raise ValueError(f"Unsupported trade side: {event.side}")

            fifo_copy = [dict(lot) for lot in fifo_lots]
            fifo_exc: Optional[PortfolioOversellError] = None
            try:
                self._consume_fifo_lots(fifo_copy, qty, key[0], event_date)
                fifo_oversold = False
                fifo_shortfall = 0.0
                next_fifo = fifo_copy
            except PortfolioOversellError as exc:
                fifo_oversold = True
                fifo_shortfall = max(0.0, float(exc.requested_quantity) - float(exc.available_quantity))
                fifo_exc = exc
                next_fifo = []

            avg_copy = _AvgState(
                quantity=avg_state.quantity,
                total_cost=avg_state.total_cost,
                legacy_quantity=avg_state.legacy_quantity,
            )
            avg_exc: Optional[PortfolioOversellError] = None
            try:
                self._consume_avg_position(avg_copy, qty, key[0], event_date)
                avg_oversold = False
                avg_shortfall = 0.0
                next_avg = avg_copy
            except PortfolioOversellError as exc:
                avg_oversold = True
                avg_shortfall = max(0.0, float(exc.requested_quantity) - float(exc.available_quantity))
                avg_exc = exc
                next_avg = _AvgState()

            sell_key = int(event_id or 0)
            if shortfalls_out is not None:
                if sell_key > 0:
                    shortfalls_out[sell_key] = (
                        fifo_oversold,
                        fifo_shortfall,
                        avg_oversold,
                        avg_shortfall,
                    )
                fifo_lots = next_fifo
                avg_state = next_avg
            elif not fifo_oversold and not avg_oversold:
                fifo_lots = next_fifo
                avg_state = next_avg
            elif baseline_shortfalls is not None:
                base_fifo_oversold, base_fifo_shortfall, base_avg_oversold, base_avg_shortfall = (
                    baseline_shortfalls.get(sell_key, (False, 0.0, False, 0.0))
                )
                fifo_ok = (not fifo_oversold) or _shortfall_not_expanded(
                    fifo_shortfall, base_fifo_oversold, base_fifo_shortfall
                )
                avg_ok = (not avg_oversold) or _shortfall_not_expanded(
                    avg_shortfall, base_avg_oversold, base_avg_shortfall
                )
                if fifo_ok and avg_ok:
                    fifo_lots = next_fifo
                    avg_state = next_avg
                else:
                    raise fifo_exc if not fifo_ok else avg_exc
            elif validate_from_key is not None and event_key < validate_from_key:
                fifo_lots = next_fifo
                avg_state = next_avg
            else:
                raise fifo_exc or avg_exc

        return fifo_lots, avg_state

    @staticmethod
    def snapshot_prices(payload: dict) -> dict:
        """Retain observed stock prices when only the FX inputs have changed."""
        return {
            (pos["symbol"], pos["market"], pos["currency"]): _ResolvedPositionPrice(
                price=pos["last_price"], source=pos["price_source"],
                price_date=date.fromisoformat(pos["price_date"]), is_stale=pos["price_stale"],
                is_available=True, provider=pos.get("price_provider"),
            )
            for pos in payload.get("positions", [])
            if pos.get("price_source") in ("realtime_quote", "history_close")
            and pos.get("price_available") and pos.get("price_date")
        }

    def _replay_account(
        self,
        *,
        account: Any,
        lookup_close: _CloseLookup,
        as_of_date: date,
        cost_method: str,
        include_realtime: bool,
        saved_prices: Optional[dict] = None,
    ) -> Dict[str, Any]:
        trades = self.repo.list_trades(account.id, as_of=as_of_date)
        cash_ledger = self.repo.list_cash_ledger(account.id, as_of=as_of_date)
        corporate_actions = self.repo.list_corporate_actions(account.id, as_of=as_of_date)

        events = []
        for row in cash_ledger:
            events.append(("cash", row.event_date, row.id, row))
        for row in trades:
            events.append(("trade", row.trade_date, row.id, row))
        for row in corporate_actions:
            events.append(("corp", row.effective_date, row.id, row))

        # Same-day deterministic ordering: cash -> corporate action -> trade.
        event_priority = {"cash": 0, "corp": 1, "trade": 2}
        events.sort(key=lambda item: (item[1], event_priority[item[0]], item[2]))

        cash_balances: Dict[str, float] = defaultdict(float)
        fees_total_base = 0.0
        taxes_total_base = 0.0
        realized_pnl_base = 0.0
        fx_stale = False
        fx_quality = FxQuality()

        fifo_lots: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
        avg_state: Dict[Tuple[str, str, str], _AvgState] = defaultdict(_AvgState)

        for event_type, event_date, _, event in events:
            if event_type == "cash":
                currency = self._normalize_currency(event.currency)
                amount = float(event.amount or 0.0)
                if event.direction == "in":
                    cash_balances[currency] += amount
                elif event.direction == "out":
                    cash_balances[currency] -= amount
                else:
                    raise ValueError(f"Unsupported cash direction: {event.direction}")
                continue

            if event_type == "trade":
                key = (
                    self._normalize_symbol_for_position(event.symbol),
                    self._normalize_market(event.market),
                    self._normalize_currency(event.currency),
                )
                qty = float(event.quantity or 0.0)
                price = float(event.price or 0.0)
                fee = float(event.fee or 0.0)
                tax = float(event.tax or 0.0)
                if qty <= 0 or price <= 0:
                    raise ValueError(f"Invalid trade quantity or price for {event.symbol}")

                gross = qty * price
                side = (event.side or "").lower().strip()
                if side == "buy":
                    cash_balances[key[2]] -= (gross + fee + tax)
                    # Keep ratios exact through partial sales and splits, including
                    # recurring unit costs such as 8/3. Convert only for display/storage.
                    bought = Fraction(str(qty))
                    purchase_cost = bought * Fraction(str(price)) + Fraction(str(fee)) + Fraction(str(tax))
                    if cost_method == "fifo":
                        unit_cost = purchase_cost / bought
                        fifo_lots[key].append(
                            {
                                "symbol": key[0],
                                "market": key[1],
                                "currency": key[2],
                                "open_date": event_date,
                                "remaining_quantity": bought,
                                "legacy_quantity": qty,
                                "unit_cost": unit_cost,
                                "source_trade_id": event.id,
                            }
                        )
                    else:
                        avg_state[key].buy(qty, purchase_cost)
                elif side == "sell":
                    cash_balances[key[2]] += (gross - fee - tax)
                    proceeds_net = gross - fee - tax
                    if cost_method == "fifo":
                        cost_basis = self._consume_fifo_lots(
                            fifo_lots[key],
                            qty,
                            key[0],
                            event_date,
                        )
                    else:
                        cost_basis = self._consume_avg_position(
                            avg_state[key],
                            qty,
                            key[0],
                            event_date,
                        )
                    realized_local = proceeds_net - cost_basis
                    realized_base, stale_realized, _ = self._convert_amount(
                        amount=realized_local,
                        from_currency=key[2],
                        to_currency=account.base_currency,
                        as_of_date=event_date,
                        historical=event_date < as_of_date,
                        quality=fx_quality,
                    )
                    realized_pnl_base += realized_base
                    fx_stale = fx_stale or stale_realized
                else:
                    raise ValueError(f"Unsupported trade side: {event.side}")

                fee_base, stale_fee, _ = self._convert_amount(
                    amount=fee,
                    from_currency=key[2],
                    to_currency=account.base_currency,
                    as_of_date=event_date,
                    historical=event_date < as_of_date,
                    quality=fx_quality,
                )
                tax_base, stale_tax, _ = self._convert_amount(
                    amount=tax,
                    from_currency=key[2],
                    to_currency=account.base_currency,
                    as_of_date=event_date,
                    historical=event_date < as_of_date,
                    quality=fx_quality,
                )
                fees_total_base += fee_base
                taxes_total_base += tax_base
                fx_stale = fx_stale or stale_fee or stale_tax
                continue

            if event_type == "corp":
                key = (
                    self._normalize_symbol_for_position(event.symbol),
                    self._normalize_market(event.market),
                    self._normalize_currency(event.currency),
                )
                action_type = (event.action_type or "").strip().lower()
                if action_type == "cash_dividend":
                    per_share = float(event.cash_dividend_per_share or 0.0)
                    if per_share <= 0:
                        continue
                    qty_held = self._held_quantity(
                        key=key,
                        cost_method=cost_method,
                        fifo_lots=fifo_lots,
                        avg_state=avg_state,
                    )
                    if qty_held > 0:
                        cash_balances[key[2]] += qty_held * per_share
                elif action_type == "split_adjustment":
                    split_ratio = float(event.split_ratio or 0.0)
                    if split_ratio <= 0:
                        raise ValueError(f"Invalid split_ratio for {event.symbol}")
                    if not self._is_effective_split_ratio(split_ratio):
                        continue
                    if cost_method == "fifo":
                        self._split_fifo_lots(fifo_lots[key], split_ratio)
                    else:
                        avg_state[key].split(split_ratio)
                else:
                    raise ValueError(f"Unsupported corporate action type: {event.action_type}")

        raw_positions, lot_rows, market_value_base, total_cost_base, stale_pos = self._build_positions(
            account=account,
            lookup_close=lookup_close,
            as_of_date=as_of_date,
            cost_method=cost_method,
            fifo_lots=fifo_lots,
            avg_state=avg_state,
            fx_quality=fx_quality,
            saved_prices=saved_prices,
            include_realtime=include_realtime,
        )
        position_rows = []
        for pos in raw_positions:
            avg_val = float(pos["avg_cost"])
            price_val = float(pos["last_price"])
            rounded_avg = round(avg_val, 8)
            rounded_price = round(price_val, 8)
            position_rows.append(
                {
                    **pos,
                    "avg_cost": rounded_avg if (avg_val <= 0 or rounded_avg > 0) else avg_val,
                    "last_price": rounded_price if (price_val <= 0 or rounded_price > 0) else price_val,
                }
            )
        fx_stale = fx_stale or stale_pos

        total_cash_base = 0.0
        for currency, amount in cash_balances.items():
            converted, stale, _ = self._convert_amount(
                amount=amount,
                from_currency=currency,
                to_currency=account.base_currency,
                as_of_date=as_of_date,
                quality=fx_quality,
            )
            total_cash_base += converted
            fx_stale = fx_stale or stale

        unrealized_pnl_base = market_value_base - total_cost_base
        total_equity_base = total_cash_base + market_value_base
        position_limitations = [
            limitation
            for position in position_rows
            for limitation in position.get("limitations", [])
        ]
        limitations = _merge_portfolio_limitations(
            _portfolio_limitations_for_market(account.market),
            position_limitations,
        )

        account_payload = {
            "account_id": account.id,
            "account_name": account.name,
            "owner_id": account.owner_id,
            "broker": account.broker,
            "market": account.market,
            "base_currency": account.base_currency,
            "as_of": as_of_date.isoformat(),
            "cost_method": cost_method,
            "total_cash": round(total_cash_base, 6),
            "total_market_value": round(market_value_base, 6),
            "total_equity": round(total_equity_base, 6),
            "realized_pnl": round(realized_pnl_base, 6),
            "unrealized_pnl": round(unrealized_pnl_base, 6),
            "fee_total": round(fees_total_base, 6),
            "tax_total": round(taxes_total_base, 6),
            "fx_stale": fx_stale,
            "data_quality": "partial" if limitations else "ok",
            "limitations": limitations,
            "positions": position_rows,
        }

        return {
            "public": account_payload,
            "fx_quotes": fx_quality.quotes,
            "payload": {**account_payload, "fx_fallback": fx_quality.used_fallback, "fx_inputs": fx_quality.inputs()},
            "raw_positions": raw_positions,
            "positions_cache": position_rows,
            "lots_cache": lot_rows,
            "total_cash": float(total_cash_base),
            "total_market_value": float(market_value_base),
            "total_equity": float(total_equity_base),
            "realized_pnl": float(realized_pnl_base),
            "unrealized_pnl": float(unrealized_pnl_base),
            "fee_total": float(fees_total_base),
            "tax_total": float(taxes_total_base),
            "fx_stale": fx_stale,
        }

    def _build_positions(
        self,
        *,
        account: Any,
        lookup_close: _CloseLookup,
        as_of_date: date,
        cost_method: str,
        fifo_lots: Dict[Tuple[str, str, str], List[Dict[str, Any]]],
        avg_state: Dict[Tuple[str, str, str], _AvgState],
        include_realtime: bool = True,
        fx_quality: Optional[FxQuality] = None,
        saved_prices: Optional[dict] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float, float, bool]:
        position_rows: List[Dict[str, Any]] = []
        lot_rows: List[Dict[str, Any]] = []
        market_value_base = 0.0
        total_cost_base = 0.0
        fx_stale = False

        keys: Iterable[Tuple[str, str, str]]
        if cost_method == "fifo":
            keys = list(fifo_lots.keys())
        else:
            keys = list(avg_state.keys())

        active_symbols: List[str] = []
        if saved_prices is None and include_realtime and as_of_date == date.today():
            for key in sorted(keys):
                symbol, _, _ = key
                if cost_method == "fifo":
                    active = sum(lot["remaining_quantity"] for lot in fifo_lots[key]) >= _QUANTITY_EPS
                else:
                    active = avg_state[key].quantity >= _QUANTITY_EPS
                if active:
                    active_symbols.append(symbol)
        realtime_prices = (
            self._prefetch_realtime_position_prices(active_symbols)
            if active_symbols
            else None
        )

        for key in sorted(keys):
            symbol, market, currency = key

            if cost_method == "fifo":
                active_lots = fifo_lots[key]
                quantity = Fraction(0)
                cost = Fraction(0)
                for lot in active_lots:
                    remaining = lot["remaining_quantity"]
                    quantity += remaining
                    cost += remaining * lot["unit_cost"]
                if quantity < _QUANTITY_EPS:
                    continue
                qty = float(quantity)
                total_cost = float(cost)
                avg_cost = cost / quantity
                lot_rows.extend({k: v for k, v in lot.items() if k != "legacy_quantity"} for lot in active_lots)
            else:
                state = avg_state[key]
                qty = float(state.quantity)
                total_cost = float(state.total_cost)
                if state.quantity < _QUANTITY_EPS:
                    continue
                avg_cost = state.total_cost / state.quantity
                lot_rows.append(
                    {
                        "symbol": symbol,
                        "market": market,
                        "currency": currency,
                        "open_date": as_of_date,
                        "remaining_quantity": qty,
                        "unit_cost": avg_cost,
                        "source_trade_id": None,
                    }
                )

            price_info = (saved_prices or {}).get(key) or self._resolve_position_price(
                market=market,
                lookup_close=lookup_close,
                symbol=symbol,
                as_of_date=as_of_date,
                realtime_prices=realtime_prices,
                include_realtime=include_realtime and saved_prices is None,
            )
            last_price = price_info.price
            limitations = _portfolio_limitations_for_market(market)

            if price_info.is_available:
                local_market_value = qty * float(last_price)
                market_base, stale_market, _ = self._convert_amount(
                    amount=local_market_value,
                    from_currency=currency,
                    to_currency=account.base_currency,
                    as_of_date=as_of_date,
                    quality=fx_quality,
                )
                cost_base, stale_cost, _ = self._convert_amount(
                    amount=total_cost,
                    from_currency=currency,
                    to_currency=account.base_currency,
                    as_of_date=as_of_date,
                    quality=fx_quality,
                )
                unrealized_base = market_base - cost_base
                fx_stale = fx_stale or stale_market or stale_cost
            else:
                market_base = 0.0
                cost_base = 0.0
                unrealized_base = 0.0

            unrealized_pct = None
            if abs(cost_base) > EPS:
                unrealized_pct = unrealized_base / cost_base * 100.0

            position_rows.append(
                {
                    "symbol": symbol,
                    "market": market,
                    "currency": currency,
                    "quantity": round(qty, 8),
                    "avg_cost": avg_cost,
                    "total_cost": round(total_cost, 8),
                    "last_price": float(last_price),
                    "market_value_base": round(market_base, 8),
                    "unrealized_pnl_base": round(unrealized_base, 8),
                    "unrealized_pnl_pct": round(unrealized_pct, 8) if unrealized_pct is not None else None,
                    "valuation_currency": account.base_currency,
                    "price_source": price_info.source,
                    "price_provider": price_info.provider,
                    "price_date": price_info.price_date.isoformat() if price_info.price_date else None,
                    "price_stale": price_info.is_stale,
                    "price_available": price_info.is_available,
                    "data_quality": "partial" if limitations else "ok",
                    "limitations": limitations,
                }
            )

            market_value_base += market_base
            total_cost_base += cost_base

        return position_rows, lot_rows, market_value_base, total_cost_base, fx_stale

    def _resolve_position_price(
        self,
        *,
        symbol: str,
        market: str,
        lookup_close: _CloseLookup,
        as_of_date: date,
        realtime_prices: Optional[Dict[str, Tuple[Optional[float], Optional[str]]]] = None,
        include_realtime: bool = True,
    ) -> _ResolvedPositionPrice:
        today = date.today()

        if include_realtime and as_of_date == today:
            if realtime_prices is None:
                realtime_price, provider = self._fetch_realtime_position_price(symbol)
            else:
                realtime_price, provider = realtime_prices.get(symbol, (None, None))
            if realtime_price is not None and realtime_price > 0:
                return _ResolvedPositionPrice(
                    price=float(realtime_price),
                    source="realtime_quote",
                    price_date=today,
                    is_stale=False,
                    is_available=True,
                    provider=provider,
                )

        return lookup_close(market, symbol)

    def _prefetch_realtime_position_prices(
        self,
        symbols: Iterable[str],
    ) -> Dict[str, Tuple[Optional[float], Optional[str]]]:
        unique_symbols = sorted({symbol for symbol in symbols if symbol})
        if not unique_symbols:
            return {}

        # Bulk prefetch (when applicable) only warms the fetcher-module-level realtime cache;
        # the manager itself is discarded so per-symbol workers cannot serialize through its
        # per-fetcher call locks when individual reads still need a live fetch (e.g. mixed
        # markets, cache miss, or bulk source returning fewer rows than requested).
        if len(unique_symbols) >= 5:
            try:
                from data_provider.base import DataFetcherManager

                DataFetcherManager().prefetch_realtime_quotes(unique_symbols)
            except Exception as exc:
                logger.warning("Failed to prefetch realtime portfolio quotes: %s", exc)

        if len(unique_symbols) == 1:
            symbol = unique_symbols[0]
            return {symbol: self._fetch_realtime_position_price(symbol)}

        results: Dict[str, Tuple[Optional[float], Optional[str]]] = {}
        max_workers = min(PORTFOLIO_REALTIME_QUOTE_MAX_WORKERS, len(unique_symbols))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="portfolio-quote") as executor:
            futures = {
                executor.submit(self._fetch_realtime_position_price, symbol): symbol
                for symbol in unique_symbols
            }
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    results[symbol] = future.result()
                except Exception as exc:  # pragma: no cover - defensive guard for patched fetchers
                    logger.warning("Failed to prefetch realtime portfolio price for %s: %s", symbol, exc)
                    results[symbol] = (None, None)

        return results

    @staticmethod
    def _fetch_realtime_position_price(symbol: str) -> Tuple[Optional[float], Optional[str]]:
        try:
            from data_provider.base import DataFetcherManager

            fetcher_manager = DataFetcherManager()
            quote = fetcher_manager.get_realtime_quote(symbol, log_final_failure=False)
        except Exception as exc:
            logger.warning("Failed to fetch realtime portfolio price for %s: %s", symbol, exc)
            return None, None

        if quote is None:
            return None, None

        price = getattr(quote, "price", None)
        try:
            numeric_price = float(price)
        except (TypeError, ValueError):
            return None, None

        if numeric_price <= 0:
            return None, None

        source = getattr(quote, "source", None)
        provider = getattr(source, "value", None) or (str(source) if source is not None else None)
        return numeric_price, provider

    @staticmethod
    def _normalize_symbol_for_storage(symbol: str) -> str:
        return canonical_stock_code(symbol)

    @staticmethod
    def _normalize_symbol_for_position(symbol: str, *, strict: bool = False) -> str:
        if not (symbol or "").strip():
            return ""

        raw = canonical_stock_code(symbol)
        if len(raw) >= 8 and raw[:2] in {"SH", "SZ", "BJ"} and raw[2:].isdigit():
            return raw

        if "." in raw:
            base, suffix = raw.rsplit(".", 1)
            if base.isdigit() and suffix in {"SH", "SS", "SZ", "BJ"}:
                exchange = "SH" if suffix == "SS" else suffix
                return f"{exchange}{base}"

        try:
            return canonical_stock_code(normalize_stock_code(symbol))
        except ValueError:
            if strict:
                raise
            return raw

    @staticmethod
    def _normalize_symbol(symbol: str) -> str:
        """
        Canonicalization for symbol filtering with exchange-qualified input preservation.

        Keep explicit A-share exchange annotations (SH/SZ/BJ) intact to avoid collapsing
        different exchange variants of the same 6-digit core code.
        """
        raw = canonical_stock_code(symbol)
        if not raw:
            return ""

        if len(raw) >= 8 and raw[:2] in {"SH", "SZ", "BJ"} and raw[2:].isdigit():
            return raw

        if "." in raw:
            base, suffix = raw.rsplit(".", 1)
            if base.isdigit() and suffix in {"SH", "SS", "SZ", "BJ"}:
                exchange = "SH" if suffix == "SS" else suffix
                return f"{exchange}{base}"

        return canonical_stock_code(normalize_stock_code(symbol))

    @classmethod
    def _build_symbol_filter_values(cls, symbol: str) -> List[str]:
        original = (symbol or "").strip().upper()
        normalized = cls._normalize_symbol(original)
        if not normalized:
            return []

        seen: Set[str] = set()
        values: List[str] = []

        def _add(value: Optional[str]) -> None:
            candidate = (value or "").strip().upper()
            if candidate and candidate not in seen:
                seen.add(candidate)
                values.append(candidate)

        _add(original)
        _add(normalized)

        if normalized.startswith("HK"):
            hk_digits = normalized[2:]
            if hk_digits.isdigit() and len(hk_digits) == 5:
                legacy_hk_digits = str(int(hk_digits))
                _add(f"HK{hk_digits}")
                _add(f"HK{legacy_hk_digits}")
                _add(f"{hk_digits}.HK")
                _add(f"{legacy_hk_digits}.HK")
            return values

        explicit_exchange: Optional[str] = None
        if len(original) >= 8 and original[:2] in {"SH", "SZ", "BJ"} and original[2:].isdigit():
            explicit_exchange = original[:2]
            explicit_code = original[2:]
        elif len(original) >= 8 and original[:2] == "SS" and original[2:].isdigit():
            explicit_exchange = "SH"
            explicit_code = original[2:]
        elif "." in original:
            base, suffix = original.rsplit(".", 1)
            if base.isdigit() and suffix in {"SH", "SS", "SZ", "BJ"}:
                explicit_exchange = "SH" if suffix == "SS" else suffix
                explicit_code = base
            else:
                explicit_code = None
        else:
            explicit_code = None

        if normalized.isdigit():
            if len(normalized) == 6:
                exchanges = [explicit_exchange] if explicit_exchange else ["SH", "SZ", "BJ"]
                for exchange in exchanges:
                    if exchange is None:
                        continue
                    _add(f"{exchange}{normalized}")
                    _add(f"{normalized}.{'SS' if exchange == 'SH' else exchange}")
                    if exchange == "SH":
                        _add(f"SS{normalized}")
                        _add(f"{normalized}.SH")
            return values

        if explicit_exchange is not None and explicit_code is not None and explicit_code.isdigit():
            if len(explicit_code) == 6:
                _add(f"{explicit_exchange}{explicit_code}")
                _add(f"{explicit_code}.{'SS' if explicit_exchange == 'SH' else explicit_exchange}")
                if explicit_exchange == "SH":
                    _add(f"SS{explicit_code}")
                    _add(f"{explicit_code}.SH")
            elif len(normalized) == 5:
                _add(f"HK{normalized}")
                _add(f"{normalized}.HK")

        return values

    @staticmethod
    def _split_fifo_lots(lots: List[Dict[str, Any]], split_ratio: float) -> None:
        ratio = Fraction(str(split_ratio))
        for lot in lots:
            lot["remaining_quantity"] *= ratio
            lot["legacy_quantity"] *= split_ratio
            lot["unit_cost"] /= ratio

    @staticmethod
    def _remaining_after_sale(balance: Fraction, legacy_balance: float) -> Fraction:
        # Only a tie depends on the old ledger. Reconstructing the float from
        # the exact balance would lose rounding from earlier buys, splits and sales.
        if balance == _QUANTITY_EPS:
            return balance if legacy_balance > EPS else Fraction(0)
        return balance if balance > _QUANTITY_EPS else Fraction(0)

    @staticmethod
    def _consume_fifo_lots(
        lots: List[Dict[str, Any]],
        quantity: float,
        symbol: str,
        trade_date: Optional[date] = None,
    ) -> float:
        # Keep fractional lot balances exact for subsequent weighted-cost calculations.
        requested = Fraction(str(quantity))
        remaining = requested
        legacy_remaining = quantity
        cost_basis = Fraction(0)
        while remaining > 0:
            if not lots:
                if remaining < requested and remaining <= _QUANTITY_EPS:
                    break
                raise PortfolioOversellError(
                    symbol=symbol,
                    trade_date=trade_date,
                    requested_quantity=quantity,
                    available_quantity=float(requested - remaining),
                )
            head = lots[0]
            take = min(remaining, head["remaining_quantity"])
            cost_basis += take * head["unit_cost"]
            if legacy_remaining > EPS:
                legacy_take = min(legacy_remaining, head["legacy_quantity"])
                head["legacy_quantity"] -= legacy_take
                legacy_remaining -= legacy_take
            head["remaining_quantity"] = PortfolioService._remaining_after_sale(
                head["remaining_quantity"] - take, head["legacy_quantity"],
            )
            remaining -= take
            if not head["remaining_quantity"]:
                lots.pop(0)
        return float(cost_basis)

    @staticmethod
    def _consume_avg_position(
        state: _AvgState,
        quantity: float,
        symbol: str,
        trade_date: Optional[date] = None,
    ) -> float:
        requested = Fraction(str(quantity))
        if not state.quantity or requested > state.quantity + _QUANTITY_EPS:
            raise PortfolioOversellError(
                symbol=symbol,
                trade_date=trade_date,
                requested_quantity=quantity,
                available_quantity=float(state.quantity),
            )
        sold = min(requested, state.quantity)
        cost_basis = state.total_cost * sold / state.quantity
        state.legacy_quantity -= quantity
        state.quantity = PortfolioService._remaining_after_sale(state.quantity - sold, state.legacy_quantity)
        if not state.quantity:
            state.legacy_quantity = 0.0
        state.total_cost = state.total_cost - cost_basis if state.quantity else Fraction(0)
        return float(cost_basis)

    @staticmethod
    def _held_quantity(
        *,
        key: Tuple[str, str, str],
        cost_method: str,
        fifo_lots: Dict[Tuple[str, str, str], List[Dict[str, Any]]],
        avg_state: Dict[Tuple[str, str, str], _AvgState],
    ) -> float:
        if cost_method == "fifo":
            return float(sum(lot["remaining_quantity"] for lot in fifo_lots.get(key, [])))
        return float(avg_state.get(key, _AvgState()).quantity)

    def fx_signature(self, base: str, target: str, day: date, *, session: Any = None) -> Optional[list]:
        return FxQuality.signature(self.repo.get_best_fx_quote(base, target, day, session=session))

    def _convert_amount(
        self,
        *,
        amount: float,
        from_currency: str,
        to_currency: str,
        as_of_date: date,
        historical: bool = False,
        session: Any = None,
        quality: Optional[FxQuality] = None,
    ) -> Tuple[float, bool, str]:
        from_norm = self._normalize_currency(from_currency)
        to_norm = self._normalize_currency(to_currency)
        if abs(amount) <= EPS:
            return 0.0, False, "zero"
        if from_norm == to_norm:
            return float(amount), False, "identity"

        key = (from_norm, to_norm, as_of_date)
        if quality is not None and key in quality.quotes:
            selected = quality.quotes[key]
        else:
            selected = self.repo.get_best_fx_quote(*key, session=session)
            if quality is not None:
                quality.quotes[key] = selected
        if quality is not None and (selected is None or selected[1]):
            quality.used_fallback = True
        if selected is not None:
            raw_rate, unreliable, method, quote_date = selected
            is_stale = unreliable or (not historical and quote_date < as_of_date)
            if method == "direct_rate":
                return float(amount) * raw_rate, is_stale, method
            return float(amount) / raw_rate, is_stale, method

        # P0 fallback: keep pipeline available even when FX cache is missing.
        return float(amount), True, "fallback_1_to_1"

    def convert_amount(
        self,
        *,
        amount: float,
        from_currency: str,
        to_currency: str,
        as_of_date: date,
        historical: bool = False,
        session: Any = None,
        quality: Optional[FxQuality] = None,
    ) -> Tuple[float, bool, str]:
        """Public conversion entry for cross-service consumers."""
        return self._convert_amount(
            amount=amount,
            from_currency=from_currency,
            to_currency=to_currency,
            as_of_date=as_of_date,
            historical=historical,
            session=session,
            quality=quality,
        )

    def _list_account_refresh_fx_pairs(
        self,
        *,
        account: Any,
        as_of_date: date,
        strict: bool = True,
    ) -> List[Tuple[str, str]]:
        """Return distinct ``(from_currency, to_currency)`` pairs needed to value one account and aggregate to CNY."""
        base_currency = self._normalize_currency(account.base_currency)
        pairs: Set[Tuple[str, str]] = set()
        if base_currency != AGGREGATE_CURRENCY:
            pairs.add((base_currency, AGGREGATE_CURRENCY))

        rows = list(self.repo.list_trades(account.id, as_of=as_of_date))
        rows.extend(self.repo.list_cash_ledger(account.id, as_of=as_of_date))
        rows.extend(
            row
            for row in self.repo.list_corporate_actions(account.id, as_of=as_of_date)
            if (getattr(row, "action_type", None) or "").strip().lower() == "cash_dividend"
            and float(getattr(row, "cash_dividend_per_share", 0.0) or 0.0) > 0
        )
        for row in rows:
            try:
                currency = self._normalize_currency(row.currency)
            except ValueError:
                if strict:
                    raise
                logger.warning(
                    "Skip invalid FX refresh currency for account %s on %s: %r",
                    account.id,
                    as_of_date.isoformat(),
                    getattr(row, "currency", None),
                )
                continue
            if currency != base_currency:
                pairs.add((currency, base_currency))
        return sorted(pairs)

    def _list_account_refresh_fx_currencies(
        self,
        *,
        account: Any,
        as_of_date: date,
        strict: bool = True,
    ) -> List[str]:
        """Return distinct source currencies participating in FX refresh for one account."""
        pairs = self._list_account_refresh_fx_pairs(
            account=account,
            as_of_date=as_of_date,
            strict=strict,
        )
        return sorted({from_currency for from_currency, _ in pairs})

    def _refresh_account_fx_rates(
        self,
        *,
        account: Any,
        as_of_date: date,
        refresh_enabled: bool,
        seen_pairs: Optional[Set[Tuple[str, str]]] = None,
    ) -> Dict[str, int]:
        """Refresh FX pairs for one account and keep stale fallback on failures."""
        refresh_pairs = self._list_account_refresh_fx_pairs(
            account=account,
            as_of_date=as_of_date,
            strict=refresh_enabled,
        )
        if seen_pairs is not None:
            refresh_pairs = [pair for pair in refresh_pairs if pair not in seen_pairs]
            seen_pairs.update(refresh_pairs)

        if not refresh_enabled:
            return {
                "pair_count": len(refresh_pairs),
                "updated_count": 0,
                "stale_count": 0,
                "error_count": 0,
            }

        summary = {
            "pair_count": len(refresh_pairs),
            "updated_count": 0,
            "stale_count": 0,
            "error_count": 0,
        }
        for from_currency, to_currency in refresh_pairs:
            try:
                fetch_started_at = datetime.now()
                quotes = self._fetch_fx_history_from_yfinance(
                    from_currency=from_currency, to_currency=to_currency, as_of_date=as_of_date,
                )
                if quotes:
                    saved_requested = self.repo.save_fx_history(
                        from_currency, to_currency, as_of_date, quotes, fetch_started_at=fetch_started_at,
                    )
                    summary["updated_count" if saved_requested else "stale_count"] += 1
                    continue
            except Exception as exc:
                logger.warning(
                    "FX refresh failed for %s/%s on %s: %s",
                    from_currency,
                    to_currency,
                    as_of_date.isoformat(),
                    exc,
                )

            fallback_quote = self.repo.get_best_fx_quote(
                from_currency=from_currency,
                to_currency=to_currency,
                as_of=as_of_date,
            )
            if fallback_quote is not None:
                # Cache fallback is read-only. Never stamp a prior quote with the request date.
                summary["stale_count"] += 1
            else:
                summary["error_count"] += 1
        return summary

    @staticmethod
    def _fetch_fx_history_from_yfinance(
        *,
        from_currency: str,
        to_currency: str,
        as_of_date: date,
    ) -> Dict[date, float]:
        """Collect valid daily closes by provider-local date, keeping the last valid duplicate."""
        if yf is None:
            return {}
        start = as_of_date - timedelta(days=7)
        ticker = yf.Ticker(f"{from_currency}{to_currency}=X")
        history = ticker.history(
            start=start.isoformat(),
            end=(as_of_date + timedelta(days=1)).isoformat(),
            interval="1d",
            auto_adjust=False,
        )
        if not isinstance(history, pd.DataFrame) or history.empty:
            return {}
        closes = history.get("Close")
        if not isinstance(closes, pd.Series):
            return {}

        quotes: Dict[date, float] = {}
        for label, value in closes.items():
            if not isinstance(label, date) or pd.isna(label):
                continue
            quote_date = label.date() if isinstance(label, datetime) else label
            if not start <= quote_date <= as_of_date:
                continue
            if isinstance(value, bool) or not isinstance(value, Real):
                continue
            try:
                rate = float(value)
            except (OverflowError, ValueError):
                continue
            if 0 < rate < math.inf:
                quotes[quote_date] = rate
        return quotes

    def _require_active_account(self, account_id: int) -> Any:
        account = self.repo.get_account(account_id, include_inactive=False)
        if account is None:
            raise ValueError(f"Active account not found: {account_id}")
        return account

    def _require_active_account_in_session(self, *, session: Any, account_id: int) -> Any:
        account = self.repo.get_account_in_session(
            session=session,
            account_id=account_id,
            include_inactive=False,
        )
        if account is None:
            raise ValueError(f"Active account not found: {account_id}")
        return account

    def _has_trade_uid(self, *, account_id: int, trade_uid: str, session: Optional[Any] = None) -> bool:
        if session is None:
            return self.repo.has_trade_uid(account_id, trade_uid)
        return self.repo.has_trade_uid_in_session(session=session, account_id=account_id, trade_uid=trade_uid)

    def has_trade_uid(self, *, account_id: int, trade_uid: str) -> bool:
        """Public idempotency probe used by broker imports before writing."""
        if not trade_uid:
            return False
        return self._has_trade_uid(account_id=account_id, trade_uid=trade_uid)

    def has_trade_uid_in_session(self, *, session: Any, account_id: int, trade_uid: str) -> bool:
        """Session-scoped idempotency probe for atomic batch imports."""
        if not trade_uid:
            return False
        return self.repo.has_trade_uid_in_session(session=session, account_id=account_id, trade_uid=trade_uid)

    def find_same_day_trade_conflicts(
        self,
        *,
        account_id: int,
        wanted: Iterable[Tuple[str, str, str, date]],
    ) -> List[Tuple[str, str, str, date]]:
        """Return ``(symbol, market, currency, date)`` keys that already hold ledger trades.

        The ledger replays each ``(normalized_symbol, market, currency)`` position
        independently by ``(trade_date, id)``, so a position's same-day rows that
        already exist cannot be interleaved with new ones in execution-time order
        — the stored ids decide. Broker imports use this to refuse the ambiguous
        case instead of silently producing a wrong FIFO order.
        """
        keys, dates = self._same_day_wanted(wanted)
        if not keys:
            return []
        rows = self.repo.list_trades(account_id, max(dates))
        return self._same_day_conflicts(rows, keys, dates)

    def find_same_day_trade_conflicts_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        wanted: Iterable[Tuple[str, str, str, date]],
    ) -> List[Tuple[str, str, str, date]]:
        """Session-scoped variant of :meth:`find_same_day_trade_conflicts`.

        Reads through the same transaction as the subsequent inserts, so the
        check and the batch share one snapshot and cannot be raced by a
        concurrent writer.
        """
        keys, dates = self._same_day_wanted(wanted)
        if not keys:
            return []
        rows = self.repo.list_trades_in_session(session=session, account_id=account_id, as_of=max(dates))
        return self._same_day_conflicts(rows, keys, dates)

    @classmethod
    def _same_day_wanted(
        cls,
        wanted: Iterable[Tuple[str, str, str, date]],
    ) -> Tuple[Set[Tuple[str, str, str, date]], Set[date]]:
        keys: Set[Tuple[str, str, str, date]] = set()
        for symbol, market, currency, day in wanted:
            if not (symbol and market and currency and day):
                continue
            keys.add(
                (
                    cls._normalize_symbol_for_position(symbol),
                    cls._normalize_market(market),
                    cls._normalize_currency(currency),
                    day,
                )
            )
        return keys, {day for _, _, _, day in keys}

    @classmethod
    def _same_day_conflicts(
        cls,
        rows: Iterable[Any],
        wanted_keys: Set[Tuple[str, str, str, date]],
        dates: Set[date],
    ) -> List[Tuple[str, str, str, date]]:
        wanted_scopes = {(market, currency, day) for _, market, currency, day in wanted_keys}
        conflicts: Set[Tuple[str, str, str, date]] = set()
        for row in rows:
            if row.trade_date not in dates:
                continue
            row_market = (row.market or "").strip().lower()
            row_currency = (row.currency or "").strip().upper()
            if (row_market, row_currency, row.trade_date) not in wanted_scopes:
                continue
            row_key = (
                cls._normalize_symbol_for_position(row.symbol),
                row_market,
                row_currency,
                row.trade_date,
            )
            if row_key in wanted_keys:
                conflicts.add(row_key)
        return sorted(conflicts)

    def _has_trade_dedup_hash(
        self,
        *,
        account_id: int,
        dedup_hash: str,
        session: Optional[Any] = None,
    ) -> bool:
        if session is None:
            return self.repo.has_trade_dedup_hash(account_id, dedup_hash)
        return self.repo.has_trade_dedup_hash_in_session(
            session=session,
            account_id=account_id,
            dedup_hash=dedup_hash,
        )

    @staticmethod
    def _account_to_dict(
        row: Any,
        ledger_scope: Optional[str] = None,
        previous_ledger_scopes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        return {
            "id": row.id,
            "owner_id": row.owner_id,
            "name": row.name,
            "broker": row.broker,
            "market": row.market,
            "base_currency": row.base_currency,
            "is_active": bool(row.is_active),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "ledger_scope": ledger_scope,
            "previous_ledger_scopes": list(previous_ledger_scopes) if previous_ledger_scopes is not None else [],
        }

    @staticmethod
    def _trade_row_to_dict(row: Any) -> Dict[str, Any]:
        return {
            "id": int(row.id),
            "account_id": int(row.account_id),
            "trade_uid": row.trade_uid,
            "symbol": row.symbol,
            "market": row.market,
            "currency": row.currency,
            "trade_date": row.trade_date.isoformat() if row.trade_date else "",
            "side": row.side,
            "quantity": float(row.quantity),
            "price": float(row.price),
            "fee": float(row.fee),
            "tax": float(row.tax),
            "note": row.note,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @staticmethod
    def _cash_ledger_row_to_dict(row: Any) -> Dict[str, Any]:
        return {
            "id": int(row.id),
            "account_id": int(row.account_id),
            "event_date": row.event_date.isoformat() if row.event_date else "",
            "direction": row.direction,
            "amount": float(row.amount),
            "currency": row.currency,
            "note": row.note,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @staticmethod
    def _corporate_action_row_to_dict(row: Any) -> Dict[str, Any]:
        return {
            "id": int(row.id),
            "account_id": int(row.account_id),
            "symbol": row.symbol,
            "market": row.market,
            "currency": row.currency,
            "effective_date": row.effective_date.isoformat() if row.effective_date else "",
            "action_type": row.action_type,
            "cash_dividend_per_share": (
                float(row.cash_dividend_per_share) if row.cash_dividend_per_share is not None else None
            ),
            "split_ratio": float(row.split_ratio) if row.split_ratio is not None else None,
            "note": row.note,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @staticmethod
    def _validate_paging(*, page: int, page_size: int) -> Tuple[int, int]:
        if page < 1:
            raise ValueError("page must be >= 1")
        if page_size < 1 or page_size > 100:
            raise ValueError("page_size must be in [1, 100]")
        return page, page_size

    @staticmethod
    def _normalize_market(value: str) -> str:
        market = (value or "").strip().lower()
        if market not in VALID_MARKETS:
            raise ValueError("market must be one of: cn, hk, us, jp, kr, tw, au")
        return market

    @staticmethod
    def _normalize_currency(value: str) -> str:
        currency = (value or "").strip().upper()
        if not currency:
            raise ValueError("currency is required")
        return currency

    @staticmethod
    def _normalize_cost_method(value: str) -> str:
        method = (value or "").strip().lower()
        if method not in VALID_COST_METHODS:
            raise ValueError("cost_method must be fifo or avg")
        return method

    @staticmethod
    def _default_currency_for_market(market: str) -> str:
        return {
            "au": "AUD",
            "hk": "HKD",
            "jp": "JPY",
            "kr": "KRW",
            "tw": "TWD",
            "us": "USD",
        }.get(market, "CNY")


def normalize_position_key(symbol: str, market: str, currency: str) -> Tuple[str, str, str]:
    """Return canonical ledger position key ``(normalized_symbol, market, currency)``."""
    return PortfolioService._position_key(symbol, market, currency)
