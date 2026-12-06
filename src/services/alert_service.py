# -*- coding: utf-8 -*-
"""Service layer for Alert API MVP."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from src.agent.events import (
    EventMonitor,
    PriceAlert,
    PriceChangeAlert,
    VolumeAlert,
    _read_quote_float,
    validate_event_alert_rule,
)
from src.repositories.alert_repo import AlertRepository
from src.services.alert_indicators import (
    TECHNICAL_ALERT_TYPES,
    TechnicalIndicatorAlert,
    compute_requested_days,
    evaluate_indicator_alert,
    normalize_indicator_parameters,
    threshold_for_indicator,
)
from src.services.alert_price_touch import TOUCH_FLAG, evaluate_intraday_touch
from src.services.portfolio_alerts import (
    DRY_RUN_TARGET_TIMEOUT_SECONDS,
    DRY_RUN_TOTAL_TIMEOUT_SECONDS,
    PORTFOLIO_ALERT_TYPES,
    SYMBOL_BATCH_TARGET_SCOPES,
    PortfolioRiskAlert,
    RuntimeAlertPayload,
    StaticAlertEvaluation,
    aggregate_dry_run_results,
    ensure_active_portfolio_account,
    evaluate_portfolio_risk_alert,
    evaluate_static_alert,
    expand_symbol_targets,
    make_portfolio_risk_payload,
    make_static_payload,
    normalize_batch_target_scope_target,
    normalize_portfolio_alert_parameters,
    portfolio_effective_target,
    result_to_target_result,
)
from src.services.market_light_alerts import (
    MARKET_ALERT_TYPES,
    MARKET_LIGHT_DATA_SOURCE,
    MarketLightAlert,
    evaluate_market_light_alert,
    make_market_light_payload,
    normalize_market_alert_parameters,
)
from src.services.market_light_service import normalize_market_alert_region
from src.services.decision_signal_summary import summarize_decision_signal
from src.analysis_context_pack_overview import (
    ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY,
    extract_analysis_context_pack_overview,
)
from src.market_phase_summary import MARKET_PHASE_SUMMARY_KEY, extract_market_phase_summary
from src.storage import (
    AlertCooldownRecord,
    AlertNotificationRecord,
    AlertRuleRecord,
    AlertTriggerRecord,
    DatabaseManager,
    StockDaily,
)
from src.utils.sanitize import sanitize_diagnostic_text


LEGACY_RUNTIME_ALERT_TYPES = frozenset({"price_cross", "price_change_percent", "volume_spike"})
SYMBOL_ALERT_TYPES = LEGACY_RUNTIME_ALERT_TYPES | TECHNICAL_ALERT_TYPES
SUPPORTED_ALERT_TYPES = SYMBOL_ALERT_TYPES | PORTFOLIO_ALERT_TYPES | MARKET_ALERT_TYPES
SUPPORTED_TARGET_SCOPES = frozenset({"single_symbol", "watchlist", "portfolio_holdings", "portfolio_account", "market"})
SUPPORTED_SEVERITIES = frozenset({"info", "warning", "critical"})
NULLABLE_RULE_UPDATE_FIELDS = frozenset({"cooldown_policy", "notification_policy", "check_interval_minutes"})

ALERT_CHECK_INTERVAL_MIN = 1
ALERT_CHECK_INTERVAL_MAX = 1440

logger = logging.getLogger(__name__)


class AlertServiceError(ValueError):
    """Raised when alert service input is invalid."""

    error_code = "validation_error"


class AlertNotFoundError(AlertServiceError):
    """Raised when an alert resource does not exist."""

    error_code = "not_found"


class UnsupportedAlertTypeError(AlertServiceError):
    """Raised when the API receives a future/non-runtime alert type."""

    error_code = "unsupported_alert_type"


class AlertService:
    """Business logic for alert rule CRUD and dry-run evaluation."""

    def __init__(self, db_manager: Optional[DatabaseManager] = None):
        self.db = db_manager or DatabaseManager.get_instance()
        self.repo = AlertRepository(self.db)

    def create_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        fields = self._normalize_rule_payload(payload)
        return self._serialize_rule(self.repo.create_rule(fields))

    def get_rule(self, rule_id: int) -> Dict[str, Any]:
        row = self.repo.get_rule(rule_id)
        if row is None:
            raise AlertNotFoundError(f"Alert rule not found: {rule_id}")
        return self._serialize_rule(row)

    def update_rule(self, rule_id: int, payload: Dict[str, Any]) -> Dict[str, Any]:
        row = self.repo.get_rule(rule_id)
        if row is None:
            raise AlertNotFoundError(f"Alert rule not found: {rule_id}")
        if not payload:
            raise AlertServiceError("No fields provided for update")
        self._validate_rule_update_payload(payload)

        merged = self._serialize_rule_base(row)
        merged.update(payload)
        fields = self._normalize_rule_payload(merged, source=merged.get("source") or "api")
        updated = self.repo.update_rule(rule_id, fields)
        if updated is None:
            raise AlertNotFoundError(f"Alert rule not found: {rule_id}")
        return self._serialize_rule(updated)

    def delete_rule(self, rule_id: int) -> bool:
        return self.repo.delete_rule(rule_id)

    def enable_rule(self, rule_id: int, enabled: bool) -> Dict[str, Any]:
        updated = self.repo.update_rule(rule_id, {"enabled": enabled})
        if updated is None:
            raise AlertNotFoundError(f"Alert rule not found: {rule_id}")
        return self._serialize_rule(updated)

    def list_rules(
        self,
        *,
        enabled: Optional[bool] = None,
        alert_type: Optional[str] = None,
        target_scope: Optional[str] = None,
        target: Optional[str] = None,
        source: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        rows, total = self.repo.list_rules(
            enabled=enabled,
            alert_type=alert_type,
            target_scope=target_scope,
            target=target,
            source=source,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._serialize_rule(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def test_rule(self, rule_id: int) -> Dict[str, Any]:
        row = self.repo.get_rule(rule_id)
        if row is None:
            raise AlertNotFoundError(f"Alert rule not found: {rule_id}")

        payloads = self.build_runtime_payloads(row)
        monitor = EventMonitor()
        try:
            if len(payloads) == 1 and row.target_scope == "single_symbol":
                result = asyncio.run(self._evaluate_rule(payloads[0].rule, monitor, daily_cache=None))
                response = self._dry_run_response_for_single(payloads[0], result, target_scope=row.target_scope)
            else:
                results = asyncio.run(self._evaluate_runtime_payloads(payloads, monitor))
                response = aggregate_dry_run_results(rule_id, row.target_scope, results)
        except Exception as exc:
            sanitized_message = self._sanitize_text(str(exc) or "Alert evaluation failed")
            response = {
                "rule_id": rule_id,
                "target_scope": row.target_scope,
                "status": "evaluation_error",
                "record_status": "failed",
                "triggered": False,
                "observed_value": None,
                "threshold": None,
                "data_source": None,
                "data_timestamp": None,
                "reason": sanitized_message,
                "message": sanitized_message,
                "evaluated_count": 0,
                "triggered_count": 0,
                "degraded_count": 0,
                "skipped_count": 0,
                "target_results": [],
            }
        self._send_test_notification(row, payloads, response)
        return response

    def _send_test_notification(
        self,
        row: AlertRuleRecord,
        payloads: List[RuntimeAlertPayload],
        response: Dict[str, Any],
    ) -> None:
        """Best-effort: push the dry-run result to the alert route, tagged 测试.

        Failures never affect the dry-run response beyond the returned
        notification summary fields. No rows are written to alert tables.
        """
        try:
            from src.notification import NotificationBuilder, NotificationService

            display_target = self._test_notification_display_target(row, payloads)
            # best-effort 名称缀在代码后；任何失败保持仅代码
            first_target = str(payloads[0].effective_target) if payloads and payloads[0].effective_target else ""
            try:
                symbol_name = self.resolve_symbol_name(first_target)
            except Exception:
                symbol_name = None
            if symbol_name and first_target and first_target in display_target:
                display_target = display_target.replace(first_target, f"{first_target} {symbol_name}", 1)
            title = f"【测试】Event Alert | {display_target}"
            lines = [
                "【测试】告警规则试跑结果（不写入触发历史）",
                f"规则：{row.name}",
                f"标的：{display_target}",
                f"状态：{response.get('status')}",
                f"触发：{'是' if response.get('triggered') else '否'}",
            ]
            observed = response.get("observed_value")
            if observed is not None:
                lines.append(f"观察值：{observed}")
            evaluated_count = response.get("evaluated_count") or 0
            if evaluated_count > 1:
                lines.append(
                    "评估 {0} · 触发 {1} · 降级 {2} · 跳过 {3}".format(
                        evaluated_count,
                        response.get("triggered_count") or 0,
                        response.get("degraded_count") or 0,
                        response.get("skipped_count") or 0,
                    )
                )
            # 批量 scope：逐个列出触发标的（聚合结果里已有明细，此前只展示总数）
            self._append_triggered_target_lines(lines, response)
            message = response.get("message") or response.get("reason")
            if message:
                lines.append(f"详情：{message}")
            alert_text = NotificationBuilder.build_simple_alert(
                title=title,
                content="\n".join(lines),
                alert_type="info",
            )
            dispatch = NotificationService().send_with_results(
                alert_text, route_type="alert", feishu_title="【测试】巡检信号"
            )
            response["notification_status"] = str(getattr(dispatch, "status", None) or "unknown")
            response["notification_message"] = self._sanitize_text(
                getattr(dispatch, "message", None) or ""
            ) or None
        except Exception as exc:
            logger.warning(
                "[AlertService] Failed to send dry-run notification for rule %s: %s",
                getattr(row, "id", "?"),
                self._sanitize_text(str(exc) or "dry-run notification failed"),
            )
            response["notification_status"] = "exception"
            response["notification_message"] = self._sanitize_text(str(exc) or "dry-run notification failed")

    _TEST_TRIGGERED_TARGET_LIMIT = 5

    def _append_triggered_target_lines(
        self,
        lines: List[str],
        response: Dict[str, Any],
    ) -> None:
        """把聚合试跑结果中触发标的的明细列进通知（最多 5 个，超出给总数）。

        明细行的名称 best-effort 解析（每个触发标的至多一次实时行情查询，
        已按上限截断）；解析失败保持仅代码，不影响通知发送。
        """
        triggered_targets = [
            str(item.get("target") or "")
            for item in (response.get("target_results") or [])
            if item.get("triggered") and item.get("target")
        ]
        if not triggered_targets:
            return
        observed_by_target = {
            str(item.get("target")): item.get("observed_value")
            for item in (response.get("target_results") or [])
        }
        for target in triggered_targets[: self._TEST_TRIGGERED_TARGET_LIMIT]:
            try:
                symbol_name = self.resolve_symbol_name(target)
            except Exception:
                symbol_name = None
            label = f"{target} {symbol_name}" if symbol_name else target
            observed = observed_by_target.get(target)
            observed_text = f"observed={observed:.4f}" if isinstance(observed, (int, float)) else "observed=--"
            lines.append(f"触发标的：{label}（{observed_text}）")
        if len(triggered_targets) > self._TEST_TRIGGERED_TARGET_LIMIT:
            lines.append(f"……另有 {len(triggered_targets) - self._TEST_TRIGGERED_TARGET_LIMIT} 个触发标的")

    @staticmethod
    def _test_notification_display_target(row: AlertRuleRecord, payloads: List[RuntimeAlertPayload]) -> str:
        scope = str(row.target_scope or "single_symbol")
        if scope in {"market", "portfolio_account"}:
            return "全部账户" if str(row.target) == "all" else f"账户 {row.target}"
        if scope == "single_symbol":
            return str((payloads[0].display_target if payloads else None) or row.target)
        scope_labels = {"watchlist": "自选股", "portfolio_holdings": "持仓标的"}
        label = scope_labels.get(scope)
        if label is None:
            return f"{scope}:{row.target}"
        return f"{label}（{row.target}）"

    async def _evaluate_rule(
        self,
        rule,
        monitor: EventMonitor,
        daily_cache: Optional[Dict[Any, Any]] = None,
    ) -> Dict[str, Any]:
        if isinstance(rule, PriceAlert):
            return await self._evaluate_price(rule, monitor)
        if isinstance(rule, PriceChangeAlert):
            return await self._evaluate_price_change(rule, monitor)
        if isinstance(rule, VolumeAlert):
            return await self._evaluate_volume(rule)
        if isinstance(rule, TechnicalIndicatorAlert):
            return await self._evaluate_technical_indicator(rule, daily_cache=daily_cache)
        if isinstance(rule, PortfolioRiskAlert):
            return await asyncio.to_thread(evaluate_portfolio_risk_alert, rule)
        if isinstance(rule, MarketLightAlert):
            return await asyncio.to_thread(evaluate_market_light_alert, rule, cache=daily_cache)
        if isinstance(rule, StaticAlertEvaluation):
            return evaluate_static_alert(rule)
        return self._evaluation_error(rule, f"unsupported runtime alert type: {rule.alert_type}")

    async def _evaluate_runtime_payloads(
        self,
        payloads: List[RuntimeAlertPayload],
        monitor: EventMonitor,
    ) -> List[Dict[str, Any]]:
        semaphore = asyncio.Semaphore(8)
        daily_cache: Dict[Any, Any] = {}

        async def _evaluate_one(payload: RuntimeAlertPayload) -> Dict[str, Any]:
            async with semaphore:
                try:
                    result = await asyncio.wait_for(
                        self._evaluate_rule(payload.rule, monitor, daily_cache=daily_cache),
                        timeout=DRY_RUN_TARGET_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    result = {
                        "rule_id": self._runtime_rule_id(payload.rule),
                        "status": "not_triggered",
                        "record_status": "skipped",
                        "triggered": False,
                        "observed_value": None,
                        "threshold": self._threshold_for_rule(payload.rule),
                        "data_source": self._data_source_for_rule(payload.rule),
                        "data_timestamp": None,
                        "reason": "dry-run evaluation timed out",
                        "message": "dry-run evaluation timed out",
                    }
                except Exception as exc:
                    sanitized_message = self._sanitize_text(str(exc) or "Alert evaluation failed")
                    result = {
                        "rule_id": self._runtime_rule_id(payload.rule),
                        "status": "evaluation_error",
                        "record_status": "failed",
                        "triggered": False,
                        "observed_value": None,
                        "threshold": self._threshold_for_rule(payload.rule),
                        "data_source": self._data_source_for_rule(payload.rule),
                        "data_timestamp": None,
                        "reason": sanitized_message,
                        "message": sanitized_message,
                    }
                return result_to_target_result(payload, result)

        tasks = [asyncio.create_task(_evaluate_one(payload)) for payload in payloads]
        done, pending = await asyncio.wait(tasks, timeout=DRY_RUN_TOTAL_TIMEOUT_SECONDS)
        for task in pending:
            task.cancel()
        output: List[Dict[str, Any]] = []
        for task in done:
            output.append(task.result())
        for task, payload in zip(tasks, payloads):
            if task in pending:
                output.append({
                    "target": payload.effective_target,
                    "display_target": payload.display_target,
                    "status": "not_triggered",
                    "record_status": "skipped",
                    "triggered": False,
                    "observed_value": None,
                    "threshold": None,
                    "message": "dry-run evaluation timed out",
                })
        return output

    @staticmethod
    def _dry_run_response_for_single(payload: RuntimeAlertPayload, result: Dict[str, Any], *, target_scope: str) -> Dict[str, Any]:
        target_result = result_to_target_result(payload, result)
        response = {
            "rule_id": result.get("rule_id") or 0,
            "target_scope": target_scope,
            "status": result.get("status") or "evaluation_error",
            "triggered": bool(result.get("triggered")),
            "observed_value": result.get("observed_value"),
            "message": result.get("message") or result.get("reason") or "",
            "evaluated_count": 1,
            "triggered_count": 1 if result.get("triggered") else 0,
            "degraded_count": 1 if result.get("record_status") == "degraded" else 0,
            "skipped_count": 1 if result.get("record_status") == "skipped" else 0,
            "target_results": [target_result],
        }
        return response

    async def _evaluate_price(self, rule: PriceAlert, monitor: EventMonitor) -> Dict[str, Any]:
        threshold = float(rule.price)
        # 场外基金（.OF）无实时行情语义：改用本地最新单位净值评估——净值由盘后同步
        # （每日 20:00 定时任务）写入 stock_daily，规则按日巡检（check_interval=1440）
        # 时在次日盘中首轮用昨夜净值判定，全程零外部调用，不打行情源熔断器。
        if str(rule.stock_code or "").upper().endswith(".OF"):
            return self._evaluate_price_against_fund_nav(rule, threshold)
        try:
            quote = await monitor._get_realtime_quote(rule.stock_code)
        except Exception as exc:
            return self._evaluation_error(
                rule,
                exc,
                threshold=threshold,
                data_source="realtime_quote",
            )
        if quote is None:
            return self._not_triggered(
                rule,
                None,
                "No realtime quote available",
                record_status="skipped",
                threshold=threshold,
                data_source="realtime_quote",
            )

        try:
            current_price = float(getattr(quote, "price", 0) or 0)
        except (TypeError, ValueError) as exc:
            return self._evaluation_error(
                rule,
                exc,
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=self._extract_quote_datetime(quote),
            )
        if current_price <= 0:
            return self._not_triggered(
                rule,
                None,
                "No valid realtime price available",
                record_status="skipped",
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=self._extract_quote_datetime(quote),
            )

        triggered = (
            (rule.direction == "above" and current_price >= rule.price)
            or (rule.direction == "below" and current_price <= rule.price)
        )
        if triggered:
            return self._triggered(
                rule,
                current_price,
                f"{rule.stock_code} price {rule.direction} {rule.price}: current = {current_price}",
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=self._extract_quote_datetime(quote),
            )

        # 两次巡检之间价格冲过线又回落：只看现价会整段漏掉，
        # 用快照自带的当日最高/最低价兜住（现价已回到线的另一侧，仍按触及报出）
        touch = evaluate_intraday_touch(
            direction=rule.direction,
            threshold=threshold,
            current_price=current_price,
            high=_read_quote_float(quote, "high", "high_price"),
            low=_read_quote_float(quote, "low", "low_price"),
            provider_timestamp=self._read_quote_field(quote, "provider_timestamp"),
        )
        if touch is not None:
            result = self._triggered(
                rule,
                touch.price,
                f"{rule.stock_code} intraday {touch.side} {touch.price} crossed {rule.direction} {rule.price}: "
                f"current = {current_price}",
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=touch.trigger_data_timestamp,
            )
            result[TOUCH_FLAG] = {
                "side": touch.side,
                "price": touch.price,
                "session_date": touch.session_date.isoformat(),
                "current_price": current_price,
            }
            return result
        return self._not_triggered(
            rule,
            current_price,
            f"{rule.stock_code} price {current_price} did not cross {rule.direction} {rule.price}",
            threshold=threshold,
            data_source="realtime_quote",
            data_timestamp=self._extract_quote_datetime(quote),
        )

    def _evaluate_price_against_fund_nav(self, rule: PriceAlert, threshold: float) -> Dict[str, Any]:
        """场外基金 price_cross 的净值评估：读 ``stock_daily`` 最新单位净值判定。

        无净值记录时返回 skipped（不触发、不报错），不阻塞同批其他规则。
        """
        symbol = str(rule.stock_code or "").upper()
        try:
            with self.db.get_session() as session:
                row = session.execute(
                    select(StockDaily.date, StockDaily.close)
                    .where(StockDaily.code == symbol)
                    .order_by(StockDaily.date.desc())
                    .limit(1)
                ).first()
        except Exception as exc:
            return self._evaluation_error(
                rule, exc, threshold=threshold, data_source="fund_nav_local"
            )
        if row is None or row.close is None or float(row.close) <= 0:
            return self._not_triggered(
                rule,
                None,
                "No local NAV available for OTC fund",
                record_status="skipped",
                threshold=threshold,
                data_source="fund_nav_local",
            )
        nav_price = float(row.close)
        nav_ts: Optional[datetime] = None
        if isinstance(row.date, date):
            nav_ts = datetime(row.date.year, row.date.month, row.date.day)
        triggered = (
            (rule.direction == "above" and nav_price >= threshold)
            or (rule.direction == "below" and nav_price <= threshold)
        )
        if triggered:
            return self._triggered(
                rule,
                nav_price,
                f"{symbol} NAV {rule.direction} {rule.price}: latest NAV = {nav_price}",
                threshold=threshold,
                data_source="fund_nav_local",
                data_timestamp=nav_ts,
            )
        return self._not_triggered(
            rule,
            nav_price,
            f"{symbol} NAV {nav_price} did not cross {rule.direction} {rule.price}",
            threshold=threshold,
            data_source="fund_nav_local",
            data_timestamp=nav_ts,
        )

    async def _evaluate_price_change(self, rule: PriceChangeAlert, monitor: EventMonitor) -> Dict[str, Any]:
        threshold = abs(float(rule.change_pct))
        try:
            quote = await monitor._get_realtime_quote(rule.stock_code)
        except Exception as exc:
            return self._evaluation_error(
                rule,
                exc,
                threshold=threshold,
                data_source="realtime_quote",
            )
        if quote is None:
            return self._not_triggered(
                rule,
                None,
                "No realtime quote available",
                record_status="skipped",
                threshold=threshold,
                data_source="realtime_quote",
            )

        current_change_pct = _read_quote_float(
            quote,
            "change_pct",
            "change_percent",
            "pct_chg",
            "change_rate",
        )
        if current_change_pct is None:
            return self._not_triggered(
                rule,
                None,
                "No valid realtime change percent available",
                record_status="skipped",
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=self._extract_quote_datetime(quote),
            )

        direction = rule.direction.lower()
        triggered = (
            (direction == "up" and current_change_pct >= threshold)
            or (direction == "down" and current_change_pct <= -threshold)
        )
        if triggered:
            return self._triggered(
                rule,
                current_change_pct,
                f"{rule.stock_code} change {direction} {threshold:.2f}%: current = {current_change_pct:+.2f}%",
                threshold=threshold,
                data_source="realtime_quote",
                data_timestamp=self._extract_quote_datetime(quote),
            )
        return self._not_triggered(
            rule,
            current_change_pct,
            f"{rule.stock_code} change {current_change_pct:+.2f}% did not cross {direction} {threshold:.2f}%",
            threshold=threshold,
            data_source="realtime_quote",
            data_timestamp=self._extract_quote_datetime(quote),
        )

    async def _evaluate_volume(self, rule: VolumeAlert) -> Dict[str, Any]:
        def _fetch_daily_data():
            from data_provider import DataFetcherManager

            return DataFetcherManager().get_daily_data(rule.stock_code, days=20)

        try:
            result = await asyncio.to_thread(_fetch_daily_data)
        except Exception as exc:
            return self._evaluation_error(rule, exc, data_source="daily_data")
        if result is None:
            return self._not_triggered(
                rule,
                None,
                "No daily volume data available",
                record_status="degraded",
                data_source="daily_data",
            )
        if not isinstance(result, tuple) or len(result) != 2:
            return self._not_triggered(
                rule,
                None,
                "Malformed daily volume data response",
                record_status="degraded",
                data_source="daily_data",
            )

        df, _source = result
        if df is None or df.empty:
            return self._not_triggered(
                rule,
                None,
                "No daily volume data available",
                record_status="degraded",
                data_source="daily_data",
            )
        if "volume" not in df:
            return self._not_triggered(
                rule,
                None,
                "daily data missing volume column",
                record_status="degraded",
                data_source="daily_data",
                data_timestamp=self._extract_daily_timestamp(df),
            )

        try:
            avg_vol = float(df["volume"].mean())
            latest_vol = float(df["volume"].iloc[-1])
        except (TypeError, ValueError, IndexError) as exc:
            return self._evaluation_error(
                rule,
                exc,
                data_source="daily_data",
                data_timestamp=self._extract_daily_timestamp(df),
            )
        if avg_vol <= 0:
            return self._not_triggered(
                rule,
                latest_vol,
                "Average volume is not available",
                record_status="degraded",
                data_source="daily_data",
                data_timestamp=self._extract_daily_timestamp(df),
            )

        ratio = latest_vol / avg_vol
        threshold = avg_vol * rule.multiplier
        data_timestamp = self._extract_daily_timestamp(df)
        if latest_vol > avg_vol * rule.multiplier:
            return self._triggered(
                rule,
                latest_vol,
                f"{rule.stock_code} volume spike: {latest_vol:,.0f} ({ratio:.1f}x avg)",
                threshold=threshold,
                data_source="daily_data",
                data_timestamp=data_timestamp,
            )
        return self._not_triggered(
            rule,
            latest_vol,
            f"{rule.stock_code} volume ratio {ratio:.1f}x did not exceed {rule.multiplier}x",
            threshold=threshold,
            data_source="daily_data",
            data_timestamp=data_timestamp,
        )

    async def _evaluate_technical_indicator(
        self,
        rule: TechnicalIndicatorAlert,
        *,
        daily_cache: Optional[Dict[tuple[str, int], Any]] = None,
    ) -> Dict[str, Any]:
        requested_days = compute_requested_days(rule.alert_type, rule.indicator_params)
        cache_key = (rule.stock_code, requested_days)

        def _fetch_daily_data():
            from data_provider import DataFetcherManager

            return DataFetcherManager().get_daily_data(rule.stock_code, days=requested_days)

        try:
            if daily_cache is not None and cache_key in daily_cache:
                result = daily_cache[cache_key]
            else:
                result = await asyncio.to_thread(_fetch_daily_data)
                if daily_cache is not None:
                    daily_cache[cache_key] = result
        except Exception as exc:
            return self._evaluation_error(rule, exc, data_source="daily_data")

        if result is None:
            return self._not_triggered(
                rule,
                None,
                "No daily indicator data available",
                record_status="degraded",
                data_source="daily_data",
            )
        if not isinstance(result, tuple) or len(result) != 2:
            return self._not_triggered(
                rule,
                None,
                "Malformed daily indicator data response",
                record_status="degraded",
                data_source="daily_data",
            )

        df, _source = result
        if df is None or getattr(df, "empty", True):
            return self._not_triggered(
                rule,
                None,
                "No daily indicator data available",
                record_status="degraded",
                data_source="daily_data",
            )

        try:
            evaluation = evaluate_indicator_alert(rule.alert_type, rule.stock_code, rule.indicator_params, df)
        except ValueError as exc:
            return self._not_triggered(
                rule,
                None,
                str(exc),
                record_status="degraded",
                threshold=threshold_for_indicator(rule.alert_type, rule.indicator_params),
                data_source="daily_data",
                data_timestamp=self._extract_daily_timestamp(df),
            )
        except Exception as exc:
            return self._evaluation_error(
                rule,
                exc,
                data_source="daily_data",
                data_timestamp=self._extract_daily_timestamp(df),
            )

        if evaluation.status == "triggered":
            return self._triggered(
                rule,
                evaluation.observed_value,
                evaluation.message,
                threshold=evaluation.threshold,
                data_source="daily_data",
                data_timestamp=evaluation.data_timestamp,
            )
        return self._not_triggered(
            rule,
            evaluation.observed_value,
            evaluation.message,
            record_status="degraded" if evaluation.status == "degraded" else None,
            threshold=evaluation.threshold,
            data_source="daily_data",
            data_timestamp=evaluation.data_timestamp,
        )

    def _triggered(
        self,
        rule,
        observed_value: Any,
        message: str,
        *,
        threshold: Optional[float] = None,
        data_source: Optional[str] = None,
        data_timestamp: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        sanitized_message = self._sanitize_text(message)
        return {
            "rule_id": self._runtime_rule_id(rule),
            "status": "triggered",
            "record_status": "triggered",
            "triggered": True,
            "observed_value": observed_value,
            "threshold": threshold,
            "data_source": data_source,
            "data_timestamp": data_timestamp,
            "reason": sanitized_message,
            "message": sanitized_message,
        }

    def _not_triggered(
        self,
        rule,
        observed_value: Any,
        message: str,
        *,
        record_status: Optional[str] = None,
        threshold: Optional[float] = None,
        data_source: Optional[str] = None,
        data_timestamp: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        sanitized_message = self._sanitize_text(message)
        return {
            "rule_id": self._runtime_rule_id(rule),
            "status": "not_triggered",
            "record_status": record_status,
            "triggered": False,
            "observed_value": observed_value,
            "threshold": threshold,
            "data_source": data_source,
            "data_timestamp": data_timestamp,
            "reason": sanitized_message,
            "message": sanitized_message,
        }

    def _evaluation_error(
        self,
        rule,
        exc: Any,
        *,
        threshold: Optional[float] = None,
        data_source: Optional[str] = None,
        data_timestamp: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        sanitized_message = self._sanitize_text(str(exc) or "Alert evaluation failed")
        return {
            "rule_id": self._runtime_rule_id(rule),
            "status": "evaluation_error",
            "record_status": "failed",
            "triggered": False,
            "observed_value": None,
            "threshold": threshold if threshold is not None else self._threshold_for_rule(rule),
            "data_source": data_source if data_source is not None else self._data_source_for_rule(rule),
            "data_timestamp": data_timestamp,
            "reason": sanitized_message,
            "message": sanitized_message,
        }

    @staticmethod
    def _runtime_rule_id(rule) -> int:
        return int(rule.metadata.get("persisted_rule_id", 0) or 0)

    @staticmethod
    def _threshold_for_rule(rule) -> Optional[float]:
        if isinstance(rule, PriceAlert):
            return float(rule.price)
        if isinstance(rule, PriceChangeAlert):
            return abs(float(rule.change_pct))
        if isinstance(rule, TechnicalIndicatorAlert):
            return threshold_for_indicator(rule.alert_type, rule.indicator_params)
        if isinstance(rule, PortfolioRiskAlert):
            return None
        if isinstance(rule, MarketLightAlert):
            if rule.alert_type == "market_light_score_drop":
                return float(rule.parameters.get("min_drop", 0) or 0)
            return None
        return None

    @staticmethod
    def _data_source_for_rule(rule) -> Optional[str]:
        if isinstance(rule, (PriceAlert, PriceChangeAlert)):
            return "realtime_quote"
        if isinstance(rule, VolumeAlert):
            return "daily_data"
        if isinstance(rule, TechnicalIndicatorAlert):
            return "daily_data"
        if isinstance(rule, PortfolioRiskAlert):
            return "portfolio_risk"
        if isinstance(rule, MarketLightAlert):
            return MARKET_LIGHT_DATA_SOURCE
        return None

    @classmethod
    def _extract_quote_datetime(cls, quote: Any) -> Optional[datetime]:
        for field_name in (
            "data_timestamp",
            "timestamp",
            "quote_time",
            "trade_time",
            "update_time",
            "updated_at",
            "datetime",
            "date",
        ):
            raw_value = cls._read_quote_field(quote, field_name)
            parsed = cls._coerce_datetime(raw_value)
            if parsed is not None:
                return parsed
        return None

    @staticmethod
    def _read_quote_field(quote: Any, field_name: str) -> Any:
        if quote is None:
            return None
        if isinstance(quote, dict):
            return quote.get(field_name)
        raw_value = getattr(quote, field_name, None)
        if raw_value is not None:
            return raw_value
        if hasattr(quote, "to_dict"):
            try:
                return quote.to_dict().get(field_name)
            except Exception:
                return None
        return None

    @classmethod
    def _extract_daily_timestamp(cls, df: Any) -> Optional[datetime]:
        if df is None or getattr(df, "empty", True):
            return None

        for field_name in ("date", "trade_date", "datetime", "time"):
            if field_name in getattr(df, "columns", []):
                try:
                    parsed = cls._coerce_datetime(df[field_name].iloc[-1])
                except Exception:
                    parsed = None
                if parsed is not None:
                    return parsed

        try:
            index_value = df.index[-1]
            if isinstance(index_value, (int, float)):
                return None
            return cls._coerce_datetime(index_value)
        except Exception:
            return None

    @staticmethod
    def _coerce_datetime(value: Any) -> Optional[datetime]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.replace(tzinfo=None) if value.tzinfo is not None else value
        if isinstance(value, date):
            return datetime.combine(value, datetime.min.time())
        if hasattr(value, "to_pydatetime"):
            try:
                parsed = value.to_pydatetime()
                return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed
            except Exception:
                return None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            try:
                if isinstance(value, float):
                    if not value.is_integer():
                        return None
                    numeric_value = int(value)
                else:
                    numeric_value = int(value)
            except (OverflowError, ValueError):
                return None
            # Numeric provider timestamps are ambiguous (seconds, millis, or
            # compact trade dates). Only accept the explicit YYYYMMDD shape.
            numeric_text = str(numeric_value)
            if re.fullmatch(r"\d{8}", numeric_text):
                try:
                    return datetime.strptime(numeric_text, "%Y%m%d")
                except ValueError:
                    return None
            return None

        text = str(value).strip()
        if not text:
            return None
        if re.fullmatch(r"\d{8}", text):
            try:
                return datetime.strptime(text, "%Y%m%d")
            except ValueError:
                return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=None) if parsed.tzinfo is not None else parsed
        except ValueError:
            return None

    def list_triggers(
        self,
        *,
        rule_id: Optional[int] = None,
        target: Optional[str] = None,
        status: Optional[str] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        rows, total = self.repo.list_triggers(
            rule_id=rule_id,
            target=target,
            status=status,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._serialize_trigger(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def list_notifications(
        self,
        *,
        trigger_id: Optional[int] = None,
        channel: Optional[str] = None,
        success: Optional[bool] = None,
        page: int = 1,
        page_size: int = 20,
    ) -> Dict[str, Any]:
        rows, total = self.repo.list_notifications(
            trigger_id=trigger_id,
            channel=channel,
            success=success,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [self._serialize_notification(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    def _normalize_rule_payload(self, payload: Dict[str, Any], *, source: str = "api") -> Dict[str, Any]:
        target_scope = str(payload.get("target_scope") or "single_symbol").strip()
        if target_scope not in SUPPORTED_TARGET_SCOPES:
            raise AlertServiceError(f"unsupported target_scope: {target_scope}")

        target = str(payload.get("target") or "").strip()
        if not target:
            raise AlertServiceError("target is required")

        alert_type = str(payload.get("alert_type") or "").strip().lower()
        if alert_type not in SUPPORTED_ALERT_TYPES:
            raise UnsupportedAlertTypeError(f"unsupported alert_type for Alert API: {alert_type or '<empty>'}")
        self._validate_scope_alert_type(target_scope, alert_type)

        severity = str(payload.get("severity") or "warning").strip().lower()
        if severity not in SUPPORTED_SEVERITIES:
            raise AlertServiceError(f"unsupported severity: {severity}")

        parameters = self._normalize_parameters(alert_type, payload.get("parameters") or {})
        target = self._normalize_target(target_scope, target)
        if target_scope == "single_symbol" and alert_type in LEGACY_RUNTIME_ALERT_TYPES:
            serialized_rule = {"stock_code": target, "alert_type": alert_type, **parameters}
            try:
                validate_event_alert_rule(serialized_rule)
            except ValueError as exc:
                raise AlertServiceError(str(exc)) from exc

        name = str(payload.get("name") or "").strip()
        if not name:
            name = self._default_rule_name(target=target, alert_type=alert_type, parameters=parameters)

        return {
            "name": name[:64],
            "target_scope": target_scope,
            "target": target,
            "alert_type": alert_type,
            "parameters": self._dump_json(parameters),
            "severity": severity,
            "enabled": bool(payload.get("enabled", True)),
            "source": str(source or "api")[:16],
            "check_interval_minutes": self._normalize_check_interval(payload.get("check_interval_minutes")),
            "cooldown_policy": self._dump_json_or_none(payload.get("cooldown_policy")),
            "notification_policy": self._dump_json_or_none(payload.get("notification_policy")),
        }

    @staticmethod
    def _normalize_check_interval(value: Any) -> Optional[int]:
        if value is None:
            return None
        try:
            minutes = int(value)
        except (TypeError, ValueError) as exc:
            raise AlertServiceError(f"invalid check_interval_minutes: {value}") from exc
        if not ALERT_CHECK_INTERVAL_MIN <= minutes <= ALERT_CHECK_INTERVAL_MAX:
            raise AlertServiceError(
                f"check_interval_minutes must be between {ALERT_CHECK_INTERVAL_MIN} and {ALERT_CHECK_INTERVAL_MAX}"
            )
        return minutes

    def _validate_rule_update_payload(self, payload: Dict[str, Any]) -> None:
        for field_name, value in payload.items():
            if value is None and field_name not in NULLABLE_RULE_UPDATE_FIELDS:
                raise AlertServiceError(f"{field_name} must not be null")

    @staticmethod
    def _validate_scope_alert_type(target_scope: str, alert_type: str) -> None:
        if target_scope == "market":
            if alert_type not in MARKET_ALERT_TYPES:
                raise AlertServiceError("market target_scope only supports market alert types")
            return
        if alert_type in MARKET_ALERT_TYPES:
            raise AlertServiceError("market alert types require target_scope=market")
        if target_scope == "portfolio_account":
            if alert_type not in PORTFOLIO_ALERT_TYPES:
                raise AlertServiceError("portfolio_account only supports portfolio alert types")
            return
        if alert_type in PORTFOLIO_ALERT_TYPES:
            raise AlertServiceError("portfolio alert types require target_scope=portfolio_account")
        if target_scope in {"single_symbol", "watchlist", "portfolio_holdings"} and alert_type not in SYMBOL_ALERT_TYPES:
            raise UnsupportedAlertTypeError(f"unsupported alert_type for {target_scope}: {alert_type}")

    def _normalize_target(self, target_scope: str, target: str) -> str:
        if target_scope == "single_symbol":
            return target.strip()
        if target_scope == "market":
            try:
                return normalize_market_alert_region(target)
            except ValueError as exc:
                raise AlertServiceError(str(exc)) from exc
        try:
            normalized = normalize_batch_target_scope_target(target_scope, target)
            if target_scope in {"portfolio_holdings", "portfolio_account"}:
                ensure_active_portfolio_account(normalized)
            return normalized
        except ValueError as exc:
            raise AlertServiceError(str(exc)) from exc

    def _normalize_parameters(self, alert_type: str, parameters: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(parameters, dict):
            raise AlertServiceError("parameters must be an object")

        if alert_type == "price_cross":
            direction = str(parameters.get("direction") or "above").strip().lower()
            if direction not in {"above", "below"}:
                raise AlertServiceError(f"invalid direction: {direction}")
            return {"direction": direction, "price": self._positive_float(parameters.get("price"), "price")}

        if alert_type == "price_change_percent":
            direction = str(parameters.get("direction") or "up").strip().lower()
            if direction not in {"up", "down"}:
                raise AlertServiceError(f"invalid direction: {direction}")
            return {
                "direction": direction,
                "change_pct": self._positive_float(parameters.get("change_pct"), "change_pct"),
            }

        if alert_type == "volume_spike":
            return {"multiplier": self._positive_float(parameters.get("multiplier"), "multiplier")}

        if alert_type in TECHNICAL_ALERT_TYPES:
            try:
                return normalize_indicator_parameters(alert_type, parameters)
            except ValueError as exc:
                raise AlertServiceError(str(exc)) from exc

        if alert_type in PORTFOLIO_ALERT_TYPES:
            try:
                return normalize_portfolio_alert_parameters(alert_type, parameters)
            except ValueError as exc:
                raise AlertServiceError(str(exc)) from exc

        if alert_type in MARKET_ALERT_TYPES:
            try:
                return normalize_market_alert_parameters(alert_type, parameters)
            except ValueError as exc:
                raise AlertServiceError(str(exc)) from exc

        raise UnsupportedAlertTypeError(f"unsupported alert_type for Alert API: {alert_type}")

    @staticmethod
    def _positive_float(value: Any, field_name: str) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise AlertServiceError(f"invalid {field_name}: {value}") from exc
        if number <= 0:
            raise AlertServiceError(f"{field_name} must be > 0")
        return number

    def build_runtime_payloads(
        self,
        row: AlertRuleRecord,
        *,
        config: Optional[Any] = None,
        include_overflow_payload: bool = True,
    ) -> List[RuntimeAlertPayload]:
        data = self._serialize_rule_base(row)
        parent_key = self._semantic_key(
            data["target_scope"],
            data["target"],
            data["alert_type"],
            data["parameters"],
        )

        if data["alert_type"] in PORTFOLIO_ALERT_TYPES:
            return [make_portfolio_risk_payload(parent_key=parent_key, data=data)]

        if data["alert_type"] in MARKET_ALERT_TYPES:
            return [make_market_light_payload(parent_key=parent_key, data=data, config=config)]

        if data["target_scope"] in SYMBOL_BATCH_TARGET_SCOPES:
            if config is None:
                from src.config import get_config

                config = get_config()
            try:
                targets, overflow_count = expand_symbol_targets(
                    target_scope=data["target_scope"],
                    target=data["target"],
                    config=config,
                )
            except Exception as exc:
                return [
                    make_static_payload(
                        parent_key=parent_key,
                        rule_id=int(data["id"] or 0),
                        alert_type=data["alert_type"],
                        effective_target=f"{data['target_scope']}:{data['target']}",
                        display_target=f"{data['target_scope']} {data['target']}",
                        message=self._sanitize_text(str(exc) or "target expansion failed"),
                        record_status="failed",
                    )
                ]

            payloads: List[RuntimeAlertPayload] = []
            for target in targets:
                child_data = dict(data)
                child_data["target"] = target.symbol
                rule = self._to_runtime_rule(row, child_data)
                effective_target = target.symbol
                payloads.append(
                    RuntimeAlertPayload(
                        key=f"{parent_key}|{effective_target}",
                        rule=rule,
                        effective_target=effective_target,
                        display_target=target.display_target,
                    )
                )
            if overflow_count:
                if include_overflow_payload:
                    payloads.append(
                        make_static_payload(
                            parent_key=parent_key,
                            rule_id=int(data["id"] or 0),
                            alert_type=data["alert_type"],
                            effective_target=f"{data['target_scope']}:{data['target']}:overflow",
                            display_target="展开目标超限",
                            message=f"Skipped {overflow_count} targets over soft cap",
                            record_status="degraded",
                        )
                    )
                logger.warning(
                    "[AlertService] Alert rule %s expansion exceeded soft cap by %s targets",
                    data["id"],
                    overflow_count,
                )
            if not payloads:
                scope_label = "watchlist" if data["target_scope"] == "watchlist" else "portfolio holdings"
                payloads.append(
                    make_static_payload(
                        parent_key=parent_key,
                        rule_id=int(data["id"] or 0),
                        alert_type=data["alert_type"],
                        effective_target=f"{data['target_scope']}:{data['target']}",
                        display_target=scope_label,
                        message=f"No {scope_label} targets to evaluate",
                        record_status="skipped",
                    )
                )
            return payloads

        rule = self._to_runtime_rule(row, data)
        effective_target = str(data["target"])
        return [
            RuntimeAlertPayload(
                key=parent_key,
                rule=rule,
                effective_target=effective_target,
                display_target=effective_target,
            )
        ]

    def _to_runtime_rule(self, row: AlertRuleRecord, data: Optional[Dict[str, Any]] = None):
        data = data or self._serialize_rule_base(row)
        parameters = data["parameters"]
        metadata = {
            "persisted_rule_id": data["id"],
            "target_scope": data.get("target_scope"),
            "parent_target": row.target,
            "effective_target": data.get("target"),
        }
        if data["alert_type"] == "price_cross":
            return PriceAlert(
                stock_code=data["target"],
                direction=str(parameters["direction"]),
                price=float(parameters["price"]),
                metadata=metadata,
            )
        if data["alert_type"] == "price_change_percent":
            return PriceChangeAlert(
                stock_code=data["target"],
                direction=str(parameters["direction"]),
                change_pct=float(parameters["change_pct"]),
                metadata=metadata,
            )
        if data["alert_type"] == "volume_spike":
            return VolumeAlert(
                stock_code=data["target"],
                multiplier=float(parameters["multiplier"]),
                metadata=metadata,
            )
        if data["alert_type"] in TECHNICAL_ALERT_TYPES:
            return TechnicalIndicatorAlert(
                stock_code=data["target"],
                alert_type=data["alert_type"],
                indicator_params=parameters,
                metadata=metadata,
            )
        raise UnsupportedAlertTypeError(f"unsupported alert_type for Alert API: {data['alert_type']}")

    @staticmethod
    def _semantic_key(target_scope: str, target: str, alert_type: str, parameters: Dict[str, Any]) -> str:
        canonical_params = json.dumps(parameters or {}, ensure_ascii=False, sort_keys=True)
        return f"{target_scope}:{target}:{alert_type}:{canonical_params}"

    def _serialize_rule(self, row: AlertRuleRecord) -> Dict[str, Any]:
        data = self._serialize_rule_base(row)
        cooldown_summary = self._cooldown_summary_for_rule(row)
        data.update({
            "last_triggered_at": cooldown_summary.get("last_triggered_at"),
            "cooldown_until": cooldown_summary.get("cooldown_until"),
            "cooldown_active": cooldown_summary.get("cooldown_active"),
        })
        return data

    def _serialize_rule_base(self, row: AlertRuleRecord) -> Dict[str, Any]:
        return {
            "id": row.id,
            "name": row.name,
            "target_scope": row.target_scope,
            "target": row.target,
            "alert_type": row.alert_type,
            "parameters": self._load_json(row.parameters, default={}),
            "severity": row.severity,
            "enabled": bool(row.enabled),
            "source": row.source,
            "check_interval_minutes": getattr(row, "check_interval_minutes", None),
            "cooldown_policy": self._load_json(row.cooldown_policy, default=None),
            "notification_policy": self._load_json(row.notification_policy, default=None),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        }

    def _cooldown_summary_for_rule(self, row: AlertRuleRecord) -> Dict[str, Any]:
        try:
            cooldown_target = (
                portfolio_effective_target(str(row.target))
                if str(row.target_scope) == "portfolio_account"
                else str(row.target)
            )
            cooldown = self.repo.get_rule_cooldown_summary(
                rule_id=int(row.id),
                target=cooldown_target,
                severity=str(row.severity) if row.severity else None,
            )
        except Exception as exc:
            logger.warning(
                "[AlertService] Failed to load alert cooldown summary for rule %s: %s",
                getattr(row, "id", "?"),
                self._sanitize_text(str(exc) or "cooldown summary read failed"),
            )
            return {"last_triggered_at": None, "cooldown_until": None, "cooldown_active": False}
        return self._serialize_cooldown_summary(cooldown)

    @staticmethod
    def _serialize_cooldown_summary(row: Optional[AlertCooldownRecord]) -> Dict[str, Any]:
        if row is None:
            return {"last_triggered_at": None, "cooldown_until": None, "cooldown_active": False}
        cooldown_active = bool(
            row.state == "active"
            and row.cooldown_until is not None
            and row.cooldown_until > datetime.now()
        )
        return {
            "last_triggered_at": row.last_triggered_at.isoformat() if row.last_triggered_at else None,
            "cooldown_until": row.cooldown_until.isoformat() if row.cooldown_until else None,
            "cooldown_active": cooldown_active,
        }

    def _serialize_trigger(self, row: AlertTriggerRecord) -> Dict[str, Any]:
        visibility = self._parse_analysis_visibility(row.diagnostics)
        return {
            "id": row.id,
            "rule_id": row.rule_id,
            "target": row.target,
            "observed_value": row.observed_value,
            "threshold": row.threshold,
            "reason": row.reason,
            "data_source": row.data_source,
            "data_timestamp": row.data_timestamp.isoformat() if row.data_timestamp else None,
            "triggered_at": row.triggered_at.isoformat() if row.triggered_at else None,
            "status": row.status,
            "diagnostics": self._sanitize_text(row.diagnostics) if row.diagnostics else None,
            "market_phase_summary": visibility.get("market_phase_summary"),
            "analysis_context_pack_overview": visibility.get("analysis_context_pack_overview"),
            "analysis_visibility_source": visibility.get("analysis_visibility_source"),
            "decision_signal_summary": visibility.get("decision_signal_summary"),
        }

    @staticmethod
    def _parse_analysis_visibility(diagnostics: Optional[str]) -> Dict[str, Any]:
        result = {
            "market_phase_summary": None,
            "analysis_context_pack_overview": None,
            "analysis_visibility_source": None,
            "decision_signal_summary": None,
        }
        if not diagnostics:
            return result
        try:
            parsed = json.loads(diagnostics)
        except (TypeError, ValueError, json.JSONDecodeError):
            result["analysis_visibility_source"] = "legacy_text"
            return result
        if not isinstance(parsed, dict):
            result["analysis_visibility_source"] = "legacy_text"
            return result
        result["decision_signal_summary"] = summarize_decision_signal(parsed.get("decision_signal_summary"))
        visibility = parsed.get("analysis_visibility")
        if not isinstance(visibility, dict):
            return result
        phase = extract_market_phase_summary({MARKET_PHASE_SUMMARY_KEY: visibility.get("market_phase_summary")})
        overview = extract_analysis_context_pack_overview(
            {ANALYSIS_CONTEXT_PACK_OVERVIEW_KEY: visibility.get("analysis_context_pack_overview")}
        )
        result["market_phase_summary"] = phase
        result["analysis_context_pack_overview"] = overview
        result["analysis_visibility_source"] = visibility.get("source")
        return result

    def _serialize_notification(self, row: AlertNotificationRecord) -> Dict[str, Any]:
        return {
            "id": row.id,
            "trigger_id": row.trigger_id,
            "channel": row.channel,
            "attempt": row.attempt,
            "success": bool(row.success),
            "error_code": row.error_code,
            "retryable": bool(row.retryable),
            "latency_ms": row.latency_ms,
            "diagnostics": self._sanitize_text(row.diagnostics) if row.diagnostics else None,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @staticmethod
    def _default_rule_name(*, target: str, alert_type: str, parameters: Dict[str, Any]) -> str:
        if alert_type == "price_cross":
            return f"{target} price {parameters['direction']} {parameters['price']}"
        if alert_type == "price_change_percent":
            return f"{target} change {parameters['direction']} {parameters['change_pct']}%"
        if alert_type == "volume_spike":
            return f"{target} volume spike {parameters['multiplier']}x"
        if alert_type == "ma_price_cross":
            return f"{target} close {parameters['direction']} MA{parameters['window']}"
        if alert_type == "rsi_threshold":
            return f"{target} RSI{parameters['period']} {parameters['direction']} {parameters['threshold']}"
        if alert_type == "macd_cross":
            return f"{target} MACD {parameters['direction']}"
        if alert_type == "kdj_cross":
            return f"{target} KDJ {parameters['direction']}"
        if alert_type == "cci_threshold":
            return f"{target} CCI{parameters['period']} {parameters['direction']} {parameters['threshold']}"
        if alert_type == "portfolio_stop_loss":
            return f"{target} portfolio stop loss {parameters.get('mode', 'near')}"
        if alert_type == "portfolio_concentration":
            return f"{target} portfolio concentration"
        if alert_type == "portfolio_drawdown":
            return f"{target} portfolio drawdown"
        if alert_type == "portfolio_price_stale":
            return f"{target} portfolio stale price"
        if alert_type == "market_light_status":
            statuses = ",".join(parameters.get("statuses") or ["red", "yellow"])
            return f"{target} market light status {statuses}"
        if alert_type == "market_light_score_drop":
            return f"{target} market light score drop {parameters['min_drop']}"
        return f"{target} {alert_type}"

    @staticmethod
    def _dump_json(value: Dict[str, Any]) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)

    def _dump_json_or_none(self, value: Optional[Dict[str, Any]]) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise AlertServiceError("policy fields must be objects")
        return self._dump_json(value)

    @staticmethod
    def _load_json(raw: Optional[str], *, default: Any) -> Any:
        if raw is None or raw == "":
            return default
        try:
            return json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return default

    @staticmethod
    def _sanitize_text(text: Any) -> str:
        return sanitize_diagnostic_text(text)

    @staticmethod
    def resolve_symbol_name(stock_code: str) -> Optional[str]:
        """Best-effort 标的名称解析：本地股票索引 → 实时行情。

        查不到或数据源异常返回 None，调用方回退为仅显示代码；
        仅在发送通知前调用（触发/dry-run 通知频率低），不给巡检轮询增加成本。
        """
        code = str(stock_code or "").strip()
        if not code or ":" in code:
            return None

        candidates = [code]
        try:
            from data_provider.base import normalize_stock_code

            normalized = normalize_stock_code(code)
            if normalized and normalized not in candidates:
                candidates.append(normalized)
        except Exception:
            pass

        try:
            from src.data.stock_index_loader import get_index_stock_name

            for candidate in candidates:
                name = str(get_index_stock_name(candidate) or "").strip()
                if name:
                    return name
        except Exception:
            pass

        # 场外基金无实时行情语义：所有行情源都会拒绝，实时兜底只会空打熔断器
        # （连续 3 次失败即熔断 300s，殃及同进程内真股票的实时行情兜底）
        if code.upper().endswith(".OF"):
            return None

        try:
            from data_provider import DataFetcherManager

            quote = DataFetcherManager().get_realtime_quote(code)
            if quote is not None:
                for field_name in ("name", "stock_name", "symbol_name"):
                    raw_name = getattr(quote, field_name, None) or (
                        quote.get(field_name) if isinstance(quote, dict) else None
                    )
                    name = str(raw_name or "").strip()
                    if name:
                        return name
        except Exception:
            pass
        return None
