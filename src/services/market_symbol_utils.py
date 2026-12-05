# -*- coding: utf-8 -*-
"""Shared market-symbol helpers for suffix-only offshore markets.

Keep this module dependency-light so it can be used by data providers, market
context, trading calendars, stock-index loading, and API input normalization
without introducing import cycles.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class SuffixMarketSpec:
    """A suffix-only Yahoo Finance market rule.

    ``digit_lengths`` accepts pure-numeric bases. ``alphanumeric`` additionally
    accepts any alphanumeric base of those lengths (ASX codes are pure letters).
    ``alnum_lengths`` accepts alphanumeric bases that contain at least one digit
    (e.g. Tokyo ``130A``); pure-letter bases are never accepted there, so US
    class shares such as ``ABCD.T`` stay out of the JP rule.
    """

    market: str
    suffixes: tuple[str, ...]
    digit_lengths: tuple[int, ...]
    alphanumeric: bool = False
    alnum_lengths: tuple[int, ...] = ()


_SUFFIX_MARKET_SPECS: tuple[SuffixMarketSpec, ...] = (
    SuffixMarketSpec("au", ("AX",), (1, 2, 3, 4, 5, 6), alphanumeric=True),
    SuffixMarketSpec("jp", ("T",), (4, 5), alnum_lengths=(4, 5)),
    SuffixMarketSpec("kr", ("KS", "KQ"), (6,)),
    # Taiwan support mirrors the same suffix-only pattern; keep it here so the
    # shared helpers stay complete for all yfinance-only offshore markets.
    SuffixMarketSpec("tw", ("TW", "TWO"), (4, 5, 6)),
)

_MARKET_TO_SPEC = {spec.market: spec for spec in _SUFFIX_MARKET_SPECS}
_SUFFIX_TO_SPEC = {
    suffix: spec
    for spec in _SUFFIX_MARKET_SPECS
    for suffix in spec.suffixes
}


def split_suffix_symbol(stock_code: str) -> tuple[str, str] | None:
    """Return ``(base, suffix)`` for dotted symbols, upper-cased and stripped."""

    code = (stock_code or "").strip().upper()
    if "." not in code:
        return None
    base, suffix = code.rsplit(".", 1)
    if not base or not suffix:
        return None
    return base, suffix


def base_matches_suffix_spec(base: str, spec: SuffixMarketSpec) -> bool:
    """Return whether a symbol base matches one suffix-market spec.

    Pure-numeric bases are governed by ``digit_lengths``. ``alphanumeric``
    markets accept any alphanumeric base of those lengths (ASX codes are pure
    letters). ``alnum_lengths`` accepts alphanumeric bases that contain at least
    one digit (Tokyo ``130A``) — excluding pure-letter bases so US class shares
    such as ``ABCD.T`` stay out of the JP rule.
    """
    if not base.isascii() or not base.isalnum():
        return False
    if base.isdigit():
        return len(base) in spec.digit_lengths
    if spec.alphanumeric:
        return len(base) in spec.digit_lengths
    if spec.alnum_lengths and len(base) in spec.alnum_lengths:
        return any(ch.isdigit() for ch in base)
    return False


def get_suffix_market(stock_code: str) -> Optional[str]:
    """Return jp/kr/tw for supported suffix-only Yahoo symbols, else None."""

    parts = split_suffix_symbol(stock_code)
    if parts is None:
        return None
    base, suffix = parts
    spec = _SUFFIX_TO_SPEC.get(suffix)
    if spec is None:
        return None
    if not base_matches_suffix_spec(base, spec):
        return None
    return spec.market


def is_suffix_market_symbol(stock_code: str, market: Optional[str] = None) -> bool:
    """Return whether a stock code is a supported suffix-only Yahoo symbol."""

    detected = get_suffix_market(stock_code)
    if market is None:
        return detected is not None
    return detected == (market or "").strip().lower()


def is_jp_suffix_symbol(stock_code: str) -> bool:
    return is_suffix_market_symbol(stock_code, "jp")


def is_kr_suffix_symbol(stock_code: str) -> bool:
    return is_suffix_market_symbol(stock_code, "kr")


def is_tw_suffix_symbol(stock_code: str) -> bool:
    return is_suffix_market_symbol(stock_code, "tw")


def normalize_suffix_market_symbol(stock_code: str) -> Optional[str]:
    """Normalize supported suffix-only symbols to upper-case Yahoo form."""

    parts = split_suffix_symbol(stock_code)
    if parts is None:
        return None
    base, suffix = parts
    if get_suffix_market(f"{base}.{suffix}") is None:
        return None
    return f"{base}.{suffix}"


def suffix_base_lookup_allowed(canonical_code: str) -> bool:
    """Return True when a suffix-market code may be resolved from its bare base.

    JP/KR intentionally allow stock-index-backed bare-code lookup to support the
    existing MVP behavior. TW remains strict suffix-only for now because its
    follow-up index work is not part of this issue.
    """

    return get_suffix_market(canonical_code) in {"jp", "kr"}


def market_suffixes(market: str) -> tuple[str, ...]:
    spec = _MARKET_TO_SPEC.get((market or "").strip().lower())
    return spec.suffixes if spec else ()
