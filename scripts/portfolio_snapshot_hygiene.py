#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""组合每日快照脏数据治理（默认 dry-run，不写库）。

处理两类问题：

1. 脏行：非 A 股交易日（周末/节假日）的快照，以及早于账户首个账本事件日的
   快照（账户创建前被自然日回补写出的全 0 行）。
2. 缺口：交易日缺失的快照（可选 ``--backfill-missing``，按 fifo + avg 对称回补）。

删除脏行必须显式加 ``--apply``；``--backfill-missing`` 只写快照行
（``replay_daily_snapshot``），不覆盖最新持仓缓存。
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import delete, select  # noqa: E402

from src.core.trading_calendar import cn_trading_days_between, is_market_open  # noqa: E402
from src.repositories.portfolio_repo import PortfolioRepository  # noqa: E402
from src.services.portfolio_trend_service import PortfolioTrendService  # noqa: E402
from src.storage import (  # noqa: E402
    DatabaseManager,
    PortfolioAccount,
    PortfolioDailySnapshot,
)


def _calendar_available() -> bool:
    try:
        import exchange_calendars  # noqa: F401
    except Exception:
        return False
    return True


def collect_dirty_rows(
    db: DatabaseManager, repo: PortfolioRepository
) -> Tuple[List[Tuple[int, int, date, str, str]], Dict[int, Optional[date]]]:
    """返回 (脏行列表, 账户首个事件日映射)。

    脏行判定只用「确定成立」的规则：周末一律脏；日历可用时节假日也算脏；早于
    账户首个账本事件日的一律脏。日历不可用时只按周末与首个事件日判定，避免误删。
    """
    calendar_ok = _calendar_available()
    with db.get_session() as session:
        rows = session.execute(
            select(
                PortfolioDailySnapshot.id,
                PortfolioDailySnapshot.account_id,
                PortfolioDailySnapshot.snapshot_date,
                PortfolioDailySnapshot.cost_method,
            )
            .join(PortfolioAccount, PortfolioAccount.id == PortfolioDailySnapshot.account_id)
            .where(PortfolioAccount.is_active.is_(True))
        ).all()

    today = date.today()
    first_activity: Dict[int, Optional[date]] = {}
    for account_id in {int(row.account_id) for row in rows}:
        first_activity[account_id] = repo.get_first_activity_date(
            account_id=account_id, as_of=today
        )

    dirty: List[Tuple[int, int, date, str, str]] = []
    for row in rows:
        account_id = int(row.account_id)
        snapshot_date = row.snapshot_date
        reason = ""
        if snapshot_date.weekday() >= 5:
            reason = "weekend"
        elif calendar_ok and not is_market_open("cn", snapshot_date):
            reason = "non_trading_day"
        else:
            first = first_activity.get(account_id)
            if first is not None and snapshot_date < first:
                reason = "before_first_activity"
        if reason:
            dirty.append((int(row.id), account_id, snapshot_date, str(row.cost_method), reason))
    return dirty, first_activity


def collect_missing_rows(
    db: DatabaseManager,
    repo: PortfolioRepository,
    first_activity: Dict[int, Optional[date]],
    start: date,
    end: date,
) -> List[Tuple[int, date, str]]:
    """返回窗口内缺失的 (account_id, snapshot_date, cost_method)。"""
    accounts = [item for item in repo.list_accounts() if item.is_active]
    target_dates = [day for day in cn_trading_days_between(start, end) if day <= end]
    missing: List[Tuple[int, date, str]] = []
    for account in accounts:
        account_id = int(account.id)
        first = first_activity.get(account_id)
        if first is None:
            continue
        for method in ("avg", "fifo"):
            existing = {
                row.snapshot_date
                for row in repo.list_daily_snapshots(
                    date_from=start,
                    date_to=end,
                    cost_method=method,
                    account_id=account_id,
                )
            }
            for day in target_dates:
                if day < first or day in existing:
                    continue
                missing.append((account_id, day, method))
    return missing


def main() -> int:
    parser = argparse.ArgumentParser(description="组合每日快照脏数据治理（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正删除脏行（缺省只统计）")
    parser.add_argument("--backfill-missing", action="store_true", help="回补缺失的交易日快照")
    parser.add_argument("--start", help="回补窗口起（含），YYYY-MM-DD，缺省取最早快照日")
    parser.add_argument("--end", help="回补窗口止（含），YYYY-MM-DD，缺省今天")
    args = parser.parse_args()

    db = DatabaseManager.get_instance()
    repo = PortfolioRepository(db)

    dirty, first_activity = collect_dirty_rows(db, repo)
    print("== 脏行（默认只统计）==")
    if not _calendar_available():
        print("警告：exchange-calendars 不可用，节假日不判定，仅按周末与首个事件日清理")
    by_reason: Dict[str, int] = {}
    for item in dirty:
        by_reason[item[4]] = by_reason.get(item[4], 0) + 1
    for reason, count in sorted(by_reason.items()):
        print(f"  {reason}: {count}")
    print(f"  合计: {len(dirty)}")
    for item in dirty[:20]:
        print(f"  id={item[0]} account_id={item[1]} date={item[2]} method={item[3]} reason={item[4]}")
    if len(dirty) > 20:
        print(f"  ... 其余 {len(dirty) - 20} 行省略")

    if args.apply and dirty:
        dirty_ids = [item[0] for item in dirty]
        with db.get_session() as session:
            session.execute(
                delete(PortfolioDailySnapshot).where(PortfolioDailySnapshot.id.in_(dirty_ids))
            )
            session.commit()
        print(f"已删除 {len(dirty_ids)} 行脏快照")
    elif dirty:
        print("未删除（需要 --apply）")

    if args.backfill_missing or args.start or args.end:
        with db.get_session() as session:
            earliest = session.execute(
                select(PortfolioDailySnapshot.snapshot_date).order_by(
                    PortfolioDailySnapshot.snapshot_date.asc()
                ).limit(1)
            ).scalar_one_or_none()
        start = date.fromisoformat(args.start) if args.start else (earliest or date.today())
        end = date.fromisoformat(args.end) if args.end else date.today()
        missing = collect_missing_rows(db, repo, first_activity, start, end)
        print(f"== 缺口（窗口 {start} ~ {end}）==")
        print(f"  缺失 {len(missing)} 个 (账户, 交易日, 成本法) 组合")
        for item in missing[:20]:
            print(f"  account_id={item[0]} date={item[1]} method={item[2]}")
        if len(missing) > 20:
            print(f"  ... 其余 {len(missing) - 20} 项省略")
        if args.backfill_missing and missing:
            result = PortfolioTrendService(db).backfill_recent_gaps(start=start, end=end)
            print(f"回补结果: {result}")
        elif missing:
            print("未回补（需要 --backfill-missing）")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
