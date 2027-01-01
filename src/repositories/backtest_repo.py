# -*- coding: utf-8 -*-
"""Backtest repository.

Provides database access helpers for backtest tables.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, case, delete, desc, func, or_, select

from src.core.backtest_engine import OVERALL_SENTINEL_CODE
from src.repositories._write_tx import run_repo_write
from src.services.stock_code_utils import resolve_daily_stock_identity

from src.storage import BacktestResult, BacktestSummary, DatabaseManager, AnalysisHistory, StockDaily

logger = logging.getLogger(__name__)

MARKET_REVIEW_REPORT_TYPE = "market_review"
BacktestResultContextRow = Tuple[
    BacktestResult,
    Optional[str],
    Optional[str],
    Optional[datetime],
    Optional[str],
    Optional[str],
    Optional[str],
    Optional[int],
    Optional[str],
]


class BacktestRepository:
    """DB access layer for backtesting."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self.db = db_manager or DatabaseManager.get_instance()

    def get_candidates(
        self,
        *,
        code: Optional[str],
        min_age_days: int,
        limit: int,
        offset: int = 0,
        eval_window_days: int,
        engine_version: str,
        force: bool,
    ) -> List[AnalysisHistory]:
        """Return AnalysisHistory rows eligible for backtest."""
        cutoff_dt = datetime.now() - timedelta(days=min_age_days)

        with self.db.get_session() as session:
            conditions = [AnalysisHistory.created_at <= cutoff_dt]
            if code:
                conditions.extend(self._build_code_conditions(AnalysisHistory.code, code))
            conditions.append(
                or_(
                    AnalysisHistory.report_type.is_(None),
                    AnalysisHistory.report_type != MARKET_REVIEW_REPORT_TYPE,
                )
            )

            query = select(AnalysisHistory).where(and_(*conditions))

            if not force:
                existing_ids = select(BacktestResult.analysis_history_id).where(
                    and_(
                        BacktestResult.eval_window_days == eval_window_days,
                        BacktestResult.engine_version == engine_version,
                    )
                )
                query = query.where(AnalysisHistory.id.not_in(existing_ids))

            query = query.order_by(desc(AnalysisHistory.created_at)).offset(offset).limit(limit)
            rows = session.execute(query).scalars().all()
            return list(rows)

    def align_existing_result_dates(
        self,
        *,
        code: Optional[str],
        min_age_days: int,
        eval_window_days: int,
        engine_version: str,
        analysis_date_from: Optional[date],
        analysis_date_to: Optional[date],
        aligned_codes_out: Optional[set[str]] = None,
        session: Optional[object] = None,
    ) -> int:
        """Align legacy result dates to their linked analysis snapshot date.

        Older backtest rows may have stored the trading/start daily date instead
        of the historical analysis snapshot date. When a date-filtered run skips
        already-existing rows, those legacy rows would remain invisible to the
        same date-filtered result query. Updating the stored result date keeps
        rerun and query semantics aligned without inserting duplicate rows.
        """
        cutoff_dt = datetime.now() - timedelta(days=min_age_days)
        base_conditions = [
            AnalysisHistory.created_at <= cutoff_dt,
            BacktestResult.eval_window_days == eval_window_days,
            BacktestResult.engine_version == engine_version,
            or_(
                AnalysisHistory.report_type.is_(None),
                AnalysisHistory.report_type != MARKET_REVIEW_REPORT_TYPE,
            ),
        ]
        if code:
            base_conditions.extend(self._build_code_conditions(AnalysisHistory.code, code))

        def _resolve_target_analysis_date(
            context_snapshot: Optional[str],
            created_at: Optional[datetime],
        ) -> Optional[date]:
            analysis_date = self.parse_analysis_date_from_snapshot(context_snapshot)
            if analysis_date is None and created_at is not None:
                analysis_date = created_at.date()
            if analysis_date is None:
                return None
            if analysis_date_from is not None and analysis_date < analysis_date_from:
                return None
            if analysis_date_to is not None and analysis_date > analysis_date_to:
                return None
            return analysis_date

        def _scan_candidate_ids(scan_session: Any) -> List[int]:
            preview_rows = scan_session.execute(
                select(
                    BacktestResult.id,
                    BacktestResult.analysis_date,
                    AnalysisHistory.context_snapshot,
                    AnalysisHistory.created_at,
                )
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(and_(*base_conditions))
            ).all()
            found: List[int] = []
            for result_id, current_analysis_date, context_snapshot, created_at in preview_rows:
                target_date = _resolve_target_analysis_date(context_snapshot, created_at)
                if target_date is not None and current_analysis_date != target_date and result_id is not None:
                    found.append(int(result_id))
            return found

        if session is not None:
            candidate_ids = _scan_candidate_ids(session)
        else:
            # Read-only pre-scan so steady-state runs with zero misaligned rows never acquire a write lock.
            with self.db.get_session() as read_session:
                candidate_ids = _scan_candidate_ids(read_session)

        if not candidate_ids:
            return 0

        def _write(target_session: Any) -> Tuple[int, set[str]]:
            updated = 0
            attempt_aligned_codes: set[str] = set()
            for chunk_start in range(0, len(candidate_ids), 500):
                chunk_ids = candidate_ids[chunk_start:chunk_start + 500]
                rows = target_session.execute(
                    select(BacktestResult, AnalysisHistory)
                    .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                    .where(and_(BacktestResult.id.in_(chunk_ids), *base_conditions))
                ).all()
                for result, analysis in rows:
                    target_date = _resolve_target_analysis_date(
                        analysis.context_snapshot,
                        analysis.created_at,
                    )
                    if target_date is not None and result.analysis_date != target_date:
                        result.analysis_date = target_date
                        updated += 1
                        if result.code:
                            attempt_aligned_codes.add(result.code)

            return updated, attempt_aligned_codes

        if session is not None:
            updated, committed_codes = _write(session)
            if updated:
                session.flush()
            if aligned_codes_out is not None and committed_codes:
                aligned_codes_out.update(committed_codes)
            return int(updated)

        updated, committed_codes = run_repo_write(self.db, "align_backtest_result_dates", _write)
        if aligned_codes_out is not None and committed_codes:
            aligned_codes_out.update(committed_codes)
        return int(updated)

    def has_misaligned_result_dates(
        self,
        *,
        code: Optional[str],
        min_age_days: int,
        eval_window_days: int,
        engine_version: str,
        analysis_date_from: Optional[date],
        analysis_date_to: Optional[date],
    ) -> bool:
        """Read-only check for legacy result dates that differ from their snapshot date."""
        cutoff_dt = datetime.now() - timedelta(days=min_age_days)
        conditions = [
            AnalysisHistory.created_at <= cutoff_dt,
            BacktestResult.eval_window_days == eval_window_days,
            BacktestResult.engine_version == engine_version,
            or_(
                AnalysisHistory.report_type.is_(None),
                AnalysisHistory.report_type != MARKET_REVIEW_REPORT_TYPE,
            ),
        ]
        if code:
            conditions.extend(self._build_code_conditions(AnalysisHistory.code, code))

        with self.db.get_session() as session:
            preview_rows = session.execute(
                select(
                    BacktestResult.id,
                    BacktestResult.analysis_date,
                    AnalysisHistory.context_snapshot,
                    AnalysisHistory.created_at,
                )
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(and_(*conditions))
            ).all()
            for result_id, current_analysis_date, context_snapshot, created_at in preview_rows:
                target_date = self.parse_analysis_date_from_snapshot(context_snapshot)
                if target_date is None and created_at is not None:
                    target_date = created_at.date()
                if target_date is None:
                    continue
                if analysis_date_from is not None and target_date < analysis_date_from:
                    continue
                if analysis_date_to is not None and target_date > analysis_date_to:
                    continue
                if current_analysis_date != target_date and result_id is not None:
                    return True
        return False

    def save_result(self, result: BacktestResult) -> None:
        with self.db.get_session() as session:
            session.add(result)
            session.commit()

    @staticmethod
    def _normalize_snapshot_timestamp(value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc)
        return value

    @classmethod
    def _matches_expected_snapshot(
        cls,
        expected: Tuple[Optional[str], Optional[str], Optional[datetime]],
        live: Tuple[Optional[str], Optional[str], Optional[datetime]],
    ) -> bool:
        exp_code, exp_query_id, exp_created_at = expected
        live_code, live_query_id, live_created_at = live
        if str(exp_code or "") != str(live_code or ""):
            return False
        norm_exp_qid = str(exp_query_id).strip() or None if exp_query_id is not None else None
        norm_live_qid = str(live_query_id).strip() or None if live_query_id is not None else None
        if norm_exp_qid != norm_live_qid:
            return False
        if (exp_created_at is None) != (live_created_at is None):
            return False
        if exp_created_at is not None and live_created_at is not None:
            if (exp_created_at.tzinfo is not None) != (live_created_at.tzinfo is not None):
                exp_utc = exp_created_at.astimezone(timezone.utc)
                live_utc = live_created_at.astimezone(timezone.utc)
                return exp_utc == live_utc
            return cls._normalize_snapshot_timestamp(exp_created_at) == cls._normalize_snapshot_timestamp(live_created_at)
        return True

    def save_results_batch(
        self,
        results: List[BacktestResult],
        *,
        replace_existing: bool = False,
        expected_snapshots: Optional[
            Dict[int, Tuple[Optional[str], Optional[str], Optional[datetime]]]
        ] = None,
        session: Optional[object] = None,
    ) -> int:
        if not results:
            return 0

        def _write(session) -> int:
            candidate_ids = sorted(
                {int(r.analysis_history_id) for r in results if r.analysis_history_id is not None}
            )
            live_rows = (
                session.execute(
                    select(
                        AnalysisHistory.id,
                        AnalysisHistory.code,
                        AnalysisHistory.query_id,
                        AnalysisHistory.created_at,
                    ).where(AnalysisHistory.id.in_(candidate_ids))
                ).all()
                if candidate_ids
                else []
            )
            live_snapshots: Dict[int, Tuple[Optional[str], Optional[str], Optional[datetime]]] = {
                int(row_id): (row_code, row_query_id, row_created_at)
                for row_id, row_code, row_query_id, row_created_at in live_rows
            }

            valid_results: List[BacktestResult] = []
            for result in results:
                history_id = result.analysis_history_id
                if history_id is None:
                    continue
                live_snapshot = live_snapshots.get(int(history_id))
                if live_snapshot is None:
                    logger.warning(
                        "Skipping backtest result for deleted analysis_history_id=%s",
                        history_id,
                    )
                    continue
                expected_snapshot = (
                    expected_snapshots.get(int(history_id))
                    if expected_snapshots is not None
                    else None
                )
                if expected_snapshot is not None and not self._matches_expected_snapshot(
                    expected_snapshot,
                    live_snapshot,
                ):
                    logger.warning(
                        "Skipping backtest result for replaced analysis_history_id=%s",
                        history_id,
                    )
                    continue
                valid_results.append(result)

            if not valid_results:
                return 0

            if replace_existing:
                analysis_ids = sorted(
                    {int(r.analysis_history_id) for r in valid_results if r.analysis_history_id is not None}
                )
                key_pairs = sorted({(r.eval_window_days, r.engine_version) for r in valid_results})

                if analysis_ids and key_pairs:
                    for window_days, engine_version in key_pairs:
                        session.execute(
                            delete(BacktestResult).where(
                                and_(
                                    BacktestResult.analysis_history_id.in_(analysis_ids),
                                    BacktestResult.eval_window_days == window_days,
                                    BacktestResult.engine_version == engine_version,
                                )
                            )
                        )

            session.add_all(valid_results)
            return len(valid_results)

        if session is not None:
            saved_count = _write(session)
            if saved_count:
                session.flush()
            return saved_count

        try:
            if hasattr(self.db, "_run_write_transaction"):
                return int(self.db._run_write_transaction("save_backtest_results_batch", _write))
            with self.db.get_session() as own_session:
                saved_count = _write(own_session)
                own_session.commit()
                return saved_count
        except Exception as exc:
            logger.error(f"Failed to batch save backtest results: {exc}")
            raise

    def get_results_paginated(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
        days: Optional[int],
        offset: int,
        limit: int,
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> Tuple[List[BacktestResultContextRow], int]:
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=days,
                code_candidates=code_candidates,
            )

            where_clause = and_(*conditions) if conditions else True

            total = session.execute(
                select(func.count(BacktestResult.id))
                .select_from(BacktestResult)
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(where_clause)
            ).scalar() or 0
            rows = session.execute(
                select(
                    BacktestResult,
                    AnalysisHistory.name,
                    AnalysisHistory.trend_prediction,
                    AnalysisHistory.created_at,
                    AnalysisHistory.context_snapshot,
                    AnalysisHistory.raw_result,
                    AnalysisHistory.report_type,
                    AnalysisHistory.sentiment_score,
                    AnalysisHistory.query_id,
                )
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(where_clause)
                .order_by(desc(BacktestResult.analysis_date), desc(BacktestResult.evaluated_at))
                .offset(offset)
                .limit(limit)
            ).all()
            return list(rows), int(total)

    def get_results_with_context_batch(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
        days: Optional[int],
        offset: int,
        limit: int,
    ) -> List[BacktestResultContextRow]:
        """Return result rows plus AnalysisHistory.context_snapshot for dynamic filtering."""
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=days,
            )
            where_clause = and_(*conditions) if conditions else True
            rows = session.execute(
                select(
                    BacktestResult,
                    AnalysisHistory.name,
                    AnalysisHistory.trend_prediction,
                    AnalysisHistory.created_at,
                    AnalysisHistory.context_snapshot,
                    AnalysisHistory.raw_result,
                    AnalysisHistory.report_type,
                    AnalysisHistory.sentiment_score,
                    AnalysisHistory.query_id,
                )
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(where_clause)
                .order_by(desc(BacktestResult.analysis_date), desc(BacktestResult.evaluated_at))
                .offset(offset)
                .limit(limit)
            ).all()
            return list(rows)

    def list_results_with_context(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
        days: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[Tuple[BacktestResult, Optional[str]]]:
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=days,
            )
            where_clause = and_(*conditions) if conditions else True
            query = (
                select(BacktestResult, AnalysisHistory.context_snapshot)
                .join(AnalysisHistory, AnalysisHistory.id == BacktestResult.analysis_history_id)
                .where(where_clause)
                .order_by(desc(BacktestResult.analysis_date), desc(BacktestResult.evaluated_at))
            )
            if limit is not None:
                query = query.limit(limit)
            return list(session.execute(query).all())

    def count_results(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
        days: Optional[int] = None,
    ) -> int:
        """Return the number of matching BacktestResult rows without loading them."""
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=days,
            )
            where_clause = and_(*conditions) if conditions else True
            count = session.execute(
                select(func.count(BacktestResult.id))
                .select_from(BacktestResult)
                .where(where_clause)
            ).scalar() or 0
            return int(count)

    @staticmethod
    def _corrupted_completed_condition():
        # Match BacktestEngine._is_corrupted_completed_row: when stock_return_pct
        # is finite, a non-finite simulated_return_pct is stripped from simulated
        # metrics without dropping the row from completed_count.
        return or_(
            BacktestResult.start_price <= 0,
            BacktestResult.start_price > 1e308,
            BacktestResult.start_price < -1e308,
            BacktestResult.end_close > 1e308,
            BacktestResult.end_close < -1e308,
            BacktestResult.stock_return_pct > 1e308,
            BacktestResult.stock_return_pct < -1e308,
            BacktestResult.start_price != BacktestResult.start_price,
            BacktestResult.end_close != BacktestResult.end_close,
            BacktestResult.stock_return_pct != BacktestResult.stock_return_pct,
            and_(
                BacktestResult.stock_return_pct.is_(None),
                or_(
                    BacktestResult.position_recommendation.is_(None),
                    BacktestResult.position_recommendation != "long",
                    BacktestResult.simulated_exit_price.is_(None),
                    BacktestResult.simulated_exit_price > 1e308,
                    BacktestResult.simulated_exit_price < -1e308,
                    BacktestResult.simulated_exit_price != BacktestResult.simulated_exit_price,
                    BacktestResult.simulated_return_pct.is_(None),
                    BacktestResult.simulated_return_pct > 1e308,
                    BacktestResult.simulated_return_pct < -1e308,
                    BacktestResult.simulated_return_pct != BacktestResult.simulated_return_pct,
                ),
            ),
        )

    def has_corrupted_completed_results(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> bool:
        """Return True if any completed row in the bucket holds corrupted numbers."""
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=None,
                analysis_date_to=None,
                days=None,
                code_candidates=code_candidates,
            )
            conditions.append(BacktestResult.eval_status == "completed")
            conditions.append(self._corrupted_completed_condition())
            row = session.execute(
                select(BacktestResult.id).where(and_(*conditions)).limit(1)
            ).scalar_one_or_none()
            return row is not None

    def list_codes_with_incomplete_ohlc(self) -> set[str]:
        """Return distinct StockDaily codes that have any NULL or non-finite OHLC cell."""
        with self.db.get_session() as session:
            conditions = []
            for col in (StockDaily.open, StockDaily.high, StockDaily.low, StockDaily.close):
                conditions.append(col.is_(None))
                conditions.append(col > 1e308)
                conditions.append(col < -1e308)
                conditions.append(col != col)
            rows = session.execute(
                select(StockDaily.code).distinct().where(or_(*conditions))
            ).scalars().all()
            return {str(c) for c in rows if c}

    def count_clean_completed_results(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> int:
        """Count completed rows in the bucket excluding corrupted numeric rows."""
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=None,
                analysis_date_to=None,
                days=None,
                code_candidates=code_candidates,
            )
            completed_conditions = [*conditions, BacktestResult.eval_status == "completed"]
            total_completed = (
                session.execute(
                    select(func.count(BacktestResult.id)).where(and_(*completed_conditions))
                ).scalar()
                or 0
            )
            corrupted_completed = (
                session.execute(
                    select(func.count(BacktestResult.id)).where(
                        and_(*completed_conditions, self._corrupted_completed_condition())
                    )
                ).scalar()
                or 0
            )
            return max(0, int(total_completed) - int(corrupted_completed))

    def list_results(
        self,
        *,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
        days: Optional[int] = None,
        limit: Optional[int] = None,
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> List[BacktestResult]:
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=eval_window_days,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=days,
                code_candidates=code_candidates,
            )
            where_clause = and_(*conditions) if conditions else True
            query = (
                select(BacktestResult)
                .where(where_clause)
                .order_by(desc(BacktestResult.analysis_date), desc(BacktestResult.evaluated_at))
            )
            if limit is not None:
                query = query.limit(limit)
            rows = session.execute(query).scalars().all()
            return list(rows)

    def upsert_summary(self, summary: BacktestSummary, *, session: Optional[object] = None) -> None:
        """Insert or replace summary row by unique key."""
        active_session = session if session is not None else getattr(self, "_active_write_session", None)

        def _upsert(target_session, *, commit: bool) -> None:
            existing = target_session.execute(
                select(BacktestSummary)
                .where(
                    and_(
                        BacktestSummary.scope == summary.scope,
                        BacktestSummary.code == summary.code,
                        BacktestSummary.eval_window_days == summary.eval_window_days,
                        BacktestSummary.engine_version == summary.engine_version,
                    )
                )
                .limit(1)
            ).scalar_one_or_none()

            if existing:
                for attr in (
                    "computed_at",
                    "total_evaluations",
                    "completed_count",
                    "insufficient_count",
                    "long_count",
                    "cash_count",
                    "win_count",
                    "loss_count",
                    "neutral_count",
                    "direction_accuracy_pct",
                    "win_rate_pct",
                    "neutral_rate_pct",
                    "avg_stock_return_pct",
                    "avg_simulated_return_pct",
                    "stop_loss_trigger_rate",
                    "take_profit_trigger_rate",
                    "ambiguous_rate",
                    "avg_days_to_first_hit",
                    "advice_breakdown_json",
                    "diagnostics_json",
                ):
                    setattr(existing, attr, getattr(summary, attr))
                if commit:
                    target_session.commit()
                else:
                    target_session.flush()
                return

            target_session.add(summary)
            if commit:
                target_session.commit()
            else:
                target_session.flush()

        if active_session is not None:
            _upsert(active_session, commit=False)
            return

        with self.db.get_session() as own_session:
            _upsert(own_session, commit=True)

    def get_summary(
        self,
        *,
        scope: str,
        code: Optional[str],
        eval_window_days: Optional[int] = None,
        engine_version: str,
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> Optional[BacktestSummary]:
        with self.db.get_session() as session:
            conditions = [
                BacktestSummary.scope == scope,
                BacktestSummary.engine_version == engine_version,
            ]
            if code or code_candidates is not None:
                conditions.extend(self._build_code_conditions(BacktestSummary.code, code, code_candidates))
            numeric = tuple(value for value in code_candidates or () if value.isdigit())
            if numeric:
                # A numeric rollup has no identity column of its own. Its
                # contributing results must witness this identity, without a
                # conflicting numeric source in the same rollup bucket.
                same_bucket = (
                    BacktestResult.eval_window_days == BacktestSummary.eval_window_days,
                    BacktestResult.engine_version == BacktestSummary.engine_version,
                )
                owned = self._strict_result_code_condition(code_candidates)
                witness = select(BacktestResult.id).where(*same_bucket, owned).correlate(BacktestSummary).exists()
                conflict = select(BacktestResult.id).where(
                    *same_bucket, BacktestResult.code.in_(numeric), ~owned,
                ).correlate(BacktestSummary).exists()
                conditions.append(or_(BacktestSummary.code.not_in(numeric), and_(witness, ~conflict)))
            if eval_window_days is not None:
                conditions.append(BacktestSummary.eval_window_days == eval_window_days)

            row = session.execute(
                select(BacktestSummary)
                .where(and_(*conditions))
                .order_by(desc(BacktestSummary.computed_at))
                .limit(1)
            ).scalar_one_or_none()
            return row

    @staticmethod
    def parse_analysis_date_from_snapshot(context_snapshot: Optional[str]) -> Optional[date]:
        if not context_snapshot:
            return None

        try:
            payload = json.loads(context_snapshot)
        except Exception:
            return None

        if not isinstance(payload, dict):
            return None

        enhanced = payload.get("enhanced_context")
        if not isinstance(enhanced, dict):
            return None

        date_str = enhanced.get("date")
        if not date_str:
            return None

        try:
            return datetime.strptime(str(date_str)[:10], "%Y-%m-%d").date()
        except Exception:
            return None

    def get_distinct_eval_windows(
        self,
        *,
        code: Optional[str],
        engine_version: Optional[str] = None,
        analysis_date_from: Optional[date] = None,
        analysis_date_to: Optional[date] = None,
    ) -> List[int]:
        """Return sorted distinct eval_window_days for matching results."""
        with self.db.get_session() as session:
            conditions = self._build_result_conditions(
                code=code,
                eval_window_days=None,
                engine_version=engine_version,
                analysis_date_from=analysis_date_from,
                analysis_date_to=analysis_date_to,
                days=None,
            )
            where_clause = and_(*conditions) if conditions else True
            rows = session.execute(
                select(BacktestResult.eval_window_days)
                .where(where_clause)
                .distinct()
                .order_by(BacktestResult.eval_window_days)
            ).scalars().all()
            return [int(w) for w in rows if w is not None]

    @staticmethod
    def _build_result_conditions(
        *,
        code: Optional[str],
        eval_window_days: Optional[int],
        engine_version: Optional[str],
        analysis_date_from: Optional[date],
        analysis_date_to: Optional[date],
        days: Optional[int],
        code_candidates: Optional[Tuple[str, ...]] = None,
    ) -> List[object]:
        conditions = []
        if code_candidates is not None:
            conditions.append(BacktestRepository._strict_result_code_condition(code_candidates))
        elif code:
            conditions.extend(BacktestRepository._build_code_conditions(BacktestResult.code, code))
        if eval_window_days is not None:
            conditions.append(BacktestResult.eval_window_days == eval_window_days)
        if engine_version:
            conditions.append(BacktestResult.engine_version == engine_version)
        if analysis_date_from is not None:
            conditions.append(BacktestResult.analysis_date >= analysis_date_from)
        if analysis_date_to is not None:
            conditions.append(BacktestResult.analysis_date <= analysis_date_to)
        if days:
            cutoff = datetime.now() - timedelta(days=int(days))
            conditions.append(BacktestResult.evaluated_at >= cutoff)
        return conditions

    @staticmethod
    def _strict_result_code_condition(code_candidates: Tuple[str, ...]):
        """Use the fixed storage namespace and existing source FK, not an index.

        Qualified keys retain their existing identity. Numeric CN writer keys
        additionally require a same-object source code and no contrary persisted
        market. Missing market uses the writer's bare-CN storage convention.
        """
        numeric = tuple(value for value in code_candidates if value.isdigit())
        if not numeric:
            return BacktestResult.code.in_(code_candidates)
        qualified = tuple(value for value in code_candidates if not value.isdigit())
        snapshot = case((func.json_valid(AnalysisHistory.context_snapshot), AnalysisHistory.context_snapshot), else_="{}")
        market = func.json_extract(snapshot, "$.market_phase_summary.market")
        source = select(AnalysisHistory.id).where(
            AnalysisHistory.id == BacktestResult.analysis_history_id,
            AnalysisHistory.code.in_(code_candidates),
            or_(market.is_(None), func.lower(market) == "cn"),
        ).correlate(BacktestResult).exists()
        return or_(BacktestResult.code.in_(qualified), and_(BacktestResult.code.in_(numeric), source))

    @staticmethod
    def _build_code_conditions(column, code: Optional[str], code_candidates: Optional[Tuple[str, ...]] = None) -> List[object]:
        if code_candidates is not None:
            # An empty explicit constraint means no matches, not legacy/all rows.
            return [column.in_(code_candidates)]
        if not code:
            return []

        raw_code = str(code).strip()
        if raw_code.lower() == OVERALL_SENTINEL_CODE.lower():
            raw_code = OVERALL_SENTINEL_CODE
        else:
            raw_code = raw_code.upper()

        if raw_code == OVERALL_SENTINEL_CODE:
            candidates = [OVERALL_SENTINEL_CODE]
        else:
            identity = resolve_daily_stock_identity(raw_code)
            candidates = list(identity.code_candidates) if identity is not None else []
        if not candidates:
            return [column.in_([])]

        if len(candidates) == 1:
            return [column == candidates[0]]

        unique = list(dict.fromkeys(candidates))
        return [or_(*[column == candidate for candidate in unique])]
