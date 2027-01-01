# -*- coding: utf-8 -*-
"""Portfolio repository.

Provides DB access helpers for portfolio account/events/snapshot tables.
"""

from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from sqlalchemy import and_, case, delete, desc, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError

from src.core.trading_calendar import was_cached_before_close
from src.storage import (
    DatabaseManager,
    PortfolioAccount,
    PortfolioCashLedger,
    PortfolioCorporateAction,
    PortfolioDailySnapshot,
    PortfolioFxRate,
    PortfolioPosition,
    PortfolioPositionLot,
    PortfolioTrade,
    StockDaily,
)

from src.repositories._write_tx import run_repo_write

logger = logging.getLogger(__name__)


class DuplicateTradeUidError(Exception):
    """Raised when trade_uid conflicts with existing record in one account."""


class DuplicateTradeDedupHashError(Exception):
    """Raised when dedup hash conflicts with existing record in one account."""


class PortfolioBusyError(Exception):
    """Raised when SQLite write serialization cannot acquire the ledger lock."""


class FxQuoteChanged(PortfolioBusyError):
    """A replay raced with a committed FX change and must be retried."""


class SnapshotBasis(NamedTuple):
    """Price-bearing row observed before replay. An empty basis expects no row."""

    row_id: Optional[int] = None
    payload: Optional[str] = None


class SnapshotChanged(PortfolioBusyError):
    """The snapshot used for a drawdown replay changed before the write."""


class PortfolioRepository:
    """DB access layer for portfolio P0 domain."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self.db = db_manager or DatabaseManager.get_instance()

    def get_ledger_scope_info(self) -> Tuple[Optional[str], List[str]]:
        """Return (current_ledger_scope, verified_ancestor_scopes) for portfolio accounts."""
        info_getter = getattr(self.db, "get_ledger_scope_info", None)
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
        getter = getattr(self.db, "get_database_fingerprint", None)
        if callable(getter):
            value = getter()
            if isinstance(value, str) and value.strip():
                return value.strip(), []
        return None, []

    def get_ledger_scope(self) -> Optional[str]:
        """Return the opaque database-level identity scope for portfolio accounts."""
        scope, _ = self.get_ledger_scope_info()
        return scope

    def _begin_ledger_mutation_in_session(self, session: Any) -> Any:
        begin_fn = getattr(self.db, "begin_portfolio_ledger_mutation_in_session", None)
        if callable(begin_fn):
            return begin_fn(session)
        return None

    def _finish_ledger_mutation_in_session(self, session: Any, pre_state: Any) -> None:
        if pre_state is None:
            return
        finish_fn = getattr(self.db, "finish_portfolio_ledger_mutation_in_session", None)
        if callable(finish_fn):
            finish_fn(session, pre_state)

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
    ) -> PortfolioAccount:
        with self.db.get_session() as session:
            if getattr(self.db, "_is_sqlite_engine", False):
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            pre_state = self._begin_ledger_mutation_in_session(session)
            row = PortfolioAccount(
                owner_id=owner_id,
                name=name,
                broker=broker,
                market=market,
                base_currency=base_currency,
                is_active=True,
            )
            session.add(row)
            session.flush()
            self._finish_ledger_mutation_in_session(session, pre_state)
            session.commit()
            session.refresh(row)
            return row

    def get_account(self, account_id: int, include_inactive: bool = False) -> Optional[PortfolioAccount]:
        with self.db.get_session() as session:
            return self.get_account_in_session(
                session=session,
                account_id=account_id,
                include_inactive=include_inactive,
            )

    def list_accounts(self, include_inactive: bool = False) -> List[PortfolioAccount]:
        with self.db.get_session() as session:
            query = select(PortfolioAccount)
            if not include_inactive:
                query = query.where(PortfolioAccount.is_active.is_(True))
            rows = session.execute(query.order_by(PortfolioAccount.id.asc())).scalars().all()
            return list(rows)

    def get_account_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        include_inactive: bool = False,
    ) -> Optional[PortfolioAccount]:
        conditions = [PortfolioAccount.id == account_id]
        if not include_inactive:
            conditions.append(PortfolioAccount.is_active.is_(True))
        return session.execute(
            select(PortfolioAccount).where(and_(*conditions)).limit(1)
        ).scalar_one_or_none()

    def update_account(self, account_id: int, fields: Dict[str, Any]) -> Optional[PortfolioAccount]:
        with self.db.get_session() as session:
            if getattr(self.db, "_is_sqlite_engine", False):
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            pre_state = self._begin_ledger_mutation_in_session(session)
            row = session.execute(
                select(PortfolioAccount).where(PortfolioAccount.id == account_id).limit(1)
            ).scalar_one_or_none()
            if row is None:
                session.rollback()
                return None
            for key, value in fields.items():
                setattr(row, key, value)
            row.updated_at = datetime.now()
            session.flush()
            self._finish_ledger_mutation_in_session(session, pre_state)
            session.commit()
            session.refresh(row)
            return row

    def deactivate_account(self, account_id: int) -> bool:
        with self.db.get_session() as session:
            if getattr(self.db, "_is_sqlite_engine", False):
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            pre_state = self._begin_ledger_mutation_in_session(session)
            row = session.execute(
                select(PortfolioAccount).where(PortfolioAccount.id == account_id).limit(1)
            ).scalar_one_or_none()
            if row is None:
                session.rollback()
                return False
            row.is_active = False
            row.updated_at = datetime.now()
            session.flush()
            self._finish_ledger_mutation_in_session(session, pre_state)
            session.commit()
            return True

    # ------------------------------------------------------------------
    # Event writes
    # ------------------------------------------------------------------
    @contextmanager
    def portfolio_write_session(self):
        session = self.db.get_session()
        try:
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        except OperationalError as exc:
            session.close()
            if self._is_sqlite_locked_error(exc):
                raise PortfolioBusyError("Portfolio ledger is busy; please retry shortly.") from exc
            raise

        try:
            pre_state = self._begin_ledger_mutation_in_session(session)
            yield session
            session.flush()
            self._finish_ledger_mutation_in_session(session, pre_state)
            session.commit()
        except OperationalError as exc:
            session.rollback()
            if self._is_sqlite_locked_error(exc):
                raise PortfolioBusyError("Portfolio ledger is busy; please retry shortly.") from exc
            raise
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def add_trade(
        self,
        *,
        account_id: int,
        trade_uid: Optional[str],
        symbol: str,
        market: str,
        currency: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        fee: float,
        tax: float,
        note: Optional[str] = None,
        dedup_hash: Optional[str] = None,
    ) -> PortfolioTrade:
        with self.portfolio_write_session() as session:
            row = self.add_trade_in_session(
                session=session,
                account_id=account_id,
                trade_uid=trade_uid,
                symbol=symbol,
                market=market,
                currency=currency,
                trade_date=trade_date,
                side=side,
                quantity=quantity,
                price=price,
                fee=fee,
                tax=tax,
                note=note,
                dedup_hash=dedup_hash,
            )
            session.expunge(row)
            return row

    def add_cash_ledger(
        self,
        *,
        account_id: int,
        event_date: date,
        direction: str,
        amount: float,
        currency: str,
        note: Optional[str] = None,
        source_uid: Optional[str] = None,
    ) -> PortfolioCashLedger:
        with self.portfolio_write_session() as session:
            row = self.add_cash_ledger_in_session(
                session=session,
                account_id=account_id,
                event_date=event_date,
                direction=direction,
                amount=amount,
                currency=currency,
                note=note,
                source_uid=source_uid,
            )
            session.expunge(row)
            return row

    def add_corporate_action(
        self,
        *,
        account_id: int,
        symbol: str,
        market: str,
        currency: str,
        effective_date: date,
        action_type: str,
        cash_dividend_per_share: Optional[float] = None,
        split_ratio: Optional[float] = None,
        note: Optional[str] = None,
    ) -> PortfolioCorporateAction:
        with self.portfolio_write_session() as session:
            row = self.add_corporate_action_in_session(
                session=session,
                account_id=account_id,
                symbol=symbol,
                market=market,
                currency=currency,
                effective_date=effective_date,
                action_type=action_type,
                cash_dividend_per_share=cash_dividend_per_share,
                split_ratio=split_ratio,
                note=note,
            )
            session.expunge(row)
            return row

    def delete_trade(self, trade_id: int) -> bool:
        with self.portfolio_write_session() as session:
            return self.delete_trade_in_session(session=session, trade_id=trade_id)

    def delete_cash_ledger(self, entry_id: int) -> bool:
        with self.portfolio_write_session() as session:
            return self.delete_cash_ledger_in_session(session=session, entry_id=entry_id)

    def delete_corporate_action(self, action_id: int) -> bool:
        with self.portfolio_write_session() as session:
            return self.delete_corporate_action_in_session(session=session, action_id=action_id)

    def has_trade_uid(self, account_id: int, trade_uid: Optional[str]) -> bool:
        """Return True when trade_uid already exists in the account."""
        uid = (trade_uid or "").strip()
        if not uid:
            return False
        with self.db.get_session() as session:
            return self.has_trade_uid_in_session(session=session, account_id=account_id, trade_uid=uid)

    def has_cash_source_uid_in_session(
        self, *, session: Any, account_id: int, source_uid: str
    ) -> bool:
        row = session.execute(
            select(PortfolioCashLedger.id).where(
                and_(
                    PortfolioCashLedger.account_id == account_id,
                    PortfolioCashLedger.source_uid == source_uid,
                )
            ).limit(1)
        ).scalar_one_or_none()
        return row is not None

    def has_trade_dedup_hash(self, account_id: int, dedup_hash: Optional[str]) -> bool:
        """Return True when dedup hash already exists in the account."""
        hash_value = (dedup_hash or "").strip()
        if not hash_value:
            return False
        with self.db.get_session() as session:
            return self.has_trade_dedup_hash_in_session(
                session=session,
                account_id=account_id,
                dedup_hash=hash_value,
            )

    def has_trade_uid_in_session(self, *, session: Any, account_id: int, trade_uid: str) -> bool:
        row = session.execute(
            select(PortfolioTrade.id).where(
                and_(
                    PortfolioTrade.account_id == account_id,
                    PortfolioTrade.trade_uid == trade_uid,
                )
            ).limit(1)
        ).scalar_one_or_none()
        return row is not None

    def has_trade_dedup_hash_in_session(self, *, session: Any, account_id: int, dedup_hash: str) -> bool:
        row = session.execute(
            select(PortfolioTrade.id).where(
                and_(
                    PortfolioTrade.account_id == account_id,
                    PortfolioTrade.dedup_hash == dedup_hash,
                )
            ).limit(1)
        ).scalar_one_or_none()
        return row is not None

    def add_trade_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        trade_uid: Optional[str],
        symbol: str,
        market: str,
        currency: str,
        trade_date: date,
        side: str,
        quantity: float,
        price: float,
        fee: float,
        tax: float,
        note: Optional[str] = None,
        dedup_hash: Optional[str] = None,
    ) -> PortfolioTrade:
        row = PortfolioTrade(
            account_id=account_id,
            trade_uid=trade_uid,
            symbol=symbol,
            market=market,
            currency=currency,
            trade_date=trade_date,
            side=side,
            quantity=quantity,
            price=price,
            fee=fee,
            tax=tax,
            note=note,
            dedup_hash=dedup_hash,
        )
        session.add(row)
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=account_id,
            from_date=trade_date,
        )
        try:
            session.flush()
        except IntegrityError as exc:
            raise self._translate_trade_integrity_error(
                exc=exc,
                account_id=account_id,
                trade_uid=trade_uid,
                dedup_hash=dedup_hash,
            ) from exc
        session.refresh(row)
        return row

    def add_cash_ledger_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        event_date: date,
        direction: str,
        amount: float,
        currency: str,
        note: Optional[str] = None,
        source_uid: Optional[str] = None,
    ) -> PortfolioCashLedger:
        row = PortfolioCashLedger(
            account_id=account_id,
            event_date=event_date,
            direction=direction,
            amount=amount,
            currency=currency,
            note=note,
            source_uid=source_uid,
        )
        session.add(row)
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=account_id,
            from_date=event_date,
        )
        session.flush()
        session.refresh(row)
        return row

    def add_corporate_action_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        symbol: str,
        market: str,
        currency: str,
        effective_date: date,
        action_type: str,
        cash_dividend_per_share: Optional[float] = None,
        split_ratio: Optional[float] = None,
        note: Optional[str] = None,
    ) -> PortfolioCorporateAction:
        row = PortfolioCorporateAction(
            account_id=account_id,
            symbol=symbol,
            market=market,
            currency=currency,
            effective_date=effective_date,
            action_type=action_type,
            cash_dividend_per_share=cash_dividend_per_share,
            split_ratio=split_ratio,
            note=note,
        )
        session.add(row)
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=account_id,
            from_date=effective_date,
        )
        session.flush()
        session.refresh(row)
        return row

    def get_trade_in_session(self, *, session: Any, trade_id: int) -> Optional[PortfolioTrade]:
        return session.execute(
            select(PortfolioTrade).where(PortfolioTrade.id == trade_id).limit(1)
        ).scalar_one_or_none()

    def get_corporate_action_in_session(
        self, *, session: Any, action_id: int
    ) -> Optional[PortfolioCorporateAction]:
        return session.execute(
            select(PortfolioCorporateAction).where(PortfolioCorporateAction.id == action_id).limit(1)
        ).scalar_one_or_none()

    def delete_trade_in_session(self, *, session: Any, trade_id: int) -> bool:
        row = session.execute(
            select(PortfolioTrade).where(PortfolioTrade.id == trade_id).limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=int(row.account_id),
            from_date=row.trade_date,
        )
        session.delete(row)
        session.flush()
        return True

    def delete_cash_ledger_in_session(self, *, session: Any, entry_id: int) -> bool:
        row = session.execute(
            select(PortfolioCashLedger).where(PortfolioCashLedger.id == entry_id).limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=int(row.account_id),
            from_date=row.event_date,
        )
        session.delete(row)
        session.flush()
        return True

    def delete_corporate_action_in_session(self, *, session: Any, action_id: int) -> bool:
        row = session.execute(
            select(PortfolioCorporateAction).where(PortfolioCorporateAction.id == action_id).limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        self._invalidate_account_cache_in_session(
            session=session,
            account_id=int(row.account_id),
            from_date=row.effective_date,
        )
        session.delete(row)
        session.flush()
        return True

    # ------------------------------------------------------------------
    # Event reads
    # ------------------------------------------------------------------
    def list_trades(self, account_id: int, as_of: date) -> List[PortfolioTrade]:
        with self.db.get_session() as session:
            return self.list_trades_in_session(session=session, account_id=account_id, as_of=as_of)

    def list_trades_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        as_of: date,
    ) -> List[PortfolioTrade]:
        rows = session.execute(
            select(PortfolioTrade)
            .where(
                and_(
                    PortfolioTrade.account_id == account_id,
                    PortfolioTrade.trade_date <= as_of,
                )
            )
            .order_by(PortfolioTrade.trade_date.asc(), PortfolioTrade.id.asc())
        ).scalars().all()
        return list(rows)

    def list_cash_ledger(self, account_id: int, as_of: date) -> List[PortfolioCashLedger]:
        with self.db.get_session() as session:
            return self.list_cash_ledger_in_session(session=session, account_id=account_id, as_of=as_of)

    def list_cash_ledger_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        as_of: date,
    ) -> List[PortfolioCashLedger]:
        rows = session.execute(
            select(PortfolioCashLedger)
            .where(
                and_(
                    PortfolioCashLedger.account_id == account_id,
                    PortfolioCashLedger.event_date <= as_of,
                )
            )
            .order_by(PortfolioCashLedger.event_date.asc(), PortfolioCashLedger.id.asc())
        ).scalars().all()
        return list(rows)

    def list_corporate_actions(self, account_id: int, as_of: date) -> List[PortfolioCorporateAction]:
        with self.db.get_session() as session:
            return self.list_corporate_actions_in_session(session=session, account_id=account_id, as_of=as_of)

    def list_corporate_actions_in_session(
        self,
        *,
        session: Any,
        account_id: int,
        as_of: date,
    ) -> List[PortfolioCorporateAction]:
        rows = session.execute(
            select(PortfolioCorporateAction)
            .where(
                and_(
                    PortfolioCorporateAction.account_id == account_id,
                    PortfolioCorporateAction.effective_date <= as_of,
                )
            )
            .order_by(PortfolioCorporateAction.effective_date.asc(), PortfolioCorporateAction.id.asc())
        ).scalars().all()
        return list(rows)

    def get_first_activity_date(self, *, account_id: int, as_of: date) -> Optional[date]:
        """Return earliest event date (trade/cash/corporate action) for one account."""
        with self.db.get_session() as session:
            first_trade = session.execute(
                select(func.min(PortfolioTrade.trade_date)).where(
                    and_(
                        PortfolioTrade.account_id == account_id,
                        PortfolioTrade.trade_date <= as_of,
                    )
                )
            ).scalar_one()
            first_cash = session.execute(
                select(func.min(PortfolioCashLedger.event_date)).where(
                    and_(
                        PortfolioCashLedger.account_id == account_id,
                        PortfolioCashLedger.event_date <= as_of,
                    )
                )
            ).scalar_one()
            first_action = session.execute(
                select(func.min(PortfolioCorporateAction.effective_date)).where(
                    and_(
                        PortfolioCorporateAction.account_id == account_id,
                        PortfolioCorporateAction.effective_date <= as_of,
                    )
                )
            ).scalar_one()

            candidates = [item for item in (first_trade, first_cash, first_action) if item is not None]
            if not candidates:
                return None
            return min(candidates)

    def query_trades(
        self,
        *,
        account_id: Optional[int],
        date_from: Optional[date],
        date_to: Optional[date],
        symbols: Optional[List[str]],
        side: Optional[str],
        page: int,
        page_size: int,
    ) -> Tuple[List[PortfolioTrade], int]:
        with self.db.get_session() as session:
            conditions = []
            if account_id is not None:
                conditions.append(PortfolioTrade.account_id == account_id)
            if date_from is not None:
                conditions.append(PortfolioTrade.trade_date >= date_from)
            if date_to is not None:
                conditions.append(PortfolioTrade.trade_date <= date_to)
            if symbols:
                conditions.append(PortfolioTrade.symbol.in_(symbols))
            if side:
                conditions.append(PortfolioTrade.side == side)

            data_query = select(PortfolioTrade).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioTrade.account_id,
            )
            count_query = select(func.count()).select_from(PortfolioTrade).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioTrade.account_id,
            )
            conditions.append(PortfolioAccount.is_active.is_(True))
            if conditions:
                where_clause = and_(*conditions)
                data_query = data_query.where(where_clause)
                count_query = count_query.where(where_clause)

            total = int(session.execute(count_query).scalar_one() or 0)
            rows = session.execute(
                data_query
                .order_by(PortfolioTrade.trade_date.desc(), PortfolioTrade.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).scalars().all()
            return list(rows), total

    def query_cash_ledger(
        self,
        *,
        account_id: Optional[int],
        date_from: Optional[date],
        date_to: Optional[date],
        direction: Optional[str],
        page: int,
        page_size: int,
    ) -> Tuple[List[PortfolioCashLedger], int]:
        with self.db.get_session() as session:
            conditions = []
            if account_id is not None:
                conditions.append(PortfolioCashLedger.account_id == account_id)
            if date_from is not None:
                conditions.append(PortfolioCashLedger.event_date >= date_from)
            if date_to is not None:
                conditions.append(PortfolioCashLedger.event_date <= date_to)
            if direction:
                conditions.append(PortfolioCashLedger.direction == direction)

            data_query = select(PortfolioCashLedger).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioCashLedger.account_id,
            )
            count_query = select(func.count()).select_from(PortfolioCashLedger).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioCashLedger.account_id,
            )
            conditions.append(PortfolioAccount.is_active.is_(True))
            if conditions:
                where_clause = and_(*conditions)
                data_query = data_query.where(where_clause)
                count_query = count_query.where(where_clause)

            total = int(session.execute(count_query).scalar_one() or 0)
            rows = session.execute(
                data_query
                .order_by(PortfolioCashLedger.event_date.desc(), PortfolioCashLedger.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).scalars().all()
            return list(rows), total

    def query_corporate_actions(
        self,
        *,
        account_id: Optional[int],
        date_from: Optional[date],
        date_to: Optional[date],
        symbols: Optional[List[str]],
        action_type: Optional[str],
        page: int,
        page_size: int,
    ) -> Tuple[List[PortfolioCorporateAction], int]:
        with self.db.get_session() as session:
            conditions = []
            if account_id is not None:
                conditions.append(PortfolioCorporateAction.account_id == account_id)
            if date_from is not None:
                conditions.append(PortfolioCorporateAction.effective_date >= date_from)
            if date_to is not None:
                conditions.append(PortfolioCorporateAction.effective_date <= date_to)
            if symbols:
                conditions.append(PortfolioCorporateAction.symbol.in_(symbols))
            if action_type:
                conditions.append(PortfolioCorporateAction.action_type == action_type)

            data_query = select(PortfolioCorporateAction).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioCorporateAction.account_id,
            )
            count_query = select(func.count()).select_from(PortfolioCorporateAction).join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioCorporateAction.account_id,
            )
            conditions.append(PortfolioAccount.is_active.is_(True))
            if conditions:
                where_clause = and_(*conditions)
                data_query = data_query.where(where_clause)
                count_query = count_query.where(where_clause)

            total = int(session.execute(count_query).scalar_one() or 0)
            rows = session.execute(
                data_query
                .order_by(PortfolioCorporateAction.effective_date.desc(), PortfolioCorporateAction.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            ).scalars().all()
            return list(rows), total

    # ------------------------------------------------------------------
    # Price / FX
    # ------------------------------------------------------------------
    def get_latest_close(self, symbol: str, as_of: date) -> Optional[float]:
        close = self.get_latest_close_with_date(symbol=symbol, as_of=as_of)
        return close[0] if close is not None else None

    def get_latest_close_with_date(
        self, symbol: str, as_of: date, *, market: Optional[str] = None, completed: Optional[date] = None,
    ) -> Optional[Tuple[float, date]]:
        # A later session may only have a partial bar. Stream candidates in
        # reverse date order so a gap never hides the last usable close.
        with self.db.get_session() as session:
            rows = session.execute(
                select(StockDaily.close, StockDaily.date, StockDaily.updated_at)
                .where(StockDaily.code == symbol, StockDaily.date <= as_of, StockDaily.close > 0)
                .order_by(desc(StockDaily.date))
                .execution_options(yield_per=8)
            )
            for price, day, updated_at in rows:
                # Preserve same-day valuation before close. Once a session has
                # ended, its intraday cache cannot stand in for the final bar.
                if completed is not None and day <= completed and was_cached_before_close(
                    symbol, day, updated_at, market=market,
                ):
                    continue
                return float(price), day
            return None

    def save_fx_rate(
        self,
        *,
        from_currency: str,
        to_currency: str,
        rate_date: date,
        rate: float,
        source: str = "manual",
        is_stale: bool = False,
        preserve_valid: bool = False,
    ) -> None:
        def _write(session: Any) -> None:
            self._write_fx_rate(
                session, from_currency, to_currency, rate_date, rate, source, is_stale, preserve_valid=preserve_valid,
            )

        run_repo_write(self.db, "save_portfolio_fx_rate", _write)

    def save_fx_history(
        self, from_currency: str, to_currency: str, requested: date, quotes: Dict[date, float],
        *, fetch_started_at: Optional[datetime] = None,
    ) -> bool:
        """Commit the batch and report whether the requested day was actually saved."""
        saved_requested = False
        with self.db.get_session() as session:
            for day, rate in quotes.items():
                saved = self._write_fx_rate(
                    session, from_currency, to_currency, day, rate, "yfinance_dated", False,
                    preserve_valid=day < requested, fetch_started_at=fetch_started_at,
                )
                if day == requested:
                    saved_requested = saved

            # Legacy online rows used the request date. Only reconsider the
            # exact day requested when this response contains an earlier quote.
            # A gap elsewhere in the batch says nothing about that day's rate.
            if quotes and max(quotes) < requested and requested.weekday() < 5:
                fx = PortfolioFxRate
                started = fetch_started_at or datetime.now()
                session.execute(
                    update(fx).where(
                        fx.from_currency == from_currency, fx.to_currency == to_currency,
                        fx.rate_date == requested, fx.source == "yfinance",
                        fx.is_stale.is_(False), fx.updated_at < started,
                    ).values(is_stale=True, updated_at=started)
                )
            session.commit()
        return saved_requested

    @staticmethod
    def _write_fx_rate(
        session: Any, from_currency: str, to_currency: str, rate_date: date, rate: float,
        source: str, is_stale: bool, *, preserve_valid: bool, fetch_started_at: Optional[datetime] = None,
    ) -> bool:
        # Check the committed row at write time, including a concurrent insert.
        fx = PortfolioFxRate
        # Order provider observations by request start, independent of completion
        # order. A same-value confirmation also advances this version.
        values = dict(rate=rate, source=source, is_stale=is_stale, updated_at=fetch_started_at or datetime.now())
        statement = sqlite_insert(fx).values(
            from_currency=from_currency, to_currency=to_currency, rate_date=rate_date, **values,
        )
        replaceable = or_(fx.is_stale.is_(True), fx.rate <= 0, fx.rate >= math.inf)
        if source == "yfinance_dated":
            # A daily label confirms the date, not that the intraday Close was final.
            replaceable = or_(replaceable, fx.source.in_(("yfinance", "yfinance_dated")))
        # Apply the same ordering to the requested day and every backfill.
        if fetch_started_at is not None:
            allowed = fx.updated_at < fetch_started_at
        else:
            allowed = or_(fx.rate != rate, fx.is_stale != is_stale, fx.source != source)
        if preserve_valid:
            allowed = and_(allowed, replaceable)
        statement = statement.on_conflict_do_update(
            index_elements=[fx.from_currency, fx.to_currency, fx.rate_date],
            set_=values, where=allowed,
        )
        return session.execute(statement).rowcount == 1

    @staticmethod
    def _fx_unreliable():
        # Weekend labels on legacy online rows cannot establish a fresh quote,
        # even before the user explicitly refreshes that date.
        fx = PortfolioFxRate
        return or_(
            fx.is_stale.is_(True),
            and_(fx.source == "yfinance", func.strftime("%w", fx.rate_date).in_(("0", "6"))),
        )

    @contextmanager
    def drawdown_read_session(self):
        # Python's SQLite driver does not implicitly begin a transaction on SELECT.
        with self.db.get_session() as session:
            session.connection().exec_driver_sql("BEGIN")
            yield session

    def get_best_fx_quote(
        self, from_currency: str, to_currency: str, as_of: date, *, session: Any = None,
    ) -> Optional[Tuple[float, bool, str, date]]:
        """Select direct and inverse quotes in one consistent database read."""
        if session is None:
            with self.db.get_session() as local:
                return self.get_best_fx_quote(from_currency, to_currency, as_of, session=local)
        fx = PortfolioFxRate
        direct = and_(fx.from_currency == from_currency, fx.to_currency == to_currency)
        inverse = and_(fx.from_currency == to_currency, fx.to_currency == from_currency)
        unreliable = self._fx_unreliable()
        # Among same-day online quotes prefer a dated observation, then the
        # newest confirmation, regardless of direction. Keep manual rates
        # ahead of online data and use direct conversion to break ties.
        online = fx.source.in_(("yfinance", "yfinance_dated"))
        confirmed_at = case((fx.source == "yfinance_dated", fx.updated_at))
        row = session.execute(
            select(fx.rate, unreliable.label("is_stale"), fx.from_currency, fx.rate_date)
            .where(or_(direct, inverse), fx.rate_date <= as_of, fx.rate > 0, fx.rate < math.inf)
            .order_by(unreliable.asc(), fx.rate_date.desc(), online.asc(), confirmed_at.desc(), direct.desc())
            .limit(1)
        ).first()
        if row is None:
            return None
        method = "direct_rate" if row.from_currency == from_currency else "inverse_rate"
        return float(row.rate), bool(row.is_stale), method, row.rate_date

    def _verify_snapshot_quotes(self, session: Any, quotes: Optional[dict]) -> None:
        if not quotes:
            return
        # Flush first: SQLite now holds the write lock until commit. A concurrent
        # refresh either precedes this check or is visible on the next risk read.
        session.flush()
        for key, expected in quotes.items():
            if self.get_best_fx_quote(*key, session=session) != expected:
                raise FxQuoteChanged("FX changed during portfolio replay")

    def get_latest_fx_rate(
        self,
        *,
        from_currency: str,
        to_currency: str,
        as_of: date,
    ) -> Optional[PortfolioFxRate]:
        with self.db.get_session() as session:
            row = session.execute(
                select(PortfolioFxRate)
                .where(
                    and_(
                        PortfolioFxRate.from_currency == from_currency,
                        PortfolioFxRate.to_currency == to_currency,
                        PortfolioFxRate.rate_date <= as_of,
                        PortfolioFxRate.rate > 0,
                        PortfolioFxRate.rate < math.inf,
                    )
                )
                .order_by(self._fx_unreliable().asc(), desc(PortfolioFxRate.rate_date))
                .limit(1)
            ).scalar_one_or_none()
            return row

    def list_daily_snapshots_for_risk(
        self,
        *,
        as_of: date,
        cost_method: str,
        account_id: Optional[int] = None,
        lookback_days: int = 180,
        session: Any = None,
    ) -> List[PortfolioDailySnapshot]:
        """Load snapshot rows in ascending date order for risk monitoring."""
        if session is None:
            with self.db.get_session() as local:
                return self.list_daily_snapshots_for_risk(
                    as_of=as_of, cost_method=cost_method, account_id=account_id,
                    lookback_days=lookback_days, session=local,
                )
        query = (
            select(PortfolioDailySnapshot)
            .join(
                PortfolioAccount,
                PortfolioAccount.id == PortfolioDailySnapshot.account_id,
            )
            .where(
                and_(
                    PortfolioDailySnapshot.snapshot_date <= as_of,
                    PortfolioDailySnapshot.cost_method == cost_method,
                    PortfolioAccount.is_active.is_(True),
                )
            )
        )
        if account_id is not None:
            query = query.where(PortfolioDailySnapshot.account_id == account_id)
        rows = session.execute(
            query.order_by(
                PortfolioDailySnapshot.snapshot_date.asc(),
                PortfolioDailySnapshot.account_id.asc(),
            )
        ).scalars().all()
        if lookback_days <= 0:
            return list(rows)
        # Keep only the latest N calendar days window for risk calculations.
        cutoff_ordinal = as_of.toordinal() - lookback_days
        return [row for row in rows if row.snapshot_date.toordinal() >= cutoff_ordinal]
    def list_cached_position_identities(
        self,
        *,
        account_id: Optional[int] = None,
    ) -> List[Tuple[str, str]]:
        """Return market/symbol identities from cached non-zero positions only."""
        with self.db.get_session() as session:
            query = (
                select(PortfolioPosition.market, PortfolioPosition.symbol)
                .join(PortfolioAccount, PortfolioPosition.account_id == PortfolioAccount.id)
                .where(
                    PortfolioPosition.quantity > 0,
                    PortfolioAccount.is_active.is_(True),
                )
            )
            if account_id is not None:
                query = query.where(PortfolioPosition.account_id == account_id)
            rows = session.execute(
                query.order_by(
                    PortfolioPosition.market.asc(),
                    PortfolioPosition.symbol.asc(),
                )
            ).all()
            seen = set()
            identities: List[Tuple[str, str]] = []
            for market, symbol in rows:
                market_text = str(market or "").strip().lower()
                symbol_text = str(symbol or "").strip()
                identity = (market_text, symbol_text)
                if market_text and symbol_text and identity not in seen:
                    seen.add(identity)
                    identities.append(identity)
            return identities

    # ------------------------------------------------------------------
    # Snapshot / position cache
    # ------------------------------------------------------------------
    def replace_positions_and_lots(
        self,
        *,
        account_id: int,
        cost_method: str,
        positions: Iterable[Dict[str, Any]],
        lots: Iterable[Dict[str, Any]],
        valuation_currency: str,
    ) -> None:
        with self.db.get_session() as session:
            session.execute(
                delete(PortfolioPosition).where(
                    and_(
                        PortfolioPosition.account_id == account_id,
                        PortfolioPosition.cost_method == cost_method,
                    )
                )
            )
            session.execute(
                delete(PortfolioPositionLot).where(
                    and_(
                        PortfolioPositionLot.account_id == account_id,
                        PortfolioPositionLot.cost_method == cost_method,
                    )
                )
            )

            for item in positions:
                session.add(
                    PortfolioPosition(
                        account_id=account_id,
                        cost_method=cost_method,
                        symbol=item["symbol"],
                        market=item["market"],
                        currency=item["currency"],
                        quantity=float(item["quantity"]),
                        avg_cost=float(item["avg_cost"]),
                        total_cost=float(item["total_cost"]),
                        last_price=float(item["last_price"]),
                        market_value_base=float(item["market_value_base"]),
                        unrealized_pnl_base=float(item["unrealized_pnl_base"]),
                        valuation_currency=valuation_currency,
                    )
                )

            for lot in lots:
                session.add(
                    PortfolioPositionLot(
                        account_id=account_id,
                        cost_method=cost_method,
                        symbol=lot["symbol"],
                        market=lot["market"],
                        currency=lot["currency"],
                        open_date=lot["open_date"],
                        remaining_quantity=float(lot["remaining_quantity"]),
                        unit_cost=float(lot["unit_cost"]),
                        source_trade_id=lot.get("source_trade_id"),
                    )
                )

            session.commit()

    def _invalidate_account_cache_in_session(self, *, session: Any, account_id: int, from_date: date) -> None:
        session.execute(
            delete(PortfolioPositionLot).where(PortfolioPositionLot.account_id == account_id)
        )
        session.execute(
            delete(PortfolioPosition).where(PortfolioPosition.account_id == account_id)
        )
        session.execute(
            delete(PortfolioDailySnapshot).where(
                and_(
                    PortfolioDailySnapshot.account_id == account_id,
                    PortfolioDailySnapshot.snapshot_date >= from_date,
                )
            )
        )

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
    def _translate_trade_integrity_error(
        *,
        exc: IntegrityError,
        account_id: int,
        trade_uid: Optional[str],
        dedup_hash: Optional[str],
    ) -> Exception:
        err_text = str(getattr(exc, "orig", exc)).lower()
        if trade_uid and ("uix_portfolio_trade_uid" in err_text or "unique" in err_text):
            return DuplicateTradeUidError(
                f"Duplicate trade_uid for account_id={account_id}: {trade_uid}"
            )
        if dedup_hash and (
            "uix_portfolio_trade_dedup_hash" in err_text
            or "portfolio_trades.account_id, portfolio_trades.dedup_hash" in err_text
            or ("unique" in err_text and "dedup_hash" in err_text)
        ):
            return DuplicateTradeDedupHashError(
                f"Duplicate dedup_hash for account_id={account_id}: {dedup_hash}"
            )
        return exc

    @staticmethod
    def _write_daily_snapshot(
        session, *, account_id: int, snapshot_date: date, cost_method: str,
        expected_snapshot: Optional[SnapshotBasis] = None, **values,
    ) -> None:
        snapshot = PortfolioDailySnapshot
        key = dict(account_id=account_id, snapshot_date=snapshot_date, cost_method=cost_method)
        changes = {**values, "updated_at": datetime.now()}
        if expected_snapshot is None:
            # Normal valuation supplies its own observations.
            statement = sqlite_insert(snapshot).values(**key, **values)
            session.execute(statement.on_conflict_do_update(index_elements=list(key), set_=changes))
            return

        # A risk backfill must still see the row (or absence) it read. Compare
        # the full payload including prices, not just the FX inputs or clock.
        row_id, payload = expected_snapshot
        if row_id is None:
            statement = sqlite_insert(snapshot).values(**key, **values).on_conflict_do_nothing(
                index_elements=list(key),
            )
        else:
            statement = update(snapshot).filter_by(**key, id=row_id, payload=payload).values(**changes)
        if session.execute(statement).rowcount != 1:
            raise SnapshotChanged("Daily snapshot changed during risk backfill")

    def upsert_daily_snapshot(
        self,
        *,
        account_id: int,
        snapshot_date: date,
        cost_method: str,
        base_currency: str,
        total_cash: float,
        total_market_value: float,
        total_equity: float,
        unrealized_pnl: float,
        realized_pnl: float,
        fee_total: float,
        tax_total: float,
        fx_stale: bool,
        payload: str,
        fx_quotes: Optional[dict] = None,
        expected_snapshot: Optional[SnapshotBasis] = None,
    ) -> None:
        with self.db.get_session() as session:
            self._write_daily_snapshot(
                session, expected_snapshot=expected_snapshot,
                account_id=account_id, snapshot_date=snapshot_date, cost_method=cost_method,
                base_currency=base_currency, total_cash=total_cash, total_market_value=total_market_value,
                total_equity=total_equity, unrealized_pnl=unrealized_pnl, realized_pnl=realized_pnl,
                fee_total=fee_total, tax_total=tax_total, fx_stale=fx_stale, payload=payload,
            )
            self._verify_snapshot_quotes(session, fx_quotes)
            session.commit()

    def replace_positions_lots_and_snapshot(
        self,
        *,
        account_id: int,
        snapshot_date: date,
        cost_method: str,
        base_currency: str,
        total_cash: float,
        total_market_value: float,
        total_equity: float,
        unrealized_pnl: float,
        realized_pnl: float,
        fee_total: float,
        tax_total: float,
        fx_stale: bool,
        payload: str,
        fx_quotes: Optional[dict] = None,
        positions: Iterable[Dict[str, Any]],
        lots: Iterable[Dict[str, Any]],
        valuation_currency: str,
    ) -> None:
        """Atomically refresh position cache and daily snapshot in one transaction."""
        with self.db.get_session() as session:
            session.execute(
                delete(PortfolioPosition).where(
                    and_(
                        PortfolioPosition.account_id == account_id,
                        PortfolioPosition.cost_method == cost_method,
                    )
                )
            )
            session.execute(
                delete(PortfolioPositionLot).where(
                    and_(
                        PortfolioPositionLot.account_id == account_id,
                        PortfolioPositionLot.cost_method == cost_method,
                    )
                )
            )

            for item in positions:
                session.add(
                    PortfolioPosition(
                        account_id=account_id,
                        cost_method=cost_method,
                        symbol=item["symbol"],
                        market=item["market"],
                        currency=item["currency"],
                        quantity=float(item["quantity"]),
                        avg_cost=float(item["avg_cost"]),
                        total_cost=float(item["total_cost"]),
                        last_price=float(item["last_price"]),
                        market_value_base=float(item["market_value_base"]),
                        unrealized_pnl_base=float(item["unrealized_pnl_base"]),
                        valuation_currency=valuation_currency,
                    )
                )

            for lot in lots:
                session.add(
                    PortfolioPositionLot(
                        account_id=account_id,
                        cost_method=cost_method,
                        symbol=lot["symbol"],
                        market=lot["market"],
                        currency=lot["currency"],
                        open_date=lot["open_date"],
                        remaining_quantity=float(lot["remaining_quantity"]),
                        unit_cost=float(lot["unit_cost"]),
                        source_trade_id=lot.get("source_trade_id"),
                    )
                )

            self._write_daily_snapshot(
                session, account_id=account_id, snapshot_date=snapshot_date, cost_method=cost_method,
                base_currency=base_currency, total_cash=total_cash, total_market_value=total_market_value,
                total_equity=total_equity, unrealized_pnl=unrealized_pnl, realized_pnl=realized_pnl,
                fee_total=fee_total, tax_total=tax_total, fx_stale=fx_stale, payload=payload,
            )
            self._verify_snapshot_quotes(session, fx_quotes)
            session.commit()
