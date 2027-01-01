# -*- coding: utf-8 -*-
"""Portfolio risk service for concentration, drawdown and stop-loss proximity."""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from threading import Lock
from typing import Any, Dict, List, Optional, Tuple

from src.config import Config, get_config
from src.repositories.portfolio_repo import FxQuoteChanged, PortfolioRepository, SnapshotBasis, SnapshotChanged
from src.services.decision_signal_service import DecisionSignalService
from src.services.decision_signal_summary import summarize_decision_signal
from src.services.portfolio_service import FxQuality, PortfolioService, make_close_lookup

logger = logging.getLogger(__name__)

DEFENSIVE_DECISION_SIGNAL_ACTIONS = ("sell", "reduce", "alert")


class PortfolioRiskService:
    """Compute portfolio risk blocks on top of replayed snapshot data."""

    # Board membership rarely changes, but each lookup goes through the provider
    # rate limiter (efinance sleeps 1.5-3s per call) and the risk endpoint builds
    # a new service per request, so non-empty results are shared per process.
    _BELONG_BOARDS_CACHE_TTL_SECONDS = 24 * 60 * 60
    _belong_boards_cache_lock = Lock()
    _belong_boards_cache: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

    def __init__(
        self,
        *,
        repo: Optional[PortfolioRepository] = None,
        portfolio_service: Optional[PortfolioService] = None,
        decision_signal_service: Optional[DecisionSignalService] = None,
        config: Optional[Config] = None,
    ):
        self.repo = repo or PortfolioRepository()
        self.portfolio_service = portfolio_service or PortfolioService(repo=self.repo)
        self.decision_signal_service = decision_signal_service or DecisionSignalService(portfolio_repo=self.repo)
        self.config = config or get_config()
        self._data_manager = None
        self._data_manager_init_error = ""

    def get_risk_report(
        self,
        *,
        account_id: Optional[int] = None,
        as_of: Optional[date] = None,
        cost_method: str = "fifo",
        include_realtime: bool = True,
    ) -> Dict[str, Any]:
        as_of_date = as_of or date.today()
        snapshot = self.portfolio_service.get_portfolio_snapshot(
            account_id=account_id,
            as_of=as_of_date,
            cost_method=cost_method,
            include_realtime=include_realtime,
            unrounded_prices=True,
        )

        thresholds = {
            "concentration_alert_pct": float(getattr(self.config, "portfolio_risk_concentration_alert_pct", 35.0)),
            "drawdown_alert_pct": float(getattr(self.config, "portfolio_risk_drawdown_alert_pct", 15.0)),
            "stop_loss_alert_pct": float(getattr(self.config, "portfolio_risk_stop_loss_alert_pct", 10.0)),
            "stop_loss_near_ratio": float(getattr(self.config, "portfolio_risk_stop_loss_near_ratio", 0.8)),
            "lookback_days": int(getattr(self.config, "portfolio_risk_lookback_days", 180)),
        }

        concentration = self._build_concentration(
            snapshot,
            thresholds["concentration_alert_pct"],
            as_of_date=as_of_date,
        )
        sector_concentration = self._build_sector_concentration(
            snapshot,
            thresholds["concentration_alert_pct"],
            as_of_date=as_of_date,
        )
        window = dict(
            account_id=account_id, as_of_date=as_of_date, cost_method=cost_method,
            lookback_days=thresholds["lookback_days"],
        )
        for attempt in range(2):
            try:
                self._ensure_drawdown_snapshot_window(**window, include_realtime=include_realtime)
                with self.repo.drawdown_read_session() as session:
                    drawdown = self._build_drawdown(
                        **window, threshold_pct=thresholds["drawdown_alert_pct"], session=session,
                    )
                break
            except (FxQuoteChanged, SnapshotChanged):
                # Retry the whole window so both prices and FX inputs are reloaded.
                if attempt:
                    raise
        stop_loss = self._build_stop_loss(snapshot, thresholds)
        decision_signal_risk = self._build_decision_signal_risk(snapshot)

        return {
            "as_of": as_of_date.isoformat(),
            "account_id": account_id,
            "cost_method": cost_method,
            "currency": snapshot["currency"],
            "thresholds": thresholds,
            "concentration": concentration,
            "sector_concentration": sector_concentration,
            "drawdown": drawdown,
            "stop_loss": stop_loss,
            "decision_signal_risk": decision_signal_risk,
        }

    def _build_decision_signal_risk(
        self,
        snapshot: Dict[str, Any],
    ) -> Dict[str, Any]:
        try:
            held_positions = self._held_position_identities(snapshot)
            if not held_positions:
                return self._empty_decision_signal_risk(available=True)
            stock_identities = sorted({
                (position["market"], position["signal_stock_code"])
                for position in held_positions
            })

            defensive_actions = set(DEFENSIVE_DECISION_SIGNAL_ACTIONS)
            latest_by_identity: Dict[Tuple[str, str], Dict[str, Any]] = {}
            page = 1
            while True:
                response = self.decision_signal_service.list_signals(
                    stock_identities=stock_identities,
                    status="active",
                    page=page,
                    page_size=100,
                )
                items = response.get("items", []) if isinstance(response, dict) else []
                for item in items:
                    if str(item.get("action") or "") not in defensive_actions:
                        continue
                    key = (
                        str(item.get("market") or "").strip().lower(),
                        str(item.get("stock_code") or "").strip().upper(),
                    )
                    if key[0] and key[1] and key not in latest_by_identity:
                        latest_by_identity[key] = item
                total = int(response.get("total", 0) or 0) if isinstance(response, dict) else 0
                if page * 100 >= total or not items:
                    break
                page += 1

            risk_items: List[Dict[str, Any]] = []
            action_counts = {action: 0 for action in DEFENSIVE_DECISION_SIGNAL_ACTIONS}
            seen: set[Tuple[Optional[int], str, str, int]] = set()
            for position in held_positions:
                signal = latest_by_identity.get((position["market"], position["signal_stock_code"]))
                summary = summarize_decision_signal(signal)
                if not summary:
                    continue
                action = str(summary.get("action") or "")
                if action not in action_counts:
                    continue
                signal_id = int(summary.get("id") or 0)
                dedupe_key = (position["account_id"], position["market"], position["signal_stock_code"], signal_id)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)
                action_counts[action] += 1
                risk_items.append({
                    "account_id": position["account_id"],
                    "symbol": position["symbol"],
                    "market": position["market"],
                    "signal": summary,
                })

            return {
                "available": True,
                "total": len(risk_items),
                "actions": action_counts,
                "items": risk_items,
            }
        except Exception:
            logger.exception("[PortfolioRiskService] Decision signal risk unavailable")
            return self._empty_decision_signal_risk(available=False)

    @staticmethod
    def _empty_decision_signal_risk(*, available: bool) -> Dict[str, Any]:
        return {
            "available": available,
            "total": 0,
            "actions": {action: 0 for action in DEFENSIVE_DECISION_SIGNAL_ACTIONS},
            "items": [],
        }

    @staticmethod
    def _held_position_identities(snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
        positions: List[Dict[str, Any]] = []
        for account in snapshot.get("accounts", []) or []:
            account_id = account.get("account_id")
            for pos in account.get("positions", []) or []:
                symbol = str(pos.get("symbol") or "").strip().upper()
                market = str(pos.get("market") or "").strip().lower()
                if not symbol or market not in {"cn", "hk", "us"}:
                    continue
                signal_stock_code = DecisionSignalService.normalize_stock_code_for_signal(symbol, market=market)
                positions.append({
                    "account_id": account_id,
                    "symbol": symbol,
                    "market": market,
                    "signal_stock_code": signal_stock_code,
                })
        return positions

    @staticmethod
    def _snapshot_payload(row: Any) -> dict:
        try:
            payload = json.loads(row.payload or "{}")
        except json.JSONDecodeError:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _fx_input_checker(self, session: Any = None):
        # Cache only within one pass. The final read must not reuse values
        # observed before a concurrent refresh or a snapshot rebuild.
        @lru_cache(maxsize=None)
        def signature(base: str, target: str, day: str) -> Optional[list]:
            return self.portfolio_service.fx_signature(base, target, date.fromisoformat(day), session=session)

        def matches(inputs: list) -> bool:
            return all(signature(base, target, day) == expected for base, target, day, expected in inputs)

        return matches

    @staticmethod
    def _has_later_close(payload: dict, snapshot_date: date) -> bool:
        """A live snapshot may include a close beyond its server date."""
        positions = payload.get("positions", [])
        if not isinstance(positions, list):
            return True
        cutoff = snapshot_date.isoformat()
        return any(
            isinstance(position, dict) and str(position.get("price_date") or "") > cutoff
            for position in positions
        )

    def _ensure_drawdown_snapshot_window(
        self,
        *,
        account_id: Optional[int],
        as_of_date: date,
        cost_method: str,
        lookback_days: int,
        include_realtime: bool,
    ) -> None:
        if lookback_days <= 0:
            return

        start_date = self._resolve_backfill_start_date(
            account_id=account_id,
            as_of_date=as_of_date,
            lookback_days=lookback_days,
        )
        if start_date > as_of_date:
            return

        existing_rows = self.repo.list_daily_snapshots_for_risk(
            as_of=as_of_date,
            cost_method=cost_method,
            account_id=account_id,
            lookback_days=lookback_days,
        )

        matches = self._fx_input_checker()
        by_key = {(row.account_id, row.snapshot_date): row for row in existing_rows}
        account_ids = [account_id] if account_id is not None else [
            account.id for account in self.repo.list_accounts(include_inactive=False)
        ]
        current_time = datetime.now(timezone.utc)
        current_date = start_date
        while current_date <= as_of_date:
            historical = current_date < as_of_date
            lookup_close = None
            for aid in account_ids:
                row = by_key.get((aid, current_date))
                saved_prices = None
                if row is not None:
                    payload = self._snapshot_payload(row)
                    # A later exchange close cannot be reused for a historical valuation.
                    # Keep the original row as the write guard even when rebuilding its prices.
                    if not historical or not self._has_later_close(payload, current_date):
                        inputs = payload.get("fx_inputs")
                        if inputs is not None and matches(inputs):
                            continue
                        saved_prices = self.portfolio_service.snapshot_prices(payload)
                if historical and lookup_close is None:
                    # The report day, not the server clock, bounds historical replay.
                    lookup_close = make_close_lookup(
                        self.portfolio_service.repo, current_date, current_time=current_time, server_day=as_of_date,
                    )
                self.portfolio_service.get_portfolio_snapshot(
                    account_id=aid,
                    lookup_close=lookup_close,
                    as_of=current_date,
                    snapshot_only=True,
                    expected_snapshot=SnapshotBasis(row.id, row.payload) if row is not None else SnapshotBasis(),
                    saved_prices=saved_prices,
                    cost_method=cost_method,
                    include_realtime=include_realtime and not historical,
                )
            current_date += timedelta(days=1)

    def _resolve_backfill_start_date(
        self,
        *,
        account_id: Optional[int],
        as_of_date: date,
        lookback_days: int,
    ) -> date:
        window_start = as_of_date - timedelta(days=lookback_days)
        if account_id is not None:
            first_activity = self.repo.get_first_activity_date(account_id=account_id, as_of=as_of_date)
            return max(window_start, first_activity or as_of_date)

        first_activity_candidates: List[date] = []
        for account in self.repo.list_accounts(include_inactive=False):
            first_activity = self.repo.get_first_activity_date(account_id=int(account.id), as_of=as_of_date)
            if first_activity is not None:
                first_activity_candidates.append(first_activity)
        if not first_activity_candidates:
            return as_of_date
        return max(window_start, min(first_activity_candidates))

    def _build_concentration(self, snapshot: Dict[str, Any], threshold_pct: float, *, as_of_date: date) -> Dict[str, Any]:
        total_mv = float(snapshot.get("total_market_value", 0.0) or 0.0)
        exposure_by_symbol: Dict[str, float] = {}
        for account in snapshot.get("accounts", []):
            for pos in account.get("positions", []):
                symbol = str(pos.get("symbol") or "").strip().upper()
                if not symbol:
                    continue
                market_value = float(pos.get("market_value_base") or 0.0)
                valuation_currency = str(pos.get("valuation_currency") or account.get("base_currency") or "CNY")
                converted, _, _ = self.portfolio_service.convert_amount(
                    amount=market_value,
                    from_currency=valuation_currency,
                    to_currency="CNY",
                    as_of_date=as_of_date,
                )
                exposure_by_symbol[symbol] = exposure_by_symbol.get(symbol, 0.0) + converted

        rows = []
        for symbol, exposure in exposure_by_symbol.items():
            weight = (exposure / total_mv * 100.0) if total_mv > 0 else 0.0
            rows.append(
                {
                    "symbol": symbol,
                    "market_value_base": round(exposure, 6),
                    "weight_pct": round(weight, 4),
                    "is_alert": bool(weight >= threshold_pct),
                }
            )
        rows.sort(key=lambda item: item["market_value_base"], reverse=True)

        top_weight = rows[0]["weight_pct"] if rows else 0.0
        return {
            "total_market_value": round(total_mv, 6),
            "top_weight_pct": round(float(top_weight), 4),
            "alert": bool(top_weight >= threshold_pct),
            "top_positions": rows[:10],
        }

    def _build_sector_concentration(
        self,
        snapshot: Dict[str, Any],
        threshold_pct: float,
        *,
        as_of_date: date,
    ) -> Dict[str, Any]:
        total_mv = float(snapshot.get("total_market_value", 0.0) or 0.0)
        sector_exposure: Dict[str, float] = {}
        sector_symbols: Dict[str, set] = {}
        coverage = {
            "classified_count": 0,
            "unclassified_count": 0,
            "failed_count": 0,
        }
        errors: List[str] = []
        board_cache: Dict[Tuple[str, str], str] = {}

        for account in snapshot.get("accounts", []):
            for pos in account.get("positions", []):
                symbol = str(pos.get("symbol") or "").strip().upper()
                market = str(pos.get("market") or account.get("market") or "").strip().lower()
                if not symbol:
                    continue

                market_value = float(pos.get("market_value_base") or 0.0)
                valuation_currency = str(pos.get("valuation_currency") or account.get("base_currency") or "CNY")
                converted, _, _ = self.portfolio_service.convert_amount(
                    amount=market_value,
                    from_currency=valuation_currency,
                    to_currency="CNY",
                    as_of_date=as_of_date,
                )

                sector = self._resolve_primary_sector(
                    symbol=symbol,
                    market=market,
                    board_cache=board_cache,
                    coverage=coverage,
                    errors=errors,
                )
                sector_exposure[sector] = sector_exposure.get(sector, 0.0) + converted
                sector_symbols.setdefault(sector, set()).add(symbol)

        rows = []
        for sector, exposure in sector_exposure.items():
            weight = (exposure / total_mv * 100.0) if total_mv > 0 else 0.0
            rows.append(
                {
                    "sector": sector,
                    "market_value_base": round(exposure, 6),
                    "weight_pct": round(weight, 4),
                    "symbol_count": len(sector_symbols.get(sector, set())),
                    "is_alert": bool(weight >= threshold_pct),
                }
            )
        rows.sort(key=lambda item: item["market_value_base"], reverse=True)
        top_weight = rows[0]["weight_pct"] if rows else 0.0

        return {
            "total_market_value": round(total_mv, 6),
            "top_weight_pct": round(float(top_weight), 4),
            "alert": bool(top_weight >= threshold_pct),
            "top_sectors": rows[:10],
            "coverage": coverage,
            "errors": errors[:20],
        }

    def _resolve_primary_sector(
        self,
        *,
        symbol: str,
        market: str,
        board_cache: Dict[Tuple[str, str], str],
        coverage: Dict[str, int],
        errors: List[str],
    ) -> str:
        cache_key = (symbol, market)
        if cache_key in board_cache:
            return board_cache[cache_key]

        if market != "cn":
            coverage["unclassified_count"] += 1
            board_cache[cache_key] = "UNCLASSIFIED"
            return board_cache[cache_key]

        try:
            boards = self._fetch_belong_boards(symbol)
            sector_name = self._pick_primary_board_name(boards)
            if sector_name:
                coverage["classified_count"] += 1
                board_cache[cache_key] = sector_name
                return board_cache[cache_key]
        except Exception as exc:
            coverage["failed_count"] += 1
            errors.append(f"{symbol}: {exc}")

        coverage["unclassified_count"] += 1
        board_cache[cache_key] = "UNCLASSIFIED"
        return board_cache[cache_key]

    @classmethod
    def clear_belong_boards_cache_for_tests(cls) -> None:
        with cls._belong_boards_cache_lock:
            cls._belong_boards_cache.clear()

    def _fetch_belong_boards(self, symbol: str) -> List[Dict[str, Any]]:
        cls = self.__class__
        now = time.monotonic()
        with cls._belong_boards_cache_lock:
            cached = cls._belong_boards_cache.get(symbol)
        if cached and cached[0] > now:
            return [dict(item) for item in cached[1]]

        manager = self._get_data_manager()
        if manager is None:
            return []
        result = manager.get_belong_boards(symbol)
        if not isinstance(result, list):
            return []
        if result:
            # Empty or failed lookups are not cached, so the next request retries them.
            expires_at = time.monotonic() + cls._BELONG_BOARDS_CACHE_TTL_SECONDS
            with cls._belong_boards_cache_lock:
                for key in [key for key, value in cls._belong_boards_cache.items() if value[0] <= now]:
                    cls._belong_boards_cache.pop(key, None)
                cls._belong_boards_cache[symbol] = (
                    expires_at,
                    [dict(item) for item in result if isinstance(item, dict)],
                )
        return result

    @staticmethod
    def _pick_primary_board_name(boards: List[Dict[str, Any]]) -> Optional[str]:
        if not boards:
            return None

        preferred: Optional[str] = None
        fallback: Optional[str] = None
        for item in boards:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            if fallback is None:
                fallback = name
            type_text = str(item.get("type") or "").strip().lower()
            if "行业" in type_text or "industry" in type_text:
                preferred = name
                break
        return preferred or fallback

    def _get_data_manager(self):
        if self._data_manager is not None:
            return self._data_manager
        if self._data_manager_init_error:
            return None
        try:
            from data_provider import DataFetcherManager

            self._data_manager = DataFetcherManager()
            return self._data_manager
        except Exception as exc:  # pragma: no cover - fail-open initialization
            self._data_manager_init_error = str(exc)
            return None

    def _build_drawdown(
        self,
        *,
        account_id: Optional[int],
        as_of_date: date,
        cost_method: str,
        threshold_pct: float,
        lookback_days: int,
        session: Any,
    ) -> Dict[str, Any]:
        rows = self.repo.list_daily_snapshots_for_risk(
            as_of=as_of_date,
            cost_method=cost_method,
            account_id=account_id,
            lookback_days=lookback_days,
            session=session,
        )
        if not rows:
            return {
                "series_points": 0,
                "max_drawdown_pct": 0.0,
                "current_drawdown_pct": 0.0,
                "alert": False,
                "fx_stale": False,
                "fx_fallback": False,
            }

        # Quote age drives the badge. Only unreliable or missing inputs
        # prevent the Web client from displaying an otherwise valid series.
        quality = FxQuality()
        matches = self._fx_input_checker(session)
        evaluated_rows: List[Tuple[Any, str, float, float, bool, str]] = []
        valid_fx_dates_by_currency: Dict[str, List[date]] = {}
        for row in rows:
            # Recheck the rows actually used, including days skipped in the
            # backfill pass. Cross-account conversions use this same read view.
            payload = self._snapshot_payload(row)
            if row.snapshot_date < as_of_date and self._has_later_close(payload, row.snapshot_date):
                raise SnapshotChanged("Historical snapshot acquired a later close during drawdown calculation")
            if not matches(payload.get("fx_inputs") or []):
                raise FxQuoteChanged("FX changed during drawdown calculation")
            if row.fx_stale and payload.get("fx_fallback") is not False:
                quality.used_fallback = True
            equity_val = float(row.total_equity or 0.0)
            from_curr = str(row.base_currency or "CNY").strip().upper() or "CNY"
            converted, stale, conv_method = self.portfolio_service.convert_amount(
                amount=equity_val,
                from_currency=from_curr,
                to_currency="CNY",
                as_of_date=row.snapshot_date,
                historical=row.snapshot_date < as_of_date,
                quality=quality,
                session=session,
            )
            if conv_method not in ("fallback_1_to_1", "zero"):
                valid_fx_dates_by_currency.setdefault(from_curr, []).append(row.snapshot_date)
            evaluated_rows.append((row, from_curr, equity_val, converted, stale, conv_method))

        for dates_list in valid_fx_dates_by_currency.values():
            dates_list.sort()

        grouped: Dict[str, float] = {}
        stale_flag = False
        for row, from_curr, equity_val, converted, stale, conv_method in evaluated_rows:
            key = row.snapshot_date.isoformat()
            if conv_method == "fallback_1_to_1" and row.snapshot_date < as_of_date:
                # Backfill missing-FX prefix snapshots with the earliest subsequent
                # snapshot date that has a valid cached FX quote (falling back to
                # as_of_date only if no later snapshot row has a valid quote) so
                # later FX appreciation cannot manufacture a phantom drawdown peak.
                later_valid_dates = valid_fx_dates_by_currency.get(from_curr, ())
                backfill_date = next(
                    (candidate for candidate in later_valid_dates if candidate > row.snapshot_date),
                    as_of_date,
                )
                backfill_converted, _, backfill_method = self.portfolio_service.convert_amount(
                    amount=equity_val,
                    from_currency=from_curr,
                    to_currency="CNY",
                    as_of_date=backfill_date,
                    session=session,
                )
                if backfill_method != "fallback_1_to_1":
                    converted = backfill_converted
                    stale = True
            grouped[key] = grouped.get(key, 0.0) + converted
            row_stale = bool(row.fx_stale)
            if row_stale and row.snapshot_date < as_of_date and row.payload:
                # Prior days can carry forward a genuine quote. Keep legacy rows
                # conservative when the reason for staleness was not recorded.
                row_stale = self._snapshot_payload(row).get("fx_fallback") is not False
            stale_flag = stale_flag or stale or row_stale

        series: List[Tuple[str, float]] = sorted(grouped.items(), key=lambda item: item[0])
        peak = 0.0
        max_drawdown = 0.0
        current_drawdown = 0.0
        for _, equity in series:
            peak = max(peak, equity)
            if peak <= 0:
                drawdown = 0.0
            else:
                drawdown = (peak - equity) / peak * 100.0
            max_drawdown = max(max_drawdown, drawdown)
            current_drawdown = drawdown

        return {
            "series_points": len(series),
            "max_drawdown_pct": round(max_drawdown, 4),
            "current_drawdown_pct": round(current_drawdown, 4),
            "alert": bool(max_drawdown >= threshold_pct),
            "fx_stale": stale_flag,
            "fx_fallback": quality.used_fallback,
        }

    @staticmethod
    def _build_stop_loss(snapshot: Dict[str, Any], thresholds: Dict[str, Any]) -> Dict[str, Any]:
        # Compare exact ratios before rounding either the unit cost or the loss.
        stop_loss_pct = Fraction(str(thresholds["stop_loss_alert_pct"]))
        near_threshold = stop_loss_pct * Fraction(str(thresholds["stop_loss_near_ratio"]))

        warnings: List[Dict[str, Any]] = []
        evaluated_count = 0
        unavailable_count = 0
        unavailable_symbols: List[str] = []
        for account in snapshot.get("accounts", []):
            for pos in account.get("positions", []):
                raw_avg_cost = pos.get("avg_cost")
                cost: Optional[Fraction] = None
                if isinstance(raw_avg_cost, Fraction):
                    cost = raw_avg_cost
                else:
                    try:
                        parsed_avg = float(raw_avg_cost or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(parsed_avg):
                        continue
                    cost = Fraction(str(parsed_avg))
                if cost == 0:
                    try:
                        total_cost = float(pos.get("total_cost", 0.0) or 0.0)
                        qty = float(pos.get("quantity", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        total_cost, qty = 0.0, 0.0
                    if math.isfinite(total_cost) and math.isfinite(qty) and total_cost > 0 and qty > 0:
                        cost = Fraction(str(total_cost)) / Fraction(str(qty))
                if cost <= 0:
                    continue

                price_available = pos.get("price_available")
                raw_last_price = pos.get("last_price")
                parsed_price: Optional[float] = None
                if raw_last_price is not None:
                    try:
                        parsed_price = float(raw_last_price)
                    except (TypeError, ValueError):
                        parsed_price = None

                is_unavailable = (
                    price_available is False
                    or parsed_price is None
                    or not math.isfinite(parsed_price)
                    or parsed_price < 0
                    or (price_available is None and parsed_price <= 0)
                )
                if is_unavailable:
                    unavailable_count += 1
                    symbol = str(pos.get("symbol") or "").strip()
                    if symbol and symbol not in unavailable_symbols:
                        unavailable_symbols.append(symbol)
                    continue

                evaluated_count += 1
                last_price = parsed_price
                loss_pct = max(Fraction(0), (cost - Fraction(str(last_price))) * 100 / cost)
                if loss_pct < near_threshold:
                    continue
                avg_cost_float = float(cost)
                rounded_warn_avg_cost = round(avg_cost_float, 8)
                rounded_warn_last_price = round(last_price, 8)
                warnings.append(
                    {
                        "account_id": account.get("account_id"),
                        "symbol": pos.get("symbol"),
                        "avg_cost": rounded_warn_avg_cost if rounded_warn_avg_cost > 0 else avg_cost_float,
                        "last_price": rounded_warn_last_price if rounded_warn_last_price > 0 else last_price,
                        "loss_pct": loss_pct,
                        "near_threshold_pct": round(float(near_threshold), 4),
                        "is_triggered": loss_pct >= stop_loss_pct,
                    }
                )

        # Rank before rounding so a tied display value cannot displace a breach.
        warnings.sort(key=lambda item: item["loss_pct"], reverse=True)
        items = warnings[:20]
        for item in items:
            item["loss_pct"] = round(float(item["loss_pct"]), 4)
        return {
            "near_alert": len(warnings) > 0,
            "triggered_count": sum(1 for item in warnings if item["is_triggered"]),
            "near_count": len(warnings),
            "evaluated_count": evaluated_count,
            "unavailable_count": unavailable_count,
            "unavailable_symbols": unavailable_symbols[:20],
            "items": items,
        }
