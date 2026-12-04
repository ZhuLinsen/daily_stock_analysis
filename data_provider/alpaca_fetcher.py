# -*- coding: utf-8 -*-
"""
AlpacaFetcher: US stocks and ETFs from Alpaca's market data API (read only, no orders).

Enabled only when ALPACA_API_KEY and ALPACA_SECRET_KEY are both set (paper keys work).
- Daily bars: consolidated (SIP) feed, requested up to 16 minutes ago, which the free plan allows.
- Live quote: IEX feed, one exchange. Its price is live but its volume is a small share of the market,
  so volume is left empty here for another source to fill.
"""

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from .base import BaseFetcher, DataFetchError, STANDARD_COLUMNS
from .realtime_types import UnifiedRealtimeQuote, RealtimeSource
from .us_index_mapping import is_us_stock_code

logger = logging.getLogger(__name__)

_DATA_URL = "https://data.alpaca.markets/v2/stocks"
_NEW_YORK = ZoneInfo("America/New_York")


def _time(text: str) -> datetime:
    # Alpaca sends nanoseconds; keep whole seconds.
    return datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)


class AlpacaFetcher(BaseFetcher):
    name = "AlpacaFetcher"
    priority = 1

    def __init__(self):
        self._key = (os.getenv("ALPACA_API_KEY") or "").strip()
        self._secret = (os.getenv("ALPACA_SECRET_KEY") or "").strip()

    @staticmethod
    def has_keys() -> bool:
        return bool((os.getenv("ALPACA_API_KEY") or "").strip() and (os.getenv("ALPACA_SECRET_KEY") or "").strip())

    def _get(self, path: str, params: dict) -> dict:
        resp = requests.get(
            f"{_DATA_URL}/{path}",
            params=params,
            headers={"APCA-API-KEY-ID": self._key, "APCA-API-SECRET-KEY": self._secret},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        if not (self._key and self._secret) or not is_us_stock_code(stock_code):
            raise DataFetchError(f"[Alpaca] not configured or not a US stock: {stock_code}")
        symbol = stock_code.strip().upper()
        end_of_day = datetime.strptime(end_date, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(hours=28)
        end = min(end_of_day, datetime.now(timezone.utc) - timedelta(minutes=16))
        params = {"timeframe": "1Day", "start": start_date, "end": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                  "feed": "sip", "adjustment": "all", "limit": 10000}
        bars = []
        try:
            while True:
                data = self._get(f"{symbol}/bars", params)
                bars += data.get("bars") or []
                if not data.get("next_page_token"):
                    break
                params["page_token"] = data["next_page_token"]
        except Exception as e:
            raise DataFetchError(f"[Alpaca] daily bars failed for {symbol}: {e}") from e
        if not bars:
            raise DataFetchError(f"[Alpaca] no daily bars for {symbol}")
        return pd.DataFrame(bars)

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        if df.empty:
            return df
        df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
        df["date"] = pd.to_datetime(df["t"], utc=True).dt.tz_convert(_NEW_YORK).dt.date
        df["pct_chg"] = (df["close"].pct_change() * 100).fillna(0).round(2)
        df["amount"] = df["volume"] * (df["vw"] if "vw" in df.columns else df["close"])
        df["code"] = stock_code
        return df[[col for col in ["code"] + STANDARD_COLUMNS if col in df.columns]]

    def get_realtime_quote(self, stock_code: str) -> Optional[UnifiedRealtimeQuote]:
        if not (self._key and self._secret) or not is_us_stock_code(stock_code):
            return None
        symbol = stock_code.strip().upper()
        try:
            data = self._get(f"{symbol}/snapshot", {"feed": "iex"})
            trade = data["latestTrade"]
            price, traded_at = float(trade["p"]), _time(trade["t"])
            today, before = data.get("dailyBar") or {}, data.get("prevDailyBar") or {}
            if today and _time(today["t"]).astimezone(_NEW_YORK).date() < traded_at.astimezone(_NEW_YORK).date():
                today, before = {}, today          # pre-market: the latest daily bar is the previous session
        except Exception as e:
            logger.warning("[Alpaca] realtime quote failed for %s: %s", symbol, e)
            return None
        if price <= 0:
            return None
        prev = before.get("c")
        high, low = today.get("h"), today.get("l")
        return UnifiedRealtimeQuote(
            code=symbol,
            source=RealtimeSource.ALPACA,
            provider_timestamp=traded_at.isoformat(),
            price=price,
            change_pct=round((price / prev - 1) * 100, 2) if prev else None,
            change_amount=round(price - prev, 4) if prev else None,
            amplitude=round((high - low) / prev * 100, 2) if prev and high and low else None,
            open_price=today.get("o"),
            high=high,
            low=low,
            pre_close=prev,
        )
