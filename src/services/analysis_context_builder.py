# -*- coding: utf-8 -*-
"""Assembler for the internal AnalysisContextPack P2 contract."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any, Dict, List, Optional, Sequence

from src.schemas.analysis_context_pack import (
    AnalysisContextBlock,
    AnalysisContextItem,
    AnalysisContextPack,
    AnalysisSubject,
    ContextFieldStatus,
    DataQuality,
)
from src.services.stock_list_parser import classify_cn_index_or_etf_target


_REALTIME_OVERLAY_WARNING = "intraday_realtime_overlay"
_REALTIME_FALLBACK_WARNING = "realtime_provider_fallback"
_QUOTE_DISABLED_REASON = "realtime_quote_disabled"
_CHIP_DISABLED_REASON = "chip_distribution_disabled"
_FUNDAMENTAL_FAILED_REASON = "fundamental_pipeline_failed"
_FUNDAMENTAL_TIMEOUT_WARNING = "fundamental_timeout"
_FUNDAMENTAL_SUBBLOCK_FAILED_WARNING = "fundamental_subblock_failed"
_CAPITAL_FLOW_TIMEOUT_WARNING = "capital_flow_timeout"
_CAPITAL_FLOW_ONLY_WARNING = "capital_flow_only_degraded"
_STRUCTURAL_PARTIAL_ONLY_WARNING = "structural_partial_only"
_QUALITY_BLOCK_WEIGHTS: Dict[str, int] = {
    "quote": 25,
    "daily_bars": 25,
    "technical": 25,
    "news": 10,
    "fundamentals": 10,
    "chip": 5,
}
_STATUS_SCORES: Dict[ContextFieldStatus, int] = {
    ContextFieldStatus.AVAILABLE: 100,
    ContextFieldStatus.PARTIAL: 75,
    ContextFieldStatus.ESTIMATED: 75,
    ContextFieldStatus.NOT_SUPPORTED: 70,
    ContextFieldStatus.FALLBACK: 65,
    ContextFieldStatus.STALE: 50,
    ContextFieldStatus.MISSING: 35,
    ContextFieldStatus.FETCH_FAILED: 25,
}
_CORE_LIMITATION_STATUSES = {
    ContextFieldStatus.STALE,
    ContextFieldStatus.FALLBACK,
    ContextFieldStatus.MISSING,
    ContextFieldStatus.FETCH_FAILED,
    ContextFieldStatus.PARTIAL,
    ContextFieldStatus.ESTIMATED,
}
_AUX_LIMITATION_STATUSES = {
    ContextFieldStatus.FETCH_FAILED,
    ContextFieldStatus.FALLBACK,
    ContextFieldStatus.STALE,
}


@dataclass(frozen=True)
class PipelineAnalysisArtifacts:
    """Artifacts already fetched by the stock analysis pipeline."""

    code: str
    stock_name: str
    market: str
    phase: Optional[Dict[str, Any]]
    base_context: Dict[str, Any]
    enhanced_context: Dict[str, Any]
    realtime_quote: Optional[Any]
    trend_result: Optional[Any]
    chip_data: Optional[Any]
    fundamental_context: Optional[Dict[str, Any]]
    news_context: Optional[str]
    news_result_count: Optional[int]
    metadata: Dict[str, Any]
    portfolio_context: Optional[Dict[str, Any]] = None


class AnalysisContextBuilder:
    """Build AnalysisContextPack from existing pipeline artifacts only."""

    @staticmethod
    def build(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextPack:
        metadata = dict(artifacts.metadata or {})
        if artifacts.news_result_count is not None:
            metadata["news_result_count"] = artifacts.news_result_count

        blocks: Dict[str, AnalysisContextBlock] = {}
        data_quality_warnings: List[str] = []

        blocks["quote"] = _build_quote_block(artifacts)
        blocks["daily_bars"] = _build_daily_bars_block(artifacts)
        technical_block, technical_warnings = _build_technical_block(artifacts)
        blocks["technical"] = technical_block
        data_quality_warnings.extend(technical_warnings)
        blocks["chip"] = _build_chip_block(artifacts)
        blocks["fundamentals"] = _build_fundamentals_block(artifacts)
        capital_flow_block = _build_capital_flow_block(artifacts)
        if capital_flow_block is not None:
            blocks["capital_flow"] = capital_flow_block
        blocks["news"] = _build_news_block(artifacts)
        portfolio_block = _build_portfolio_block(artifacts)
        if portfolio_block is not None:
            blocks["portfolio"] = portfolio_block
        data_quality = _build_data_quality(blocks, warnings=data_quality_warnings)

        return AnalysisContextPack(
            subject=AnalysisSubject(
                code=artifacts.code,
                stock_name=artifacts.stock_name or None,
                market=artifacts.market or None,
            ),
            phase=artifacts.phase,
            blocks=blocks,
            data_quality=data_quality,
            metadata=metadata,
        )

    @staticmethod
    def build_batch(items: Sequence[PipelineAnalysisArtifacts]) -> List[AnalysisContextPack]:
        return [AnalysisContextBuilder.build(item) for item in items]


def _build_quote_block(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextBlock:
    quote = _to_dict(artifacts.realtime_quote)
    if not quote:
        disabled = bool((artifacts.metadata or {}).get("quote_disabled"))
        missing_reason = _QUOTE_DISABLED_REASON if disabled else "realtime_quote_missing"
        warnings = [_QUOTE_DISABLED_REASON] if disabled else []
        return AnalysisContextBlock(
            status=ContextFieldStatus.MISSING,
            items={
                "quote": AnalysisContextItem(
                    status=ContextFieldStatus.MISSING,
                    missing_reason=missing_reason,
                    warnings=list(warnings),
                )
            },
            warnings=warnings,
        )

    source = _source_text(quote.get("source"))
    status = ContextFieldStatus.AVAILABLE
    warnings: List[str] = []
    fallback_from = _metadata_value(
        quote,
        "fallback_from",
        "quote_fallback_from",
        "realtime_fallback_from",
        "fallback_provider",
    ) or _metadata_value(
        artifacts.metadata,
        "quote_fallback_from",
        "realtime_fallback_from",
        "fallback_from",
    )
    timestamp = _quote_timestamp(artifacts, quote)
    is_fallback = fallback_from is not None or source == "fallback"

    if _has_explicit_quote_stale_marker(artifacts, quote):
        status = ContextFieldStatus.STALE
        warnings.append("quote_stale")
        if is_fallback:
            warnings.append(_REALTIME_FALLBACK_WARNING)
    elif is_fallback:
        status = ContextFieldStatus.FALLBACK
        if fallback_from is None:
            warnings.append(_REALTIME_FALLBACK_WARNING)

    items = {
        key: AnalysisContextItem(
            status=status,
            value=value,
            source=source,
            timestamp=timestamp,
            fallback_from=fallback_from if is_fallback else None,
            warnings=list(warnings),
        )
        for key, value in quote.items()
        if value is not None
    }
    return AnalysisContextBlock(
        status=status,
        items=items,
        source=source,
        timestamp=timestamp,
        warnings=warnings,
        metadata=_quote_metadata(artifacts, quote),
    )


def _build_daily_bars_block(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextBlock:
    context = artifacts.base_context or {}
    date_value = context.get("date")
    metadata = {
        key: value
        for key, value in {
            "date": date_value,
            "data_missing": bool(context.get("data_missing")),
        }.items()
        if value not in (None, "")
    }
    if context.get("data_missing"):
        return AnalysisContextBlock(
            status=ContextFieldStatus.MISSING,
            items={
                "today": AnalysisContextItem(
                    status=ContextFieldStatus.MISSING,
                    value=context.get("today") or None,
                    missing_reason="daily_bars_missing",
                    metadata={"date": date_value} if date_value else {},
                ),
                "yesterday": AnalysisContextItem(
                    status=ContextFieldStatus.MISSING,
                    value=context.get("yesterday") or None,
                    missing_reason="daily_bars_missing",
                ),
            },
            source="storage.get_analysis_context",
            metadata=metadata,
        )

    items: Dict[str, AnalysisContextItem] = {}
    for key in ("today", "yesterday"):
        value = context.get(key)
        items[key] = AnalysisContextItem(
            status=ContextFieldStatus.AVAILABLE if value else ContextFieldStatus.MISSING,
            value=value or None,
            source="storage.get_analysis_context",
            missing_reason=None if value else f"{key}_missing",
        )
    if date_value:
        items["date"] = AnalysisContextItem(
            status=ContextFieldStatus.AVAILABLE,
            value=date_value,
            source="storage.get_analysis_context",
            metadata={"date": date_value},
        )

    bar_statuses = [items[key].status for key in ("today", "yesterday")]
    if all(status == ContextFieldStatus.AVAILABLE for status in bar_statuses):
        block_status = ContextFieldStatus.AVAILABLE
    elif any(status == ContextFieldStatus.AVAILABLE for status in bar_statuses):
        block_status = ContextFieldStatus.PARTIAL
    else:
        block_status = ContextFieldStatus.MISSING
    return AnalysisContextBlock(
        status=block_status,
        items=items,
        source="storage.get_analysis_context",
        metadata=metadata,
    )


def _build_technical_block(
    artifacts: PipelineAnalysisArtifacts,
) -> tuple[AnalysisContextBlock, List[str]]:
    from src.stock_analyzer import is_trend_result_populated

    trend = _to_dict(artifacts.trend_result)
    if not trend or not is_trend_result_populated(trend):
        return (
            AnalysisContextBlock(
                status=ContextFieldStatus.MISSING,
                items={
                    "trend_result": AnalysisContextItem(
                        status=ContextFieldStatus.MISSING,
                        missing_reason="trend_result_missing",
                    )
                },
            ),
            [],
        )

    explicit_intraday_overlay = _has_explicit_intraday_overlay(
        artifacts.enhanced_context
    )
    has_realtime_overlay = explicit_intraday_overlay or _has_realtime_overlay(
        artifacts.enhanced_context
    )
    warnings = [_REALTIME_OVERLAY_WARNING] if has_realtime_overlay else []
    block_status = (
        ContextFieldStatus.PARTIAL
        if has_realtime_overlay
        else ContextFieldStatus.AVAILABLE
    )
    items: Dict[str, AnalysisContextItem] = {
        "trend_result": AnalysisContextItem(
            status=ContextFieldStatus.AVAILABLE,
            value=trend,
            warnings=list(warnings),
        )
    }
    if has_realtime_overlay:
        items["intraday_overlay"] = AnalysisContextItem(
            status=ContextFieldStatus.ESTIMATED,
            value=(artifacts.enhanced_context or {}).get("today"),
            warnings=list(warnings),
        )

    return (
        AnalysisContextBlock(
            status=block_status,
            items=items,
            warnings=warnings,
            metadata={
                key: value
                for key, value in {
                    "overlay_source": _realtime_overlay_source(
                        artifacts.enhanced_context
                    ),
                    "is_partial_bar": _today_metadata_value(
                        artifacts.enhanced_context, "is_partial_bar", "isPartialBar"
                    ),
                    "is_estimated": _today_metadata_value(
                        artifacts.enhanced_context, "is_estimated", "isEstimated"
                    ),
                    "estimated_fields": _today_metadata_value(
                        artifacts.enhanced_context,
                        "estimated_fields",
                        "estimatedFields",
                    ),
                }.items()
                if value is not None
            },
        ),
        warnings,
    )


def _build_chip_block(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextBlock:
    chip = _to_dict(artifacts.chip_data)
    if not chip:
        not_supported = bool((artifacts.metadata or {}).get("chip_not_supported"))
        disabled = bool((artifacts.metadata or {}).get("chip_disabled")) and not not_supported
        status = (
            ContextFieldStatus.NOT_SUPPORTED
            if not_supported
            else ContextFieldStatus.MISSING
        )
        missing_reason = (
            "chip_not_supported"
            if not_supported
            else (_CHIP_DISABLED_REASON if disabled else "chip_distribution_missing")
        )
        warnings = [_CHIP_DISABLED_REASON] if disabled else []
        return AnalysisContextBlock(
            status=status,
            items={
                "chip_distribution": AnalysisContextItem(
                    status=status,
                    missing_reason=missing_reason,
                    warnings=list(warnings),
                )
            },
            warnings=warnings,
        )

    source = _source_text(chip.get("source"))
    status = ContextFieldStatus.ESTIMATED if source == "local_estimate_baostock" else ContextFieldStatus.AVAILABLE
    return AnalysisContextBlock(
        status=status,
        items={
            key: AnalysisContextItem(
                status=status,
                value=value,
                source=source,
            )
            for key, value in chip.items()
            if value is not None
        },
        source=source,
        metadata={"date": chip.get("date")} if chip.get("date") else {},
    )


def _build_fundamentals_block(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextBlock:
    context = artifacts.fundamental_context if isinstance(artifacts.fundamental_context, dict) else None
    if not context:
        return AnalysisContextBlock(
            status=ContextFieldStatus.MISSING,
            items={
                "fundamental_context": AnalysisContextItem(
                    status=ContextFieldStatus.MISSING,
                    missing_reason="fundamental_context_missing",
                )
            },
        )

    raw_status = str(context.get("status") or "").strip().lower()
    status = _fundamental_status(raw_status)
    missing_reason = (
        _FUNDAMENTAL_FAILED_REASON
        if raw_status == "failed"
        else ("fundamentals_not_supported" if raw_status == "not_supported" else None)
    )
    coverage = context.get("coverage") if isinstance(context.get("coverage"), dict) else {}
    source_chain = context.get("source_chain") if isinstance(context.get("source_chain"), list) else []
    source = _source_from_chain(source_chain)
    session_date = _resolve_analysis_session_date(artifacts)
    upcoming_dividends = _extract_upcoming_dividends(context, reference_date=session_date)
    warnings = _build_upcoming_dividend_warnings(upcoming_dividends)
    if raw_status == "failed" and _has_non_capital_flow_timeout_marker(context):
        warnings.append(_FUNDAMENTAL_TIMEOUT_WARNING)
    elif raw_status == "partial":
        if coverage:
            non_cf_statuses = [
                str(val or "").strip().lower()
                for key, val in coverage.items()
                if key != "capital_flow"
            ]
            cf_cov_status = str(coverage.get("capital_flow") or "").strip().lower()
            cf_mapping = context.get("capital_flow") if isinstance(context.get("capital_flow"), Mapping) else None
            cf_stock_flow_degraded = (
                cf_cov_status in {"failed", "partial", "missing"}
                or (
                    cf_mapping is not None
                    and "data" in cf_mapping
                    and cf_cov_status in {"ok", "available"}
                    and not _has_stock_level_capital_flow(cf_mapping.get("data"))
                )
            )
            if non_cf_statuses and all(st in {"ok", "available", "not_supported"} for st in non_cf_statuses):
                if cf_stock_flow_degraded:
                    warnings.append(_CAPITAL_FLOW_ONLY_WARNING)
                elif not cf_cov_status or cf_cov_status in {"ok", "available", "not_supported"}:
                    warnings.append(_STRUCTURAL_PARTIAL_ONLY_WARNING)
            elif (
                _is_cn_etf_artifact(artifacts.code, artifacts.market)
                and "failed" not in non_cf_statuses
                and not _has_timeout_error_marker(
                    (context.get("valuation") or {}).get("errors")
                    if isinstance(context.get("valuation"), Mapping)
                    else None
                )
            ):
                warnings.append(_STRUCTURAL_PARTIAL_ONLY_WARNING)

        if (
            _CAPITAL_FLOW_ONLY_WARNING not in warnings
            and _STRUCTURAL_PARTIAL_ONLY_WARNING not in warnings
        ):
            if coverage and any(
                str(val or "").strip().lower() == "failed"
                for key, val in coverage.items()
                if key != "capital_flow"
            ):
                warnings.append(_FUNDAMENTAL_SUBBLOCK_FAILED_WARNING)
            if _has_non_capital_flow_timeout_marker(context):
                warnings.append(_FUNDAMENTAL_TIMEOUT_WARNING)
    metadata = {
        "status": raw_status or None,
        "coverage": coverage,
        "source_chain": source_chain,
        "upcoming_dividends": upcoming_dividends,
    }
    metadata = {key: value for key, value in metadata.items() if value not in (None, {}, [])}

    items: Dict[str, AnalysisContextItem] = {
        "status": AnalysisContextItem(
            status=status,
            value=raw_status or None,
            source=source,
            missing_reason=missing_reason,
        ),
        "coverage": AnalysisContextItem(
            status=_fundamental_payload_status(status, bool(coverage)),
            value=coverage or None,
            source=source,
            missing_reason=_fundamental_payload_missing_reason(
                raw_status,
                bool(coverage),
                "fundamental_coverage_missing",
            ),
        ),
        "source_chain": AnalysisContextItem(
            status=_fundamental_payload_status(status, bool(source_chain)),
            value=source_chain or None,
            source=source,
            missing_reason=_fundamental_payload_missing_reason(
                raw_status,
                bool(source_chain),
                "fundamental_source_chain_missing",
            ),
        ),
    }
    if upcoming_dividends is not None:
        items["upcoming_dividends"] = AnalysisContextItem(
            status=ContextFieldStatus.AVAILABLE,
            value=upcoming_dividends,
            source=source,
            warnings=list(warnings),
        )

    return AnalysisContextBlock(
        status=status,
        items=items,
        source=source,
        warnings=warnings,
        metadata=metadata,
    )


def _has_timeout_error_marker(errors: Any) -> bool:
    if not isinstance(errors, (list, tuple)):
        return False
    for item in errors:
        if not isinstance(item, str):
            continue
        lowered = item.lower()
        if "timeout" in lowered or "timed out" in lowered:
            return True
    return False


def _has_non_capital_flow_timeout_marker(context: Mapping[str, Any]) -> bool:
    cf_error_prefixes = (
        "capital_flow:",
        "stock_individual_fund_flow:",
        "stock_sector_fund_flow_rank:",
    )
    non_cf_keys = ("valuation", "growth", "earnings", "institution", "dragon_tiger", "boards")
    has_sub_blocks = any(isinstance(context.get(key), Mapping) for key in non_cf_keys)
    collected: List[Any] = []
    if has_sub_blocks:
        for key in non_cf_keys:
            sub = context.get(key)
            if not isinstance(sub, Mapping):
                continue
            sub_status = str(sub.get("status") or "").strip().lower()
            if sub_status in {"failed", "partial"} and isinstance(sub.get("errors"), (list, tuple)):
                collected.extend(
                    err
                    for err in (sub.get("errors") or ())
                    if not (isinstance(err, str) and err.strip().lower().startswith(cf_error_prefixes))
                )
    elif isinstance(context.get("errors"), (list, tuple)):
        collected.extend(
            err
            for err in (context.get("errors") or ())
            if not (isinstance(err, str) and err.strip().lower().startswith(cf_error_prefixes))
        )
    return _has_timeout_error_marker(collected)


def _has_finite_numeric_value(mapping: Mapping[str, Any]) -> bool:
    for val in mapping.values():
        if isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and math.isfinite(float(val)):
            return True
    return False


def _has_stock_level_capital_flow(data: Any) -> bool:
    if not isinstance(data, Mapping) or not data:
        return False
    if "latest" in data or "rows" in data:
        latest = data.get("latest")
        rows = data.get("rows")
        if isinstance(latest, Mapping) and _has_finite_numeric_value(latest):
            return True
        if isinstance(latest, (int, float)) and not isinstance(latest, bool) and math.isfinite(float(latest)):
            return True
        if isinstance(rows, list) and any(
            isinstance(row, Mapping) and _has_finite_numeric_value(row) for row in rows
        ):
            return True
        return False
    if "stock_flow" in data or "sector_rankings" in data:
        stock_flow = data.get("stock_flow")
        return isinstance(stock_flow, Mapping) and _has_finite_numeric_value(stock_flow)
    return True


def _is_cn_etf_artifact(code: str, market: Optional[str]) -> bool:
    _, is_cn_etf = classify_cn_index_or_etf_target(code, market)
    return is_cn_etf


def _has_independent_capital_flow_evidence(
    cf_mapping: Optional[Mapping[str, Any]],
    raw_cf_status: str,
) -> bool:
    if raw_cf_status in {"ok", "available", "partial"}:
        return True
    if raw_cf_status != "failed" or not isinstance(cf_mapping, Mapping):
        return False
    raw_errors = cf_mapping.get("errors")
    if isinstance(raw_errors, (list, tuple)) and any(
        isinstance(err, str)
        and err.strip().lower().startswith(
            ("capital_flow:", "stock_individual_fund_flow:", "stock_sector_fund_flow_rank:")
        )
        for err in raw_errors
    ):
        return True
    raw_chain = cf_mapping.get("source_chain")
    if isinstance(raw_chain, (list, tuple)) and any(
        isinstance(step, Mapping)
        and str(step.get("provider") or "").strip() not in {"", "fundamental_pipeline"}
        for step in raw_chain
    ):
        return True
    return False


def _build_capital_flow_block(
    artifacts: PipelineAnalysisArtifacts,
) -> Optional[AnalysisContextBlock]:
    context = artifacts.fundamental_context if isinstance(artifacts.fundamental_context, dict) else None
    if not context:
        return None
    raw_overall = str(context.get("status") or "").strip().lower()

    cf_payload = context.get("capital_flow")
    cf_mapping = cf_payload if isinstance(cf_payload, Mapping) else None
    coverage = context.get("coverage") if isinstance(context.get("coverage"), Mapping) else {}
    if cf_mapping is None and "capital_flow" not in coverage:
        return None

    raw_cf_status = ""
    if cf_mapping is not None and cf_mapping.get("status") is not None:
        raw_cf_status = str(cf_mapping.get("status") or "").strip().lower()
    elif "capital_flow" in coverage:
        raw_cf_status = str(coverage.get("capital_flow") or "").strip().lower()
    if not raw_cf_status:
        return None
    if raw_overall == "failed" and not _has_independent_capital_flow_evidence(cf_mapping, raw_cf_status):
        return None

    status = _fundamental_status(raw_cf_status)
    effective_raw_status = raw_cf_status
    raw_cf_errors = (
        [
            err
            for err in (cf_mapping.get("errors") or ())
            if isinstance(err, str) and err.strip()
        ]
        if cf_mapping is not None and isinstance(cf_mapping.get("errors"), (list, tuple))
        else []
    )
    stock_cf_errors = [
        err
        for err in raw_cf_errors
        if not err.strip().lower().startswith("stock_sector_fund_flow_rank:")
    ]
    if (
        cf_mapping is not None
        and "data" in cf_mapping
        and not _has_stock_level_capital_flow(cf_mapping.get("data"))
    ):
        if status in {ContextFieldStatus.AVAILABLE, ContextFieldStatus.PARTIAL}:
            if stock_cf_errors:
                status = ContextFieldStatus.FETCH_FAILED
                effective_raw_status = "failed"
            else:
                status = ContextFieldStatus.MISSING
                effective_raw_status = "missing"
        elif status == ContextFieldStatus.FETCH_FAILED and raw_cf_errors and not stock_cf_errors:
            # Only sector_rankings errored while stock_individual_fund_flow returned empty with no error.
            status = ContextFieldStatus.MISSING
            effective_raw_status = "missing"

    source = _source_from_chain(cf_mapping.get("source_chain")) if cf_mapping is not None else None
    warnings: List[str] = []
    if (
        status == ContextFieldStatus.FETCH_FAILED
        and _has_timeout_error_marker(stock_cf_errors)
    ):
        warnings.append(_CAPITAL_FLOW_TIMEOUT_WARNING)

    if effective_raw_status == "failed":
        missing_reason = "capital_flow_failed"
    elif effective_raw_status == "not_supported":
        missing_reason = "capital_flow_not_supported"
    elif status == ContextFieldStatus.MISSING:
        missing_reason = "capital_flow_missing"
    else:
        missing_reason = None

    return AnalysisContextBlock(
        status=status,
        items={
            "status": AnalysisContextItem(
                status=status,
                value=effective_raw_status,
                source=source,
                missing_reason=missing_reason,
                warnings=list(warnings),
            )
        },
        source=source,
        warnings=warnings,
        metadata={"auxiliary": True, "quality_weighted": False},
    )


def _build_news_block(artifacts: PipelineAnalysisArtifacts) -> AnalysisContextBlock:
    content = (artifacts.news_context or "").strip()
    metadata: Dict[str, Any] = {}
    if artifacts.news_result_count is not None:
        metadata["news_result_count"] = artifacts.news_result_count

    if not content:
        return AnalysisContextBlock(
            status=ContextFieldStatus.MISSING,
            items={
                "content": AnalysisContextItem(
                    status=ContextFieldStatus.MISSING,
                    missing_reason="news_context_missing",
                )
            },
            metadata=metadata,
        )

    return AnalysisContextBlock(
        status=ContextFieldStatus.AVAILABLE,
        items={
            "content": AnalysisContextItem(
                status=ContextFieldStatus.AVAILABLE,
                value=content,
            )
        },
        metadata=metadata,
    )


def _build_portfolio_block(artifacts: PipelineAnalysisArtifacts) -> Optional[AnalysisContextBlock]:
    context = _to_dict(artifacts.portfolio_context)
    if not context:
        return None

    price_available = context.get("price_available")
    price_stale = context.get("price_stale")
    status = ContextFieldStatus.AVAILABLE
    warnings: List[str] = []
    if price_available is False:
        status = ContextFieldStatus.MISSING
        warnings.append("portfolio_price_unavailable")
    elif price_stale is True:
        status = ContextFieldStatus.STALE
        warnings.append("portfolio_price_stale")

    item_status = status if status != ContextFieldStatus.AVAILABLE else ContextFieldStatus.AVAILABLE
    exposed_keys = (
        "account_id",
        "account_name",
        "symbol",
        "market",
        "currency",
        "quantity",
        "avg_cost",
        "total_cost",
        "unrealized_pnl_base",
        "unrealized_pnl_pct",
        "price_source",
        "price_provider",
        "price_date",
        "price_stale",
        "price_available",
        "cost_method",
    )
    items = {
        key: AnalysisContextItem(status=item_status, value=context.get(key))
        for key in exposed_keys
        if key in context
    }
    if not items:
        return None

    return AnalysisContextBlock(
        status=status,
        items=items,
        source="portfolio_context",
        warnings=warnings,
        metadata={"auxiliary": True, "quality_weighted": False},
    )


def _build_data_quality(
    blocks: Dict[str, AnalysisContextBlock],
    *,
    warnings: List[str],
) -> DataQuality:
    block_scores: Dict[str, int] = {}
    weighted_sum = 0
    for key, weight in _QUALITY_BLOCK_WEIGHTS.items():
        status = _quality_block_status(blocks, key)
        score = _STATUS_SCORES.get(status, _STATUS_SCORES[ContextFieldStatus.MISSING])
        block_scores[key] = score
        weighted_sum += score * weight

    overall_score = int(round(weighted_sum / 100))
    return DataQuality(
        overall_score=overall_score,
        level=_quality_level(overall_score),
        block_scores=block_scores,
        limitations=_quality_limitations(blocks),
        warnings=warnings,
    )


def _quality_block_status(
    blocks: Dict[str, AnalysisContextBlock],
    key: str,
) -> ContextFieldStatus:
    block = blocks.get(key)
    if block is None:
        return ContextFieldStatus.MISSING
    status = block.status
    if isinstance(status, ContextFieldStatus):
        return status
    try:
        return ContextFieldStatus(str(status))
    except ValueError:
        return ContextFieldStatus.MISSING


def _quality_level(score: int) -> str:
    if score >= 85:
        return "good"
    if score >= 70:
        return "usable"
    if score >= 55:
        return "limited"
    return "poor"


def _quality_limitations(blocks: Dict[str, AnalysisContextBlock]) -> List[str]:
    limitations: List[str] = []
    for key in ("quote", "daily_bars", "technical"):
        status = _quality_block_status(blocks, key)
        if status in _CORE_LIMITATION_STATUSES:
            limitations.append(f"{key}: {status.value}")
        # Staleness takes precedence for scoring, but does not erase provenance.
        if (
            key == "quote"
            and status == ContextFieldStatus.STALE
            and _REALTIME_FALLBACK_WARNING in blocks[key].warnings
        ):
            limitations.append("quote: fallback")

    for key in ("news", "fundamentals", "chip"):
        status = _quality_block_status(blocks, key)
        if status in _AUX_LIMITATION_STATUSES:
            limitations.append(f"{key}: {status.value}")

    return limitations[:5]


def _to_dict(value: Optional[Any]) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        result = to_dict()
        if not isinstance(result, Mapping):
            raise TypeError(
                f"{type(value).__name__}.to_dict() must return a mapping"
            )
        return dict(result)
    value_dict = getattr(value, "__dict__", None)
    if isinstance(value_dict, dict):
        return dict(value_dict)
    return {}


def _source_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    enum_value = getattr(value, "value", None)
    if enum_value is not None:
        value = enum_value
    text = str(value).strip()
    return text or None


def _metadata_value(metadata: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = (metadata or {}).get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _metadata_iso_datetime_value(metadata: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = (metadata or {}).get(key)
        if value in (None, ""):
            continue
        if isinstance(value, datetime):
            return value.isoformat()
        text = str(value).strip()
        if not text:
            continue
        if "T" not in text:
            continue
        normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
        try:
            datetime.fromisoformat(normalized)
        except ValueError:
            continue
        return text
    return None


def _quote_timestamp(
    artifacts: PipelineAnalysisArtifacts,
    quote: Dict[str, Any],
) -> Optional[str]:
    return _metadata_iso_datetime_value(
        quote,
        "provider_timestamp",
        "quote_timestamp",
    ) or _metadata_iso_datetime_value(
        artifacts.metadata,
        "provider_timestamp",
        "quote_timestamp",
        "realtime_provider_timestamp",
    ) or _metadata_iso_datetime_value(
        quote,
        "fetched_at",
        "realtime_fetched_at",
    ) or _metadata_iso_datetime_value(
        artifacts.metadata,
        "fetched_at",
        "realtime_fetched_at",
    )


def _has_explicit_quote_stale_marker(
    artifacts: PipelineAnalysisArtifacts,
    quote: Dict[str, Any],
) -> bool:
    metadata = artifacts.metadata or {}
    for key in ("price_stale", "quote_stale", "is_stale"):
        if bool(metadata.get(key)) or bool(quote.get(key)):
            return True
    if bool(metadata.get("quote_stale_seconds")) or bool(
        quote.get("quote_stale_seconds")
    ):
        return True
    return False


def _quote_metadata(
    artifacts: PipelineAnalysisArtifacts,
    quote: Dict[str, Any],
) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {}
    for key in (
        "price_stale",
        "quote_stale",
        "quote_stale_seconds",
        "is_stale",
        "stale_seconds",
        "fetched_at",
        "provider_timestamp",
        "fallback_from",
    ):
        if key in {"fetched_at", "provider_timestamp"}:
            value = _metadata_iso_datetime_value(artifacts.metadata or {}, key)
            if value is None:
                value = _metadata_iso_datetime_value(quote, key)
        else:
            value = (artifacts.metadata or {}).get(key)
            if value is None:
                value = quote.get(key)
        if value is not None:
            metadata[key] = value
    return metadata


def _today_dict(enhanced_context: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    today = (enhanced_context or {}).get("today")
    return today if isinstance(today, dict) else None


def _today_metadata_value(enhanced_context: Dict[str, Any], *keys: str) -> Any:
    today = _today_dict(enhanced_context)
    if today is None:
        return None
    for key in keys:
        value = today.get(key)
        if value is not None:
            return value
    return None


def _has_explicit_intraday_overlay(enhanced_context: Dict[str, Any]) -> bool:
    today = _today_dict(enhanced_context)
    if today is None:
        return False
    if bool(today.get("is_partial_bar")) or bool(today.get("isPartialBar")):
        return True
    if bool(today.get("is_estimated")) or bool(today.get("isEstimated")):
        return True
    estimated_fields = today.get("estimated_fields") or today.get("estimatedFields")
    return bool(estimated_fields)


def _has_realtime_overlay(enhanced_context: Dict[str, Any]) -> bool:
    today = _today_dict(enhanced_context)
    if today is None:
        return False
    data_source = today.get("data_source") or today.get("dataSource")
    return isinstance(data_source, str) and data_source.startswith("realtime:")


def _realtime_overlay_source(enhanced_context: Dict[str, Any]) -> Optional[str]:
    today = _today_dict(enhanced_context)
    if today is None:
        return None
    value = today.get("data_source") or today.get("dataSource")
    return value if isinstance(value, str) and value else None


def _fundamental_status(status: str) -> ContextFieldStatus:
    if status in {"ok", "available"}:
        return ContextFieldStatus.AVAILABLE
    if status == "not_supported":
        return ContextFieldStatus.NOT_SUPPORTED
    if status == "partial":
        return ContextFieldStatus.PARTIAL
    if status == "failed":
        return ContextFieldStatus.FETCH_FAILED
    return ContextFieldStatus.MISSING


def _fundamental_payload_status(
    block_status: ContextFieldStatus,
    has_payload: bool,
) -> ContextFieldStatus:
    if has_payload:
        return block_status
    if block_status in {
        ContextFieldStatus.NOT_SUPPORTED,
        ContextFieldStatus.FETCH_FAILED,
    }:
        return block_status
    return ContextFieldStatus.MISSING


def _fundamental_payload_missing_reason(
    raw_status: str,
    has_payload: bool,
    missing_reason: str,
) -> Optional[str]:
    if raw_status == "failed":
        return _FUNDAMENTAL_FAILED_REASON
    if raw_status == "not_supported":
        return "fundamentals_not_supported"
    if has_payload:
        return None
    return missing_reason


def _source_from_chain(source_chain: Any) -> Optional[str]:
    if not isinstance(source_chain, list) or not source_chain:
        return None
    first = source_chain[0]
    if isinstance(first, dict):
        return _source_text(first.get("provider") or first.get("source"))
    return _source_text(first)


def _parse_iso_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value.strip()) >= 10:
        try:
            return date.fromisoformat(value.strip()[:10])
        except ValueError:
            return None
    return None


def _resolve_analysis_session_date(artifacts: PipelineAnalysisArtifacts) -> Optional[date]:
    phase = artifacts.phase if isinstance(artifacts.phase, Mapping) else {}
    for candidate in (
        phase.get("session_date"),
        (artifacts.base_context or {}).get("date") if isinstance(artifacts.base_context, Mapping) else None,
    ):
        parsed = _parse_iso_date(candidate)
        if parsed is not None:
            return parsed
    return None


def _extract_upcoming_dividends(
    context: Dict[str, Any],
    *,
    reference_date: Optional[date] = None,
) -> Optional[Dict[str, Any]]:
    earnings_block = context.get("earnings")
    if not isinstance(earnings_block, Mapping):
        return None
    earnings_data = (
        earnings_block.get("data")
        if isinstance(earnings_block.get("data"), Mapping)
        else earnings_block
    )
    dividend = earnings_data.get("dividend")
    if not isinstance(dividend, Mapping):
        return None

    dividend_as_of = _parse_iso_date(dividend.get("as_of"))
    realign_to_ref = (
        reference_date is not None
        and dividend_as_of is not None
        and reference_date > dividend_as_of
    )

    raw_upcoming = dividend.get("upcoming_events")
    upcoming_events: List[Dict[str, Any]] = []
    if isinstance(raw_upcoming, list):
        for item in raw_upcoming[:5]:
            if not isinstance(item, Mapping):
                continue
            cleaned_item: Dict[str, Any] = {}
            for date_key in ("event_date", "ex_dividend_date", "record_date", "announcement_date"):
                raw_date = item.get(date_key)
                if isinstance(raw_date, str) and raw_date.strip():
                    cleaned_item[date_key] = raw_date.strip()[:10]
            cash = item.get("cash_dividend_per_share")
            if (
                not isinstance(cash, bool)
                and isinstance(cash, (int, float))
                and math.isfinite(float(cash))
                and float(cash) > 0
            ):
                cleaned_item["cash_dividend_per_share"] = round(float(cash), 6)
            for days_key in ("days_until_ex_dividend", "days_until_event"):
                raw_days = item.get(days_key)
                if not isinstance(raw_days, bool) and isinstance(raw_days, int) and raw_days >= 0:
                    cleaned_item[days_key] = raw_days
            if realign_to_ref and reference_date is not None:
                ev_date = _parse_iso_date(
                    cleaned_item.get("ex_dividend_date") or cleaned_item.get("event_date")
                )
                if ev_date is None or ev_date <= reference_date:
                    continue
                ex_date = _parse_iso_date(cleaned_item.get("ex_dividend_date"))
                cleaned_item["days_until_event"] = (ev_date - reference_date).days
                if ex_date is not None and ex_date > reference_date:
                    cleaned_item["days_until_ex_dividend"] = (ex_date - reference_date).days
                else:
                    cleaned_item.pop("days_until_ex_dividend", None)
            if cleaned_item:
                upcoming_events.append(cleaned_item)

    raw_next_ex = dividend.get("next_ex_dividend_date")
    next_ex_date = (
        raw_next_ex.strip()[:10]
        if isinstance(raw_next_ex, str) and raw_next_ex.strip()
        else None
    )
    raw_days_until = dividend.get("days_until_ex_dividend")
    days_until_ex = (
        raw_days_until
        if not isinstance(raw_days_until, bool) and isinstance(raw_days_until, int) and raw_days_until >= 0
        else None
    )
    raw_next_cash = dividend.get("next_cash_dividend_per_share")
    next_cash = (
        round(float(raw_next_cash), 6)
        if not isinstance(raw_next_cash, bool)
        and isinstance(raw_next_cash, (int, float))
        and math.isfinite(float(raw_next_cash))
        and float(raw_next_cash) > 0
        else None
    )

    if realign_to_ref and reference_date is not None:
        next_ex_item = next(
            (item for item in upcoming_events if item.get("ex_dividend_date")),
            None,
        )
        if next_ex_item is not None:
            next_ex_date = next_ex_item["ex_dividend_date"]
            days_until_ex = next_ex_item.get("days_until_ex_dividend")
            next_cash = next_ex_item.get("cash_dividend_per_share", next_cash)
        elif next_ex_date is not None:
            parsed_next_ex = _parse_iso_date(next_ex_date)
            if parsed_next_ex is None or parsed_next_ex <= reference_date:
                next_ex_date = None
                days_until_ex = None
            else:
                days_until_ex = (parsed_next_ex - reference_date).days
        else:
            days_until_ex = None

    if not upcoming_events and not next_ex_date:
        return None

    summary: Dict[str, Any] = {
        "next_ex_dividend_date": next_ex_date,
        "days_until_ex_dividend": days_until_ex,
        "upcoming_events": upcoming_events,
    }
    if next_cash is not None:
        summary["next_cash_dividend_per_share"] = next_cash
    return summary


def _build_upcoming_dividend_warnings(
    upcoming_dividends: Optional[Dict[str, Any]],
) -> List[str]:
    if not upcoming_dividends:
        return []
    next_ex = upcoming_dividends.get("next_ex_dividend_date")
    days = upcoming_dividends.get("days_until_ex_dividend")
    if isinstance(next_ex, str) and next_ex:
        if isinstance(days, int) and days >= 0:
            return [f"upcoming_ex_dividend:{next_ex}(T+{days}d)"]
        return [f"upcoming_ex_dividend:{next_ex}"]
    upcoming_events = upcoming_dividends.get("upcoming_events")
    if isinstance(upcoming_events, list) and upcoming_events:
        first_date = upcoming_events[0].get("event_date")
        if isinstance(first_date, str) and first_date:
            return [f"upcoming_dividend:{first_date}"]
    return ["upcoming_dividend"]
