# -*- coding: utf-8 -*-
"""Daily dedup marker for the schedule-mode startup-immediate analysis run.

The marker records the last successful full analysis run (date + scope +
the stock codes actually covered) so that ``python main.py --schedule`` can
skip the ``SCHEDULE_RUN_IMMEDIATELY`` run when today's full analysis already
happened AND covered everything the current startup would analyze (e.g. the
container restarted later the same day). Manual/explicit paths and the daily
scheduled invocation never consult the gate.

Design rules (see docs/CHANGELOG.md):

- Fail-open first: a missing, corrupt, unreadable, unknown-schema or
  malformed marker always lets the run through ("never miss a run"
  outranks "never re-run").
- Schema 2 decision = run_date is today + scope "full" + coverage: the
  expected stock list (what this startup would analyze after the
  trading-day filter) must be a subset of the marker's covered
  ``stock_codes``. A morning run that only covered the CN market therefore
  re-runs after the US market opens, while a watchlist shrink still skips.
- The caller computes ``expected_stock_codes`` through the real target
  resolution chain (live portfolio first, ``STOCK_LIST`` .env hot-reload
  second); a failed or empty portfolio resolution never reaches this
  decision — the caller fails open and runs instead.
- The ``stock_list_fingerprint`` field is kept for observability only
  since schema 2 and never participates in the decision; the stock codes
  are normalized with plain ``str(code)`` on both the writer and the gate
  (when ``--portfolio futu`` replaces the watchlist, the marker may hold
  canonical position codes under a full scope — the gate's expected list
  resolves through the same live-portfolio chain, so the subset check
  still matches and skips).
- Schema 1 markers were written by older code that could record
  partial-failure rounds; they are treated as unknown schema and fail
  open once, so the next full run upgrades the marker to schema 2.
- Market-review completeness is recorded for observability but does NOT
  gate the dedup decision: otherwise a persistently failing review would
  resurrect the very restart-loop bug this gate fixes. The daily scheduled
  run covers review backfill. Whether the marker run *requested* a review
  does gate it: ``market_review.requested`` records the post trading-day
  filter decision and ``market_review.region`` the effective region it
  ran for. When this startup would run a market review that today's
  marker run did not request (``--no-market-review``, or the region was
  closed) or whose region it did not cover, the gate executes, so an empty
  or fully covered stock list cannot skip a review that never ran. A
  marker without a recorded region fails open.
- scope=subset runs never overwrite today's existing full marker.
"""

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, FrozenSet, Iterable, List, Optional

from src.utils.market_review_region import normalize_market_review_region_lenient

logger = logging.getLogger(__name__)

MARKER_FILE_NAME = "analysis_run_state.json"
MARKER_SCHEMA_VERSION = 2
_SCOPE_FULL = "full"
_SCOPE_SUBSET = "subset"


@dataclass
class StartupRunDecision:
    """Result of the startup dedup gate (fail-open always yields skip=False)."""

    skip: bool
    reason: str


def analysis_run_marker_path(config: Any) -> Path:
    """Marker location next to the SQLite database (data/ in deployments)."""
    database_path = getattr(config, "database_path", "./data/stock_analysis.db")
    return Path(database_path).parent / MARKER_FILE_NAME


def compute_stock_list_fingerprint(codes: Optional[Iterable[Any]]) -> str:
    """Stable fingerprint of the watchlist: sorted unique codes, sha256[0:16].

    An empty/absent list hashes the empty string so pure-portfolio
    deployments still produce a consistent fingerprint on both sides.
    """
    normalized = sorted(
        {
            str(code).strip()
            for code in (codes or [])
            if str(code or "").strip()
        }
    )
    payload = ",".join(normalized)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _read_marker_payload(marker_path: Path) -> tuple[Optional[dict], str]:
    """Single marker read+parse point: returns ``(payload, reason)``.

    ``payload`` is ``None`` and ``reason`` is a machine-readable detail string
    for every failure branch: "missing" / "unreadable" / "corrupt" /
    "not-object". The user-facing Chinese warnings stay here so both callers
    log identically.
    """
    try:
        raw = marker_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, "missing"
    except OSError as exc:
        logger.warning(
            "Failed to read analysis run marker (treating as missing): %s", exc
        )
        return None, f"unreadable ({exc})"
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "Analysis run marker is corrupt (treating as missing): %s", exc
        )
        return None, f"corrupt ({exc})"
    if not isinstance(payload, dict):
        logger.warning(
            "Analysis run marker content is not a JSON object (treating as missing)"
        )
        return None, "not-object"
    return payload, "ok"


def _load_marker(marker_path: Path) -> Optional[dict]:
    """Best-effort marker read: returns None when missing/corrupt/unreadable."""
    return _read_marker_payload(marker_path)[0]


def _market_review_region_set(region: Any) -> Optional[FrozenSet[str]]:
    """Expand a review region ("us", "cn,us", "both") into its market set.

    Returns None when no usable region is given, so callers can fail open.
    """
    if not isinstance(region, str) or not region.strip():
        return None
    normalized = normalize_market_review_region_lenient(region)
    if normalized is None:
        return None
    return frozenset(normalized.split(","))


def should_skip_startup_immediate_run(
    config: Any,
    expected_stock_codes: Optional[Iterable[Any]] = None,
    market_review_due: bool = False,
    market_review_region: Optional[str] = None,
) -> StartupRunDecision:
    """Decide whether the startup-immediate schedule run may be skipped.

    Dedup key (schema 2): today's local date + scope == "full" + coverage —
    ``expected_stock_codes`` (the list this startup would analyze after the
    trading-day filter; falls back to ``config.stock_list``) must be a
    subset of the marker's covered ``stock_codes``. The stock-list
    fingerprint is observability only and never decides. When
    ``market_review_due`` is True (this startup would run a market review),
    the marker run must also have requested one, and when
    ``market_review_region`` is given, the marker's recorded review region
    must cover it (no recorded region is fail-open). A missing or non-list
    ``stock_codes`` field, and any other error, is fail-open (execute).
    """
    try:
        if not getattr(config, "schedule_startup_dedup", True):
            return StartupRunDecision(
                skip=False,
                reason="startup dedup kill switch disabled",
            )

        marker_path = analysis_run_marker_path(config)
        payload, marker_detail = _read_marker_payload(marker_path)
        if payload is None:
            if marker_detail == "missing":
                return StartupRunDecision(
                    skip=False,
                    reason="no analysis run marker file (first run of the day)",
                )
            return StartupRunDecision(
                skip=False,
                reason=f"analysis run marker {marker_detail}, fail-open",
            )

        schema_version = payload.get("schema_version")
        if schema_version != MARKER_SCHEMA_VERSION:
            return StartupRunDecision(
                skip=False,
                reason=(
                    "unknown analysis run marker schema version "
                    f"{schema_version!r}, fail-open"
                ),
            )

        marker_run_date = str(payload.get("run_date") or "")
        today = date.today().isoformat()
        if marker_run_date != today:
            return StartupRunDecision(
                skip=False,
                reason=(
                    f"marker run_date {marker_run_date!r} is not today ({today})"
                ),
            )

        if payload.get("scope") != _SCOPE_FULL:
            return StartupRunDecision(
                skip=False,
                reason=(
                    f"marker scope {payload.get('scope')!r} is not "
                    f"{_SCOPE_FULL!r}"
                ),
            )

        covered_raw = payload.get("stock_codes")
        if not isinstance(covered_raw, list):
            return StartupRunDecision(
                skip=False,
                reason=(
                    "analysis run marker stock_codes field is missing or "
                    "not a list, fail-open"
                ),
            )
        covered = {str(code) for code in covered_raw}

        expected = (
            expected_stock_codes
            if expected_stock_codes is not None
            else getattr(config, "stock_list", None)
        )
        expected_set = {str(code) for code in (expected or [])}
        missing = expected_set - covered
        if missing:
            return StartupRunDecision(
                skip=False,
                reason=(
                    "marker does not cover the expected stock list: missing "
                    f"{sorted(missing)} (covered={sorted(covered)})"
                ),
            )

        market_review = payload.get("market_review")
        if market_review_due and not (
            isinstance(market_review, dict)
            and market_review.get("requested") is True
        ):
            return StartupRunDecision(
                skip=False,
                reason=(
                    "this startup would run a market review that today's "
                    "marker run did not request"
                ),
            )
        due_regions = (
            _market_review_region_set(market_review_region)
            if market_review_due
            else None
        )
        if due_regions is not None:
            recorded_regions = _market_review_region_set(
                market_review.get("region")
            )
            if recorded_regions is None:
                return StartupRunDecision(
                    skip=False,
                    reason=(
                        "analysis run marker has no market review region "
                        "recorded, fail-open"
                    ),
                )
            missing_regions = due_regions - recorded_regions
            if missing_regions:
                return StartupRunDecision(
                    skip=False,
                    reason=(
                        "marker market review does not cover the due review "
                        f"region: missing {sorted(missing_regions)} "
                        f"(recorded={sorted(recorded_regions)})"
                    ),
                )

        return StartupRunDecision(
            skip=True,
            reason=(
                "today's full analysis already recorded and covers every "
                f"expected stock (run_date={marker_run_date}, "
                f"covered={sorted(covered)})"
            ),
        )
    except Exception as exc:  # pragma: no cover - defensive fail-open
        return StartupRunDecision(
            skip=False,
            reason=f"startup dedup gate error, fail-open: {exc}",
        )


def record_analysis_run_marker(
    config: Any,
    *,
    scope: str,
    stock_codes: Optional[Iterable[Any]],
    market_review_requested: bool,
    market_review_completed: Optional[bool],
    market_review_region: Optional[str] = None,
    dry_run: bool = False,
    args: Any = None,
) -> None:
    """Persist a run marker on a successful AND complete analysis.

    ``stock_codes`` are the codes this run actually covered, written
    verbatim as ``str(code)`` — the gate's coverage subset check compares
    against exactly this normalization. ``market_review_requested`` is the
    post trading-day filter decision (whether this run performed a review)
    and ``market_review_region`` the effective region it ran for; the
    region is stored only for a requested review. The stock-list fingerprint is
    observability only since schema 2. Writes atomically (tmp file +
    ``os.replace``). A subset run never overwrites today's existing full
    marker. Any error is logged and swallowed: marker bookkeeping must
    never break an analysis run.
    """
    try:
        if args is not None and getattr(args, "dry_run", False):
            dry_run = True

        marker_path = analysis_run_marker_path(config)
        normalized_scope = (
            _SCOPE_FULL if scope == _SCOPE_FULL else _SCOPE_SUBSET
        )

        if normalized_scope == _SCOPE_SUBSET and not dry_run:
            existing = _load_marker(marker_path)
            if (
                existing is not None
                and existing.get("scope") == _SCOPE_FULL
                and existing.get("run_date") == date.today().isoformat()
            ):
                logger.info(
                    "Full analysis already recorded today; subset run will not overwrite today's full marker: %s",
                    marker_path,
                )
                return

        market_review = {
            "requested": bool(market_review_requested),
            "completed": market_review_completed,
        }
        if market_review_requested and market_review_region:
            market_review["region"] = str(market_review_region)

        payload = {
            "schema_version": MARKER_SCHEMA_VERSION,
            "run_date": date.today().isoformat(),
            "scope": normalized_scope,
            "stock_list_fingerprint": compute_stock_list_fingerprint(
                getattr(config, "stock_list", None)
            ),
            "stock_codes": [str(code) for code in (stock_codes or [])],
            "market_review": market_review,
            "completed_at": datetime.now().isoformat(timespec="seconds"),
            "pid": os.getpid(),
        }

        if dry_run:
            logger.info("Skipping analysis run marker write in dry-run mode: %s", marker_path)
            return

        marker_path.parent.mkdir(parents=True, exist_ok=True)
        # pid-suffixed tmp name: two analyzer processes writing concurrently
        # must never interleave into the same tmp file (os.replace stays atomic).
        tmp_path = marker_path.with_name(
            f"{marker_path.name}.{os.getpid()}.tmp"
        )
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, marker_path)
        logger.info(
            "Recorded analysis run marker (%s): %s", normalized_scope, marker_path
        )
    except Exception as exc:
        logger.warning(
            "Failed to write analysis run marker (ignored; analysis result unaffected): %s",
            exc,
        )
