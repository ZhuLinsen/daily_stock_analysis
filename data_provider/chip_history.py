"""Incremental, validated raw-bar history for the optional BaoStock chip estimate."""
from datetime import date, timedelta
import hashlib
import json
import math
from pathlib import Path
import tempfile
import time

from .chip_estimate import estimate_chips, supports_estimate
from .realtime_types import chip_unavailable
from src.core import trading_calendar


CACHE = Path("data") / "chip_history"
WINDOWS = (1460, 2920, 4380)


def _read(path):
    try:
        payload = path.read_bytes()
        digest, data = payload.split(b"\n", 1)
        if hashlib.sha256(data).hexdigest().encode() != digest:
            return None
        cached = json.loads(data)
        if not 0 <= time.time() - cached["created"] < 30 * 86400:
            return None
        return cached
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write(path, start, rows, created):
    # One replace per stock. A read-only data directory must not disable estimates.
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps(dict(start=start.isoformat(), rows=rows, created=created),
                          separators=(",", ":")).encode()
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(hashlib.sha256(data).hexdigest().encode() + b"\n" + data)
        tmp.replace(path)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def estimate_from_history(code, target, fetch):
    """Refresh the last week and any missing sessions, backfilling only older ranges."""
    if not supports_estimate(code):
        return chip_unavailable("Unsupported")
    path = CACHE / f"{code}-v1.json"
    cached = _read(path)
    created = time.time()
    start = target - timedelta(days=WINDOWS[0] - 1)
    prior = []
    if cached and cached["rows"][-1]["date"] <= target.isoformat():
        # Never join a future bar or cache an unfinished target as historical data.
        cutoff = (target - timedelta(days=7)).isoformat()
        prior = [row for row in cached["rows"] if row["date"] <= cutoff]
        if prior and prior[-1]["date"] >= start.isoformat():
            created = cached["created"]
        else:
            prior = []
    refresh = date.fromisoformat(prior[-1]["date"]) + timedelta(days=1) if prior else start
    fresh = fetch(refresh, target)
    if any(not refresh.isoformat() <= r["date"] <= target.isoformat() for r in fresh):
        return chip_unavailable("ChipDateMismatch")
    rows = prior + fresh
    if not rows or rows[-1]["date"] != target.isoformat():
        return chip_unavailable("ChipDateMismatch" if rows else "InsufficientHistory")
    covered = date.fromisoformat(cached["start"]) if prior else start
    for days in WINDOWS:
        start = target - timedelta(days=days - 1)
        if start < covered:
            earlier = fetch(start, covered - timedelta(days=1))
            if any(not start.isoformat() <= r["date"] < covered.isoformat() for r in earlier):
                return chip_unavailable("ChipDateMismatch")
            rows = earlier + rows
            covered = start
        sample = [r for r in rows if r["date"] >= start.isoformat()]
        try:
            remaining = math.prod(1 - float(r["turn"] or 0) / 100 for r in sample)
        except (KeyError, TypeError, ValueError):
            return chip_unavailable("InvalidTurnover")
        # Avoid asking for pre-listing years when the first bar is well inside this window.
        if remaining <= .01 or date.fromisoformat(sample[0]["date"]) > start + timedelta(days=30):
            break
    first = date.fromisoformat(sample[0]["date"])
    sessions = trading_calendar.get_trading_dates("cn", first, target)
    chip = estimate_chips(code, target, sample, sessions.date if sessions is not None else None)
    if chip is not None and (not cached or cached["rows"][-1]["date"] <= target.isoformat()):
        _write(path, covered, rows, created)
    return chip
