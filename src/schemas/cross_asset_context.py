# -*- coding: utf-8 -*-
"""Internal CrossAssetContext schema for Issue #1910 / #2823 (cross-asset-v1).

Contract rules (from issue #1910, #2823 + maintainer comments):

- ``risk_appetite`` only gives a direction (risk_on/neutral/risk_off/unknown);
  it is NEVER a trading instruction.
- Asset groups are filled per market with whatever data is available; no group
  is mandatory.
- Every field-level datum carries ``source`` / ``as_of`` / ``stale`` / ``error``
  so degraded data can never masquerade as fresh data.
- Prompt and reports only receive the low-sensitivity summary produced by
  :meth:`CrossAssetContext.to_safe_dict`, never the raw payload.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, Optional

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from src.utils.sanitize import redact_sensitive_mapping


CROSS_ASSET_SCHEMA_VERSION = "cross-asset-v1"
_CROSS_ASSET_VERSION_ADAPTER = TypeAdapter(Literal["cross-asset-v1"])

CrossAssetRiskAppetite = Literal["risk_on", "neutral", "risk_off", "unknown"]
CrossAssetItemStatus = Literal["ok", "not_supported", "error"]
CrossAssetSeriesType = Literal["contract", "dominant", "continuous"]
CrossAssetPriceBasis = Literal["close", "settlement"]
CrossAssetTimestampBasis = Literal["provider", "scheduled_close"]
CrossAssetWindowState = Literal[
    "comparable",
    "insufficient_history",
    "missing_session",
    "rollover",
    "continuous_roll_unknown",
    "contract_unknown",
    "invalid_baseline",
    "non_finite_value",
    "stale",
    "calendar_unknown",
]

# The six asset groups of the cross-asset-v1 contract.
CROSS_ASSET_GROUPS = ("indices", "fx", "rates", "commodities", "crypto", "volatility")

_VALID_MARKETS = frozenset({"cn", "hk", "us", "jp", "kr", "tw", "au"})
_CONTRACT_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _validate_iso_date_str(value: Optional[str], *, field_name: str) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        datetime.strptime(text[:10], "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"{field_name} must be a YYYY-MM-DD date string") from exc
    return text[:10]


def _validate_contract_month_str(value: Optional[str], *, field_name: str) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not _CONTRACT_MONTH_RE.match(text):
        raise ValueError(f"{field_name} must be a YYYY-MM contract month string")
    return text


def _normalize_utc_datetime(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    return value.astimezone(timezone.utc)


def _format_utc_iso(value: Optional[datetime]) -> Optional[str]:
    if value is None:
        return None
    utc_dt = value.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class _CrossAssetModel(BaseModel):
    """Base model for the cross-asset-v1 internal contract."""

    model_config = ConfigDict(validate_assignment=True)


class CrossAssetChangeWindow(_CrossAssetModel):
    """Provenance and comparability state for a single return window (1d or 5d)."""

    start: Optional[str] = None
    end: Optional[str] = None
    state: CrossAssetWindowState
    rollover_detected: Optional[bool] = None
    start_contract_month: Optional[str] = None
    end_contract_month: Optional[str] = None

    @field_validator("start", "end")
    @classmethod
    def _dates_must_be_iso(cls, value: Optional[str], info) -> Optional[str]:
        return _validate_iso_date_str(value, field_name=info.field_name)

    @field_validator("start_contract_month", "end_contract_month")
    @classmethod
    def _contract_months_must_be_ym(cls, value: Optional[str], info) -> Optional[str]:
        return _validate_contract_month_str(value, field_name=info.field_name)

    @model_validator(mode="after")
    def _check_window_order(self) -> "CrossAssetChangeWindow":
        if self.start is not None and self.end is not None and self.start >= self.end:
            raise ValueError("window start must be strictly earlier than window end")
        return self

    def to_safe_dict(self) -> Dict[str, Any]:
        return {
            "start": self.start,
            "end": self.end,
            "state": self.state,
            "rollover_detected": self.rollover_detected,
            "start_contract_month": self.start_contract_month,
            "end_contract_month": self.end_contract_month,
        }


class CrossAssetItem(_CrossAssetModel):
    """Field-level cross-asset datum with mandatory quality quadruple.

    ``source`` / ``as_of`` / ``stale`` / ``error`` exist on every item so a
    degraded datum is always explicitly labelled (issue hard requirement).
    Optional commodity/futures metadata fields default to ``None`` so legacy
    snapshots and non-commodity items remain 100% backward compatible.
    """

    status: CrossAssetItemStatus = "not_supported"
    value: Optional[float] = None
    change_pct: Optional[float] = None
    name: Optional[str] = None
    source: Optional[str] = None
    as_of: Optional[str] = None
    stale: bool = False
    error: Optional[str] = None

    # Additive commodity/futures & timestamp metadata (Issue #2823)
    change_5d_pct: Optional[float] = None
    symbol: Optional[str] = None
    exchange: Optional[str] = None
    series_type: Optional[CrossAssetSeriesType] = None
    contract_month: Optional[str] = None
    currency: Optional[str] = None
    quote_unit: Optional[str] = None
    price_basis: Optional[CrossAssetPriceBasis] = None
    is_proxy: Optional[bool] = None
    proxy_reason: Optional[str] = None
    as_of_timestamp: Optional[AwareDatetime] = None
    timestamp_basis: Optional[CrossAssetTimestampBasis] = None
    window_1d: Optional[CrossAssetChangeWindow] = None
    window_5d: Optional[CrossAssetChangeWindow] = None
    limitations: Optional[List[str]] = None

    @field_validator("as_of")
    @classmethod
    def _as_of_must_be_date_string(cls, value: Optional[str]) -> Optional[str]:
        return _validate_iso_date_str(value, field_name="as_of")

    @field_validator("contract_month")
    @classmethod
    def _contract_month_must_be_ym(cls, value: Optional[str]) -> Optional[str]:
        return _validate_contract_month_str(value, field_name="contract_month")

    @field_validator("as_of_timestamp")
    @classmethod
    def _as_of_timestamp_to_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        return _normalize_utc_datetime(value)


class SectorLink(_CrossAssetModel):
    """Why this analysis should watch a given external asset."""

    asset: str
    asset_name: Optional[str] = None
    group: str
    link_reason: str = ""

    @field_validator("group")
    @classmethod
    def _group_must_be_known(cls, value: str) -> str:
        if value not in CROSS_ASSET_GROUPS:
            raise ValueError(f"group must be one of {CROSS_ASSET_GROUPS}")
        return value


class CrossAssetGroupQuality(_CrossAssetModel):
    """Per-group quality summary (source/as_of/stale/error quadruple)."""

    source: Optional[str] = None
    as_of: Optional[str] = None
    stale: bool = False
    error: Optional[str] = None
    item_count: int = 0
    ok_count: int = 0


class CrossAssetDataQuality(_CrossAssetModel):
    """Low-sensitivity data quality summary for a CrossAssetContext."""

    indices: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    fx: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    rates: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    commodities: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    crypto: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    volatility: CrossAssetGroupQuality = Field(default_factory=CrossAssetGroupQuality)
    limitations: List[str] = Field(default_factory=list)


class CrossAssetContext(_CrossAssetModel):
    """Versioned cross-asset background envelope (cross-asset-v1)."""

    market: str
    trade_date: str
    schema_version: Literal["cross-asset-v1"] = CROSS_ASSET_SCHEMA_VERSION
    risk_appetite: CrossAssetRiskAppetite = "unknown"
    indices: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    fx: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    rates: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    commodities: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    crypto: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    volatility: Dict[str, CrossAssetItem] = Field(default_factory=dict)
    sector_links: List[SectorLink] = Field(default_factory=list)
    impact_summary: str = ""
    risk_tags: List[str] = Field(default_factory=list)
    data_quality: CrossAssetDataQuality = Field(default_factory=CrossAssetDataQuality)
    cutoff_at: Optional[AwareDatetime] = None
    generated_at: Optional[datetime] = None

    @field_validator("market")
    @classmethod
    def _market_must_be_known(cls, value: str) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in _VALID_MARKETS:
            raise ValueError(f"market must be one of {sorted(_VALID_MARKETS)}")
        return normalized

    @field_validator("trade_date")
    @classmethod
    def _trade_date_must_be_date_string(cls, value: str) -> str:
        validated = _validate_iso_date_str(value, field_name="trade_date")
        if not validated:
            raise ValueError("trade_date must be a YYYY-MM-DD date string")
        return validated

    @field_validator("cutoff_at")
    @classmethod
    def _cutoff_at_to_utc(cls, value: Optional[datetime]) -> Optional[datetime]:
        return _normalize_utc_datetime(value)

    @staticmethod
    def _project_safe_item(group: str, item: CrossAssetItem) -> Dict[str, Any]:
        projected: Dict[str, Any] = {
            "status": item.status,
            "value": item.value,
            "change_pct": item.change_pct,
            "source": item.source,
            "as_of": item.as_of,
            "stale": item.stale,
            "error": item.error,
        }
        if group != "commodities":
            return projected

        projected.update(
            {
                "change_5d_pct": item.change_5d_pct,
                "symbol": item.symbol,
                "exchange": item.exchange,
                "series_type": item.series_type,
                "contract_month": item.contract_month,
                "currency": item.currency,
                "quote_unit": item.quote_unit,
                "price_basis": item.price_basis,
                "is_proxy": item.is_proxy,
                "proxy_reason": item.proxy_reason,
                "as_of_timestamp": _format_utc_iso(item.as_of_timestamp),
                "timestamp_basis": item.timestamp_basis,
                "window_1d": item.window_1d.to_safe_dict() if item.window_1d is not None else None,
                "window_5d": item.window_5d.to_safe_dict() if item.window_5d is not None else None,
                "limitations": list(item.limitations) if item.limitations is not None else [],
            }
        )
        return projected

    def to_safe_dict(self) -> Dict[str, Any]:
        """Return the low-sensitivity whitelist dict injected into prompts.

        Per contract: no raw payload, no ``name``/``generated_at``; non-commodity
        groups strictly expose the 7 core fields, while ``commodities`` appends
        only explicitly whitelisted instrument, timestamp, and window fields.
        """

        payload: Dict[str, Any] = {
            "schema_version": self.schema_version,
            "market": self.market,
            "trade_date": self.trade_date,
            "risk_appetite": self.risk_appetite,
            "impact_summary": self.impact_summary,
            "risk_tags": list(self.risk_tags),
            "sector_links": [
                {
                    "asset": link.asset,
                    "asset_name": link.asset_name,
                    "group": link.group,
                    "link_reason": link.link_reason,
                }
                for link in self.sector_links
            ],
            "data_quality": redact_sensitive_mapping(
                self.data_quality.model_dump(mode="json")
            ),
        }
        if self.cutoff_at is not None:
            payload["cutoff_at"] = _format_utc_iso(self.cutoff_at)
        for group in CROSS_ASSET_GROUPS:
            items = getattr(self, group) or {}
            payload[group] = {
                key: self._project_safe_item(group, item)
                for key, item in items.items()
            }
        return payload

    def model_copy(
        self,
        *,
        update: Optional[Mapping[str, Any]] = None,
        deep: bool = False,
    ) -> "CrossAssetContext":
        """Copy the context without bypassing the fixed contract fields."""

        if update is not None and "schema_version" in update:
            _CROSS_ASSET_VERSION_ADAPTER.validate_python(update["schema_version"])
        return super().model_copy(update=update, deep=deep)


def now_utc() -> datetime:
    """Current UTC timestamp (kept here so callers share one clock source)."""

    return datetime.now(timezone.utc)
