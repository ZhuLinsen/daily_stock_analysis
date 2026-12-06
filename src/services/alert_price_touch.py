# -*- coding: utf-8 -*-
"""price_cross 的「日内触及」判定。

巡检按规则间隔轮询，且只看评估那一刻的最新价：两次评估之间价格冲过线再回落，
仅看现价会整段漏掉（30 分钟间隔下实测，卖出线被触及的交易日约四成没有任何触发记录）。

本模块用实时快照自带的当日最高/最低价补上这个缺口：
- 方向 above：当日最高价 ≥ 阈值
- 方向 below：当日最低价 ≤ 阈值

只在评估时现价并未越线时才判定——现价已越线走原有的「持续触发」路径。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

# 触发结果上的标记键；worker 据此做「当天只通知一次」且不写冷却
TOUCH_FLAG = "intraday_touch"


@dataclass(frozen=True)
class IntradayTouch:
    side: str  # "high"（above）或 "low"（below）
    price: float  # 触线的当日极值
    session_date: date  # 行情所属交易日

    @property
    def trigger_data_timestamp(self) -> datetime:
        """同一天的触及共用一条触发记录（worker 去重 + 进程重启兜底）。"""
        return datetime(self.session_date.year, self.session_date.month, self.session_date.day)


def _positive_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _provider_date(value: Any) -> Optional[date]:
    """行情时间所属日期；解析不了返回 None（交由调用方按当日处理）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip()).date()
        except ValueError:
            return None
    return None


def evaluate_intraday_touch(
    *,
    direction: str,
    threshold: float,
    current_price: float,
    high: Any,
    low: Any,
    provider_timestamp: Any = None,
    today: Optional[date] = None,
) -> Optional[IntradayTouch]:
    """现价未越线时，判断当日极值是否已经触线；不触线或数据不可用返回 None。"""
    session_date = today or date.today()
    provider_date = _provider_date(provider_timestamp)
    if provider_date is not None and provider_date != session_date:
        # 非当日的定格快照（如开盘前沿用的上一交易日数据）：极值不属于本交易日
        return None

    if direction == "above":
        extreme = _positive_float(high)
        # 最高价低于现价说明两者不是同一时刻的数据，不判，避免误报
        if extreme is None or extreme < current_price:
            return None
        touched = extreme >= threshold
        side = "high"
    elif direction == "below":
        extreme = _positive_float(low)
        if extreme is None or extreme > current_price:
            return None
        touched = extreme <= threshold
        side = "low"
    else:
        return None

    if not touched:
        return None
    return IntradayTouch(side=side, price=extreme, session_date=session_date)
