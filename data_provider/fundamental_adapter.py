# -*- coding: utf-8 -*-
"""
AkShare fundamental adapter (fail-open).

This adapter intentionally uses capability probing against multiple AkShare
endpoint candidates. It should never raise to caller; partial data is allowed.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

_DIVIDEND_KEYWORD_MAP: Dict[str, List[str]] = {
    "per_share": [
        "每股派息",
        "每股现金红利",
        "每股分红",
        "每股派现",
        "派现(元/股)",
        "派息(元/股)",
        "税前派息(元/股)",
        "现金分红(税前)",
    ],
    # AkShare dividend endpoints quote cash dividends per 10 shares (RMB, pre-tax):
    # - stock_fhps_detail_em: "现金分红-现金分红比例"
    # - stock_history_dividend_detail: "派息"
    # - stock_dividend_cninfo: "派息比例"
    "per_10_shares_exact": [
        "现金分红-现金分红比例",
        "派息",
        "派息比例",
        "现金分红比例",
        "每10股派息",
        "每10股派现",
        "税前派息(元/10股)",
        "10股派息",
    ],
    "plan_text": [
        "现金分红-现金分红比例描述",
        "实施方案分红说明",
        "分配方案",
        "分红方案",
        "派息方案",
        "方案说明",
        "分红说明",
        "分红送配方案",
        "预案",
    ],
    "status": ["方案进度", "进度"],
    "ex_dividend_date": ["除权除息日", "除息日", "除权日", "除权除息", "除息日期"],
    "record_date": ["股权登记日", "登记日"],
    "announce_date": ["最新公告日期", "实施方案公告日期", "公告日期", "公告日", "实施公告日", "预案公告日"],
    "report_date": ["报告期", "报告日期", "截止日期", "统计截止日期"],
}

_PLAN_TEXT_EXCLUDE_SUBSTRINGS = ("进度", "日期", "公告日", "时间", "率")
_DIVIDEND_INACTIVE_STATUS_KEYWORDS = ("未通过", "停止实施", "取消", "不分配", "终止")


def _cn_market_today() -> date:
    """Return the current calendar date in the CN market timezone (Asia/Shanghai)."""
    try:
        return datetime.now(ZoneInfo("Asia/Shanghai")).date()
    except Exception:
        return datetime.now(timezone(timedelta(hours=8))).date()


def _safe_float(value: Any) -> Optional[float]:
    """Best-effort float conversion."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _safe_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _safe_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    try:
        parsed = pd.to_datetime(value)
    except Exception:
        return None
    if pd.isna(parsed):
        return None
    try:
        return parsed.to_pydatetime()
    except Exception:
        return None


def _normalize_code(raw: Any) -> str:
    s = _safe_str(raw).upper()
    if "." in s:
        s = s.split(".", 1)[0]
    s = re.sub(r"^(SH|SZ|BJ)", "", s)
    return s


def _is_non_empty_cell(val: Any) -> bool:
    if val is None:
        return False
    try:
        if pd.isna(val):
            return False
    except (TypeError, ValueError):
        pass
    return str(val).strip().lower() not in ("", "-", "nan", "none", "nat", "<na>")


def _pick_by_keywords(
    row: pd.Series,
    keywords: List[str],
    *,
    exclude_substrings: Tuple[str, ...] = (),
    exact_only: bool = False,
) -> Optional[Any]:
    """Return first non-empty row value matching keywords in priority order.

    Exact column matches take precedence over substring matches, and keywords
    are evaluated in priority order so generic tokens never shadow specific
    schema columns (e.g. CNINFO's ``实施方案公告日期`` vs ``实施方案分红说明``).
    """
    columns = [(col, str(col)) for col in row.index]

    for keyword in keywords:
        for col, col_s in columns:
            if exclude_substrings and any(ex in col_s for ex in exclude_substrings):
                continue
            if col_s == keyword:
                val = row.get(col)
                if _is_non_empty_cell(val):
                    return val

    if exact_only:
        return None

    for keyword in keywords:
        for col, col_s in columns:
            if exclude_substrings and any(ex in col_s for ex in exclude_substrings):
                continue
            if keyword in col_s:
                val = row.get(col)
                if _is_non_empty_cell(val):
                    return val
    return None


def _parse_dividend_plan_to_per_share(plan_text: str) -> Optional[float]:
    """Parse per-share cash dividend from Chinese plan text."""
    text = _safe_str(plan_text)
    if not text:
        return None

    for pattern in (
        r"(?:每)?\s*10\s*股?[^，。；;派]*?派(?:发现金红利|发现金|发|现金红利|现金|息)?\s*([0-9]+(?:\.[0-9]+)?)\s*元",
        r"(?:每)?\s*10\s*股?[^，。；;派]*?派(?:发现金红利|发现金|发|现金红利|现金|息)?\s*([0-9]+(?:\.[0-9]+)?)(?=$|[\s(（,，;；])",
    ):
        match = re.search(pattern, text)
        if match:
            parsed = _safe_float(match.group(1))
            if parsed is not None and math.isfinite(parsed) and parsed > 0:
                return parsed / 10.0

    match_per_share = re.search(
        r"每\s*股\s*派(?:发现金红利|发现金|发|现金红利|现金|息)?\s*([0-9]+(?:\.[0-9]+)?)\s*元",
        text,
    )
    if match_per_share:
        parsed = _safe_float(match_per_share.group(1))
        if parsed is not None and math.isfinite(parsed) and parsed > 0:
            return parsed
    return None


def _extract_cash_dividend_per_share(row: pd.Series) -> Optional[float]:
    """Extract pre-tax cash dividend per share from a row."""
    status_text = _safe_str(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["status"], exact_only=True))
    if status_text and any(token in status_text for token in _DIVIDEND_INACTIVE_STATUS_KEYWORDS):
        return None

    plan_text = _safe_str(
        _pick_by_keywords(
            row,
            _DIVIDEND_KEYWORD_MAP["plan_text"],
            exclude_substrings=_PLAN_TEXT_EXCLUDE_SUBSTRINGS,
        )
    )
    # Keep pre-tax semantics; skip explicit after-tax plans unless pre-tax marker exists.
    if "税后" in plan_text and "税前" not in plan_text and "含税" not in plan_text:
        return None

    direct = _safe_float(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["per_share"]))
    if direct is not None and math.isfinite(direct) and direct > 0:
        return direct

    per_10_shares = _safe_float(
        _pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["per_10_shares_exact"], exact_only=True)
    )
    if per_10_shares is not None and math.isfinite(per_10_shares) and per_10_shares > 0:
        return per_10_shares / 10.0

    return _parse_dividend_plan_to_per_share(plan_text)


def _filter_rows_by_code(
    df: pd.DataFrame, stock_code: str, *, require_code: bool = False,
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "symbol", "ts_code"))]
    if not code_cols:
        if require_code:
            raise ValueError("Market-wide result is missing a stock code column")
        return df

    target = _normalize_code(stock_code)
    for col in code_cols:
        try:
            series = df[col].astype(str).map(_normalize_code)
            filtered = df[series == target]
            if not filtered.empty:
                return filtered
        except Exception:
            continue
    return pd.DataFrame()


def _recent_report_dates(now: Optional[datetime] = None) -> List[str]:
    """Bound report-period fallback to the two most recently completed quarters."""
    if now is None:
        today = _cn_market_today()
        now = datetime.combine(today, datetime.min.time())
    quarter_start = datetime(now.year, (now.month - 1) // 3 * 3 + 1, 1)
    dates = []
    for _ in range(2):
        end = quarter_start - timedelta(days=1)
        dates.append(end.strftime("%Y%m%d"))
        quarter_start = datetime(end.year, (end.month - 1) // 3 * 3 + 1, 1)
    return dates


def _normalize_report_date(value: Any) -> Optional[str]:
    parsed = _safe_datetime(value)
    return parsed.date().isoformat() if parsed else None


def _earnings_forecast_summary(row: pd.Series) -> str:
    """Read disclosure text by exact column, never an announcement date/rate."""
    for column in ("业绩变动", "业绩变动原因", "预告类型", "预告", "摘要"):
        value = row.get(column)
        if isinstance(value, str) and value.strip().lower() not in ("", "-", "nan", "none", "nat", "<na>"):
            return value.strip()[:200]
    return ""


def _earnings_quick_summary(row: pd.Series) -> str:
    """Summarize AkShare's numeric quick-report columns, excluding metadata."""
    fields = (
        ("营业收入-营业收入", "营业收入", "元"),
        ("营业收入-同比增长", "营收同比", "%"),
        ("净利润-净利润", "净利润", "元"),
        ("净利润-同比增长", "净利润同比", "%"),
        ("每股收益", "每股收益", "元"),
        ("净资产收益率", "净资产收益率", "%"),
    )
    parts = []
    for column, label, unit in fields:
        value = _safe_float(row.get(column))
        if value is not None and math.isfinite(value):
            parts.append(f"{label}{value:.12g}{unit}")
    return "；".join(parts)[:200]


def _build_dividend_payload(
    dividend_df: pd.DataFrame,
    stock_code: str,
    max_events: int = 5,
    *,
    reference_date: Optional[date] = None,
) -> Dict[str, Any]:
    work_df = _filter_rows_by_code(dividend_df, stock_code)
    if work_df.empty:
        return {}

    if isinstance(reference_date, datetime):
        now_date = reference_date.date()
    elif isinstance(reference_date, date):
        now_date = reference_date
    else:
        now_date = _cn_market_today()
    ttm_start_date = now_date - timedelta(days=365)
    dedupe_keys = set()
    events: List[Dict[str, Any]] = []
    upcoming_events: List[Dict[str, Any]] = []

    for _, row in work_df.iterrows():
        if not isinstance(row, pd.Series):
            continue
        ex_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["ex_dividend_date"]))
        record_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["record_date"]))
        announce_dt = _safe_datetime(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["announce_date"]))
        event_dt = ex_dt or record_dt or announce_dt
        if event_dt is None:
            continue
        event_date = event_dt.date()

        per_share = _extract_cash_dividend_per_share(row)
        if per_share is None or per_share <= 0:
            continue

        dedupe_key = (event_date.isoformat(), round(per_share, 6))
        if dedupe_key in dedupe_keys:
            continue
        dedupe_keys.add(dedupe_key)

        ex_date_obj = ex_dt.date() if ex_dt else None
        record_date_obj = record_dt.date() if record_dt else None
        announce_date_obj = announce_dt.date() if announce_dt else None

        if event_date > now_date:
            days_until_ex = (
                (ex_date_obj - now_date).days
                if ex_date_obj is not None and ex_date_obj > now_date
                else None
            )
            upcoming_events.append(
                {
                    "event_date": event_date.isoformat(),
                    "ex_dividend_date": ex_date_obj.isoformat() if ex_date_obj else None,
                    "record_date": record_date_obj.isoformat() if record_date_obj else None,
                    "announcement_date": announce_date_obj.isoformat() if announce_date_obj else None,
                    "cash_dividend_per_share": round(per_share, 6),
                    "is_pre_tax": True,
                    "days_until_ex_dividend": days_until_ex,
                    "days_until_event": (event_date - now_date).days,
                }
            )
            continue

        events.append(
            {
                "event_date": event_date.isoformat(),
                "ex_dividend_date": ex_date_obj.isoformat() if ex_date_obj else None,
                "record_date": record_date_obj.isoformat() if record_date_obj else None,
                "announcement_date": announce_date_obj.isoformat() if announce_date_obj else None,
                "cash_dividend_per_share": round(per_share, 6),
                "is_pre_tax": True,
            }
        )

    if not events and not upcoming_events:
        return {}

    events.sort(key=lambda item: item.get("event_date") or "", reverse=True)
    upcoming_events.sort(
        key=lambda item: item.get("ex_dividend_date") or item.get("event_date") or ""
    )
    ttm_events: List[Dict[str, Any]] = []
    for item in events:
        event_dt = _safe_datetime(item.get("event_date"))
        if event_dt is None:
            continue
        event_date = event_dt.date()
        if ttm_start_date <= event_date <= now_date:
            ttm_events.append(item)

    bounded_limit = max(1, max_events)
    next_ex_event = next(
        (item for item in upcoming_events if item.get("ex_dividend_date")),
        None,
    )
    next_ex_dividend_date = (
        next_ex_event["ex_dividend_date"] if next_ex_event is not None else None
    )
    days_until_ex_dividend = (
        next_ex_event["days_until_ex_dividend"] if next_ex_event is not None else None
    )

    payload: Dict[str, Any] = {
        "events": events[:bounded_limit],
        "upcoming_events": upcoming_events[:bounded_limit],
        "next_ex_dividend_date": next_ex_dividend_date,
        "days_until_ex_dividend": days_until_ex_dividend,
        "ttm_event_count": len(ttm_events),
        "ttm_cash_dividend_per_share": (
            round(sum(float(item.get("cash_dividend_per_share") or 0.0) for item in ttm_events), 6)
            if ttm_events else None
        ),
        "coverage": "cash_dividend_pre_tax",
        "as_of": now_date.isoformat(),
    }
    if upcoming_events:
        anchor_upcoming = next_ex_event or upcoming_events[0]
        payload["next_cash_dividend_per_share"] = anchor_upcoming.get("cash_dividend_per_share")
    return payload


def _extract_latest_row(df: pd.DataFrame, stock_code: str) -> Optional[pd.Series]:
    """
    Select the most relevant row for the given stock.
    """
    if df is None or df.empty:
        return None

    code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码", "ts_code", "symbol"))]
    target = _normalize_code(stock_code)
    if code_cols:
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                matched = df[series == target]
                if not matched.empty:
                    return matched.iloc[0]
            except Exception:
                continue
        return None

    # Fallback: use latest row
    return df.iloc[0]


def _financial_abstract_row(df: pd.DataFrame) -> Optional[pd.Series]:
    """Normalize Sina's metric rows and report-period columns into one row."""
    periods = [c for c in df.columns if re.fullmatch(r"\d{8}", str(c)) and _normalize_report_date(str(c))]
    if not periods:
        return None
    period = max(periods, key=str)
    metrics = df.drop_duplicates(subset=["指标"]).set_index("指标")[period]
    # Include AkShare's unit-bearing labels; exact aliases keep percentages
    # separate from amounts and preserve qualifiers such as weighted ROE.
    aliases = {
        "营业总收入": ["营业总收入", "营业收入", "营业总收入(元)"],
        "归母净利润": ["归母净利润", "归属于母公司股东的净利润", "归属净利润(元)"],
        "经营活动产生的现金流量净额": [
            "经营活动产生的现金流量净额", "经营活动产生的现金流量净额(元)", "经营现金流量净额(元)", "经营现金流量净额",
        ],
        "营业收入同比": ["营业总收入同比增长率", "营业收入同比增长率", "营业总收入同比增长(%)", "营业总收入增长率"],
        "净利润同比": ["净利润同比增长率", "归母净利润同比增长率", "归属净利润同比增长(%)", "归属母公司净利润增长率"],
        "净资产收益率": ["净资产收益率", "净资产收益率(加权)", "净资产收益率(%)", "净资产收益率(加权)(%)", "净资产收益率(ROE)"],
        "毛利率": ["销售毛利率", "毛利率", "销售毛利率(%)"],
    }
    values = {"报告期": str(period)}
    for key, names in aliases.items():
        for name in names:
            value = _safe_float(metrics.get(name))
            if value is not None and math.isfinite(value):
                values[key] = value
                break
    return pd.Series(values)


def _is_akshare_empty_payload_error(func_name: str, exc: BaseException) -> bool:
    """Return True when AkShare raises an empty-DataFrame ValueError on a 200-OK empty payload."""
    if func_name not in {"stock_individual_fund_flow", "stock_sector_fund_flow_rank"}:
        return False
    if isinstance(exc, json.JSONDecodeError) or not isinstance(exc, ValueError):
        return False
    message = str(exc)
    return "Expected axis has 0 elements" in message or "No objects to concatenate" in message


class AkshareFundamentalAdapter:
    """AkShare adapter for fundamentals, capital flow and dragon-tiger signals."""

    def _call_df_candidates(
        self,
        candidates: List[Tuple[str, Dict[str, Any]]],
        *,
        stock_code: Optional[str] = None,
        validator: Optional[Callable[[pd.DataFrame], bool]] = None,
    ) -> Tuple[Optional[pd.DataFrame], Optional[str], List[str]]:
        errors: List[str] = []
        try:
            import akshare as ak
        except Exception as exc:
            return None, None, [f"import_akshare:{type(exc).__name__}"]

        for func_name, kwargs in candidates:
            fn = getattr(ak, func_name, None)
            if fn is None:
                continue
            try:
                df = fn(**kwargs)
                if isinstance(df, pd.Series):
                    df = df.to_frame().T
                if isinstance(df, pd.DataFrame) and not df.empty and stock_code is not None:
                    # Market-wide endpoints must contain the requested stock.
                    # A nonempty table for other stocks must not stop fallback.
                    df = _filter_rows_by_code(df, stock_code, require_code=True)
                if isinstance(df, pd.DataFrame) and not df.empty:
                    if validator is None or validator(df):
                        return df, func_name, errors
            except Exception as exc:
                if _is_akshare_empty_payload_error(func_name, exc):
                    continue
                exc_name = type(exc).__name__
                exc_tag = (
                    f"TimeoutError({exc_name})"
                    if isinstance(exc, TimeoutError) and "timeout" not in exc_name.lower()
                    else exc_name
                )
                errors.append(f"{func_name}:{exc_tag}")
                continue
        return None, None, errors

    def get_fundamental_bundle(
        self,
        stock_code: str,
        *,
        reference_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """
        Return normalized fundamental blocks from AkShare with partial tolerance.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "growth": {},
            "earnings": {},
            "institution": {},
            "source_chain": [],
            "errors": [],
        }

        # Reuse the provider's market mapping after package initialization;
        # importing it at module scope would cycle through data_provider.base.
        from .akshare_fetcher import _to_sina_tx_symbol

        shareholder_symbol = _to_sina_tx_symbol(stock_code)
        stock_code = _normalize_code(stock_code)
        if isinstance(reference_date, datetime):
            market_today = reference_date.date()
        elif isinstance(reference_date, date):
            market_today = reference_date
        else:
            market_today = _cn_market_today()
        report_dates = _recent_report_dates()

        # Financial indicators
        fin_df, fin_source, fin_errors = self._call_df_candidates([
            ("stock_financial_abstract", {"symbol": stock_code}),
            ("stock_financial_analysis_indicator", {"symbol": stock_code}),
            ("stock_financial_analysis_indicator", {}),
        ])
        result["errors"].extend(fin_errors)
        if fin_df is not None:
            row = _financial_abstract_row(fin_df) if "指标" in fin_df else _extract_latest_row(fin_df, stock_code)
            if row is not None:
                revenue_yoy = _safe_float(_pick_by_keywords(row, ["营业收入同比", "营收同比", "收入同比", "同比增长"]))
                profit_yoy = _safe_float(_pick_by_keywords(row, ["净利润同比", "净利同比", "归母净利润同比"]))
                roe = _safe_float(_pick_by_keywords(row, ["净资产收益率", "ROE", "净资产收益"]))
                gross_margin = _safe_float(_pick_by_keywords(row, ["毛利率"]))
                report_date = _normalize_report_date(_pick_by_keywords(row, _DIVIDEND_KEYWORD_MAP["report_date"]))
                is_wide = "指标" in fin_df
                revenue = _safe_float(
                    row.get("营业总收入") if is_wide else _pick_by_keywords(row, ["营业总收入", "营业收入", "营收"])
                )
                net_profit_parent = _safe_float(
                    row.get("归母净利润") if is_wide else _pick_by_keywords(row, ["归母净利润", "母公司股东净利润", "净利润"])
                )
                operating_cash_flow = _safe_float(
                    _pick_by_keywords(row, ["经营活动产生的现金流量净额", "经营现金流", "经营活动现金流"])
                )
                growth_payload = {
                    "revenue_yoy": revenue_yoy,
                    "net_profit_yoy": profit_yoy,
                    "roe": roe,
                    "gross_margin": gross_margin,
                }
                financial_report_payload = {
                    "report_date": report_date,
                    "revenue": revenue,
                    "net_profit_parent": net_profit_parent,
                    "operating_cash_flow": operating_cash_flow,
                    "roe": roe,
                }
                if any(v is not None for k, v in financial_report_payload.items() if k != "report_date"):
                    result["earnings"]["financial_report"] = financial_report_payload
                if any(v is not None for v in growth_payload.values()):
                    result["growth"] = growth_payload
                if result["growth"] or result["earnings"].get("financial_report"):
                    result["source_chain"].append(f"growth:{fin_source}")

        # Earnings forecast
        forecast_df, forecast_source, forecast_errors = self._call_df_candidates([
            ("stock_yjyg_em", {"date": report_date})
            for report_date in report_dates
        ], stock_code=stock_code)
        result["errors"].extend(forecast_errors)
        if forecast_df is not None:
            row = _extract_latest_row(forecast_df, stock_code)
            if row is not None:
                summary = _earnings_forecast_summary(row)
                if summary:
                    result["earnings"]["forecast_summary"] = summary
                    result["source_chain"].append(f"earnings_forecast:{forecast_source}")

        # Earnings quick report
        quick_df, quick_source, quick_errors = self._call_df_candidates([
            ("stock_yjkb_em", {"date": report_date})
            for report_date in report_dates
        ], stock_code=stock_code)
        result["errors"].extend(quick_errors)
        if quick_df is not None:
            row = _extract_latest_row(quick_df, stock_code)
            if row is not None:
                summary = _earnings_quick_summary(row)
                if summary:
                    result["earnings"]["quick_report_summary"] = summary
                    result["source_chain"].append(f"earnings_quick:{quick_source}")

        # Dividend details (cash dividend, pre-tax); validate parsed output so a
        # non-empty but unparseable primary table falls back to secondary sources.
        dividend_payload_holder: Dict[str, Any] = {}

        def _validate_dividend_df(df: pd.DataFrame) -> bool:
            parsed = _build_dividend_payload(
                df,
                stock_code,
                max_events=5,
                reference_date=market_today,
            )
            if parsed:
                dividend_payload_holder["payload"] = parsed
                return True
            return False

        dividend_df, dividend_source, dividend_errors = self._call_df_candidates(
            [
                ("stock_fhps_detail_em", {"symbol": stock_code}),
                ("stock_history_dividend_detail", {"symbol": stock_code, "indicator": "分红", "date": ""}),
                ("stock_dividend_cninfo", {"symbol": stock_code}),
            ],
            validator=_validate_dividend_df,
        )
        result["errors"].extend(dividend_errors)
        if dividend_df is not None:
            dividend_payload = dividend_payload_holder.get("payload") or _build_dividend_payload(
                dividend_df,
                stock_code,
                max_events=5,
                reference_date=market_today,
            )
            if dividend_payload:
                result["earnings"]["dividend"] = dividend_payload
                result["source_chain"].append(f"dividend:{dividend_source}")

        # Institution / top shareholders
        inst_df, inst_source, inst_errors = self._call_df_candidates([
            ("stock_institute_hold", {
                "symbol": f"{report_date[:4]}{int(report_date[4:6]) // 3}",
            })
            for report_date in report_dates
        ], stock_code=stock_code)
        result["errors"].extend(inst_errors)
        if inst_df is not None:
            row = _extract_latest_row(inst_df, stock_code)
            if row is not None:
                inst_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "变动", "持股变化"]))
                result["institution"]["institution_holding_change"] = inst_change
                result["source_chain"].append(f"institution:{inst_source}")

        top10_df, top10_source, top10_errors = self._call_df_candidates([
            ("stock_gdfx_top_10_em", {"symbol": shareholder_symbol, "date": report_date})
            for report_date in report_dates
        ])
        result["errors"].extend(top10_errors)
        if top10_df is not None:
            row = _extract_latest_row(top10_df, stock_code)
            if row is not None:
                holder_change = _safe_float(_pick_by_keywords(row, ["增减", "变化", "持股变化", "变动"]))
                result["institution"]["top10_holder_change"] = holder_change
                result["source_chain"].append(f"top10:{top10_source}")

        has_content = bool(result["growth"] or result["earnings"] or result["institution"])
        result["status"] = "partial" if has_content else "not_supported"
        return result

    def get_capital_flow(
        self,
        stock_code: str,
        top_n: int = 5,
        *,
        _stage_sink: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Return stock + sector capital flow.
        """
        result: Dict[str, Any] = {
            "status": "partial",
            "stock_flow": {},
            "sector_rankings": {"top": [], "bottom": []},
            "source_chain": [],
            "errors": [],
        }

        from .akshare_fetcher import _to_sina_tx_symbol

        market = _to_sina_tx_symbol(stock_code)[:2]
        stock_code = _normalize_code(stock_code)
        stock_df, stock_source, stock_errors = self._call_df_candidates([
            ("stock_individual_fund_flow", {"stock": stock_code, "market": market}),
        ])
        result["errors"].extend(stock_errors)
        if stock_df is not None and "日期" in stock_df:
            dates = pd.to_datetime(stock_df["日期"], errors="coerce")
            if dates.notna().any():
                row = stock_df.loc[dates.idxmax()]
                net_inflow = _safe_float(row.get("主力净流入-净额"))
                if net_inflow is not None and math.isfinite(net_inflow):
                    result["stock_flow"] = {
                        "main_net_inflow": net_inflow,
                        "inflow_5d": None,
                        "inflow_10d": None,
                    }
                    result["source_chain"].append(f"capital_stock:{stock_source}")
        if isinstance(_stage_sink, dict):
            snapshot = (
                dict(result["stock_flow"]),
                list(stock_errors),
                list(result["source_chain"]),
            )
            sink_lock = _stage_sink.get("lock")
            if sink_lock is not None:
                with sink_lock:
                    if not _stage_sink.get("closed"):
                        _stage_sink["snapshot"] = snapshot
            elif not _stage_sink.get("closed"):
                _stage_sink["snapshot"] = snapshot

        sector_df, sector_source, sector_errors = self._call_df_candidates([
            ("stock_sector_fund_flow_rank", {}),
        ])
        result["errors"].extend(sector_errors)
        if sector_df is not None:
            name_col = next((c for c in sector_df.columns if any(k in str(c) for k in ("板块", "行业", "名称", "name"))), None)
            flow_col = "今日主力净流入-净额" if "今日主力净流入-净额" in sector_df else None
            if name_col and flow_col:
                work_df = sector_df[[name_col, flow_col]].copy()
                work_df[flow_col] = pd.to_numeric(work_df[flow_col], errors="coerce")
                work_df = work_df.loc[work_df[flow_col].between(-math.inf, math.inf, inclusive="neither")]
                top_df = work_df.nlargest(top_n, flow_col)
                bottom_df = work_df.nsmallest(top_n, flow_col)
                result["sector_rankings"] = {
                    "top": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in top_df.iterrows()],
                    "bottom": [{"name": _safe_str(r[name_col]), "net_inflow": float(r[flow_col])} for _, r in bottom_df.iterrows()],
                }
                result["source_chain"].append(f"capital_sector:{sector_source}")

        has_content = bool(result["stock_flow"] or result["sector_rankings"]["top"] or result["sector_rankings"]["bottom"])
        if not has_content and result["errors"]:
            result["status"] = "failed"
        return result

    def get_dragon_tiger_flag(self, stock_code: str, lookback_days: int = 20) -> Dict[str, Any]:
        """
        Return dragon-tiger signal in lookback window.
        """
        result: Dict[str, Any] = {
            "status": "not_supported",
            "is_on_list": False,
            "recent_count": 0,
            "latest_date": None,
            "source_chain": [],
            "errors": [],
        }

        df, source, errors = self._call_df_candidates([
            ("stock_lhb_stock_statistic_em", {}),
            ("stock_lhb_detail_em", {}),
            ("stock_lhb_jgmmtj_em", {}),
        ])
        result["errors"].extend(errors)
        if df is None:
            return result

        # Try code filter
        code_cols = [c for c in df.columns if any(k in str(c) for k in ("代码", "股票代码", "证券代码"))]
        target = _normalize_code(stock_code)
        matched = pd.DataFrame()
        for col in code_cols:
            try:
                series = df[col].astype(str).map(_normalize_code)
                cur = df[series == target]
                if not cur.empty:
                    matched = cur
                    break
            except Exception:
                continue
        if matched.empty:
            result["source_chain"].append(f"dragon_tiger:{source}")
            result["status"] = "ok" if code_cols else "partial"
            return result

        date_col = next((c for c in matched.columns if any(k in str(c) for k in ("日期", "上榜", "交易日", "time"))), None)
        parsed_dates: List[datetime] = []
        if date_col is not None:
            for val in matched[date_col].astype(str).tolist():
                try:
                    parsed_dates.append(pd.to_datetime(val).to_pydatetime())
                except Exception:
                    continue
        now = datetime.now()
        start = now - timedelta(days=max(1, lookback_days))
        recent_dates = [d for d in parsed_dates if start <= d <= now]

        result["is_on_list"] = bool(recent_dates)
        result["recent_count"] = len(recent_dates) if recent_dates else int(len(matched))
        result["latest_date"] = max(recent_dates).date().isoformat() if recent_dates else (
            max(parsed_dates).date().isoformat() if parsed_dates else None
        )
        result["status"] = "ok"
        result["source_chain"].append(f"dragon_tiger:{source}")
        return result
