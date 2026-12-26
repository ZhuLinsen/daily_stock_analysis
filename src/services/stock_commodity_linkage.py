# -*- coding: utf-8 -*-
"""Per-stock commodity role and business-linkage resolver (Issue #2824).

Design rules:
- Treats the market-level ``CrossAssetContext`` snapshot as strictly READ-ONLY
  and builds a fresh per-stock ``sector_links`` list without mutating shared
  ``(market, trade_date, cutoff)`` cache entries.
- Identifies company role from traceable business disclosures / segment
  breakdowns first, then explicitly maintained curated profiles (with source
  and date), and falls back to whitelisted commodity industry labels as
  ``industry_only`` (never inferring directional benefit from a coarse label).
- Separates Market Facts, Company Linkage, and Open Questions / Counter-evidence,
  flags assumptions that conflict with prior technical trends without
  mechanically overriding ratings or actions, and sanitizes all external text.
"""

from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from src.report_language import normalize_report_language
from src.stock_analyzer import (
    INSUFFICIENT_DATA_RISK_FACTOR,
    _TREND_ALL_SCHEMA_FIELDS,
    is_trend_result_populated,
)
from src.utils.sanitize import sanitize_decision_signal_text
from src.schemas.cross_asset_context import (
    CommodityEvidenceTier,
    CommodityLinkExposure,
    CommodityLinkRole,
    CommodityPriceState,
    CommodityPrimaryWindow,
    CrossAssetChangeWindow,
    CrossAssetContext,
    CrossAssetItem,
    SectorLink,
)

logger = logging.getLogger(__name__)

SUPPORTED_COMMODITIES: Tuple[str, ...] = ("COPPER", "GOLD", "SILVER", "CRUDE_OIL")
_MAX_LINKS_PER_STOCK = 3
_MAX_TEXT_LEN = 520
_MAX_SOURCE_LEN = 64

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\x85\u2028\u2029]+")
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_AUTOLINK_RE = re.compile(r"<(?:https?|ftp|javascript|data|mailto):[^>]*>", re.IGNORECASE)
_RAW_URL_RE = re.compile(r"https?://[^\s,;)\]}\"'<>]+", re.IGNORECASE)
_PROTO_REL_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_:])//[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?:/[^\s,;)\]}\"'<>]*)?"
)
_SENSITIVE_KEY_PREFIX_RE = re.compile(
    r"""(?i)\b(?:api[_-]?key|apikey|api[_-]?token|auth[_-]?token|access[_-]?token|refresh[_-]?token|"""
    r"""session[_-]?token|license[_-]?key|private[_-]?key|secret[_-]?key|read[_-]?key|readkey|client[_-]?secret|"""
    r"""token|secret|password|passwd|pwd|authorization|proxy[_-]?authorization|cookie|set[_-]?cookie|"""
    r"""send[_-]?key|sendkey|webhook[_-]?url|webhook)\b(?:\\{0,16}["'`])?\s*[:=]\s*"""
)
_UNQUOTED_SENSITIVE_VAL_RE = re.compile(
    r"""(?i)(?:\\{0,16}["'`])?(?:(?:Bearer|Basic|Token|Digest)\s+)?[^\s,;}{\]]+"""
)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COMPACT_TZ_OFFSET_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_SENTINELS = (
    "BEGIN_UNTRUSTED_CROSS_ASSET_SUMMARY",
    "END_UNTRUSTED_CROSS_ASSET_SUMMARY",
)
_MARKET_TIMEZONES: Dict[str, str] = {
    "cn": "Asia/Shanghai",
    "hk": "Asia/Shanghai",
    "tw": "Asia/Taipei",
    "jp": "Asia/Tokyo",
    "kr": "Asia/Seoul",
    "us": "America/New_York",
    "au": "Australia/Sydney",
}
_PRICE_BASIS_ZH: Dict[str, str] = {"close": "收盘", "settlement": "结算"}
_PRICE_BASIS_EN: Dict[str, str] = {"close": "close", "settlement": "settle"}

_TREND_STATUS_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "强势多头": {"zh": "强势多头", "en": "Strong Bull"},
    "strong_bull": {"zh": "强势多头", "en": "Strong Bull"},
    "多头排列": {"zh": "多头排列", "en": "Bullish Alignment"},
    "bull": {"zh": "多头排列", "en": "Bullish Alignment"},
    "弱势多头": {"zh": "弱势多头", "en": "Weak Bull"},
    "weak_bull": {"zh": "弱势多头", "en": "Weak Bull"},
    "盘整": {"zh": "盘整", "en": "Consolidation"},
    "consolidation": {"zh": "盘整", "en": "Consolidation"},
    "弱势空头": {"zh": "弱势空头", "en": "Weak Bear"},
    "weak_bear": {"zh": "弱势空头", "en": "Weak Bear"},
    "空头排列": {"zh": "空头排列", "en": "Bearish Alignment"},
    "bear": {"zh": "空头排列", "en": "Bearish Alignment"},
    "强势空头": {"zh": "强势空头", "en": "Strong Bear"},
    "strong_bear": {"zh": "强势空头", "en": "Strong Bear"},
}
_BUY_SIGNAL_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "强烈买入": {"zh": "强烈买入", "en": "Strong Buy"},
    "strong_buy": {"zh": "强烈买入", "en": "Strong Buy"},
    "买入": {"zh": "买入", "en": "Buy"},
    "buy": {"zh": "买入", "en": "Buy"},
    "持有": {"zh": "持有", "en": "Hold"},
    "hold": {"zh": "持有", "en": "Hold"},
    "观望": {"zh": "观望", "en": "Watch"},
    "wait": {"zh": "观望", "en": "Watch"},
    "watch": {"zh": "观望", "en": "Watch"},
    "减仓": {"zh": "减仓", "en": "Reduce"},
    "reduce": {"zh": "减仓", "en": "Reduce"},
    "卖出": {"zh": "卖出", "en": "Sell"},
    "sell": {"zh": "卖出", "en": "Sell"},
    "强烈卖出": {"zh": "强烈卖出", "en": "Strong Sell"},
    "strong_sell": {"zh": "强烈卖出", "en": "Strong Sell"},
}
_ROLE_TIEBREAK_ORDER: Tuple[CommodityLinkRole, ...] = (
    "integrated_producer_processor",
    "upstream_miner",
    "upstream_producer",
    "midstream_smelter",
    "midstream_refiner",
    "downstream_cable_fabricator",
    "downstream_processor",
    "downstream_consumer",
    "industry_only",
)

_COMMODITY_NAMES_ZH: Dict[str, str] = {
    "COPPER": "铜",
    "GOLD": "黄金",
    "SILVER": "白银",
    "CRUDE_OIL": "WTI原油",
}
_COMMODITY_NAMES_EN: Dict[str, str] = {
    "COPPER": "Copper",
    "GOLD": "Gold",
    "SILVER": "Silver",
    "CRUDE_OIL": "WTI Crude Oil",
}
_COMMODITY_DECIMALS: Dict[str, int] = {
    "COPPER": 4,
    "GOLD": 2,
    "SILVER": 3,
    "CRUDE_OIL": 2,
}
_UNIT_LABELS: Dict[str, str] = {
    "lb": "lb",
    "troy_oz": "oz",
    "bbl": "bbl",
    "ton": "ton",
    "gram": "g",
}

_VALID_ROLES = frozenset(
    {
        "upstream_miner",
        "upstream_producer",
        "midstream_smelter",
        "midstream_refiner",
        "downstream_cable_fabricator",
        "downstream_processor",
        "downstream_consumer",
        "integrated_producer_processor",
        "industry_only",
    }
)
_VALID_EXPOSURES = frozenset(
    {
        "revenue_dominant",
        "processing_spread",
        "cost_dominant",
        "mixed_integrated",
        "undetermined",
    }
)
_VALID_TIERS = frozenset({"business_disclosure", "curated_mapping", "industry_label"})
_VALID_PRICE_STATES = frozenset({"up", "down", "flat", "non_comparable", "missing"})
_VALID_WINDOWS = frozenset({"5d", "1d", "none"})

_ROLE_DEFAULT_EXPOSURE: Dict[CommodityLinkRole, CommodityLinkExposure] = {
    "upstream_miner": "revenue_dominant",
    "upstream_producer": "revenue_dominant",
    "midstream_smelter": "processing_spread",
    "midstream_refiner": "processing_spread",
    "downstream_cable_fabricator": "cost_dominant",
    "downstream_processor": "cost_dominant",
    "downstream_consumer": "cost_dominant",
    "integrated_producer_processor": "mixed_integrated",
    "industry_only": "undetermined",
}


@dataclass(frozen=True)
class _ResolvedCandidate:
    asset: str
    role: CommodityLinkRole
    evidence_tier: CommodityEvidenceTier
    evidence_source: str
    evidence_date: Optional[str]
    basis_note_zh: str
    basis_note_en: str
    weight: float = 1.0
    diversified: bool = False
    hedging_disclosed: bool = False
    pricing_cycle_disclosed: bool = False
    traceable: bool = True
    unverified_provenance: bool = False
    conflicting_roles: bool = False
    matched_stages: Tuple[str, ...] = ()


@dataclass(frozen=True)
class _EvaluatedCommodityFact:
    price_state: CommodityPriceState
    primary_window: CommodityPrimaryWindow
    window_start: Optional[str]
    window_end: Optional[str]
    effective_pct: Optional[float]
    market_fact: str
    limitations: Tuple[str, ...]


@dataclass(frozen=True)
class _CuratedCommoditySpec:
    asset: str
    role: CommodityLinkRole
    basis_zh: str
    basis_en: str
    weight: float = 1.0


@dataclass(frozen=True)
class _CuratedCompanyProfile:
    specs: Tuple[_CuratedCommoditySpec, ...]
    evidence_source: str
    evidence_date: str
    published_date: str = "2026-04-30"
    published_at: Optional[str] = None
    diversified: bool = False


# ---------------------------------------------------------------------------
# Curated profiles: traceable annual-report disclosures with source and date.
# Keyed strictly by (market, canonical_code) to prevent cross-market collisions.
# ---------------------------------------------------------------------------
CURATED_STOCK_COMMODITY_PROFILES: Dict[Tuple[str, str], _CuratedCompanyProfile] = {
    # --- Copper chain: upstream miners ---
    ("cn", "601899"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产铜采选与销售为核心营收与毛利来源之一（铜金多元化矿企）",
                basis_en="Annual report segment disclosure: mined copper production and sales are a primary revenue/profit driver (diversified copper-gold miner)",
                weight=0.55,
            ),
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产金采选与销售为并列核心盈利板块（铜金多元化矿企）",
                basis_en="Annual report segment disclosure: mined gold production and sales are a co-primary earnings segment (diversified copper-gold miner)",
                weight=0.38,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "02899"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产铜采选与销售为核心盈利来源之一（铜金多元化矿企）",
                basis_en="Annual report segment disclosure: mined copper production and sales are a primary profit driver (diversified copper-gold miner)",
                weight=0.55,
            ),
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产金采选与销售为并列核心盈利板块（铜金多元化矿企）",
                basis_en="Annual report segment disclosure: mined gold production and sales are a co-primary profit driver",
                weight=0.38,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "601168"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：玉龙铜矿等自产铜精矿采选为核心利润来源，兼营铅锌等多金属",
                basis_en="Annual report segment disclosure: self-mined copper concentrate is the core profit contributor alongside polymetallic mining",
                weight=0.65,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "603993"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：刚果(金)TFM/KFM铜钴矿自产铜销售为核心收入来源，兼有钴钼钨及贸易业务",
                basis_en="Annual report segment disclosure: mined copper from TFM/KFM operations is a core earnings driver alongside cobalt, molybdenum, and trading",
                weight=0.60,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "03993"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：自产矿产铜为核心盈利板块，兼有钴钼钨及金属贸易业务",
                basis_en="Annual report segment disclosure: mined copper is a core profit driver alongside cobalt, molybdenum, and metal trading",
                weight=0.60,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "01208"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：Las Bambas等海外铜矿采选销售为核心主业",
                basis_en="Annual report segment disclosure: upstream copper mining (Las Bambas and peers) is the primary revenue driver",
                weight=0.80,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("us", "FCX"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="10-K分部披露：铜矿开采与精炼铜销售占核心营收，伴生矿产金业务",
                basis_en="10-K segment disclosure: mined copper sales represent core revenue alongside Grasberg mined gold by-product",
                weight=0.75,
            ),
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="10-K分部披露：伴生矿产金销售构成重要副产品收入",
                basis_en="10-K segment disclosure: mined gold sales contribute meaningful co-product revenue",
                weight=0.20,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-13",
        published_at="2026-02-13T14:44:37-05:00",
        diversified=True,
    ),
    ("us", "SCCO"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="10-K分部披露：秘鲁与墨西哥自产铜矿采选与销售为核心主业",
                basis_en="10-K segment disclosure: upstream copper mining and sales are the dominant revenue source",
                weight=0.82,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
    # --- Copper chain: midstream smelters / integrated ---
    ("cn", "000878"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="midstream_smelter",
                basis_zh="年报主营披露：阴极铜冶炼加工为主（外购铜精矿占比高，盈利受TC/RC加工费与硫酸副产品影响显著）",
                basis_en="Annual report segment disclosure: copper cathode smelting dominates revenue; margins depend primarily on TC/RC charges and sulfuric-acid by-products",
                weight=0.85,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "000630"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="midstream_smelter",
                basis_zh="年报主营披露：大规模阴极铜冶炼与铜材加工，兼有部分自产铜矿（需同时核对TC/RC加工费与矿山自给率）",
                basis_en="Annual report segment disclosure: large-scale copper smelting and fabrication with partial self-mined ore; depends on TC/RC spreads and concentrate self-sufficiency",
                weight=0.82,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "600362"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="integrated_producer_processor",
                basis_zh="年报主营披露：涵盖自有铜矿采选及大规模外购铜精矿冶炼与铜加工，兼产伴生黄金",
                basis_en="Annual report segment disclosure: integrated self-mined copper plus large custom smelting/refining and copper rod processing, with by-product gold",
                weight=0.78,
            ),
            _CuratedCommoditySpec(
                asset="GOLD",
                role="midstream_smelter",
                basis_zh="年报主营披露：冶炼伴生及外购原料提炼黄金占一定营收比重",
                basis_en="Annual report segment disclosure: by-product and custom-refined gold contributes secondary revenue",
                weight=0.16,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "00358"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="integrated_producer_processor",
                basis_zh="年报主营披露：自有铜矿采选与大规模阴极铜冶炼加工并存，盈利受自产矿售价与TC/RC加工费双重传导",
                basis_en="Annual report segment disclosure: integrated copper mining and large-scale custom smelting/processing exposed to both realized price and TC/RC spreads",
                weight=0.78,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    # --- Copper chain: downstream cable / wire / foil fabricators ---
    ("cn", "603606"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：海底电缆与陆缆系统制造，采购电解铜/铜杆作为核心导体原材料",
                basis_en="Annual report segment disclosure: submarine and land power cable manufacturer procuring copper as core conductor raw material",
                weight=0.90,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "600973"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：电线电缆与裸导体制造，电解铜采购占营业成本比重高",
                basis_en="Annual report segment disclosure: wire, power cable, and bare conductor manufacturer with copper procurement as the dominant input cost",
                weight=0.90,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "600869"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：智能缆网（电线电缆）为主要营收板块并采购大量铜材，兼营锂电与智慧机场业务",
                basis_en="Annual report segment disclosure: power cable manufacturing is the primary segment procuring copper, alongside battery and airport engineering",
                weight=0.72,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "600577"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：铜基电磁线（漆包线）制造，采用“铜价+加工费”模式为主，采购电解铜为主要原料",
                basis_en="Annual report segment disclosure: copper magnet-wire manufacturer procuring copper cathode primarily under copper-plus-processing-fee pricing",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "002276"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：电力电缆核心制造板块采购铜材作为主要导体原料，兼营高分子材料与充电业务",
                basis_en="Annual report segment disclosure: power cable manufacturing procures copper conductor material, alongside polymer materials and EV charging",
                weight=0.70,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "688388"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="COPPER",
                role="downstream_cable_fabricator",
                basis_zh="年报主营披露：电解铜箔研发制造，采购阴极铜/铜线并收取铜箔加工费",
                basis_en="Annual report segment disclosure: electrolytic copper foil manufacturer procuring copper cathode under copper-plus-conversion-fee pricing",
                weight=0.90,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    # --- Gold & Silver chains ---
    ("cn", "600547"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报主营披露：自产黄金矿山采选为核心利润来源，兼有外购合质金精炼业务",
                basis_en="Annual report segment disclosure: self-mined gold production drives core earnings alongside custom bullion refining",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("hk", "01787"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报主营披露：黄金矿山采选为核心盈利来源",
                basis_en="Annual report segment disclosure: upstream gold mining is the core profit driver",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "600489"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产金采选与冶炼为核心业务，伴生矿产铜业务",
                basis_en="Annual report segment disclosure: mined gold production and refining are core operations alongside mined copper",
                weight=0.72,
            ),
            _CuratedCommoditySpec(
                asset="COPPER",
                role="upstream_miner",
                basis_zh="年报主营披露：矿产铜与阴极铜为重要并行盈利品种",
                basis_en="Annual report segment disclosure: mined and refined copper is a meaningful secondary profit contributor",
                weight=0.25,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("us", "NEM"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="10-K分部披露：全球金矿采选为核心主业，伴生铜银等副产品",
                basis_en="10-K segment disclosure: global gold mining is the dominant earnings driver with copper/silver co-products",
                weight=0.85,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=True,
    ),
    ("us", "AEM"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报分部披露：自产金矿采选销售占绝对主营比重",
                basis_en="Annual report segment disclosure: upstream mined gold sales represent the vast majority of revenue",
                weight=0.92,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
    ("cn", "000603"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="SILVER",
                role="upstream_miner",
                basis_zh="年报主营披露：含银铅锌多金属矿采选为核心业务，白银贡献主要贵金属弹性",
                basis_en="Annual report segment disclosure: silver-rich polymetallic mining is the core business",
                weight=0.72,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("us", "PAAS"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="SILVER",
                role="upstream_miner",
                basis_zh="年报分部披露：白银与黄金矿山采选为核心主业",
                basis_en="Annual report segment disclosure: upstream silver and gold mining operations",
                weight=0.55,
            ),
            _CuratedCommoditySpec(
                asset="GOLD",
                role="upstream_miner",
                basis_zh="年报分部披露：矿产金与白银并列贡献核心矿山营收",
                basis_en="Annual report segment disclosure: mined gold co-drives segment revenue alongside silver",
                weight=0.45,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=True,
    ),
    ("cn", "600612"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="downstream_processor",
                basis_zh="年报主营披露：黄金珠宝首饰加工批发零售，采购黄金原料并受存货周转、黄金租赁与终端克重需求传导",
                basis_en="Annual report segment disclosure: gold jewelry fabrication and wholesale/retail exposed to bullion procurement, leasing hedges, and consumer demand elasticity",
                weight=0.85,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("hk", "01929"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="GOLD",
                role="downstream_processor",
                basis_zh="2025财年年报（截至2025-03-31）主营披露：黄金首饰及珠宝零售加工，受金价波动对毛利、黄金借贷对冲损益与消费需求双重影响",
                basis_en="FY2025 annual report (fiscal year ended 2025-03-31) segment disclosure: gold jewelry retail and manufacturing exposed to gold inventory pricing, gold-loan hedging P&L, and retail demand",
                weight=0.82,
            ),
        ),
        evidence_source="curated_fy2025_annual_report",
        evidence_date="2025-03-31",
        published_date="2025-06-13",
        diversified=False,
    ),
    ("cn", "300842"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="SILVER",
                role="downstream_processor",
                basis_zh="年报主营披露：光伏导电银浆研发制造，银粉原料成本占比较高，采用银点价加加工费模式为主",
                basis_en="Annual report segment disclosure: photovoltaic conductive silver paste manufacturer where silver powder dominates raw-material cost",
                weight=0.90,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    # --- Crude Oil chain ---
    ("cn", "600938"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="upstream_producer",
                basis_zh="年报主营披露：海洋原油与天然气勘探开发生产，原油销售收入直接受国际油价传导",
                basis_en="Annual report segment disclosure: offshore crude oil and natural gas E&P with revenue directly linked to international oil benchmarks",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("hk", "00883"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="upstream_producer",
                basis_zh="年报主营披露：纯上游油气勘探开发生产企业，原油实现售价为核心盈利变量",
                basis_en="Annual report segment disclosure: upstream oil and gas E&P producer where realized crude oil price drives earnings",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "601857"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="integrated_producer_processor",
                basis_zh="年报主营披露：油气勘探开发、炼油化工与天然气销售一体化经营，上游受益高油价但炼化端受原料成本对冲",
                basis_en="Annual report segment disclosure: integrated upstream oil/gas E&P, refining/chemicals, and natural gas marketing with internal upstream-refining offset",
                weight=0.80,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "00857"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="integrated_producer_processor",
                basis_zh="年报主营披露：上游油气开采与中下游炼化销售一体化，需综合评估上游实现油价与炼化裂解价差",
                basis_en="Annual report segment disclosure: integrated E&P, refining, and gas business requiring joint review of upstream oil realization and refining spreads",
                weight=0.80,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "600028"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="年报主营披露：炼油、成品油销售与化工占比高，外购原油加工比例大，兼有上游勘探开发业务",
                basis_en="Annual report segment disclosure: refining, marketing, and petrochemicals dominate external crude processing alongside partial upstream E&P",
                weight=0.82,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("hk", "00386"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="年报主营披露：炼油化工与成品油分销为主并兼有上游油气开采，核心核对裂解价差与原油库存周期",
                basis_en="Annual report segment disclosure: refining and chemical processing dominate with partial upstream E&P; crack spreads and crude inventory lag are decisive",
                weight=0.82,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("cn", "002493"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="年报主营披露：民营大炼化（采购原油加工芳烃、烯烃及成品油），盈利取决于产品裂解价差与在途原油库存损益",
                basis_en="Annual report segment disclosure: large refining-petrochemical complex procuring crude oil; profitability depends on chemical/fuel crack spreads and inventory lag",
                weight=0.90,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "600346"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="年报主营披露：炼化一体化加工进口原油生产PX、PTA与聚酯化工品，受原油采购成本与化工价差双重传导",
                basis_en="Annual report segment disclosure: integrated refining and polyester chemical complex processing imported crude oil",
                weight=0.88,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=True,
    ),
    ("us", "XOM"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="integrated_producer_processor",
                basis_zh="10-K分部披露：全球上游油气开采与下游炼油化工一体化经营",
                basis_en="10-K segment disclosure: integrated global upstream oil/gas production and downstream refining/chemicals",
                weight=0.85,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=True,
    ),
    ("us", "COP"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="upstream_producer",
                basis_zh="10-K分部披露：纯上游原油与天然气勘探生产企业",
                basis_en="10-K segment disclosure: pure-play upstream crude oil and natural gas E&P producer",
                weight=0.90,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
    ("us", "VLO"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="10-K分部披露：独立炼油企业，采购原油生产汽柴油及航煤，核心驱动为3-2-1裂解价差",
                basis_en="10-K segment disclosure: independent petroleum refiner procuring crude feedstock; earnings driven by refining crack spreads",
                weight=0.92,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
    ("us", "MPC"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="midstream_refiner",
                basis_zh="10-K分部披露：原油炼制与成品油管输分销为主业，核心关注裂解价差与重质原油贴水",
                basis_en="10-K segment disclosure: crude oil refining and midstream logistics driven by crack spreads and crude differentials",
                weight=0.90,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
    ("cn", "601111"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="downstream_consumer",
                basis_zh="年报成本披露：航空客货运主业中航油为最大单项营业成本，受原油及航煤裂解价差与燃油附加费传导",
                basis_en="Annual report cost disclosure: jet fuel is the largest operating cost item in airline operations, affected by crude prices and fuel surcharges",
                weight=0.85,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("cn", "600029"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="downstream_consumer",
                basis_zh="年报成本披露：航空运输主业中航油成本占比较高，受国际油价与燃油附加费政策影响",
                basis_en="Annual report cost disclosure: jet fuel procurement represents a major operating expense exposed to crude oil swings",
                weight=0.85,
            ),
        ),
        evidence_source="curated_annual_report_2025",
        evidence_date="2025-12-31",
        diversified=False,
    ),
    ("us", "DAL"): _CuratedCompanyProfile(
        specs=(
            _CuratedCommoditySpec(
                asset="CRUDE_OIL",
                role="downstream_consumer",
                basis_zh="10-K成本披露：航空运输主业以航煤为关键营业成本（且旗下炼厂仅部分对冲航煤裂解价差）",
                basis_en="10-K cost disclosure: airline operations carry significant jet-fuel cost exposure partially hedged by refinery crack-spread operations",
                weight=0.85,
            ),
        ),
        evidence_source="curated_10k_2025",
        evidence_date="2025-12-31",
        published_date="2026-02-28",
        diversified=False,
    ),
}


# ---------------------------------------------------------------------------
# Strict coarse industry whitelist (Tier 3 -> always role="industry_only"!)
# Excludes broad labels ("有色金属", "Basic Materials", "基础化工", "电力设备", "Energy")
# so unrelated lithium/aluminum/coal/solar/chemical companies NEVER false-hit.
# ---------------------------------------------------------------------------
_EXACT_INDUSTRY_LABEL_TO_COMMODITIES: Dict[str, Tuple[str, ...]] = {
    "铜": ("COPPER",),
    "铜ⅱ": ("COPPER",),
    "铜ii": ("COPPER",),
    "铜ⅲ": ("COPPER",),
    "铜iii": ("COPPER",),
    "铜业": ("COPPER",),
    "工业金属-铜": ("COPPER",),
    "电线电缆": ("COPPER",),
    "电网设备-线缆": ("COPPER",),
    "线缆部件及其他": ("COPPER",),
    "copper": ("COPPER",),
    "wire & cable": ("COPPER",),
    "electrical wire & cable": ("COPPER",),
    "黄金": ("GOLD",),
    "黄金ⅱ": ("GOLD",),
    "黄金ii": ("GOLD",),
    "黄金ⅲ": ("GOLD",),
    "黄金iii": ("GOLD",),
    "黄金行业": ("GOLD",),
    "gold": ("GOLD",),
    "白银": ("SILVER",),
    "silver": ("SILVER",),
    "贵金属": ("GOLD", "SILVER"),
    "贵金属ⅱ": ("GOLD", "SILVER"),
    "贵金属ii": ("GOLD", "SILVER"),
    "other precious metals & mining": ("GOLD", "SILVER"),
    "precious metals": ("GOLD", "SILVER"),
    "油气开采": ("CRUDE_OIL",),
    "油气开采ⅱ": ("CRUDE_OIL",),
    "油气开采ii": ("CRUDE_OIL",),
    "油气开采ⅲ": ("CRUDE_OIL",),
    "油气开采iii": ("CRUDE_OIL",),
    "石油开采": ("CRUDE_OIL",),
    "石油加工": ("CRUDE_OIL",),
    "炼化及贸易": ("CRUDE_OIL",),
    "油服工程": ("CRUDE_OIL",),
    "石油行业": ("CRUDE_OIL",),
    "石油石化": ("CRUDE_OIL",),
    "航空机场": ("CRUDE_OIL",),
    "航空运输": ("CRUDE_OIL",),
    "航空运输ⅱ": ("CRUDE_OIL",),
    "航空运输ii": ("CRUDE_OIL",),
    "oil & gas e&p": ("CRUDE_OIL",),
    "oil & gas integrated": ("CRUDE_OIL",),
    "oil & gas refining & marketing": ("CRUDE_OIL",),
    "oil & gas midstream": ("CRUDE_OIL",),
    "oil & gas equipment & services": ("CRUDE_OIL",),
    "oil & gas drilling": ("CRUDE_OIL",),
    "airlines": ("CRUDE_OIL",),
}


# ---------------------------------------------------------------------------
# Tier 1 disclosure text classification rules (concrete value-chain terms only)
# ---------------------------------------------------------------------------
_PLACE_OR_FALSE_NOISE_RE = re.compile(
    r"(?i)(?:铜陵|铜仁|铜川|铜山|铜梁|铜鼓|金华|金昌|金坛|金山|金门|金牛|金杯|金蝶|金龙鱼|"
    r"金融|银行|证券|保险|基金|金控|金服|金租|信托|五金交电|"
    r"银川|白银市|银河|"
    r"食用油|植物油|粮油|花生油|菜籽油|大豆油|棕榈油|玉米油|葵花籽油|芝麻油|橄榄油|茶油|"
    r"酱油|蚝油|耗油|调味油|辣椒油|香油|精油|油脂食品|油墨|油漆|"
    r"edible\s+oil|cooking\s+oil|soybean\s+oil|palm\s+oil|vegetable\s+oil|essential\s+oil)"
)

_DISCLOSURE_PATTERNS: Tuple[Tuple[str, CommodityLinkRole, re.Pattern[str]], ...] = (
    # COPPER
    (
        "COPPER",
        "upstream_miner",
        re.compile(
            r"(?i)(?:矿产铜|自产铜(?!箔|杆|线|材|带|管|排|丝|粉|球)|铜矿采选|铜矿开采|铜矿勘探|铜精矿采选|铜矿山开采|"
            r"mined\s+copper|copper\s+mining|copper\s+ore\s+extraction|copper\s+concentrate\s+mining)"
        ),
    ),
    (
        "COPPER",
        "midstream_smelter",
        re.compile(
            r"(?i)(?:铜冶炼|阴极铜冶炼|外购铜精矿|粗铜精炼|铜火法冶炼|tc\s*/\s*rc|"
            r"copper\s+smelt(?:ing|er)|custom\s+copper\s+refin(?:ing|er)|copper\s+cathode\s+smelting)"
        ),
    ),
    (
        "COPPER",
        "downstream_cable_fabricator",
        re.compile(
            r"(?i)(?:电线电缆|电力电缆|海底电缆|特种电缆|电磁线|漆包线|电解铜箔|锂电铜箔|标准铜箔|铜箔|"
            r"铜杆加工|铜管加工|铜板带|铜排制造|采购电解铜|外购电解铜|采购阴极铜|采购铜材|"
            r"power\s+cable|submarine\s+cable|wire\s+and\s+cable|magnet\s+wire|copper\s+foil|"
            r"copper\s+fabrication|procure[sd]?\s+copper\s+cathode)"
        ),
    ),
    # GOLD
    (
        "GOLD",
        "upstream_miner",
        re.compile(
            r"(?i)(?:矿产金|自产金(?!饰|箔|丝)|黄金采选|金矿采选|金矿开采|黄金矿山开采|"
            r"mined\s+gold|gold\s+mining|gold\s+ore\s+extraction)"
        ),
    ),
    (
        "GOLD",
        "midstream_smelter",
        re.compile(
            r"(?i)(?:黄金冶炼|外购合质金|贵金属冶炼回收|阳极泥提金|"
            r"gold\s+smelting|custom\s+gold\s+refining|bullion\s+refining)"
        ),
    ),
    (
        "GOLD",
        "downstream_processor",
        re.compile(
            r"(?i)(?:黄金珠宝|黄金首饰|足金饰品|K金首饰|"
            r"gold\s+jewel(?:ry|lery)|gold\s+ornament\s+manufacturing)"
        ),
    ),
    # SILVER
    (
        "SILVER",
        "upstream_miner",
        re.compile(
            r"(?i)(?:矿产银|自产银(?!浆|粉|丝)|白银采选|银矿采选|银矿开采|伴生银矿开采|"
            r"mined\s+silver|silver\s+mining|silver\s+ore\s+extraction)"
        ),
    ),
    (
        "SILVER",
        "midstream_smelter",
        re.compile(
            r"(?i)(?:白银冶炼|阳极泥提银|银精矿冶炼|"
            r"silver\s+smelting|silver\s+refining)"
        ),
    ),
    (
        "SILVER",
        "downstream_processor",
        re.compile(
            r"(?i)(?:光伏银浆|导电银浆|正面银浆|背银浆料|电子银粉|电接触银触点|"
            r"silver\s+paste|conductive\s+silver\s+paste|pv\s+silver\s+metallization)"
        ),
    ),
    # CRUDE_OIL
    (
        "CRUDE_OIL",
        "upstream_producer",
        re.compile(
            r"(?i)(?:原油开采|油气勘探开发|油气开采|海洋油气开发|陆上油气开采|原油生产销售|"
            r"crude\s+oil\s+production|oil\s+and\s+gas\s+exploration|upstream\s+oil\s+e&p)"
        ),
    ),
    (
        "CRUDE_OIL",
        "midstream_refiner",
        re.compile(
            r"(?i)(?:原油炼制|石油炼制|炼油化工|炼化一体化|成品油炼制|采购原油加工|"
            r"petroleum\s+refining|crude\s+oil\s+refining|oil\s+refiner|crack\s+spread)"
        ),
    ),
    (
        "CRUDE_OIL",
        "downstream_consumer",
        re.compile(
            r"(?i)(?:航空客运|航空货运|航油成本|航空煤油采购|远洋航运燃油|船用燃油成本|"
            r"jet\s+fuel\s+cost|airline\s+passenger|bunker\s+fuel\s+cost)"
        ),
    ),
)

_NON_COMMODITY_DIVERSIFICATION_RE = re.compile(
    r"(?i)(?:锂电池|储能系统|软件服务|房地产|医药|白酒|光伏组件|风电整机|汽车整车|消费电子|智慧机场|"
    r"lithium\s+battery|energy\s+storage|software|real\s+estate|pharmaceutical|ev\s+manufacturing)"
)
_STATEMENT_SPLIT_RE = re.compile(r"[；;。！!？?\n\r]+")
_CLAUSE_SPLIT_RE = re.compile(
    r"[，,]+|(?i:\b(?:but|whereas|while)\b)"
    r"|(?=\s*[（(]?\s*(?:不含|不包括|但排除|除外))"
    r"|(?i:(?=\s*[（(]?\s*\b(?:excluding|without)\b))"
)
_CLAUSE_NEGATION_RE = re.compile(
    r"(?i)(?:不从事|未从事|不再从事|不涉及|未涉及|不开展|未开展|不生产|不经营|不拥有|没有|并无|无自产|无矿山|无自有|"
    r"非自产|非铜|非金|非银|非油|不含|不包括|并非|不是|"
    r"已剥离|剥离了|拟剥离|已退出|退出了|已出售|出售了|已转让|转让了|已关停|已停产|停产|终止经营|不再保留|不再经营|"
    r"(?:已于|完成)[^，,；;。]{0,16}(?:剥离|退出|出售|转让|关停|停产|终止)|"
    r"^无|(?<![A-Za-z0-9])无(?=自产|自有|矿产|铜矿|金矿|银矿|油气|原油)|"
    r"\b(?:no(?!\s*\.)|does\s+not|do\s+not|did\s+not|not\s+engage|not\s+involved|no\s+longer|no\s+self[- ]?mined|no\s+mined|"
    r"without|exclud(?:ing|ed|es)|divested|disposed|sold\s+off|"
    r"(?:was|were|has\s+been|have\s+been|business|operations?|segment|division|assets?|mine|mines)\s+sold|"
    r"spun\s+off|exited|ceased|discontinued|shut\s+down|wound\s+down|non-operating)\b)"
)
_HISTORICAL_CLAUSE_RE = re.compile(
    r"(?i)(?:历史主营|历史上?曾(?:主营|从事|经营)|原主营|曾主营|曾从事|曾经从事|此前主营|此前从事|过去主营|过去从事|"
    r"\b(?:formerly|previously\s+(?:engaged|operated|focused|mined|produced|involved)|"
    r"historically\s+(?:engaged|operated|focused|mined|produced))\b)"
)
_DISPOSAL_REVOCATION_RE = re.compile(
    r"(?i)(?:已剥离|剥离了|拟剥离|已退出|退出了|已出售|出售了|已转让|转让了|已关停|已停产|已终止|终止经营|不再保留|不再从事|不再经营|现已停止|已停止|"
    r"(?:已于|完成)[^，,；;。]{0,16}(?:剥离|退出|出售|转让|关停|停产|终止)|"
    r"\b(?:divested|disposed(?:\s+of)?|sold\s+off|"
    r"(?:was|were|has\s+been|have\s+been|business|operations?|segment|division|assets?|mine|mines)\s+sold|"
    r"spun\s+off|exited|ceased|discontinued|shut\s+down|wound\s+down|"
    r"no\s+longer\s+(?:engage|engaged|operate|operates|involved|retain|retains))\b)"
)
_ANAPHORIC_BACKREF_RE = re.compile(
    r"(?i)(?:相关|有关|该项?|上述|前述|此项?|其|原|以上|均已|皆已|"
    r"\b(?:which|that|it|they|them|those|these|such|the\s+(?:business|operations?|segment|division|assets?|mine|mines|project))\b)"
)
_DISPOSAL_STRIP_NOISE_RE = re.compile(
    r"(?i)(?:\d{4}\s*(?:年(?:\s*\d{1,2}\s*月(?:\s*\d{1,2}\s*日)?)?|[-/]\d{1,2}(?:[-/]\d{1,2})?)|"
    r"现已|目前|此前|后来|随后|已经|已于|于|完成|全面|全部|均已|皆已|并|且|但|而|均|皆|现|已|"
    r"相关|有关|该项?|上述|前述|此项?|其|原|以上|"
    r"业务|板块|资产|项目|产能|矿山|股权|子公司|部分|主体|公司|"
    r"剥离了?|退出了?|出售了?|转让了?|关停|停产|终止经营|终止|不再保留|不再从事|不再经营|停止|处置|出清|"
    r"\b(?:which|that|it|they|them|those|these|such|the|was|were|has|have|had|been|is|are|all|fully|completely|"
    r"business|operations?|segment|division|assets?|mine|mines|project|subsidiary|company|"
    r"divested|disposed|of|sold|off|spun|exited|ceased|discontinued|shut|down|wound|no|longer|engaged|operate|operates|involved|retain|retains|in|during|by|since|as|and|but|now)\b|"
    r"[\s（）()·、\-—:：])+"
)
_NON_OPERATING_SERVICE_CLAUSE_RE = re.compile(
    r"(?i)(?:软件|信息化|系统集成|SaaS|云平台|管理咨询|技术咨询|咨询服务|技术服务|技术开发|设计院|认证服务|培训服务|广告|猎头|招聘|证券研究|财经媒体|ERP|"
    r"设备|装备|机械|维护|维修|检修|运维|工程承包|工程施工|工程设计|勘察设计|选矿药剂|爆破服务|监理|"
    r"\b(?:software|it\s+services?|consulting|technical\s+services?|cloud\s+platform|information\s+technology|"
    r"equipment|machinery|maintenance|repair|epc\s+contractor|engineering\s+services?)\b)"
)
_HEDGING_NEGATED_RE = re.compile(
    r"(?i)(?:未披露套保|套保比例不明|套保比例未披露|无套保披露|hedg(?:e|ing)\s+ratio\s+(?:undisclosed|unknown|not\s+disclosed))"
)
_PRICING_NEGATED_RE = re.compile(
    r"(?i)(?:未披露调价|调价周期不明|调价周期未披露|repricing\s+cycle\s+(?:undisclosed|unknown|not\s+disclosed))"
)
_HEDGING_DISCLOSED_RE = re.compile(
    r"(?i)(?:套保比例\s*[:：约为]?\s*\d|套期保值比例\s*[:：约为]?\s*\d|hedg(?:e|ing)\s+ratio\s*(?:of|is|[:=])?\s*\d)"
)
_PRICING_CYCLE_DISCLOSED_RE = re.compile(
    r"(?i)(?:调价周期\s*[:：约为]?\s*\d|月度均价结算|点价周期\s*[:：约为]?\s*\d|(?:order\s+)?repricing\s+cycle\s*(?:of|is|[:=])?\s*\d)"
)
_ASSET_MENTION_PATTERNS: Dict[str, re.Pattern[str]] = {
    "COPPER": re.compile(r"(?i)(?:铜|铜矿|\bcopper\b)"),
    "GOLD": re.compile(r"(?i)(?:黄金|金矿|金价|足金|\bgold\b)"),
    "SILVER": re.compile(r"(?i)(?:白银|银矿|银粉|银浆|银价|\bsilver\b)"),
    "CRUDE_OIL": re.compile(r"(?i)(?:原油|石油|油田|航油|燃油|成品油|油气|\bcrude\b|\boil\b|\bjet\s+fuel\b|\bbunker\b)"),
}
_ROLE_STAGE_MAP: Dict[CommodityLinkRole, str] = {
    "upstream_miner": "upstream",
    "upstream_producer": "upstream",
    "midstream_smelter": "midstream",
    "midstream_refiner": "midstream",
    "downstream_cable_fabricator": "downstream",
    "downstream_processor": "downstream",
    "downstream_consumer": "downstream",
    "integrated_producer_processor": "integrated",
    "industry_only": "unknown",
}

_PROFILE_BUSINESS_KEYS = frozenset(
    {
        "main_business",
        "business_scope",
        "business_summary",
        "summary",
        "description",
        "profile",
        "longbusinesssummary",
        "role_hint",
        "business_description",
        "core_business",
        "主营业务",
        "经营范围",
        "公司简介",
        "业务简介",
        "业务概况",
        "业务描述",
        "主营构成",
        "主要产品",
        "核心业务",
        "产品与服务",
    }
)
_EXPLICIT_FILING_DATE_KEYS: Tuple[str, ...] = (
    "disclosure_date",
    "filing_date",
    "published_at",
    "披露日期",
    "公告日期",
)
_PUBLIC_DISCLOSURE_DATE_KEYS: Tuple[str, ...] = (
    *_EXPLICIT_FILING_DATE_KEYS,
    "evidence_date",
    "as_of",
    "更新日期",
)
_PERIOD_DATE_KEYS: Tuple[str, ...] = (
    "report_date",
    "报告期",
    "截止日期",
)
_DATE_META_KEYS: Tuple[str, ...] = (
    *_PUBLIC_DISCLOSURE_DATE_KEYS,
    *_PERIOD_DATE_KEYS,
)


# ---------------------------------------------------------------------------
# Sanitization and canonicalization helpers
# ---------------------------------------------------------------------------
def _find_balanced_close(text: str, open_idx: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _strip_markdown_images_and_links(text: str) -> str:
    """Strip Markdown images and links (including nested brackets and // URLs) in O(N) time."""
    if "[" not in text:
        return text
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        is_img = text[i] == "!" and (i + 1 < n) and text[i + 1] == "["
        is_lnk = text[i] == "["
        if is_img or is_lnk:
            bracket_start = i + 1 if is_img else i
            bracket_end = _find_balanced_close(text, bracket_start, "[", "]")
            if bracket_end != -1:
                inner_label = text[bracket_start + 1 : bracket_end]
                next_idx = bracket_end + 1
                if next_idx < n and text[next_idx] == "(":
                    paren_end = _find_balanced_close(text, next_idx, "(", ")")
                    if paren_end != -1:
                        cleaned_inner = _strip_markdown_images_and_links(inner_label).strip()
                        if cleaned_inner:
                            out.append(cleaned_inner)
                        i = paren_end + 1
                        continue
                elif next_idx < n and text[next_idx] == "[":
                    ref_end = _find_balanced_close(text, next_idx, "[", "]")
                    if ref_end != -1:
                        cleaned_inner = _strip_markdown_images_and_links(inner_label).strip()
                        if cleaned_inner:
                            out.append(cleaned_inner)
                        i = ref_end + 1
                        continue
            if is_img:
                out.append("[")
                i += 2
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _redact_sensitive_kv(text: str) -> str:
    """Redact quoted, escaped-quoted (1x..Nx JSON-encoded), and unquoted credential KV pairs in O(N) time."""
    out: List[str] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = _SENSITIVE_KEY_PREFIX_RE.search(text, pos)
        if not m:
            out.append(text[pos:])
            break
        kstart = m.start()
        if kstart > pos and text[kstart - 1] in ('"', "'", "`"):
            kstart -= 1
            while kstart > pos and text[kstart - 1] == "\\":
                kstart -= 1
        out.append(text[pos:kstart])
        vstart = m.end()
        k = 0
        while vstart + k < n and text[vstart + k] == "\\":
            k += 1
        end_pos = -1
        if vstart + k < n and text[vstart + k] in ('"', "'", "`"):
            q = text[vstart + k]
            i = vstart + k + 1
            step = 2 * (k + 1)
            while i < n:
                if text[i] == q:
                    run_bs = 0
                    j = i - 1
                    while j > vstart + k and text[j] == "\\":
                        run_bs += 1
                        j -= 1
                    if run_bs >= k and (run_bs - k) % step == 0:
                        end_pos = i + 1
                        break
                i += 1
        if end_pos == -1:
            um = _UNQUOTED_SENSITIVE_VAL_RE.match(text, vstart)
            end_pos = um.end() if um else vstart
        if end_pos > vstart:
            out.append("[REDACTED]")
            pos = end_pos
        else:
            out.append(text[kstart : m.end()])
            pos = m.end()
    return "".join(out)


def sanitize_linkage_text(value: Any, *, max_len: int = _MAX_TEXT_LEN) -> str:
    """Sanitize untrusted external text: strip control chars, images/links/HTML, secrets, sentinels, and bound length."""
    text = _CONTROL_CHARS_RE.sub(" ", str(value or "")).strip()
    if not text:
        return ""
    text = _strip_markdown_images_and_links(text)
    text = _AUTOLINK_RE.sub(" ", text)
    text = _HTML_TAG_RE.sub(" ", text)
    text = _redact_sensitive_kv(text)
    text = sanitize_decision_signal_text(text)
    text = _RAW_URL_RE.sub("[REDACTED_URL]", text)
    text = _PROTO_REL_URL_RE.sub("[REDACTED_URL]", text)
    text = _redact_sensitive_kv(text)
    text = text.replace("![", "[")
    for sentinel in _SENTINELS:
        text = text.replace(sentinel, sentinel.replace("_", r"\_"))
    text = re.sub(r"\s{2,}", " ", text).strip()
    if len(text) > max_len:
        cutoff = max_len - 1
        slice_text = text[:cutoff]
        if (
            cutoff < len(text)
            and slice_text
            and slice_text[-1].isascii()
            and slice_text[-1].isalnum()
            and text[cutoff].isascii()
            and text[cutoff].isalnum()
        ):
            boundary = max(
                slice_text.rfind(" "),
                slice_text.rfind(";"),
                slice_text.rfind(","),
                slice_text.rfind("/"),
            )
            if boundary >= max(1, cutoff - 24):
                slice_text = slice_text[:boundary]
        return slice_text.rstrip() + "…"
    return text


def _clean_iso_date(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    if not text:
        return None
    candidate = text[:10]
    if not _ISO_DATE_RE.match(candidate):
        return None
    try:
        datetime.strptime(candidate, "%Y-%m-%d")
    except ValueError:
        return None
    return candidate


def _parse_iso_date_obj(value: Any) -> Optional[date]:
    cleaned = _clean_iso_date(value)
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _parse_timestamp_utc(value: Any, *, market: str = "cn") -> Optional[datetime]:
    """Parse an ISO timestamp carrying a time component to UTC (interpreting naive timestamps in market tz)."""
    if isinstance(value, datetime):
        dt_obj = value
    elif isinstance(value, str):
        text = value.strip()
        if len(text) <= 10 or ("T" not in text and "t" not in text and ":" not in text and " " not in text[10:]):
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        else:
            text = _COMPACT_TZ_OFFSET_RE.sub(r"\1:\2", text)
        try:
            dt_obj = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if dt_obj.tzinfo is None or dt_obj.utcoffset() is None:
        tz_name = _MARKET_TIMEZONES.get(market, "UTC")
        try:
            dt_obj = dt_obj.replace(tzinfo=ZoneInfo(tz_name))
        except Exception:
            dt_obj = dt_obj.replace(tzinfo=timezone.utc)
    try:
        return dt_obj.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _resolve_reference_cutoff(
    market_context: CrossAssetContext,
    stock_as_of: Optional[str],
) -> Tuple[Optional[date], Optional[datetime]]:
    """Determine point-in-time reference (date, cutoff_utc) so future filings/timestamps are rejected."""
    market = str(market_context.market or "cn").strip().lower() or "cn"
    trade_dt = _parse_iso_date_obj(market_context.trade_date)
    cutoff_dt: Optional[date] = None
    cutoff_utc: Optional[datetime] = None
    raw_cutoff = getattr(market_context, "cutoff_at", None)
    if isinstance(raw_cutoff, datetime) and raw_cutoff.tzinfo is not None and raw_cutoff.utcoffset() is not None:
        cutoff_utc = raw_cutoff.astimezone(timezone.utc)
        tz_name = _MARKET_TIMEZONES.get(market, "UTC")
        try:
            cutoff_dt = raw_cutoff.astimezone(ZoneInfo(tz_name)).date()
        except Exception:
            cutoff_dt = cutoff_utc.date()
    elif isinstance(raw_cutoff, str) and raw_cutoff.strip():
        cutoff_utc = _parse_timestamp_utc(raw_cutoff, market=market)
        if cutoff_utc is not None:
            tz_name = _MARKET_TIMEZONES.get(market, "UTC")
            try:
                cutoff_dt = cutoff_utc.astimezone(ZoneInfo(tz_name)).date()
            except Exception:
                cutoff_dt = cutoff_utc.date()
        else:
            cutoff_dt = _parse_iso_date_obj(raw_cutoff)

    anchors = [d for d in (trade_dt, cutoff_dt) if d is not None]
    ref_date = min(anchors) if anchors else _parse_iso_date_obj(stock_as_of)
    return ref_date, cutoff_utc


def _clean_source_token(value: Any, default: str) -> str:
    cleaned = sanitize_linkage_text(value, max_len=_MAX_SOURCE_LEN)
    cleaned = cleaned.replace("[REDACTED_URL]", "").replace("![", "").replace("](", " ").strip()
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned if cleaned else default


def canonicalize_stock_identity(market: Any, stock_code: Any) -> Tuple[str, str]:
    """Normalize ``(market, stock_code)`` aligned with ``data_provider.base.normalize_stock_code``."""
    norm_market = str(market or "cn").strip().lower() or "cn"
    raw = str(stock_code or "").strip()
    if not raw:
        return norm_market, ""
    upper = raw.upper()

    if upper.startswith("HK.") and upper[3:].isdigit() and 1 <= len(upper[3:]) <= 5:
        return "hk", upper[3:].zfill(5)
    if upper.startswith("HK") and not upper.startswith("HK.") and upper[2:].isdigit() and 1 <= len(upper[2:]) <= 5:
        return "hk", upper[2:].zfill(5)
    if upper.endswith(".HK") and upper[:-3].isdigit() and 1 <= len(upper[:-3]) <= 5:
        return "hk", upper[:-3].zfill(5)

    if upper.startswith("US.") and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", upper[3:]):
        return "us", upper[3:]
    if upper.endswith(".US") and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", upper[:-3]):
        return "us", upper[:-3]

    has_cn_qualifier = (
        (upper.startswith(("SH.", "SZ.", "SS.", "BJ.")) and upper[3:].isdigit() and len(upper[3:]) == 6)
        or (
            upper.startswith(("SH", "SZ", "SS", "BJ"))
            and not upper.startswith(("SH.", "SZ.", "SS.", "BJ."))
            and upper[2:].isdigit()
            and len(upper[2:]) == 6
        )
        or (
            upper.endswith((".SH", ".SZ", ".SS", ".BJ"))
            and upper.rsplit(".", 1)[0].isdigit()
            and len(upper.rsplit(".", 1)[0]) == 6
        )
    )

    if (
        (upper.startswith(("SH.", "SZ.", "SS.", "BJ.")) and upper[3:].isdigit() and len(upper[3:]) != 6)
        or (
            upper.startswith(("SH", "SZ", "SS", "BJ"))
            and not upper.startswith(("SH.", "SZ.", "SS.", "BJ."))
            and upper[2:].isdigit()
            and len(upper[2:]) != 6
        )
        or (
            upper.endswith((".SH", ".SZ", ".SS", ".BJ"))
            and upper.rsplit(".", 1)[0].isdigit()
            and len(upper.rsplit(".", 1)[0]) != 6
        )
    ):
        return norm_market, f"INVALID_CN_LEN:{upper}"

    normalized = upper
    try:
        from data_provider.base import normalize_stock_code

        normalized = normalize_stock_code(raw).strip().upper()
    except Exception:
        normalized = upper

    if normalized.startswith("HK") and normalized[2:].isdigit() and 1 <= len(normalized[2:]) <= 5:
        return "hk", normalized[2:].zfill(5)
    if normalized.endswith(".T") and normalized[:-2].isdigit():
        return "jp", normalized
    if normalized.endswith((".KS", ".KQ")) and normalized.rsplit(".", 1)[0].isdigit():
        return "kr", normalized
    if normalized.endswith((".TW", ".TWO")) and normalized.rsplit(".", 1)[0].isdigit():
        return "tw", normalized
    if normalized.endswith(".AX"):
        return "au", normalized
    if has_cn_qualifier and normalized.isdigit() and len(normalized) == 6:
        return "cn", normalized

    if norm_market == "hk" and normalized.isdigit() and 1 <= len(normalized) <= 5:
        return "hk", normalized.zfill(5)
    if norm_market == "cn" and normalized.isdigit():
        return "cn", normalized if len(normalized) == 6 else f"INVALID_CN_LEN:{normalized}"
    if norm_market == "us" and re.fullmatch(r"[A-Z][A-Z0-9.\-]{0,9}", normalized):
        return "us", normalized
    if normalized.isalpha() and norm_market not in {"hk", "jp", "kr", "tw", "au"}:
        return "us", normalized
    return norm_market, normalized


# ---------------------------------------------------------------------------
# Candidate extraction across the 3 evidence tiers
# ---------------------------------------------------------------------------
def _is_index_or_etf_context(
    fundamental_context: Optional[Mapping[str, Any]],
    *,
    is_index_etf: bool = False,
) -> bool:
    if is_index_etf:
        return True
    if not isinstance(fundamental_context, Mapping):
        return False
    errors = fundamental_context.get("errors")
    if isinstance(errors, list):
        joined = " ".join(str(err).lower() for err in errors)
        if "index target" in joined or "etf not fully supported" in joined:
            return True
    return False


def _extract_mapping_dates(
    mapping: Mapping[str, Any],
    *,
    ignore_keys: Tuple[str, ...] = (),
) -> List[date]:
    found: List[date] = []
    for k in _DATE_META_KEYS:
        if k in ignore_keys:
            continue
        if k in mapping:
            parsed = _parse_iso_date_obj(mapping.get(k))
            if parsed is not None:
                found.append(parsed)
    return found


def _extract_primary_iso_date(
    mapping: Mapping[str, Any],
    *,
    keys: Tuple[str, ...] = _PUBLIC_DISCLOSURE_DATE_KEYS,
) -> Optional[str]:
    for k in keys:
        if k in mapping:
            cleaned = _clean_iso_date(mapping.get(k))
            if cleaned:
                return cleaned
    return None


def _is_future_dated_mapping(
    mapping: Mapping[str, Any],
    ref_date: Optional[date],
    *,
    cutoff_utc: Optional[datetime] = None,
    market: str = "cn",
    ignore_keys: Tuple[str, ...] = (),
) -> bool:
    if cutoff_utc is not None:
        for k in _DATE_META_KEYS:
            if k in ignore_keys:
                continue
            if k in mapping:
                ts_utc = _parse_timestamp_utc(mapping.get(k), market=market)
                if ts_utc is not None and ts_utc > cutoff_utc:
                    return True
    if ref_date is None:
        return False
    return any(dt > ref_date for dt in _extract_mapping_dates(mapping, ignore_keys=ignore_keys))


def _extract_source_from_chain(source_chain: Any) -> Optional[str]:
    """Extract only genuine business/company-profile providers (never realtime_quote/valuation/earnings chains)."""
    if not isinstance(source_chain, list):
        return None
    for entry in source_chain:
        if isinstance(entry, Mapping):
            res = str(entry.get("result") or "ok").strip().lower()
            provider = _clean_source_token(entry.get("provider") or entry.get("source"), "")
            if not provider or res in {"not_supported", "error", "failed"}:
                continue
            low = provider.lower()
            if any(tok in low for tok in ("profile", "business", "segment", "annual_report", "cninfo", "sec")):
                return provider
        elif isinstance(entry, str):
            tok = _clean_source_token(entry, "")
            if not tok:
                continue
            low = tok.lower()
            if low.startswith(("company_profile:", "business_profile:", "revenue_breakdown:", "business_segments:")):
                return tok
    return None


def _parse_segment_weight(seg: Mapping[str, Any]) -> Tuple[float, bool, bool]:
    """Return ``(weight, has_explicit_weight, skip_non_positive)``."""
    for key in ("revenue_ratio", "ratio", "weight", "revenue_share", "share_pct", "revenue_pct"):
        raw_val = seg.get(key)
        if raw_val is None or isinstance(raw_val, bool):
            continue
        if isinstance(raw_val, str):
            norm_raw = raw_val.replace("％", "%").strip()
            if not norm_raw:
                continue
            has_pct_sign = "%" in norm_raw
            txt = norm_raw.rstrip("%").strip()
            try:
                num = float(txt)
            except ValueError:
                return 0.0, True, True
            if has_pct_sign or key.endswith("_pct") or num > 1.0:
                num = num / 100.0
        elif isinstance(raw_val, (int, float)):
            num = float(raw_val)
            if not math.isfinite(num):
                return 0.0, True, True
            if key.endswith("_pct") or (1.0 < num <= 100.0):
                num = num / 100.0
        else:
            continue
        if not math.isfinite(num) or num <= 0.0:
            return 0.0, True, True
        return max(0.001, min(1.0, num)), True, False
    return 1.0, False, False


def _stable_sum(values: Iterable[float]) -> float:
    return round(math.fsum(sorted(float(v) for v in values)), 9)


def _date_rank_key(iso_dt: Optional[str]) -> int:
    parsed = _parse_iso_date_obj(iso_dt)
    return -parsed.toordinal() if parsed is not None else 0


def _select_role_provenance(
    records: Sequence[Tuple[float, bool, bool, str, Optional[str], str]],
    default_source: str,
) -> Tuple[str, Optional[str], bool, str]:
    """Order-invariant provenance & snippet selection strictly from the SAME top-ranked record."""
    if not records:
        return default_source, None, False, ""
    ranked = sorted(
        records,
        key=lambda rec: (
            -int(rec[1]),
            -round(float(rec[0]), 9),
            _date_rank_key(rec[4]),
            -int(rec[2]),
            rec[3] if rec[2] else "",
            rec[5],
        ),
    )
    best = ranked[0]
    total_w = _stable_sum(r[0] for r in records)
    traceable_w = _stable_sum(r[0] for r in records if r[1])
    is_traceable = bool(best[1]) and (total_w <= 0.0 or round(traceable_w / total_w, 9) > 0.50)
    chosen_src = best[3] if best[2] else default_source
    chosen_dt = best[4]
    chosen_snip = best[5]
    return chosen_src, chosen_dt, is_traceable, chosen_snip


def _extract_tier1_business_candidates(
    fundamental_context: Optional[Mapping[str, Any]],
    business_profile: Any,
    *,
    ref_date: Optional[date] = None,
    cutoff_utc: Optional[datetime] = None,
    market: str = "cn",
) -> List[_ResolvedCandidate]:
    """Tier 1: Extract traceable company role from main-business segments or disclosures."""
    default_source = "company_business_disclosure"
    top_profile_source: Optional[str] = None
    top_profile_date: Optional[str] = None

    if isinstance(fundamental_context, Mapping):
        # Outer fundamental_context["as_of"] is the aggregation fetch wall-clock timestamp
        # (recorded after cutoff_at is frozen), NOT a disclosure publication date.
        if _is_future_dated_mapping(
            fundamental_context,
            ref_date,
            cutoff_utc=cutoff_utc,
            market=market,
            ignore_keys=("as_of",),
        ):
            return []
        top_profile_source = (
            _clean_source_token(fundamental_context.get("source"), "")
            or _extract_source_from_chain(fundamental_context.get("source_chain"))
            or None
        )
        # Never borrow fetch as_of or earnings report_date onto an undated business_profile!
        top_profile_date = _extract_primary_iso_date(
            fundamental_context,
            keys=_EXPLICIT_FILING_DATE_KEYS,
        )

    disclosure_keys = (
        "business_profile",
        "revenue_breakdown",
        "business_segments",
        "main_business",
        "company_profile",
        "business_summary",
    )
    containers: List[Tuple[Any, Optional[str], Optional[str]]] = []
    if business_profile is not None:
        containers.append((business_profile, None, None))

    if isinstance(fundamental_context, Mapping):
        for key in disclosure_keys:
            val = fundamental_context.get(key)
            if val is not None:
                containers.append((val, top_profile_source, top_profile_date))

        for block_name in ("institution", "earnings", "growth", "valuation"):
            block = fundamental_context.get(block_name)
            if not isinstance(block, Mapping):
                continue
            allow_block_meta = block_name == "institution"
            if allow_block_meta and _is_future_dated_mapping(
                block,
                ref_date,
                cutoff_utc=cutoff_utc,
                market=market,
                ignore_keys=("as_of",),
            ):
                continue
            block_src = (
                _extract_source_from_chain(block.get("source_chain"))
                if allow_block_meta
                else None
            )
            block_dt = (
                _extract_primary_iso_date(block, keys=_EXPLICIT_FILING_DATE_KEYS)
                if allow_block_meta
                else None
            )
            nested_targets: List[Mapping[str, Any]] = []
            block_data = block.get("data")
            if isinstance(block_data, Mapping):
                nested_targets.append(block_data)
            nested_targets.append(block)
            for target_map in nested_targets:
                if allow_block_meta and _is_future_dated_mapping(
                    target_map,
                    ref_date,
                    cutoff_utc=cutoff_utc,
                    market=market,
                    ignore_keys=("as_of",),
                ):
                    continue
                t_dt = (
                    (_extract_primary_iso_date(target_map, keys=_EXPLICIT_FILING_DATE_KEYS) or block_dt)
                    if allow_block_meta
                    else None
                )
                for key in disclosure_keys:
                    val = target_map.get(key)
                    if val is not None:
                        containers.append((val, block_src, t_dt))

    if not containers:
        return []

    segments: List[Tuple[str, float, bool, str, bool, Optional[str], bool, bool]] = []
    total_segment_count = 0
    explicit_diversified = False

    for container, inh_src, inh_dt in containers:
        if isinstance(container, str):
            cleaned = sanitize_linkage_text(container, max_len=_MAX_TEXT_LEN)
            if cleaned:
                src_val = inh_src or default_source
                segments.append((cleaned, 1.0, False, src_val, bool(inh_src), inh_dt, False, False))
        elif isinstance(container, Mapping):
            if _is_future_dated_mapping(container, ref_date, cutoff_utc=cutoff_utc, market=market):
                continue
            own_src = _clean_source_token(container.get("source") or container.get("provider"), "")
            eff_explicit_src = own_src or inh_src
            src_val = eff_explicit_src or default_source
            dt = _extract_primary_iso_date(container) or inh_dt
            if bool(container.get("diversified")):
                explicit_diversified = True
            cont_hedge = bool(container.get("hedging_disclosed") is True)
            cont_pricing = bool(container.get("pricing_cycle_disclosed") is True)

            seg_list = container.get("segments") or container.get("revenue_breakdown")
            if isinstance(seg_list, list):
                for seg in seg_list:
                    if isinstance(seg, Mapping):
                        if _is_future_dated_mapping(seg, ref_date, cutoff_utc=cutoff_utc, market=market):
                            continue
                        weight, has_exp_w, skip_zero = _parse_segment_weight(seg)
                        if skip_zero:
                            continue
                        total_segment_count += 1
                        seg_text = sanitize_linkage_text(
                            " ".join(
                                str(seg.get(k) or "")
                                for k in ("segment", "name", "product", "business", "description", "role")
                            ),
                            max_len=280,
                        )
                        if has_exp_w and weight < 0.70:
                            explicit_diversified = True
                        seg_dt = _extract_primary_iso_date(seg) or dt
                        seg_own_src = _clean_source_token(seg.get("source") or seg.get("provider"), "")
                        seg_exp_src = seg_own_src or eff_explicit_src
                        seg_src = seg_exp_src or default_source
                        seg_hedge = bool(seg.get("hedging_disclosed") is True) or (cont_hedge and len(seg_list) == 1)
                        seg_price = bool(seg.get("pricing_cycle_disclosed") is True) or (cont_pricing and len(seg_list) == 1)
                        if seg_text:
                            segments.append(
                                (seg_text, weight, has_exp_w, seg_src, bool(seg_exp_src), seg_dt, seg_hedge, seg_price)
                            )

            text_parts: List[str] = []
            for k, v in container.items():
                if not v or k in {"segments", "revenue_breakdown"}:
                    continue
                if str(k).strip().lower() in _PROFILE_BUSINESS_KEYS:
                    text_parts.append(str(v))
            if text_parts:
                cleaned = sanitize_linkage_text(" ".join(text_parts), max_len=_MAX_TEXT_LEN)
                if cleaned:
                    segments.append(
                        (cleaned, 1.0, False, src_val, bool(eff_explicit_src), dt, cont_hedge, cont_pricing)
                    )
        elif isinstance(container, list):
            for seg in container:
                if isinstance(seg, Mapping):
                    if _is_future_dated_mapping(seg, ref_date, cutoff_utc=cutoff_utc, market=market):
                        continue
                    weight, has_exp_w, skip_zero = _parse_segment_weight(seg)
                    if skip_zero:
                        continue
                    total_segment_count += 1
                    seg_text = sanitize_linkage_text(
                        " ".join(
                            str(seg.get(k) or "")
                            for k in ("segment", "name", "product", "business", "description", "role")
                        ),
                        max_len=280,
                    )
                    if has_exp_w and weight < 0.70:
                        explicit_diversified = True
                    seg_dt = _extract_primary_iso_date(seg) or inh_dt
                    seg_own_src = _clean_source_token(seg.get("source") or seg.get("provider"), "")
                    seg_exp_src = seg_own_src or inh_src
                    seg_src = seg_exp_src or default_source
                    seg_hedge = bool(seg.get("hedging_disclosed") is True)
                    seg_price = bool(seg.get("pricing_cycle_disclosed") is True)
                    if seg_text:
                        segments.append(
                            (seg_text, weight, has_exp_w, seg_src, bool(seg_exp_src), seg_dt, seg_hedge, seg_price)
                        )

    if not segments:
        return []

    by_asset: Dict[str, Dict[str, Any]] = {}
    has_non_commodity_segment = False

    for raw_text, weight, has_exp_w, src, has_exp_src, dt, seg_hedge_flag, seg_price_flag in segments:
        if _NON_COMMODITY_DIVERSIFICATION_RE.search(raw_text):
            has_non_commodity_segment = True

        statements = [s.strip() for s in _STATEMENT_SPLIT_RE.split(raw_text) if s and s.strip()]
        matched_assets_in_seg: Dict[str, Tuple[set[CommodityLinkRole], Dict[CommodityLinkRole, str]]] = {}
        hedge_assets_in_seg: set[str] = set()
        pricing_assets_in_seg: set[str] = set()

        for stmt in statements:
            stmt_has_hedge = bool(_HEDGING_DISCLOSED_RE.search(stmt)) and not bool(_HEDGING_NEGATED_RE.search(stmt))
            stmt_has_pricing = bool(_PRICING_CYCLE_DISCLOSED_RE.search(stmt)) and not bool(_PRICING_NEGATED_RE.search(stmt))
            clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(stmt) if c and c.strip()]
            stmt_matches: List[Tuple[str, CommodityLinkRole, str]] = []
            last_clause_matches: List[Tuple[str, CommodityLinkRole]] = []
            hedge_named_assets: set[str] = set()
            pricing_named_assets: set[str] = set()

            for clause in clauses:
                c_hedge = bool(_HEDGING_DISCLOSED_RE.search(clause)) and not bool(_HEDGING_NEGATED_RE.search(clause))
                c_pricing = bool(_PRICING_CYCLE_DISCLOSED_RE.search(clause)) and not bool(_PRICING_NEGATED_RE.search(clause))
                if c_hedge:
                    for a_key, a_pat in _ASSET_MENTION_PATTERNS.items():
                        if a_pat.search(clause):
                            hedge_named_assets.add(a_key)
                if c_pricing:
                    for a_key, a_pat in _ASSET_MENTION_PATTERNS.items():
                        if a_pat.search(clause):
                            pricing_named_assets.add(a_key)

                if _NON_OPERATING_SERVICE_CLAUSE_RE.search(clause):
                    has_non_commodity_segment = True
                    last_clause_matches = []
                    continue

                scrubbed = _PLACE_OR_FALSE_NOISE_RE.sub(" ", clause)
                if _DISPOSAL_REVOCATION_RE.search(clause):
                    revoked_pairs = {
                        (asset, role)
                        for asset, role, pattern in _DISCLOSURE_PATTERNS
                        if pattern.search(scrubbed)
                    }
                    if revoked_pairs:
                        stmt_matches = [m for m in stmt_matches if (m[0], m[1]) not in revoked_pairs]
                    else:
                        mentioned_assets = {
                            a_key
                            for a_key, a_pat in _ASSET_MENTION_PATTERNS.items()
                            if a_pat.search(scrubbed)
                        }
                        if mentioned_assets:
                            stmt_matches = [m for m in stmt_matches if m[0] not in mentioned_assets]
                        elif last_clause_matches and not _NON_COMMODITY_DIVERSIFICATION_RE.search(clause):
                            if _ANAPHORIC_BACKREF_RE.search(clause) or not _DISPOSAL_STRIP_NOISE_RE.sub("", clause):
                                revoke_set = set(last_clause_matches)
                                stmt_matches = [m for m in stmt_matches if (m[0], m[1]) not in revoke_set]
                    last_clause_matches = []
                    continue

                if _CLAUSE_NEGATION_RE.search(clause):
                    negated_pairs = {
                        (asset, role)
                        for asset, role, pattern in _DISCLOSURE_PATTERNS
                        if pattern.search(scrubbed)
                    }
                    if negated_pairs:
                        stmt_matches = [m for m in stmt_matches if (m[0], m[1]) not in negated_pairs]
                    last_clause_matches = []
                    continue

                if _HISTORICAL_CLAUSE_RE.search(clause):
                    last_clause_matches = []
                    continue

                clause_matched: List[Tuple[str, CommodityLinkRole]] = []
                for asset, role, pattern in _DISCLOSURE_PATTERNS:
                    if not pattern.search(scrubbed):
                        continue
                    snip = sanitize_linkage_text(clause, max_len=96)
                    stmt_matches.append((asset, role, snip))
                    clause_matched.append((asset, role))
                if clause_matched:
                    last_clause_matches = clause_matched

            stmt_assets: set[str] = set()
            for asset, role, snip in stmt_matches:
                stmt_assets.add(asset)
                roles_set, role_snips = matched_assets_in_seg.setdefault(asset, (set(), {}))
                roles_set.add(role)
                if role not in role_snips or snip < role_snips[role]:
                    role_snips[role] = snip

            if stmt_has_hedge:
                target_h = hedge_named_assets if hedge_named_assets else (stmt_assets if len(stmt_assets) == 1 else set())
                hedge_assets_in_seg.update(target_h)
            if stmt_has_pricing:
                target_p = pricing_named_assets if pricing_named_assets else (stmt_assets if len(stmt_assets) == 1 else set())
                pricing_assets_in_seg.update(target_p)

        if not matched_assets_in_seg:
            if total_segment_count >= 2:
                has_non_commodity_segment = True
            continue

        if seg_hedge_flag and len(matched_assets_in_seg) == 1:
            hedge_assets_in_seg.update(matched_assets_in_seg.keys())
        if seg_price_flag and len(matched_assets_in_seg) == 1:
            pricing_assets_in_seg.update(matched_assets_in_seg.keys())

        full_seg_traceable = bool(has_exp_src and dt)
        for asset, (roles_set, role_snips) in matched_assets_in_seg.items():
            entry = by_asset.get(asset)
            if entry is None:
                entry = {
                    "role_weights": {},
                    "role_explicit_weights": {},
                    "all_explicit_weights": True,
                    "role_records": {},
                    "hedging_disclosed": False,
                    "pricing_disclosed": False,
                }
                by_asset[asset] = entry

            per_role_w = weight / float(len(roles_set))
            if not has_exp_w or len(roles_set) > 1:
                entry["all_explicit_weights"] = False
            for r in roles_set:
                entry["role_weights"].setdefault(r, []).append(per_role_w)
                if has_exp_w and len(roles_set) == 1:
                    entry["role_explicit_weights"].setdefault(r, []).append(weight)
                entry["role_records"].setdefault(r, []).append(
                    (
                        per_role_w,
                        full_seg_traceable,
                        bool(has_exp_src),
                        src,
                        dt,
                        role_snips.get(r, ""),
                    )
                )

            if asset in hedge_assets_in_seg:
                entry["hedging_disclosed"] = True
            if asset in pricing_assets_in_seg:
                entry["pricing_disclosed"] = True

    if not by_asset:
        return []

    resolved_entries: List[
        Tuple[str, CommodityLinkRole, float, str, str, Optional[str], bool, Dict[str, Any], bool, bool, Tuple[str, ...]]
    ] = []
    for asset, info in by_asset.items():
        r_weights: Dict[CommodityLinkRole, float] = {
            r: _stable_sum(vals) for r, vals in info["role_weights"].items()
        }
        r_exp_weights: Dict[CommodityLinkRole, float] = {
            r: _stable_sum(vals) for r, vals in info["role_explicit_weights"].items()
        }
        r_records: Dict[CommodityLinkRole, List[Tuple[float, bool, bool, str, Optional[str], str]]] = info["role_records"]
        sorted_roles = sorted(
            r_weights.keys(),
            key=lambda r: (-r_weights[r], _ROLE_TIEBREAK_ORDER.index(r)),
        )
        top_role = sorted_roles[0]
        total_w = _stable_sum(r_weights.values())
        asset_diversified = False
        conflicting_roles = False

        if len(sorted_roles) == 1:
            chosen_role = top_role
            chosen_src, chosen_dt, is_traceable, snippet = _select_role_provenance(
                r_records.get(chosen_role, ()),
                default_source,
            )
            stages = (_ROLE_STAGE_MAP.get(chosen_role, "unknown"),)
        else:
            total_exp = _stable_sum(r_exp_weights.values())
            top_exp = r_exp_weights.get(top_role, 0.0)
            if info["all_explicit_weights"] and total_exp > 0.0 and round(top_exp / total_exp, 9) >= 0.80:
                chosen_role = top_role
                chosen_src, chosen_dt, is_traceable, snippet = _select_role_provenance(
                    r_records.get(chosen_role, ()),
                    default_source,
                )
                asset_diversified = True
                stages = (_ROLE_STAGE_MAP.get(chosen_role, "unknown"),)
            else:
                chosen_role = "integrated_producer_processor"
                asset_diversified = True
                conflicting_roles = True
                all_recs: List[Tuple[float, bool, bool, str, Optional[str], str]] = []
                combined_snips: List[str] = []
                stage_list: List[str] = []
                each_role_traceable = True
                for r in sorted_roles:
                    recs_for_r = r_records.get(r, [])
                    all_recs.extend(recs_for_r)
                    _rs, _rd, r_ok, best_snip = _select_role_provenance(recs_for_r, default_source)
                    if not r_ok:
                        each_role_traceable = False
                    if best_snip and best_snip not in combined_snips:
                        combined_snips.append(best_snip)
                    st = _ROLE_STAGE_MAP.get(r, "unknown")
                    if st not in stage_list:
                        stage_list.append(st)
                chosen_src, chosen_dt, merged_ok, _merged_snip = _select_role_provenance(all_recs, default_source)
                is_traceable = each_role_traceable and merged_ok
                snippet = sanitize_linkage_text("；".join(combined_snips), max_len=96)
                stages = tuple(stage_list)

        resolved_entries.append(
            (
                asset,
                chosen_role,
                min(1.0, total_w),
                snippet,
                chosen_src,
                chosen_dt,
                is_traceable,
                info,
                asset_diversified,
                conflicting_roles,
                stages,
            )
        )

    base_diversified = explicit_diversified or has_non_commodity_segment or len(resolved_entries) >= 2
    resolved_entries.sort(key=lambda item: (-item[2], SUPPORTED_COMMODITIES.index(item[0])))

    results: List[_ResolvedCandidate] = []
    for (
        asset,
        chosen_role,
        total_w,
        snippet,
        chosen_src,
        chosen_dt,
        is_traceable,
        info,
        asset_div,
        conflicting,
        stages,
    ) in resolved_entries[:_MAX_LINKS_PER_STOCK]:
        results.append(
            _ResolvedCandidate(
                asset=asset,
                role=chosen_role,
                evidence_tier="business_disclosure",
                evidence_source=chosen_src,
                evidence_date=chosen_dt,
                basis_note_zh=f"业务/分部披露（{snippet}）",
                basis_note_en=f"Business/segment disclosure ({snippet})",
                weight=float(total_w),
                diversified=base_diversified or asset_div,
                hedging_disclosed=bool(info["hedging_disclosed"]),
                pricing_cycle_disclosed=bool(info["pricing_disclosed"]),
                traceable=bool(is_traceable),
                conflicting_roles=conflicting,
                matched_stages=stages,
            )
        )
    return results


def _extract_tier2_curated_candidates(
    market: str,
    stock_code: Any,
    *,
    ref_date: Optional[date] = None,
    cutoff_utc: Optional[datetime] = None,
) -> List[_ResolvedCandidate]:
    """Tier 2: Explicit curated profile keyed by canonical (market, code) with point-in-time filing gate."""
    norm_market, canonical_code = canonicalize_stock_identity(market, stock_code)
    if not canonical_code:
        return []
    profile = CURATED_STOCK_COMMODITY_PROFILES.get((norm_market, canonical_code))
    if profile is None:
        return []
    ev_dt = _parse_iso_date_obj(profile.evidence_date)
    pub_dt = _parse_iso_date_obj(profile.published_date)
    pub_ts_utc = _parse_timestamp_utc(profile.published_at, market=norm_market) if profile.published_at else None

    if ref_date is not None and ev_dt is not None and ev_dt > ref_date:
        return []

    if cutoff_utc is not None:
        if pub_ts_utc is not None:
            if pub_ts_utc > cutoff_utc:
                return []
            if ref_date is not None and pub_dt is not None and pub_dt > ref_date:
                return []
        elif pub_dt is not None:
            # Date-only published_date has no intraday filing timestamp; require cutoff_utc
            # to be on a subsequent calendar day in the market timezone so same-day pre-filing
            # analyses cannot look ahead.
            tz_name = _MARKET_TIMEZONES.get(norm_market, "UTC")
            try:
                local_cutoff_date = cutoff_utc.astimezone(ZoneInfo(tz_name)).date()
            except Exception:
                local_cutoff_date = cutoff_utc.date()
            if local_cutoff_date <= pub_dt:
                return []
            if ref_date is not None and ref_date <= pub_dt:
                return []
    elif ref_date is not None and pub_dt is not None:
        if pub_dt >= ref_date:
            return []
    return [
        _ResolvedCandidate(
            asset=spec.asset,
            role=spec.role,
            evidence_tier="curated_mapping",
            evidence_source=profile.evidence_source,
            evidence_date=profile.evidence_date,
            basis_note_zh=spec.basis_zh,
            basis_note_en=spec.basis_en,
            weight=spec.weight,
            diversified=profile.diversified or len(profile.specs) >= 2,
        )
        for spec in profile.specs[:_MAX_LINKS_PER_STOCK]
    ]


def _extract_tier3_industry_candidates(
    market: str,
    industry: Optional[str],
    fundamental_context: Optional[Mapping[str, Any]],
    *,
    ref_date: Optional[date] = None,
) -> List[_ResolvedCandidate]:
    """Tier 3: Strict whitelisted commodity industry label -> role='industry_only' (never directional!)."""
    labels: List[Tuple[str, str]] = []
    if industry and str(industry).strip():
        labels.append((sanitize_linkage_text(industry, max_len=64), "industry_tag"))

    board_source = "belong_boards"
    board_date: Optional[str] = None
    if isinstance(fundamental_context, Mapping):
        raw_board_date = _clean_iso_date(fundamental_context.get("as_of"))
        parsed_board_dt = _parse_iso_date_obj(raw_board_date)
        if parsed_board_dt is not None and (ref_date is None or parsed_board_dt <= ref_date):
            board_date = raw_board_date
        source_chain = fundamental_context.get("source_chain")
        if isinstance(source_chain, list):
            for entry in source_chain:
                if isinstance(entry, str) and entry.startswith("belong_boards:"):
                    board_source = _clean_source_token(entry, "belong_boards")
                    break
        raw_boards = fundamental_context.get("belong_boards")
        if isinstance(raw_boards, list):
            for item in raw_boards[:12]:
                if not isinstance(item, Mapping):
                    continue
                name = sanitize_linkage_text(item.get("name") or item.get("industry"), max_len=64)
                if not name:
                    continue
                btype = sanitize_linkage_text(item.get("type"), max_len=24)
                if name.endswith(("概念", "龙头", "指数", "ETF", "板块")):
                    continue
                if market == "cn" and btype == "概念":
                    continue
                labels.append((name, board_source))

    matched_assets: List[Tuple[str, str, str]] = []
    seen_assets: set[str] = set()
    for label_text, src in labels:
        lookup_key = label_text.strip().lower()
        commodities = _EXACT_INDUSTRY_LABEL_TO_COMMODITIES.get(lookup_key)
        if not commodities:
            continue
        for asset in commodities:
            if asset not in seen_assets:
                seen_assets.add(asset)
                matched_assets.append((asset, label_text, src))

    return [
        _ResolvedCandidate(
            asset=asset,
            role="industry_only",
            evidence_tier="industry_label",
            evidence_source=src,
            evidence_date=board_date,
            basis_note_zh=f"行业/板块分类标签「{label_text}」（缺少公司主营分部明细，仅提示可能相关）",
            basis_note_en=f"Industry classification label '{label_text}' (no company segment breakdown; relevance hint only)",
            weight=0.5,
            diversified=len(matched_assets) >= 2,
        )
        for asset, label_text, src in matched_assets[:_MAX_LINKS_PER_STOCK]
    ]


# ---------------------------------------------------------------------------
# Commodity quote & comparability evaluation (reusing Issue #2823 / #2831 state)
# ---------------------------------------------------------------------------
def _is_window_comparable(window: Optional[CrossAssetChangeWindow], item: CrossAssetItem) -> bool:
    if window is None or item.status != "ok" or item.stale:
        return False
    if item.is_proxy or item.series_type == "continuous":
        return False
    if item.symbol and str(item.symbol).strip().upper().endswith("=F"):
        return False
    if window.state != "comparable" or window.rollover_detected is True:
        return False
    if not window.start or not window.end or window.start >= window.end:
        return False
    if item.as_of and window.end != item.as_of:
        return False
    if (
        window.start_contract_month
        and window.end_contract_month
        and window.start_contract_month != window.end_contract_month
    ):
        return False
    return True


def _is_rollover_window(window: Optional[CrossAssetChangeWindow]) -> bool:
    if window is None:
        return False
    if window.state == "rollover" or window.rollover_detected is True:
        return True
    if (
        window.start_contract_month
        and window.end_contract_month
        and window.start_contract_month != window.end_contract_month
    ):
        return True
    return False


def _format_pct(pct: float) -> str:
    if pct == 0.0:
        return "0.00%"
    if 0.0 < abs(pct) < 0.005:
        return "+<0.01%" if pct > 0 else "-<0.01%"
    return f"{pct:+.2f}%"


def _evaluate_commodity_fact(
    asset: str,
    item: Optional[CrossAssetItem],
    *,
    zh: bool,
) -> _EvaluatedCommodityFact:
    """Evaluate a commodity quote item into a structured window-aware fact record."""
    name = (_COMMODITY_NAMES_ZH if zh else _COMMODITY_NAMES_EN).get(asset, asset)
    lims: List[str] = []

    if item is None or item.status != "ok" or item.value is None or not math.isfinite(item.value):
        err_code = sanitize_linkage_text(getattr(item, "error", None) or "unavailable", max_len=32)
        src_note = sanitize_linkage_text(getattr(item, "source", None) or "n/a", max_len=32)
        lims.append(f"commodity_quote_missing:{err_code}")
        if zh:
            fact = f"{name}期货行情暂不可用（状态：{err_code}，来源：{src_note}），暂停商品价格方向推断。"
        else:
            fact = f"{name} futures quote unavailable (reason: {err_code}, source: {src_note}); directional inference suspended."
        return _EvaluatedCommodityFact("missing", "none", None, None, None, fact, tuple(lims))

    decimals = _COMMODITY_DECIMALS.get(asset, 2)
    price_str = f"{item.value:,.{decimals}f}"
    currency = sanitize_linkage_text(item.currency or "", max_len=8).upper()
    unit = _UNIT_LABELS.get(str(item.quote_unit or "").lower(), "")
    unit_str = f" {currency}/{unit}" if (currency and unit) else (f" {currency}" if currency else "")
    symbol = sanitize_linkage_text(item.symbol or asset, max_len=24)
    exchange = sanitize_linkage_text(item.exchange or "", max_len=12)
    contract_month = sanitize_linkage_text(item.contract_month or "", max_len=10)
    as_of = _clean_iso_date(item.as_of) or ("未知日期" if zh else "unknown-date")
    source = _clean_source_token(item.source, "unknown_source")
    raw_basis = str(item.price_basis or "").strip().lower()
    basis_zh = _PRICE_BASIS_ZH.get(raw_basis, "报价")
    basis_en = _PRICE_BASIS_EN.get(raw_basis, "price")

    inst_parts = [p for p in (name, symbol, exchange, contract_month) if p]
    inst_header = " ".join(inst_parts)

    is_proxy = bool(item.is_proxy) or item.series_type == "continuous" or symbol.upper().endswith("=F")
    if item.stale:
        lims.append("commodity_quote_stale")
        if zh:
            fact = f"{inst_header} {basis_zh} {price_str}{unit_str}（截止 {as_of}，来源 {source}），数据滞后，暂停涨跌方向传导判断。"
        else:
            fact = f"{inst_header} {basis_en} {price_str}{unit_str} (as of {as_of}, source {source}) is stale; directional inference suspended."
        return _EvaluatedCommodityFact("non_comparable", "none", None, None, None, fact, tuple(lims))

    if is_proxy:
        lims.append("continuous_proxy_roll_unverified")
        if zh:
            fact = f"{inst_header} 连续合约代理价 {price_str}{unit_str}（截止 {as_of}，来源 {source}），换月价差未确认，暂停1日/5日方向推断。"
        else:
            fact = f"{inst_header} continuous proxy {price_str}{unit_str} (as of {as_of}, source {source}); rollover unverified, 1d/5d returns suspended."
        return _EvaluatedCommodityFact("non_comparable", "none", None, None, None, fact, tuple(lims))

    w5 = item.window_5d
    w1 = item.window_1d
    w5_ok = (
        item.change_5d_pct is not None
        and math.isfinite(item.change_5d_pct)
        and _is_window_comparable(w5, item)
    )
    w1_ok = (
        item.change_pct is not None
        and math.isfinite(item.change_pct)
        and _is_window_comparable(w1, item)
    )

    if _is_rollover_window(w5):
        lims.append("window_5d_rollover_suspended")
    if _is_rollover_window(w1):
        lims.append("window_1d_rollover_suspended")

    if not w5_ok and not w1_ok:
        roll_win = w5 if _is_rollover_window(w5) else (w1 if _is_rollover_window(w1) else None)
        if roll_win is not None:
            span_cm = ""
            if roll_win.start_contract_month and roll_win.end_contract_month:
                span_cm = f" {roll_win.start_contract_month}→{roll_win.end_contract_month}"
            if zh:
                fact = (
                    f"{inst_header} {basis_zh} {price_str}{unit_str}（截止 {as_of}，来源 {source}），"
                    f"区间发生合约换月{span_cm}导致跨期不可比，不能将换月跳空视作真实涨跌。"
                )
            else:
                fact = (
                    f"{inst_header} {basis_en} {price_str}{unit_str} (as of {as_of}, source {source}); "
                    f"contract rollover{span_cm} makes return windows non-comparable."
                )
        else:
            state_code = sanitize_linkage_text(
                (w5.state if w5 is not None else (w1.state if w1 is not None else "window_unverified")),
                max_len=32,
            )
            lims.append(f"commodity_window_non_comparable:{state_code}")
            if zh:
                fact = f"{inst_header} {basis_zh} {price_str}{unit_str}（截止 {as_of}，来源 {source}），历史可比窗口不足（{state_code}），暂停涨跌幅判断。"
            else:
                fact = f"{inst_header} {basis_en} {price_str}{unit_str} (as of {as_of}, source {source}); comparable return window unavailable ({state_code})."
        return _EvaluatedCommodityFact("non_comparable", "none", None, None, None, fact, tuple(lims))

    primary_win: CommodityPrimaryWindow = "5d" if w5_ok else "1d"
    selected_win = w5 if w5_ok else w1
    win_start = _clean_iso_date(selected_win.start) if selected_win is not None else None
    win_end = _clean_iso_date(selected_win.end) if selected_win is not None else None
    primary_pct = float(item.change_5d_pct if w5_ok else item.change_pct)  # type: ignore[arg-type]
    if primary_pct == 0.0:
        state: CommodityPriceState = "flat"
    elif primary_pct > 0.0:
        state = "up"
    else:
        state = "down"

    window_parts: List[str] = []
    if w5_ok and w5 is not None:
        if zh:
            dir_5d = "真实持平" if float(item.change_5d_pct or 0.0) == 0.0 else ("上行" if float(item.change_5d_pct or 0.0) > 0 else "回落")
            window_parts.append(f"近5个交易日（{w5.start}→{w5.end}）{dir_5d} {_format_pct(float(item.change_5d_pct or 0.0))}")
        else:
            dir_5d = "truly flat" if float(item.change_5d_pct or 0.0) == 0.0 else ("up" if float(item.change_5d_pct or 0.0) > 0 else "down")
            window_parts.append(f"5d ({w5.start}→{w5.end}) {dir_5d} {_format_pct(float(item.change_5d_pct or 0.0))}")
    elif _is_rollover_window(w5):
        window_parts.append("5日窗口因换月暂停可比" if zh else "5d suspended due to rollover")

    if w1_ok and w1 is not None:
        if zh:
            dir_1d = "持平" if float(item.change_pct or 0.0) == 0.0 else ("涨" if float(item.change_pct or 0.0) > 0 else "跌")
            window_parts.append(f"1日（{w1.start}→{w1.end}）{dir_1d} {_format_pct(float(item.change_pct or 0.0))}")
        else:
            dir_1d = "flat" if float(item.change_pct or 0.0) == 0.0 else ("up" if float(item.change_pct or 0.0) > 0 else "down")
            window_parts.append(f"1d ({w1.start}→{w1.end}) {dir_1d} {_format_pct(float(item.change_pct or 0.0))}")

    win_summary = "，".join(window_parts) if zh else "; ".join(window_parts)
    if zh:
        fact = f"{inst_header} {basis_zh} {price_str}{unit_str}，{win_summary}（截止 {as_of}，来源 {source}）。"
    else:
        fact = f"{inst_header} {basis_en} {price_str}{unit_str}; {win_summary} (as of {as_of}, source {source})."
    return _EvaluatedCommodityFact(state, primary_win, win_start, win_end, primary_pct, fact, tuple(lims))


# ---------------------------------------------------------------------------
# Role × Price-State transmission narratives & prior-trend conflict detection
# ---------------------------------------------------------------------------
def _coerce_trend_mapping(prior_trend: Any) -> Optional[Dict[str, Any]]:
    """Normalize TrendAnalysisResult / dict / SimpleNamespace while rejecting mock placeholders."""
    if prior_trend is None:
        return None
    if type(prior_trend).__module__.startswith("unittest.mock"):
        return None
    if isinstance(prior_trend, Mapping):
        return dict(prior_trend)
    to_dict = getattr(prior_trend, "to_dict", None)
    if callable(to_dict):
        try:
            mapped = to_dict()
            if isinstance(mapped, Mapping):
                return dict(mapped)
        except Exception:
            pass
    if is_dataclass(prior_trend) and not isinstance(prior_trend, type):
        return {f.name: getattr(prior_trend, f.name) for f in fields(prior_trend)}
    obj_vars = getattr(prior_trend, "__dict__", None)
    if isinstance(obj_vars, Mapping) and obj_vars:
        return dict(obj_vars)
    return None


def _localize_trend_token(raw_token: str, table: Mapping[str, Mapping[str, str]], *, zh: bool) -> str:
    cleaned = raw_token.strip()
    if not cleaned:
        return ""
    entry = table.get(cleaned) or table.get(cleaned.lower())
    if entry is not None:
        return entry["zh" if zh else "en"]
    return cleaned


def _extract_prior_trend_stance(
    prior_trend: Any,
    *,
    explicit_trend_as_of: Optional[str] = None,
    fallback_date: Optional[str] = None,
    zh: bool = True,
) -> Tuple[Optional[str], Optional[str], str]:
    """Return ``(stance: 'bullish'|'bearish'|None, anchor_date, localized_short_label)``.

    Strips non-schema metadata keys (``date``, ``as_of``) before calling
    ``is_trend_result_populated`` so sparse zero-score placeholders are never
    misclassified as bearish signals.
    """
    mapped = _coerce_trend_mapping(prior_trend)
    if not mapped:
        return None, explicit_trend_as_of or fallback_date, ""

    as_of = (
        _clean_iso_date(explicit_trend_as_of)
        or _clean_iso_date(mapped.get("as_of") or mapped.get("date"))
        or fallback_date
    )
    risk_factors = mapped.get("risk_factors")
    if isinstance(risk_factors, (list, tuple, set)) and INSUFFICIENT_DATA_RISK_FACTOR in risk_factors:
        return None, as_of, ""

    explicit_stance = str(mapped.get("stance") or "").strip().lower()
    ts_obj = mapped.get("trend_status")
    bs_obj = mapped.get("buy_signal")
    trend_status = str(getattr(ts_obj, "value", ts_obj) or "").strip()
    buy_signal = str(getattr(bs_obj, "value", bs_obj) or "").strip()
    localized_ts = _localize_trend_token(trend_status, _TREND_STATUS_TRANSLATIONS, zh=zh)
    localized_bs = _localize_trend_token(buy_signal, _BUY_SIGNAL_TRANSLATIONS, zh=zh)
    label = sanitize_linkage_text(
        " / ".join(p for p in (localized_ts, localized_bs) if p),
        max_len=48,
    )
    if explicit_stance in {"bullish", "bearish"}:
        return explicit_stance, as_of, label or explicit_stance

    # Strip non-schema metadata keys (date/as_of/stance/etc.) before population check!
    schema_only_map = {k: v for k, v in mapped.items() if k in _TREND_ALL_SCHEMA_FIELDS}
    if not is_trend_result_populated(schema_only_map):
        return None, as_of, ""

    ts_norm = trend_status.lower()
    bs_norm = buy_signal.lower()
    if ts_norm in {"盘整", "consolidation"} and bs_norm in {"观望", "持有", "wait", "watch", "hold"}:
        return None, as_of, label

    score = mapped.get("signal_score")
    numeric_score: Optional[float] = None
    if isinstance(score, (int, float)) and not isinstance(score, bool) and math.isfinite(score):
        numeric_score = float(score)

    bullish_tokens = {"强烈买入", "买入", "强势多头", "多头排列", "strong_buy", "buy", "strong_bull", "bull"}
    bearish_tokens = {"强烈卖出", "卖出", "减仓", "强势空头", "空头排列", "strong_sell", "sell", "reduce", "strong_bear", "bear"}
    if ts_norm in bullish_tokens or bs_norm in bullish_tokens or (numeric_score is not None and numeric_score >= 65.0):
        return "bullish", as_of, label or "bullish"
    if ts_norm in bearish_tokens or bs_norm in bearish_tokens or (
        numeric_score is not None and 0.0 < numeric_score <= 35.0
    ):
        return "bearish", as_of, label or "bearish"
    return None, as_of, label


def _adapt_disclosed_pending_verification(
    default_pending: str,
    *,
    hedging_disclosed: bool,
    pricing_cycle_disclosed: bool,
    zh: bool,
) -> str:
    """Adapt pending_verification text when hedging and/or repricing cycle are already disclosed."""
    if not hedging_disclosed and not pricing_cycle_disclosed:
        return default_pending
    if hedging_disclosed and pricing_cycle_disclosed:
        if zh:
            return "虽已披露套保比例与调价/结算周期，但合同实际执行穿透率、库存成本结转滞后及当期加工/实现价差仍尚待确认，暂不能直接量化利润率变动。"
        return (
            "Although hedging ratio and repricing/settlement cycle are disclosed, realized contract pass-through "
            "execution, inventory cost-accounting lag, and current processing/realized spreads still require verification."
        )
    if hedging_disclosed:
        if zh:
            return "虽已披露套保比例，但订单调价/结算周期、联动合同穿透率、库存成本结转及当期加工/实现价差仍尚待确认，暂不能直接判断利润率变化。"
        return (
            "Although hedging ratio is disclosed, order repricing/settlement cycle, pass-through contract coverage, "
            "inventory cost accounting, and processing/realized spreads remain to be verified."
        )
    if zh:
        return "虽已披露调价/结算周期，但套期保值比例、敞口库存成本结转及当期加工/实现价差仍尚待确认，暂不能直接判断利润率变化。"
    return (
        "Although repricing/settlement cycle is disclosed, hedging ratio, unhedged inventory cost accounting, "
        "and current processing/realized spreads remain to be verified."
    )


def _build_role_transmission(
    candidate: _ResolvedCandidate,
    current_eval: _EvaluatedCommodityFact,
    *,
    commodity_as_of: Optional[str],
    prior_stance: Optional[str],
    prior_as_of: Optional[str],
    prior_label: str,
    peer_evals: Mapping[str, _EvaluatedCommodityFact],
    zh: bool,
) -> Tuple[str, str, str, Optional[str], bool, List[str]]:
    """Build ``(company_linkage, pending_verification, counter_evidence, conflict_note, allow_direction, lims)``."""
    price_state = current_eval.price_state
    asset = candidate.asset
    role = candidate.role
    cname = (_COMMODITY_NAMES_ZH if zh else _COMMODITY_NAMES_EN).get(asset, asset)
    basis = candidate.basis_note_zh if zh else candidate.basis_note_en
    lims: List[str] = []

    if not candidate.hedging_disclosed and not candidate.pricing_cycle_disclosed:
        lims.append("undisclosed_hedging_and_pricing_cycle")
    elif not candidate.hedging_disclosed:
        lims.append("undisclosed_hedging")
    elif not candidate.pricing_cycle_disclosed:
        lims.append("undisclosed_pricing_cycle")
    if candidate.diversified:
        lims.append("diversified_multi_commodity")
    if candidate.unverified_provenance:
        lims.append("unverified_disclosure_provenance")
    if candidate.conflicting_roles:
        lims.append("conflicting_or_integrated_roles")

    # 1. Industry-label-only (or unverified anonymous disclosure): strictly non-directional!
    if role == "industry_only":
        lims.append("industry_label_only_no_direction")
        if zh:
            company_linkage = f"{basis}；尚未确认公司在{cname}产业链的可追溯主营环节（上游采选/中游冶炼/下游用料），禁止推断受益或受损方向。"
            pending = "需核对带来源与报告期的年报/半年报主营构成、原材料采购或矿产自给披露，确认实际敞口前暂不作利润方向判断。"
            counter = "若公司实际主营为无关细分产品或纯代工服务，该商品价格波动对公司业绩无实质传导。"
        else:
            company_linkage = f"{basis}; specific traceable value-chain role (upstream/midstream/downstream) is unverified — never infer directional profit benefit or harm."
            pending = "Verify dated revenue breakdown, raw-material procurement, or self-sufficiency in company filings before inferring earnings impact."
            counter = "If actual operations focus on unrelated sub-segments or fixed-fee tolling, commodity swings will not materially transmit to earnings."
        return company_linkage, pending, counter, None, False, lims

    comparable_move = price_state in {"up", "down"}
    allow_direction = comparable_move and role in {
        "upstream_miner",
        "upstream_producer",
        "downstream_cable_fabricator",
        "downstream_processor",
        "downstream_consumer",
    }

    # Cross-commodity divergence requires identical window horizon AND identical (start, end) dates.
    divergent_peers: List[str] = []
    if (
        price_state in {"up", "down", "flat"}
        and current_eval.primary_window in {"5d", "1d"}
        and current_eval.window_start
        and current_eval.window_end
    ):
        for other_asset, other_eval in peer_evals.items():
            if other_asset == asset:
                continue
            if (
                other_eval.price_state in {"up", "down", "flat"}
                and other_eval.primary_window == current_eval.primary_window
                and other_eval.window_start == current_eval.window_start
                and other_eval.window_end == current_eval.window_end
                and other_eval.price_state != price_state
            ):
                divergent_peers.append(
                    (_COMMODITY_NAMES_ZH if zh else _COMMODITY_NAMES_EN).get(other_asset, other_asset)
                )
    div_note_zh = ""
    div_note_en = ""
    if candidate.diversified:
        if divergent_peers:
            lims.append("multi_commodity_divergence")
            peers_str = "、".join(divergent_peers)
            div_note_zh = f"公司业务多元且关联品种（与{peers_str}）走势分化，需按各分部营收与毛利占比综合权衡，不可用单一品种外推整体业绩。"
            div_note_en = f" Diversified business with divergent linked commodities ({', '.join(divergent_peers)}); weight by segment gross-profit mix rather than extrapolating from one commodity."
        else:
            div_note_zh = "公司业务多元，单一商品波动不等同于整体盈利同等幅度变化，需结合分部占比核对。"
            div_note_en = " Diversified business; weight exposure by segment revenue/gross-profit share rather than assuming 1:1 company-wide sensitivity."

    # 2. Upstream miners / oil & gas E&P producers
    if role in {"upstream_miner", "upstream_producer"}:
        if zh:
            if price_state == "up":
                move_clause = f"近期{cname}价格上行对自产资源销售收入端构成潜在顺风，但不直接等同于当期净利润增厚"
            elif price_state == "down":
                move_clause = f"近期{cname}价格回落对自产资源实现售价与收入端构成潜在压力"
            elif price_state == "flat":
                move_clause = f"近期{cname}价格真实持平（0.00%），当期边际价格驱动中性，收入弹性主要取决于产销量变化"
            else:
                move_clause = f"公司自产资源收入端与{cname}价格相关，但当前期货涨跌窗口不可比或缺失，暂不作方向推断"
            company_linkage = f"{basis}；{move_clause}。{div_note_zh}".strip()
            if asset == "CRUDE_OIL":
                default_pending = "实际实现油价贴水（WTI与布伦特/本地结算基准价差）、桶油完全成本、特别收益金/资源税费及套保锁价比例尚待确认。"
                counter = "若公司高比例远期套保锁定旧价、产销量下滑、或成本税费同步抬升，油价变动对利润的传导将被削弱甚至反转。"
            else:
                default_pending = "自产矿销量占比（对比低毛利外购冶炼/贸易量）、实际实现售价计价周期、矿山品位与完全成本及套保锁价比例尚待确认。"
                counter = f"若公司远期套保头寸锁死价格上限、外购冶炼占比高而自产矿占比低、或矿山减产/成本抬升，将推翻单纯按{cname}涨跌推断的利润方向。"
        else:
            if price_state == "up":
                move_clause = f"recent {cname} gains provide a potential revenue tailwind on self-produced output, though net profit impact is not automatic"
            elif price_state == "down":
                move_clause = f"recent {cname} pullback creates potential pressure on realized selling prices and upstream revenue"
            elif price_state == "flat":
                move_clause = f"recent {cname} price is truly flat (0.00%), leaving marginal price impulse neutral and revenue driven by volume"
            else:
                move_clause = f"upstream revenue relates to {cname}, but return window is missing or non-comparable so directional inference is suspended"
            company_linkage = f"{basis}; {move_clause}.{div_note_en}".strip()
            default_pending = "Realized benchmark pricing lag/discount, self-produced share vs trading/smelting mix, unit extraction cost, and forward hedging ratio remain to be verified."
            counter = "Heavy forward price hedges, production/grade shortfalls, or concurrent cost/royalty inflation would invalidate direct earnings extrapolation."

    # 3. Midstream copper/precious smelters & crude refiners (spread-driven!)
    elif role in {"midstream_smelter", "midstream_refiner"}:
        if zh:
            if asset == "CRUDE_OIL":
                company_linkage = (
                    f"{basis}；炼化盈利核心取决于成品油/化工品裂解价差与原油在途库存损益，不能将原油单边涨跌直接判为利好或利空。{div_note_zh}"
                ).strip()
                default_pending = "成品油及芳烃/烯烃裂解价差、原油在途与库存计价周期、国内成品油调价机制影响及套保比例尚待确认，暂不能直接判断毛利变化。"
                counter = "原油上涨若源于供给冲击且下游需求疲软导致裂解价差收窄，炼厂毛利反而承压；原油下跌若伴随高价库存跌价，短期业绩亦可能受损。"
            else:
                company_linkage = (
                    f"{basis}；中游冶炼外购矿石原料与产出金属同步随{cname}计价，盈利核心在TC/RC粗炼精炼加工费、副产品（如硫酸/伴生贵金属）及原料自给率，而非单纯金属单边涨跌。{div_note_zh}"
                ).strip()
                default_pending = "长单与现货TC/RC加工费水平、精矿原料自给率、敞口库存套保匹配度及副产品价格尚待确认，暂不能仅凭期货涨跌判断利润变化。"
                counter = f"若{cname}上涨由矿端紧缺驱动并伴随现货TC/RC加工费大幅压缩，纯冶炼环节利润反而可能受损；完全套保的加工敞口也会抵消单边价格弹性。"
        else:
            if asset == "CRUDE_OIL":
                company_linkage = (
                    f"{basis}; refining profitability hinges on fuel/petrochemical crack spreads and crude transit inventory lag rather than standalone crude price direction.{div_note_en}"
                ).strip()
                default_pending = "Refined product/chemical crack spreads, crude inventory accounting lag, regulated fuel pricing adjustments, and hedging ratios remain to be verified."
                counter = "Rising crude paired with weak downstream demand can compress crack spreads, while falling crude can trigger FIFO/weighted-average inventory write-downs."
            else:
                company_linkage = (
                    f"{basis}; custom smelting buys concentrate and sells refined metal on {cname}-linked formulas, so margins depend primarily on TC/RC processing charges, by-product credits, and ore self-sufficiency.{div_note_en}"
                ).strip()
                default_pending = "Contract/spot TC/RC charges, concentrate self-sufficiency ratio, inventory hedging match, and sulfuric-acid/by-product credits remain unverified."
                counter = f"If {cname} rises due to concentrate tightness while spot TC/RC collapses, pure smelting margins can contract despite higher metal prices."

    # 4. Integrated or conflicting multi-stage exposure (directional inference disabled!)
    elif role == "integrated_producer_processor":
        stages_set = set(candidate.matched_stages)
        has_upstream_stage = (not stages_set) or ("upstream" in stages_set) or ("integrated" in stages_set)
        has_midstream_stage = (not stages_set) or ("midstream" in stages_set) or ("integrated" in stages_set)
        if not has_upstream_stage:
            if zh:
                company_linkage = (
                    f"{basis}；公司同时涉及{cname}中游冶炼/炼化加工与下游制造用料环节（未见自产矿山/油气上游披露），价格波动在加工价差与原料采购成本间传导机制不同，暂停单边方向推断。{div_note_zh}"
                ).strip()
                default_pending = "中游加工与下游制造各自的营收毛利占比、加工费/裂解价差、下游订单顺价周期、库存成本及套保比例尚待确认，需拆分板块核对。"
                counter = "若中游加工费收窄与下游原料成本未能顺畅转嫁同步发生（或未套保高价库存跌价），综合毛利可能双向承压，不可按上游资源企业外推。"
            else:
                company_linkage = (
                    f"{basis}; operations span midstream smelting/refining and downstream fabrication/consumption (with no upstream self-produced resource disclosed), creating distinct spread vs input-cost dynamics and suspending one-sided directional inference.{div_note_en}"
                ).strip()
                default_pending = "Segment revenue/gross-profit split between midstream processing and downstream fabrication, processing spreads, order pass-through lag, inventory cost accounting, and hedging remain to be verified."
                counter = "Concurrent midstream spread compression and incomplete downstream cost pass-through (or unhedged inventory write-downs) can pressure margins from both ends."
        elif not has_midstream_stage and "downstream" in stages_set:
            if zh:
                company_linkage = (
                    f"{basis}；公司同时涉及{cname}上游自产资源与下游制造耗材环节，价格波动在资源销售收入与下游原料成本间存在内部对冲，暂停单边方向推断。{div_note_zh}"
                ).strip()
                default_pending = "上游自产对外销售与内部自用/下游外购占比、下游顺价周期、库存成本及套保头寸尚待确认，需拆分板块核对。"
                counter = "若下游耗用原料体量远大于上游自产资源且终端顺价受阻（或高比例套保），整体业绩弹性将显著偏离纯上游资源企业。"
            else:
                company_linkage = (
                    f"{basis}; operations span upstream self-produced resources and downstream manufacturing consumption, creating internal revenue-vs-cost offset when {cname} moves and suspending one-sided directional inference.{div_note_en}"
                ).strip()
                default_pending = "Upstream external sales vs downstream feedstock consumption ratio, order pass-through lag, inventory cost accounting, and hedging remain to be verified."
                counter = "If downstream input consumption exceeds self-produced output while pass-through lags, net earnings sensitivity will diverge from pure upstream producers."
        else:
            if zh:
                company_linkage = (
                    f"{basis}；公司兼具{cname}上游自产资源与中下游冶炼/炼化加工敞口，价格波动在内部各板块间存在对冲或分化，暂停单边方向推断。{div_note_zh}"
                ).strip()
                default_pending = "各业务环节营收与毛利占比、自产资源自给率、加工费/裂解价差、库存成本及集团套保头寸尚待确认，需拆分板块核对。"
                counter = "若外购加工或下游耗材体量远大于自产资源且加工价差恶化（或集团高比例套保），整体业绩弹性将显著偏离上游纯资源企业。"
            else:
                company_linkage = (
                    f"{basis}; multi-stage exposure across upstream production and midstream/downstream processing creates internal offset when {cname} moves, suspending one-sided directional inference.{div_note_en}"
                ).strip()
                default_pending = "Segment revenue/gross-profit mix, self-sufficiency ratio, processing/crack spreads, inventory cost accounting, and group hedging remain to be verified."
                counter = "Compression in midstream/downstream processing spreads or high group hedging can offset upstream realization gains."

    # 5. Downstream cable / copper fabricator / gold jewelry / silver paste / airline fuel consumer
    else:
        if asset == "CRUDE_OIL":
            if zh:
                if price_state == "up":
                    move_clause = "公司运营以航油/燃油为重要营业成本项（受国际原油基准传导），近期油价上行意味着燃油成本与航煤裂解价差压力值得重点关注"
                elif price_state == "down":
                    move_clause = "公司运营以航油/燃油为重要营业成本项（受国际原油基准传导），近期油价回落有助于缓解边际燃油成本压力，但需结合航煤裂解价差与燃油附加费调整评估"
                elif price_state == "flat":
                    move_clause = "公司运营以航油/燃油为重要营业成本项（受国际原油基准传导），近期原油期货真实持平（0.00%），燃油成本边际冲击暂偏中性"
                else:
                    move_clause = "公司运营燃油成本受国际原油传导，但当前期货窗口不可比或缺失，暂不推断燃油成本边际方向"
                company_linkage = f"{basis}；{move_clause}。{div_note_zh}".strip()
                default_pending = "燃油附加费调整覆盖率、航煤与WTI原油裂解价差、燃油套保比例及客货票价转嫁能力尚待确认，暂不能直接量化利润变动。"
                counter = "若票价/运价与燃油附加费顺畅转嫁成本，或航煤裂解价差走弱/燃油套保锁定成本，油价波动对净利率的冲击将显著弱于预期。"
            else:
                if price_state == "up":
                    move_clause = "jet/bunker fuel is a major operating expense linked to crude benchmarks; recent crude gains flag fuel-cost and crack-spread pressure to monitor"
                elif price_state == "down":
                    move_clause = "jet/bunker fuel is a major operating expense linked to crude benchmarks; recent crude pullback eases marginal fuel cost, subject to jet-fuel crack spreads and surcharge adjustments"
                elif price_state == "flat":
                    move_clause = "jet/bunker fuel cost links to crude benchmarks; recent crude futures are truly flat (0.00%), leaving marginal fuel-cost impulse neutral"
                else:
                    move_clause = "operating fuel cost links to crude benchmarks, but return window is missing/non-comparable so directional fuel-cost inference is suspended"
                company_linkage = f"{basis}; {move_clause}.{div_note_en}".strip()
                default_pending = "Fuel-surcharge pass-through coverage, jet-fuel-to-WTI crack spreads, fuel hedging ratio, and fare pricing power remain unverified; earnings impact cannot be quantified directly."
                counter = "Strong fare and fuel-surcharge pass-through, narrower jet-fuel crack spreads, or locked-in fuel hedges can materially dampen crude-driven margin swings."
        elif asset == "GOLD":
            if zh:
                if price_state == "up":
                    move_clause = "公司采购黄金原料用于首饰加工批发零售，近期金价上行推升补库资金占用，需同步关注黄金租赁损益与终端克重消费弹性"
                elif price_state == "down":
                    move_clause = "公司采购黄金原料用于首饰加工批发零售，近期金价回落降低边际补库成本，但需关注自营库存成本跌价与终端观望情绪"
                elif price_state == "flat":
                    move_clause = "公司采购黄金原料用于首饰加工批发零售，近期金价真实持平（0.00%），原料端边际价格冲击暂偏中性"
                else:
                    move_clause = "公司黄金首饰加工零售业务关联黄金原料采购，但当前期货窗口不可比或缺失，暂不推断成本边际方向"
                company_linkage = f"{basis}；{move_clause}。{div_note_zh}".strip()
                default_pending = "黄金租赁对冲比例、加盟批发（按克加工费）与自营一口价库存成本占比、以及金价波动对终端消费克重需求的影响尚待确认。"
                counter = "若以加盟周转赚取固定加工费且黄金租赁全额对冲库存，单边金价波动对毛利影响有限；反之金价急涨抑制终端动销可能拖累周转。"
            else:
                if price_state == "up":
                    move_clause = "bullion procurement drives jewelry fabrication/retail input cost; recent gold gains raise restocking outlay while interacting with gold-loan hedges and retail demand elasticity"
                elif price_state == "down":
                    move_clause = "bullion procurement drives jewelry fabrication/retail input cost; recent gold pullback lowers marginal restocking cost, though inventory valuation and buyer wait-and-see sentiment warrant review"
                elif price_state == "flat":
                    move_clause = "bullion procurement drives jewelry input cost; recent gold futures are truly flat (0.00%), leaving marginal raw-material impulse neutral"
                else:
                    move_clause = "jewelry fabrication/retail cost links to gold bullion procurement, but return window is missing/non-comparable so directional inference is suspended"
                company_linkage = f"{basis}; {move_clause}.{div_note_en}".strip()
                default_pending = "Gold-loan/leasing hedge ratio, wholesale per-gram fee mix vs self-operated fixed-price inventory cost, and retail demand elasticity remain to be verified."
                counter = "High-turnover wholesale tolling ('bullion + per-gram fee') with matched gold-loan hedging neutralizes directional gold swings, whereas sharp gold spikes can curb retail volume."
        elif asset == "SILVER":
            if zh:
                if price_state == "up":
                    move_clause = "公司采购银粉作为核心生产原料，近期银价上行抬升原材料采购与营运资金压力，需重点跟踪加工费顺价与下游组件端接受度"
                elif price_state == "down":
                    move_clause = "公司采购银粉作为核心生产原料，近期银价回落有助于缓解边际采购与垫资压力，但需核对在库银粉库存成本跌价与加工费重谈情况"
                elif price_state == "flat":
                    move_clause = "公司采购银粉作为核心生产原料，近期白银期货真实持平（0.00%），原料成本边际冲击暂偏中性"
                else:
                    move_clause = "公司生产成本高度关联银粉采购，但当前白银期货窗口不可比或缺失，暂不推断成本边际方向"
                company_linkage = f"{basis}；{move_clause}。{div_note_zh}".strip()
                default_pending = "“银点价+加工费”结算穿透率、银粉库存周转与套保比例、以及下游组件厂少银/铜电镀替代进度尚待确认。"
                counter = "若银价通过点价机制实时传导且库存完全套保，利润主要取决于出货量与加工费；若银价过高加速下游降银耗，反而可能压制需求。"
            else:
                if price_state == "up":
                    move_clause = "silver powder feedstock dominates production cost; recent silver gains raise raw-material and working-capital pressure alongside downstream pass-through scrutiny"
                elif price_state == "down":
                    move_clause = "silver powder feedstock dominates production cost; recent silver pullback eases marginal procurement outlay, subject to inventory write-downs and conversion-fee repricing"
                elif price_state == "flat":
                    move_clause = "silver powder feedstock dominates production cost; recent silver futures are truly flat (0.00%), leaving marginal feedstock impulse neutral"
                else:
                    move_clause = "manufacturing cost links closely to silver powder procurement, but return window is missing/non-comparable so directional cost inference is suspended"
                company_linkage = f"{basis}; {move_clause}.{div_note_en}".strip()
                default_pending = "Spot-silver-plus-conversion-fee pass-through coverage, silver-powder inventory hedging ratio, and downstream PV silver-thrifting substitution pace remain unverified."
                counter = "Real-time spot pass-through paired with hedged inventory leaves margins driven by shipment volume and conversion fees, whereas high silver prices can accelerate PV silver thrifting."
        else:
            if zh:
                if price_state == "up":
                    move_clause = f"公司采购电解铜/铜材作为重要营业成本项，近期{cname}期货上行意味着原料采购成本与营运资金占用端值得重点关注"
                elif price_state == "down":
                    move_clause = f"公司采购电解铜/铜材作为重要成本项，近期{cname}期货回落有助于缓解新签订单边际采购成本压力，但需关注前期高价库存减值与客户重新议价"
                elif price_state == "flat":
                    move_clause = f"公司采购电解铜/铜材作为核心成本项，近期{cname}期货真实持平（0.00%），成本端边际冲击暂偏中性"
                else:
                    move_clause = f"公司成本端关联电解铜/铜材采购，但当前{cname}期货窗口不可比或缺失，暂不推断成本边际方向"
                company_linkage = f"{basis}；{move_clause}。{div_note_zh}".strip()
                default_pending = "订单调价周期、“铜价联动+加工费”闭口合同占比、套保比例和库存成本不明，暂不能直接判断利润率变化；下一步核对公司披露和加工价差。"
                counter = "若订单执行严格“原材料价格联动+加工费”闭口背靠背锁铜，铜价上涨未必侵蚀单位毛利；反之铜价下跌时若持有未套保高价库存，可能计提存货跌价。"
            else:
                if price_state == "up":
                    move_clause = "company procures copper cathode/rod as core conductor input; recent copper gains flag raw-material cost and working-capital pressure to monitor"
                elif price_state == "down":
                    move_clause = "company procures copper cathode/rod as core conductor input; recent copper pullback eases marginal input cost, though high-cost inventory write-downs and customer repricing warrant review"
                elif price_state == "flat":
                    move_clause = "company procures copper cathode/rod as core conductor input; recent copper futures are truly flat (0.00%), leaving marginal input-cost impulse neutral"
                else:
                    move_clause = "cost structure links to copper cathode/rod procurement, but return window is missing/non-comparable so directional cost inference is suspended"
                company_linkage = f"{basis}; {move_clause}.{div_note_en}".strip()
                default_pending = "Order repricing cycle, copper-linked cost-plus contract share, hedging ratio, and inventory cost accounting remain undisclosed; profit change cannot be inferred yet — check filings and conversion spreads next."
                counter = "Back-to-back copper-plus-conversion-fee contracts with matched inventory hedging can neutralize raw-material margin squeeze, whereas unhedged high-cost inventory can face write-downs when copper falls."

    pending = _adapt_disclosed_pending_verification(
        default_pending,
        hedging_disclosed=candidate.hedging_disclosed,
        pricing_cycle_disclosed=candidate.pricing_cycle_disclosed,
        zh=zh,
    )

    # 6. Conflict check against prior technical trend (timestamped assumption review!)
    conflict_note: Optional[str] = None
    if allow_direction and prior_stance in {"bullish", "bearish"}:
        is_upstream = role in {"upstream_miner", "upstream_producer"}
        is_downstream_cost = role in {
            "downstream_cable_fabricator",
            "downstream_processor",
            "downstream_consumer",
        }
        commodity_headwind = (is_upstream and price_state == "down") or (is_downstream_cost and price_state == "up")
        commodity_tailwind = (is_upstream and price_state == "up") or (is_downstream_cost and price_state == "down")

        c_time = commodity_as_of or ("最新商品截止日" if zh else "latest commodity cutoff")
        s_time = prior_as_of or ("当前个股分析日" if zh else "stock analysis date")
        s_tag = f"（{prior_label}，截至 {s_time}）" if prior_label else f"（截至 {s_time}）"
        s_tag_en = f" ({prior_label}, as of {s_time})" if prior_label else f" (as of {s_time})"

        if prior_stance == "bullish" and commodity_headwind:
            lims.append("prior_trend_conflict_review")
            if zh:
                assumption = (
                    f"原技术面偏多{s_tag}隐含的销售景气/售价支撑假设"
                    if is_upstream
                    else f"原技术面偏多{s_tag}隐含的原料成本平稳与毛利率维持假设"
                )
                conflict_note = (
                    f"{assumption}与{cname}期货近期逆风（行情截至 {c_time}）存在冲突；"
                    f"复查条件：核对套保/成本转嫁披露、后续加工价差及股价关键均线支撑，"
                    f"证据不足前保留不确定性，不仅凭商品波动机械下调评级或直接改为卖出指令。"
                )
            else:
                assumption = (
                    f"Prior bullish technical stance{s_tag_en} assuming supportive realized pricing"
                    if is_upstream
                    else f"Prior bullish technical stance{s_tag_en} assuming stable input costs/margins"
                )
                conflict_note = (
                    f"{assumption} conflicts with recent {cname} futures headwind (quote as of {c_time}). "
                    f"Review triggers: verify hedging/pass-through disclosures, spreads, and key MA support; "
                    f"do not mechanically downgrade rating or issue sell instructions solely on commodity moves."
                )
        elif prior_stance == "bearish" and commodity_tailwind:
            lims.append("prior_trend_conflict_review")
            if zh:
                assumption = (
                    f"原技术面偏弱{s_tag}对应的售价承压假设"
                    if is_upstream
                    else f"原技术面偏弱{s_tag}对应的原料成本挤压假设"
                )
                conflict_note = (
                    f"{assumption}与{cname}期货边际顺风（行情截至 {c_time}）方向背离；"
                    f"复查条件：确认公司产销/订单转嫁/库存未出现独立恶化且技术面止跌企稳前，"
                    f"保留不确定性，不仅凭商品反弹机械上调评级或直接给出买入指令。"
                )
            else:
                assumption = (
                    f"Prior bearish technical stance{s_tag_en} assuming realized-price weakness"
                    if is_upstream
                    else f"Prior bearish technical stance{s_tag_en} assuming input-cost pressure"
                )
                conflict_note = (
                    f"{assumption} diverges from recent {cname} futures tailwind (quote as of {c_time}). "
                    f"Review triggers: confirm operating volume/inventory/pass-through fundamentals and technical stabilization; "
                    f"do not mechanically upgrade rating or issue buy instructions solely on commodity moves."
                )

    return company_linkage, pending, counter, conflict_note, allow_direction, lims


# ---------------------------------------------------------------------------
# Public resolution APIs (pure, fail-open, cache-isolated)
# ---------------------------------------------------------------------------
def resolve_stock_commodity_links(
    market_context: CrossAssetContext,
    *,
    stock_code: Optional[str] = None,
    stock_name: Optional[str] = None,
    industry: Optional[str] = None,
    fundamental_context: Optional[Mapping[str, Any]] = None,
    business_profile: Any = None,
    prior_trend: Any = None,
    stock_as_of: Optional[str] = None,
    trend_as_of: Optional[str] = None,
    is_index_etf: bool = False,
    report_language: str = "zh",
) -> List[SectorLink]:
    """Build fresh per-stock ``SectorLink`` items from a READ-ONLY market context.

    Never mutates ``market_context``. Returns ``[]`` when no reliable linkage
    exists or on any internal failure (fail-open).
    """
    del stock_name  # Intentionally unused for matching to prevent name-substring false hits.
    try:
        if market_context is None:
            return []
        if _is_index_or_etf_context(fundamental_context, is_index_etf=is_index_etf):
            return []

        lang = normalize_report_language(report_language)
        zh = lang not in ("en", "ko")
        market = str(market_context.market or "cn").strip().lower() or "cn"
        ref_date, cutoff_utc = _resolve_reference_cutoff(market_context, stock_as_of)

        # Priority: Tier 1 (traceable business disclosure) -> Tier 2 (curated mapping) -> Tier 3 (industry label only)
        tier1 = _extract_tier1_business_candidates(
            fundamental_context,
            business_profile,
            ref_date=ref_date,
            cutoff_utc=cutoff_utc,
            market=market,
        )
        tier2 = _extract_tier2_curated_candidates(
            market,
            stock_code,
            ref_date=ref_date,
            cutoff_utc=cutoff_utc,
        )
        candidates: List[_ResolvedCandidate] = []
        if tier1:
            traceable_tier1 = [c for c in tier1 if c.traceable]
            if traceable_tier1:
                candidates = traceable_tier1
            elif tier2:
                # Untrusted anonymous/undated strings must not override dated curated profiles.
                candidates = tier2
            else:
                # Uncurated stock with anonymous/undated disclosure: conservatively downgrade to non-directional.
                candidates = [
                    replace(c, role="industry_only", unverified_provenance=True)
                    for c in tier1
                ]
        elif tier2:
            candidates = tier2
        else:
            candidates = _extract_tier3_industry_candidates(
                market,
                industry,
                fundamental_context,
                ref_date=ref_date,
            )
        if not candidates:
            return []

        commodities_map = market_context.commodities or {}
        eval_by_asset: Dict[str, _EvaluatedCommodityFact] = {}
        for cand in candidates:
            eval_by_asset[cand.asset] = _evaluate_commodity_fact(
                cand.asset,
                commodities_map.get(cand.asset),
                zh=zh,
            )

        effective_stock_date = _clean_iso_date(stock_as_of) or _clean_iso_date(market_context.trade_date)
        prior_stance, prior_as_of, prior_label = _extract_prior_trend_stance(
            prior_trend,
            explicit_trend_as_of=trend_as_of,
            fallback_date=effective_stock_date,
            zh=zh,
        )

        links: List[SectorLink] = []
        for cand in candidates:
            current_eval = eval_by_asset[cand.asset]
            price_state = current_eval.price_state
            primary_window = current_eval.primary_window
            market_fact = current_eval.market_fact
            quote_lims = current_eval.limitations
            item = commodities_map.get(cand.asset)
            commodity_as_of = _clean_iso_date(getattr(item, "as_of", None)) if item is not None else None
            (
                company_linkage,
                pending_verification,
                counter_evidence,
                conflict_note,
                allow_direction,
                role_lims,
            ) = _build_role_transmission(
                cand,
                current_eval,
                commodity_as_of=commodity_as_of,
                prior_stance=prior_stance,
                prior_as_of=prior_as_of,
                prior_label=prior_label,
                peer_evals=eval_by_asset,
                zh=zh,
            )
            combined_lims: List[str] = []
            for code in (*quote_lims, *role_lims):
                if code not in combined_lims:
                    combined_lims.append(code)

            asset_display = (_COMMODITY_NAMES_ZH if zh else _COMMODITY_NAMES_EN).get(cand.asset, cand.asset)
            summary_reason = sanitize_linkage_text(company_linkage, max_len=_MAX_TEXT_LEN)
            links.append(
                SectorLink(
                    asset=cand.asset,
                    asset_name=asset_display,
                    group="commodities",
                    link_reason=summary_reason,
                    role=cand.role,
                    exposure=_ROLE_DEFAULT_EXPOSURE.get(cand.role, "undetermined"),
                    directional_inference_allowed=allow_direction,
                    diversified_business=cand.diversified,
                    evidence_tier=cand.evidence_tier,
                    evidence_source=cand.evidence_source,
                    evidence_date=cand.evidence_date,
                    market_fact=sanitize_linkage_text(market_fact, max_len=_MAX_TEXT_LEN),
                    price_state=price_state,
                    primary_window=primary_window,
                    company_linkage=sanitize_linkage_text(company_linkage, max_len=_MAX_TEXT_LEN),
                    pending_verification=sanitize_linkage_text(pending_verification, max_len=_MAX_TEXT_LEN),
                    counter_evidence=sanitize_linkage_text(counter_evidence, max_len=_MAX_TEXT_LEN),
                    conflict_note=(
                        sanitize_linkage_text(conflict_note, max_len=_MAX_TEXT_LEN)
                        if conflict_note
                        else None
                    ),
                    limitations=combined_lims,
                )
            )
        return links
    except Exception as exc:
        logger.warning(
            "Stock commodity linkage resolution failed for %s, continuing without linkage: %s",
            stock_code,
            exc,
            exc_info=True,
        )
        return []


def resolve_stock_commodity_context(
    market_context: Optional[CrossAssetContext],
    *,
    stock_code: Optional[str] = None,
    stock_name: Optional[str] = None,
    industry: Optional[str] = None,
    fundamental_context: Optional[Mapping[str, Any]] = None,
    business_profile: Any = None,
    prior_trend: Any = None,
    stock_as_of: Optional[str] = None,
    trend_as_of: Optional[str] = None,
    is_index_etf: bool = False,
    report_language: str = "zh",
) -> Optional[CrossAssetContext]:
    """Return a deep-isolated per-stock ``CrossAssetContext`` copy without mutating ``market_context``."""
    if market_context is None:
        return None
    links = resolve_stock_commodity_links(
        market_context,
        stock_code=stock_code,
        stock_name=stock_name,
        industry=industry,
        fundamental_context=fundamental_context,
        business_profile=business_profile,
        prior_trend=prior_trend,
        stock_as_of=stock_as_of,
        trend_as_of=trend_as_of,
        is_index_etf=is_index_etf,
        report_language=report_language,
    )
    return market_context.model_copy(
        update={
            "sector_links": list(links),
            "stock_linkage_evaluated": True,
        },
        deep=True,
    )


# ---------------------------------------------------------------------------
# Persisted report snapshot normalization & historical Markdown rendering
# ---------------------------------------------------------------------------
def _as_dict(value: Any) -> Optional[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


def normalize_persisted_commodity_links(raw_links: Any) -> List[Dict[str, Any]]:
    """Whitelist-normalize persisted commodity linkage records for safe report replay."""
    if not isinstance(raw_links, Sequence) or isinstance(raw_links, (str, bytes)):
        return []
    normalized: List[Dict[str, Any]] = []
    for raw in list(raw_links)[:_MAX_LINKS_PER_STOCK]:
        if isinstance(raw, SectorLink):
            item = raw.to_safe_dict()
        elif isinstance(raw, Mapping):
            item = dict(raw)
        else:
            continue

        group = str(item.get("group") or "commodities").strip().lower()
        if group != "commodities":
            continue
        asset = sanitize_linkage_text(item.get("asset"), max_len=24).upper()
        if asset not in SUPPORTED_COMMODITIES:
            continue

        role = str(item.get("role") or "").strip()
        role_val = role if role in _VALID_ROLES else None
        exposure = str(item.get("exposure") or "").strip()
        exposure_val = exposure if exposure in _VALID_EXPOSURES else None
        tier = str(item.get("evidence_tier") or "").strip()
        tier_val = tier if tier in _VALID_TIERS else None
        pstate = str(item.get("price_state") or "").strip()
        pstate_val = pstate if pstate in _VALID_PRICE_STATES else None
        pwin = str(item.get("primary_window") or "").strip()
        pwin_val = pwin if pwin in _VALID_WINDOWS else None

        market_fact = sanitize_linkage_text(item.get("market_fact"), max_len=_MAX_TEXT_LEN)
        company_linkage = sanitize_linkage_text(item.get("company_linkage"), max_len=_MAX_TEXT_LEN)
        link_reason = sanitize_linkage_text(item.get("link_reason"), max_len=_MAX_TEXT_LEN)
        pending = sanitize_linkage_text(item.get("pending_verification"), max_len=_MAX_TEXT_LEN)
        counter = sanitize_linkage_text(item.get("counter_evidence"), max_len=_MAX_TEXT_LEN)
        conflict = sanitize_linkage_text(item.get("conflict_note"), max_len=_MAX_TEXT_LEN) or None
        if not (market_fact or company_linkage or link_reason):
            continue

        raw_lims = item.get("limitations")
        clean_lims: List[str] = []
        if isinstance(raw_lims, list):
            for lim in raw_lims[:10]:
                tok = sanitize_linkage_text(lim, max_len=64)
                if tok and tok not in clean_lims:
                    clean_lims.append(tok)

        normalized.append(
            {
                "asset": asset,
                "asset_name": sanitize_linkage_text(item.get("asset_name"), max_len=32) or None,
                "group": "commodities",
                "link_reason": link_reason,
                "role": role_val,
                "exposure": exposure_val,
                "directional_inference_allowed": bool(item.get("directional_inference_allowed", False)),
                "diversified_business": bool(item.get("diversified_business", False)),
                "evidence_tier": tier_val,
                "evidence_source": _clean_source_token(item.get("evidence_source"), "") or None,
                "evidence_date": _clean_iso_date(item.get("evidence_date")),
                "market_fact": market_fact,
                "price_state": pstate_val,
                "primary_window": pwin_val,
                "company_linkage": company_linkage,
                "pending_verification": pending,
                "counter_evidence": counter,
                "conflict_note": conflict,
                "limitations": clean_lims,
            }
        )
    return normalized


def extract_persisted_commodity_links(
    raw_result: Any,
    context_snapshot: Any = None,
) -> List[Dict[str, Any]]:
    """Extract frozen analysis-time commodity links from persisted ``raw_result`` or ``context_snapshot``.

    Never queries live market caches or providers, guaranteeing historical reports
    always display the evidence captured when the report was generated.
    """
    raw_map = _as_dict(raw_result)
    if raw_map is not None and "commodity_links" in raw_map:
        return normalize_persisted_commodity_links(raw_map.get("commodity_links"))

    snap_map = _as_dict(context_snapshot)
    if snap_map is not None:
        enhanced = _as_dict(snap_map.get("enhanced_context"))
        if enhanced is not None:
            cross_ctx = _as_dict(enhanced.get("cross_asset_context"))
            if cross_ctx is not None and "sector_links" in cross_ctx:
                return normalize_persisted_commodity_links(cross_ctx.get("sector_links"))
    return []


def format_commodity_linkage_markdown_lines(
    links: Iterable[Any],
    *,
    report_language: str = "zh",
) -> List[str]:
    """Render frozen commodity linkage evidence lines for Markdown reports (empty when unlinked)."""
    normalized = normalize_persisted_commodity_links(list(links or []))
    if not normalized:
        return []

    lang = normalize_report_language(report_language)
    if lang in ("en", "ko"):
        heading = "### ⛓️ Commodity & Business Linkage"
        lbl_fact = "Market Facts"
        lbl_link = "Company Linkage"
        lbl_basis = "Basis"
        lbl_pending = "Pending Verification"
        lbl_counter = "Counter-evidence"
        lbl_conflict = "Assumption Review"
    else:
        heading = "### ⛓️ 商品与业务联动"
        lbl_fact = "市场事实"
        lbl_link = "公司关联"
        lbl_basis = "依据"
        lbl_pending = "尚待确认"
        lbl_counter = "反例/推翻条件"
        lbl_conflict = "冲突复查"

    zh = lang not in ("en", "ko")
    lines: List[str] = [heading, ""]
    for item in normalized:
        asset = item["asset"]
        title = item.get("asset_name") or (_COMMODITY_NAMES_ZH if zh else _COMMODITY_NAMES_EN).get(asset, asset)
        lines.append(f"**{title} ({asset})**")
        if item.get("market_fact"):
            lines.append(f"- **{lbl_fact}**: {item['market_fact']}")
        company_text = item.get("company_linkage") or item.get("link_reason") or ""
        if company_text:
            basis_parts = [p for p in (item.get("evidence_source"), item.get("evidence_date")) if p]
            basis_suffix = f" ({lbl_basis}: {' / '.join(basis_parts)})" if basis_parts else ""
            lines.append(f"- **{lbl_link}**: {company_text}{basis_suffix}")
        if item.get("pending_verification"):
            lines.append(f"- **{lbl_pending}**: {item['pending_verification']}")
        if item.get("counter_evidence"):
            lines.append(f"- **{lbl_counter}**: {item['counter_evidence']}")
        if item.get("conflict_note"):
            lines.append(f"- **{lbl_conflict}**: {item['conflict_note']}")
        lines.append("")
    return lines
