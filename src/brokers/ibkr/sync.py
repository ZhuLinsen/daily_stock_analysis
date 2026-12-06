# -*- coding: utf-8 -*-
"""Sync an IBKR Flex statement into the portfolio ledger (idempotent).

Imports stock executions (Trades) as trades and deposits/withdrawals
(CashTransactions) as cash events. Currency conversions, dividends,
withholding tax, fees, corporate actions, and unsupported-exchange holdings
are reported as skipped. Re-runs are safe: trades dedup on IBKR ``tradeID``
and cash events on IBKR ``transactionID``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from collections import defaultdict
from datetime import date, time, timedelta
from typing import Any, Dict, List, Optional, Tuple

from src.brokers.ibkr.flex import IbkrPortfolioError, download_flex_statement
from src.brokers.ibkr.statement import (
    NOTE_MARKER,
    StatementParseResult,
    TradeRecord,
    parse_statement,
)
from src.services.portfolio_service import (
    PortfolioConflictError,
    PortfolioOversellError,
    PortfolioService,
    normalize_position_key,
)

logger = logging.getLogger(__name__)

_STATEMENT_LOOKBACK_DAYS = 400
_WINDOW_MAX_DAYS = 365


def _yyyymmdd(value: date) -> str:
    return value.strftime("%Y%m%d")


def _chunk_windows(since: date, to_date: date) -> List[Tuple[str, str]]:
    """Split ``[since, to_date]`` into IBKR windows of at most 365 days."""
    windows: List[Tuple[str, str]] = []
    cursor = since
    while cursor <= to_date:
        end = min(cursor + timedelta(days=_WINDOW_MAX_DAYS - 1), to_date)
        windows.append((_yyyymmdd(cursor), _yyyymmdd(end)))
        cursor = end + timedelta(days=1)
    return windows


def _resolve_account_id(service: PortfolioService, account_id: Optional[int]) -> int:
    accounts = service.list_accounts(include_inactive=False)
    if not accounts:
        raise IbkrPortfolioError("没有可用的持仓账户，请先创建 IBKR 账户")

    # Match by broker BEFORE any shortcut: a sole active account may belong to
    # another broker (e.g. Futu), and an explicit --account-id may point at one
    # by mistake. Both would silently mix two brokers' positions and cash.
    ibkr_accounts = [
        a for a in accounts if (a.get("broker") or "").strip().lower() == "ibkr"
    ]

    if account_id is not None:
        requested = int(account_id)
        if not any(int(a["id"]) == requested for a in ibkr_accounts):
            raise IbkrPortfolioError(
                f"--account-id={requested} 不是 broker=IBKR 的活跃账户；"
                "IBKR 同步只允许写入 IBKR 账本，避免与其他券商的持仓和现金混记"
            )
        return requested

    if len(ibkr_accounts) == 1:
        return int(ibkr_accounts[0]["id"])
    if len(ibkr_accounts) > 1:
        raise IbkrPortfolioError(
            "存在多个 IBKR 持仓账户，请用 --account-id 指定目标账户"
        )
    raise IbkrPortfolioError(
        "没有 broker=IBKR 的持仓账户，请先创建 IBKR 账户，或用 --account-id 显式指定目标账户"
    )


def _resolve_credentials() -> Tuple[str, str]:
    token = (os.getenv("IBKR_FLEX_TOKEN") or "").strip()
    query_id = (
        os.getenv("IBKR_FLEX_STATEMENT_QUERY_ID")
        or os.getenv("IBKR_FLEX_QUERY_ID")
        or ""
    ).strip()
    if not token or not query_id:
        raise IbkrPortfolioError(
            "IBKR 同步需要配置 IBKR_FLEX_TOKEN 与 IBKR_FLEX_STATEMENT_QUERY_ID"
        )
    return token, query_id


def _download_and_parse(
    token: str,
    query_id: str,
    *,
    since: Optional[date],
    to_date: date,
) -> StatementParseResult:
    since = since or (to_date - timedelta(days=_STATEMENT_LOOKBACK_DAYS))
    if since > to_date:
        raise IbkrPortfolioError("--since 不能晚于今天")

    merged = StatementParseResult()
    for from_date, to_date_str in _chunk_windows(since, to_date):
        statement = download_flex_statement(
            token,
            query_id,
            from_date=from_date,
            to_date=to_date_str,
        )
        parsed = parse_statement(statement)
        merged.trades.extend(parsed.trades)
        merged.cash_events.extend(parsed.cash_events)
        merged.skipped_trades.extend(parsed.skipped_trades)
        merged.skipped_cash.extend(parsed.skipped_cash)
        merged.skipped_corporate_actions.extend(parsed.skipped_corporate_actions)
    return merged


def _is_unrepresentable_short(record: TradeRecord) -> bool:
    """True for executions the long-only ledger cannot represent.

    A BUY marked "C" closes a short and a SELL marked "O" opens one; booking
    either would create a phantom long or silently change a residual long.
    """
    return (record.open_close == "C" and record.side == "buy") or (
        record.open_close == "O" and record.side == "sell"
    )


def _trade_sort_key(record: TradeRecord) -> Tuple[date, time, int]:
    """Order trades by execution time, with the trade id only as a tie-break.

    ``trade_uid`` is not a time sequence (it is a numeric id that IBKR may emit
    in any order within a day), so using it as the primary key let a sell be
    committed before the buy it closes, which the ledger reports as an oversell
    and then excludes for the rest of the run.
    """
    uid_int = int(record.trade_uid) if record.trade_uid.isdigit() else 0
    return (record.trade_date, record.trade_time, uid_int)


def _import_position_trades(
    service: PortfolioService,
    session: Any,
    account_id: int,
    position_key: Tuple[str, str, str],
    trades: List[TradeRecord],
    errors: List[str],
) -> Tuple[int, int, int]:
    """Apply trades in execution order and roll back one position on a later-sale conflict."""
    position_symbol, position_market, position_currency = position_key
    position_label = f"{position_symbol} ({position_market}/{position_currency})"
    inserted = duplicates = skipped = 0
    has_sell = False
    try:
        with session.begin_nested():
            for index, record in enumerate(trades):
                try:
                    service.record_trade_in_session(
                        session=session,
                        account_id=account_id,
                        symbol=record.symbol,
                        trade_date=record.trade_date,
                        side=record.side,
                        quantity=record.quantity,
                        price=record.price,
                        fee=record.fee,
                        tax=record.tax,
                        market=record.market,
                        currency=record.currency,
                        trade_uid=record.trade_uid,
                        note=NOTE_MARKER,
                        defer_future_validation=True,
                    )
                except PortfolioConflictError:
                    duplicates += 1
                except PortfolioOversellError as exc:
                    errors.append(f"oversell {record.symbol}@{record.trade_date}: {exc}")
                    skipped += len(trades) - index - 1
                    break
                except Exception as exc:
                    logger.exception("IBKR trade import failed for %s", position_label)
                    errors.append(f"trade {record.symbol}: {exc}")
                else:
                    inserted += 1
                    if record.side == "sell":
                        has_sell = True

            # Other trades in this batch may restore shares before a later
            # sale. Validate the complete staged timeline before releasing it.
            if has_sell:
                service.validate_position_timeline_in_session(
                    session=session,
                    account_id=account_id,
                    symbol=position_symbol,
                    market=position_market,
                    currency=position_currency,
                )
    except PortfolioOversellError as exc:
        errors.append(f"backfill oversell {position_label}: {exc}; position trades rolled back")
        skipped += inserted
        inserted = 0
    return inserted, duplicates, skipped


def sync_ibkr_portfolio(
    *,
    account_id: Optional[int] = None,
    since: Optional[date] = None,
    dry_run: bool = False,
) -> Dict[str, object]:
    """Download and commit the IBKR Flex statement into the ledger.

    ``dry_run`` never touches the database: it resolves credentials, downloads
    and parses the statement, then reports what it would import. Constructing
    ``PortfolioService`` initializes the database and runs the ledger
    migrations, so that step is skipped entirely for a preview.
    """
    token, query_id = _resolve_credentials()

    parsed = _download_and_parse(
        token, query_id, since=since, to_date=date.today() - timedelta(days=1)
    )

    trades = sorted(
        (record for record in parsed.trades if not _is_unrepresentable_short(record)),
        key=_trade_sort_key,
    )
    errors: List[str] = []

    if dry_run:
        resolved_account_id: Optional[int] = account_id
    else:
        service = PortfolioService()
        resolved_account_id = _resolve_account_id(service, account_id)

    summary: Dict[str, object] = {
        "account_id": resolved_account_id,
        "dry_run": dry_run,
        "trades_total": len(parsed.trades),
        "trades_inserted": 0,
        "trades_duplicate": 0,
        "cash_total": len(parsed.cash_events),
        "cash_inserted": 0,
        "cash_duplicate": 0,
        "skipped_trades": parsed.skipped_trades[:20],
        "skipped_trades_count": len(parsed.skipped_trades),
        "skipped_cash": parsed.skipped_cash[:20],
        "skipped_cash_count": len(parsed.skipped_cash),
        "skipped_corporate_actions": parsed.skipped_corporate_actions[:20],
        "skipped_corporate_actions_count": len(parsed.skipped_corporate_actions),
        "trades_skipped_unbalanced": len(parsed.trades) - len(trades),
    }

    if dry_run:
        summary["trades_inserted"] = len(trades)
    else:
        # The conflict check and every insert share one write transaction, so a
        # concurrent writer (Portfolio API / CSV / Futu) cannot commit a same-day
        # row between the check and this batch: SQLite serializes writers at
        # BEGIN IMMEDIATE.
        with service.portfolio_write_session() as session:
            pending = [
                record
                for record in trades
                if not service.has_trade_uid_in_session(
                    session=session,
                    account_id=resolved_account_id,
                    trade_uid=record.trade_uid,
                )
            ]
            conflicts = service.find_same_day_trade_conflicts_in_session(
                session=session,
                account_id=resolved_account_id,
                wanted=[
                    (record.symbol, record.market, record.currency, record.trade_date)
                    for record in pending
                ],
            )
            if conflicts:
                listed = ", ".join(
                    f"{symbol}@{day.isoformat()} ({market}/{currency})"
                    for symbol, market, currency, day in conflicts[:5]
                )
                more = f" (+{len(conflicts) - 5} more)" if len(conflicts) > 5 else ""
                raise IbkrPortfolioError(
                    "IBKR 同步拒绝写入：账本已存在同日成交，无法保证同日成交顺序（"
                    f"{listed}{more}）。请先清理这些同日的本地成交记录，或分批导入"
                )
            trades_by_position: Dict[Tuple[str, str, str], List[TradeRecord]] = defaultdict(list)
            for record in trades:
                position_key = normalize_position_key(record.symbol, record.market, record.currency)
                trades_by_position[position_key].append(record)
            for position_key, position_trades in trades_by_position.items():
                inserted, duplicates, skipped = _import_position_trades(
                    service, session, resolved_account_id, position_key, position_trades, errors,
                )
                summary["trades_inserted"] += inserted
                summary["trades_duplicate"] += duplicates
                summary["trades_skipped_unbalanced"] += skipped

    for record in parsed.cash_events:
        if dry_run:
            summary["cash_inserted"] += 1
            continue
        try:
            service.record_cash_ledger(
                account_id=resolved_account_id,
                event_date=record.event_date,
                direction=record.direction,
                amount=record.amount,
                currency=record.currency,
                note=record.note,
                source_uid=record.source_uid,
            )
            summary["cash_inserted"] += 1
        except PortfolioConflictError:
            summary["cash_duplicate"] += 1
        except Exception as exc:  # defensive
            logger.exception("IBKR cash import failed for %s", record.source_uid)
            errors.append(f"cash {record.source_uid}: {exc}")

    summary["errors"] = errors[:20]
    summary["errors_count"] = len(errors)
    logger.info(
        "IBKR sync finished: account=%s dry_run=%s trades=%s(inserted)/%s(dup)/%s(skip) "
        "cash=%s(inserted)/%s(dup)/%s(skip) ca_skip=%s errors=%s",
        resolved_account_id,
        dry_run,
        summary["trades_inserted"],
        summary["trades_duplicate"],
        summary["skipped_trades_count"],
        summary["cash_inserted"],
        summary["cash_duplicate"],
        summary["skipped_cash_count"],
        summary["skipped_corporate_actions_count"],
        summary["errors_count"],
    )
    return summary


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync IBKR Flex statement into the portfolio ledger")
    parser.add_argument("--account-id", type=int, default=None, help="Target ledger account id")
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Backfill start date (YYYY-MM-DD); default is the last ~400 days",
    )
    parser.add_argument("--dry-run", action="store_true", help="Parse and report without writing")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Load .env / ENV_FILE exactly like main.py, otherwise a source install that
    # configures the Flex credentials in .env cannot run this entry point.
    from src.config import setup_env

    setup_env()
    args = _parse_args(argv)
    since = date.fromisoformat(args.since) if args.since else None
    summary = sync_ibkr_portfolio(account_id=args.account_id, since=since, dry_run=args.dry_run)
    print(json.dumps(summary, ensure_ascii=False, default=str))
    return 1 if summary["errors_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
