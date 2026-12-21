# -*- coding: utf-8 -*-
"""
FinnhubFetcher — US market data source (Priority 2)

Data source: Finnhub.io REST API
Rate limit: 60 calls/min (free tier)
Markets: US only
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional
from urllib.parse import quote

import pandas as pd
import requests

from .base import BaseFetcher, DataFetchError, STANDARD_COLUMNS
from .realtime_types import UnifiedRealtimeQuote, RealtimeSource
from .us_index_mapping import is_us_stock_code

logger = logging.getLogger(__name__)

_FINNHUB_BASE_URL = "https://finnhub.io/api/v1"
_SECRET_QUERY_PARAM_RE = re.compile(r'([?&](?:token|apikey)=)[^&\s\'"\)]+', re.IGNORECASE)


class FinnhubFetcher(BaseFetcher):
    name = "FinnhubFetcher"
    priority = 2

    def __init__(self):
        from src.config import get_config
        config = get_config()
        raw_key = getattr(config, 'finnhub_api_key', None) or os.getenv('FINNHUB_API_KEY')
        self._api_key = raw_key.strip() if isinstance(raw_key, str) and raw_key.strip() else None
        if not self._api_key:
            logger.debug("[Finnhub] API key not configured, fetcher disabled")

    def _is_us_stock(self, stock_code: str) -> bool:
        return is_us_stock_code(stock_code)

    def _auth_headers(self) -> Dict[str, str]:
        """Pass Finnhub token via HTTP header so it never appears in request URLs."""
        if not self._api_key:
            return {}
        return {'X-Finnhub-Token': self._api_key.strip()}

    @staticmethod
    def _reject_redirect(resp: requests.Response, symbol: str) -> None:
        """Fail safely on 3xx responses so X-Finnhub-Token is never forwarded across origins."""
        status_code = getattr(resp, 'status_code', None)
        if isinstance(status_code, int) and 300 <= status_code < 400:
            raise DataFetchError(
                f"[Finnhub] Unexpected HTTP redirect ({status_code}) for {symbol}"
            )

    def _sanitize_error(self, exc: Exception) -> str:
        """Redact API key and token query parameters before logging or raising."""
        if isinstance(exc, requests.exceptions.InvalidHeader):
            return "InvalidHeader: Finnhub API key contains invalid HTTP header characters"
        msg = _SECRET_QUERY_PARAM_RE.sub(r'\1***', str(exc))
        if self._api_key:
            candidates = [
                self._api_key,
                self._api_key.strip(),
                repr(self._api_key)[1:-1],
                quote(self._api_key, safe=''),
                quote(self._api_key.strip(), safe=''),
            ]
            for part in self._api_key.splitlines():
                stripped_part = part.strip()
                if len(stripped_part) >= 4:
                    candidates.append(stripped_part)
            for candidate in sorted({c for c in candidates if c}, key=len, reverse=True):
                msg = msg.replace(candidate, '***')
        return msg

    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        if not self._api_key:
            raise DataFetchError("[Finnhub] API key not configured")
        if not self._is_us_stock(stock_code):
            raise DataFetchError(f"[Finnhub] {stock_code} is not a US stock")

        symbol = stock_code.strip().upper()
        # Finnhub daily candles are stamped at 00:00 UTC, so build the bounds in
        # UTC and make the end bound cover the whole end day.
        start_ts = int(
            datetime.strptime(start_date, '%Y-%m-%d').replace(tzinfo=timezone.utc).timestamp()
        )
        end_ts = int(
            (
                datetime.strptime(end_date, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                + timedelta(days=1)
            ).timestamp()
        ) - 1

        url = f"{_FINNHUB_BASE_URL}/stock/candle"
        params = {
            'symbol': symbol,
            'resolution': 'D',
            'from': start_ts,
            'to': end_ts,
        }

        try:
            self.random_sleep(0.3, 0.8)
            resp = requests.get(
                url,
                params=params,
                headers=self._auth_headers(),
                allow_redirects=False,
                timeout=15,
            )
            self._reject_redirect(resp, symbol)
            resp.raise_for_status()
            data = resp.json()
        except DataFetchError:
            raise
        except Exception as e:
            raise DataFetchError(
                f"[Finnhub] HTTP request failed for {symbol}: {self._sanitize_error(e)}"
            ) from None

        if data.get('s') != 'ok' or not data.get('c'):
            raise DataFetchError(f"[Finnhub] No data returned for {symbol}")

        return pd.DataFrame({
            'c': data['c'],
            'h': data['h'],
            'l': data['l'],
            'o': data['o'],
            't': data['t'],
            'v': data['v'],
        })

    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        if df.empty:
            return df

        df = df.copy()
        df['date'] = pd.to_datetime(df['t'], unit='s').dt.date
        df = df.rename(columns={
            'o': 'open', 'h': 'high', 'l': 'low',
            'c': 'close', 'v': 'volume',
        })
        from .base import derive_pct_chg_with_missing_dates

        df = df.sort_values('date', ascending=True).reset_index(drop=True)
        raw_pct_chg, pct_chg_missing_dates = derive_pct_chg_with_missing_dates(
            df.get('date'),
            df['close'],
        )
        df['pct_chg'] = raw_pct_chg.fillna(0).round(2)
        df['amount'] = df['volume'] * df['close']
        df['code'] = stock_code

        keep = ['code'] + STANDARD_COLUMNS
        df = df[[col for col in keep if col in df.columns]]
        if pct_chg_missing_dates:
            df.attrs['pct_chg_missing_dates'] = pct_chg_missing_dates
        return df

    def get_realtime_quote(self, stock_code: str) -> Optional[UnifiedRealtimeQuote]:
        if not self._api_key or not self._is_us_stock(stock_code):
            return None

        symbol = stock_code.strip().upper()
        try:
            self.random_sleep(0.3, 0.8)
            resp = requests.get(
                f"{_FINNHUB_BASE_URL}/quote",
                params={'symbol': symbol},
                headers=self._auth_headers(),
                allow_redirects=False,
                timeout=15,
            )
            self._reject_redirect(resp, symbol)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.warning(
                f"[Finnhub] Realtime quote failed for {symbol}: {self._sanitize_error(e)}"
            )
            return None

        price = data.get('c')
        if not price:
            return None

        prev_close = data.get('pc', 0)
        change_pct = data.get('dp')
        change_amount = data.get('d')
        high = data.get('h')
        low = data.get('l')
        open_price = data.get('o')

        amplitude = None
        if high and low and prev_close and prev_close > 0:
            amplitude = round((high - low) / prev_close * 100, 2)

        provider_timestamp = None
        raw_ts = data.get('t')
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0:
            from datetime import timezone as _tz

            provider_timestamp = datetime.fromtimestamp(float(raw_ts), tz=_tz.utc).isoformat()

        return UnifiedRealtimeQuote(
            code=symbol,
            source=RealtimeSource.FALLBACK,
            price=price,
            change_pct=round(change_pct, 2) if change_pct is not None else None,
            change_amount=round(change_amount, 4) if change_amount is not None else None,
            volume=data.get('v'),
            amount=None,
            volume_ratio=None,
            turnover_rate=None,
            amplitude=amplitude,
            open_price=open_price,
            high=high,
            low=low,
            pre_close=prev_close,
            provider_timestamp=provider_timestamp,
        )

    def get_stock_name(self, stock_code: str) -> Optional[str]:
        if not self._api_key or not self._is_us_stock(stock_code):
            return None

        symbol = stock_code.strip().upper()
        try:
            resp = requests.get(
                f"{_FINNHUB_BASE_URL}/search",
                params={'q': symbol},
                headers=self._auth_headers(),
                allow_redirects=False,
                timeout=10,
            )
            self._reject_redirect(resp, symbol)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.debug(
                f"[Finnhub] Symbol search failed for {symbol}: {self._sanitize_error(e)}"
            )
            return None

        for item in data.get('result', []):
            if item.get('symbol') == symbol and item.get('description'):
                return item['description']
        return None
