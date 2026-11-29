"""Recover chip evidence only for the exact completed daily-bar session."""
from __future__ import annotations

import json
import logging
import math
import sqlite3
from dataclasses import fields
from pathlib import Path

from data_provider.realtime_types import ChipDistribution

logger = logging.getLogger(__name__)


def _valid(data, session):
    if not isinstance(data, dict) or data.get('date') != session:
        return False
    required = ('profit_ratio', 'avg_cost', 'cost_90_low', 'cost_90_high', 'concentration_90')
    if not all(isinstance(data.get(k), (int, float)) and not isinstance(data[k], bool)
               and math.isfinite(data[k]) for k in required):
        return False
    return (0 <= data['profit_ratio'] <= 1 and data['avg_cost'] > 0
            and 0 < data['cost_90_low'] <= data['cost_90_high']
            and 0 < data['concentration_90'] <= 1)


def recover_chip(code, session, database_path):
    """Never promote an old, future, incomplete or different-stock snapshot."""
    canonical = str(code).upper().removesuffix('.SZ').removesuffix('.SH')
    if len(canonical) != 6 or not canonical.isdigit() or not session:
        return None
    path = Path(database_path).expanduser().resolve()
    if not path.is_file():
        return None
    try:
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=1) as connection:
            rows = connection.execute(
                'SELECT context_snapshot FROM analysis_history WHERE code IN (?,?,?) ORDER BY id DESC LIMIT 30',
                (canonical, canonical + '.SZ', canonical + '.SH'),
            ).fetchall()
        for (raw,) in rows:
            try:
                data = json.loads(raw or '{}').get('chip_distribution_raw')
                if not _valid(data, session):
                    continue
                cached_code = str(data.get('code', '')).upper().removesuffix('.SZ').removesuffix('.SH')
                if cached_code != canonical:
                    continue
                allowed = {field.name for field in fields(ChipDistribution)}
                data = {key: value for key, value in data.items() if key in allowed}
                data['source'] = str(data.get('source') or 'akshare').removesuffix(':same_session_cache') + ':same_session_cache'
                logger.info('Recovered same-session chip evidence: code=%s date=%s', code, session)
                return ChipDistribution(**data)
            except (ValueError, TypeError):
                continue
    except (OSError, sqlite3.Error) as exc:
        logger.warning('Chip cache recovery unavailable: %s', type(exc).__name__)
    return None


def fetch_chip_with_recovery(fetch, code, session, database_path):
    """One bounded retry after a failed request, then exact-session recovery."""
    from src.core.stock_execution_context import raise_if_stock_cancelled
    for attempt in range(2):
        raise_if_stock_cancelled()
        try:
            chip = fetch(code)
            if chip is not None:
                data = chip.to_dict()
                if _valid(data, session):
                    return chip
                logger.warning('Chip session or values rejected: code=%s expected=%s actual=%s', code, session, data.get('date'))
                break
        except Exception as exc:
            raise_if_stock_cancelled()
            logger.warning('Chip attempt failed: code=%s attempt=%s error=%s', code, attempt + 1, type(exc).__name__)
    return recover_chip(code, session, database_path)
