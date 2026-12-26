# -*- coding: utf-8 -*-
"""
===================================
实时行情统一类型定义 & 熔断机制
===================================

设计目标：
1. 统一各数据源的实时行情返回结构
2. 实现熔断/冷却机制，避免连续失败时反复请求
3. 支持多数据源故障切换

使用方式：
- 所有 Fetcher 的 get_realtime_quote() 统一返回 UnifiedRealtimeQuote
- CircuitBreaker 管理各数据源的熔断状态
"""

import logging
from contextvars import ContextVar
from http.client import RemoteDisconnected
import time
from threading import RLock
from dataclasses import dataclass, field
from datetime import date
from typing import Optional, Dict, Any, Union
from enum import Enum

logger = logging.getLogger(__name__)


# Direct callers still receive None. A manager call captures only a bounded reason code.
_chip_reason = ContextVar("chip_reason", default=None)


def chip_session_date(value: Any) -> Optional[date]:
    """Read the provider's trading date without shifting it to the server timezone."""
    from src.core.intraday_volume import parse_iso_datetime

    text = str(value).strip().removesuffix("(日)").removesuffix("（日）")
    if len(text) == 8 and text.isascii() and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    observed = parse_iso_datetime(text)
    return observed.date() if observed is not None else None


def chip_unavailable(reason: str) -> None:
    if _chip_reason.get() is not None:
        _chip_reason.set(reason)


def chip_error_code(error: Exception) -> str:
    """Classify transport failures without including provider payloads or credentials."""
    from requests.exceptions import ConnectionError as RequestsConnectionError, Timeout

    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (RemoteDisconnected, ConnectionError, RequestsConnectionError, TimeoutError, Timeout)):
            return "ConnectionFailure"
        error = error.__cause__ or error.__context__
    return "ProviderError"


def fetch_chip_with_reason(fetch_chip, stock_code: str):
    token = _chip_reason.set("empty")
    try:
        result = fetch_chip(stock_code)
        return result, _chip_reason.get()
    finally:
        _chip_reason.reset(token)



# ============================================
# 通用类型转换工具函数
# ============================================
# 设计说明：
# 各数据源返回的原始数据类型不一致（str/float/int/NaN），
# 使用这些函数统一转换，避免在各 Fetcher 中重复定义。

def safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    """
    安全转换为浮点数
    
    处理场景：
    - None / 空字符串 → default
    - pandas NaN / numpy NaN → default
    - 数值字符串 → float
    - 已是数值 → float
    
    Args:
        val: 待转换的值
        default: 转换失败时的默认值
        
    Returns:
        转换后的浮点数，或默认值
    """
    try:
        if val is None:
            return default
        
        # 处理字符串
        if isinstance(val, str):
            val = val.strip()
            if val == "" or val == "-" or val == "--":
                return default
        
        # 处理 pandas/numpy NaN
        # 使用 math.isnan 而不是 pd.isna，避免强制依赖 pandas
        import math
        try:
            if math.isnan(float(val)):
                return default
        except (ValueError, TypeError):
            pass
        
        return float(val)
    except (ValueError, TypeError):
        return default


def safe_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    """
    安全转换为整数
    
    先转换为 float，再取整，处理 "123.0" 这类情况
    
    Args:
        val: 待转换的值
        default: 转换失败时的默认值
        
    Returns:
        转换后的整数，或默认值
    """
    f_val = safe_float(val, default=None)
    if f_val is not None:
        return int(f_val)
    return default


class RealtimeSource(Enum):
    """实时行情数据源"""
    EFINANCE = "efinance"           # 东方财富（efinance库）
    AKSHARE_EM = "akshare_em"       # 东方财富（akshare库）
    AKSHARE_SINA = "akshare_sina"   # 新浪财经
    AKSHARE_QQ = "akshare_qq"       # 腾讯财经
    TUSHARE = "tushare"             # Tushare Pro
    TICKPLUS = "tickplus"           # TickPlus
    TICKFLOW = "tickflow"           # TickFlow
    TENCENT = "tencent"             # 腾讯直连
    SINA = "sina"                   # 新浪直连
    STOOQ = "stooq"                 # Stooq 美股兜底
    LONGBRIDGE = "longbridge"       # 长桥（美股/港股兜底）
    FUTU = "futu"                   # 富途 OpenD（港股）
    FALLBACK = "fallback"           # 降级兜底


@dataclass
class UnifiedRealtimeQuote:
    """
    统一实时行情数据结构
    
    设计原则：
    - 各数据源返回的字段可能不同，缺失字段用 None 表示
    - 主流程使用 getattr(quote, field, None) 获取，保证兼容性
    - source 字段标记数据来源，便于调试
    """
    code: str
    name: str = ""
    source: RealtimeSource = RealtimeSource.FALLBACK

    # === 数据质量元数据（由 DataFetcherManager 统一补齐）===
    fetched_at: Optional[str] = None             # 本系统获取时间（ISO 8601 datetime）
    provider_timestamp: Optional[str] = None     # Provider 真实行情时间（ISO 8601 datetime）
    quote_date: Optional[str] = None             # Provider 仅提供的行情交易日（无具体时间）
    is_stale: Optional[bool] = None              # provider_timestamp 超过最小 TTL 阈值时为 True
    stale_seconds: Optional[int] = None          # provider_timestamp 距 fetched_at 的秒数
    fallback_from: Optional[str] = None          # 整源 fallback 的失败首选源 token
    market: Optional[str] = None                 # 市场标签（cn/hk/us/jp/kr/tw）
    currency: Optional[str] = None               # 报价币种（JPY/KRW/TWD/USD/HKD/CNY 等）
    data_quality: Optional[str] = None           # ok/partial/unavailable
    missing_fields: Optional[list[str]] = None   # provider 缺失的关键字段
    
    # === 核心价格数据（几乎所有源都有）===
    price: Optional[float] = None           # 最新价
    change_pct: Optional[float] = None      # 涨跌幅(%)
    change_amount: Optional[float] = None   # 涨跌额
    
    # === 量价指标（部分源可能缺失）===
    volume: Optional[int] = None            # 成交量（股，与历史日线口径一致）
    amount: Optional[float] = None          # 成交额（元）
    volume_ratio: Optional[float] = None    # 量比
    turnover_rate: Optional[float] = None   # 换手率(%)
    amplitude: Optional[float] = None       # 振幅(%)
    
    # === 价格区间 ===
    open_price: Optional[float] = None      # 开盘价
    high: Optional[float] = None            # 最高价
    low: Optional[float] = None             # 最低价
    pre_close: Optional[float] = None       # 昨收价
    
    # === 估值指标（仅东财等全量接口有）===
    pe_ratio: Optional[float] = None        # 市盈率(动态)
    pb_ratio: Optional[float] = None        # 市净率
    total_mv: Optional[float] = None        # 总市值(元)
    circ_mv: Optional[float] = None         # 流通市值(元)
    
    # === 其他指标 ===
    change_60d: Optional[float] = None      # 60日涨跌幅(%)
    high_52w: Optional[float] = None        # 52周最高
    low_52w: Optional[float] = None         # 52周最低
    
    quote_type: Optional[str] = None       # Provider instrument type (EQUITY/ETF), never inferred from name

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典（过滤 None 值）"""
        result = {
            'code': self.code,
            'name': self.name,
            'source': self.source.value,
        }
        # 只添加非 None 的字段
        optional_fields = [
            'fetched_at', 'provider_timestamp', 'quote_date', 'is_stale', 'stale_seconds',
            'fallback_from', 'market', 'currency', 'quote_type', 'data_quality', 'missing_fields',
            'price', 'change_pct', 'change_amount', 'volume', 'amount',
            'volume_ratio', 'turnover_rate', 'amplitude',
            'open_price', 'high', 'low', 'pre_close',
            'pe_ratio', 'pb_ratio', 'total_mv', 'circ_mv',
            'change_60d', 'high_52w', 'low_52w'
        ]
        for f in optional_fields:
            val = getattr(self, f, None)
            if val is not None:
                result[f] = val
        return result
    
    def has_basic_data(self) -> bool:
        """检查是否有基本的价格数据"""
        return self.price is not None and self.price > 0
    
    def has_volume_data(self) -> bool:
        """检查是否有量价数据"""
        return self.volume_ratio is not None or self.turnover_rate is not None


@dataclass
class ChipDistribution:
    """
    筹码分布数据
    
    反映持仓成本分布和获利情况
    """
    code: str
    date: str = ""
    source: str = "akshare"
    
    # 获利情况
    profit_ratio: Optional[float] = 0.0     # 获利比例(0-1)
    avg_cost: float = 0.0         # 平均成本
    
    # 筹码集中度
    cost_90_low: float = 0.0      # 90%筹码成本下限
    cost_90_high: float = 0.0     # 90%筹码成本上限
    concentration_90: Optional[float] = 0.0  # 90%筹码集中度（越小越集中）
    
    cost_70_low: float = 0.0      # 70%筹码成本下限
    cost_70_high: float = 0.0     # 70%筹码成本上限
    concentration_70: Optional[float] = 0.0  # 70%筹码集中度

    # Only the optional local model distinguishes the recent and full windows.
    estimate_sessions: Optional[int] = None
    recent_weight: Optional[float] = None
    median_cost: Optional[float] = None
    history_profit_ratio: Optional[float] = None
    history_avg_cost: Optional[float] = None
    recent_sessions: Optional[int] = None
    recent_profit_ratio: Optional[float] = None
    unresolved_weight: Optional[float] = None

    def estimate_metadata(self) -> Dict[str, Any]:
        if self.source != "local_estimate_baostock":
            return {}
        return {
            "estimated": True,
            "estimate_sessions": self.estimate_sessions,
            "recent_weight": self.recent_weight,
            "median_cost": self.median_cost,
            "history_profit_ratio": self.history_profit_ratio,
            "history_avg_cost": self.history_avg_cost,
            "recent_sessions": self.recent_sessions,
            "recent_profit_ratio": self.recent_profit_ratio,
            "unresolved_weight": self.unresolved_weight,
        }
    
    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'code': self.code,
            'date': self.date,
            'source': self.source,
            **self.estimate_metadata(),
            'profit_ratio': self.profit_ratio,
            'avg_cost': self.avg_cost,
            'cost_90_low': self.cost_90_low,
            'cost_90_high': self.cost_90_high,
            'concentration_90': self.concentration_90,
            'concentration_70': self.concentration_70,
        }
    
    def get_chip_status(self, current_price: float) -> str:
        """
        获取筹码状态描述
        
        Args:
            current_price: 当前股价
            
        Returns:
            筹码状态描述
        """
        status_parts = []
        
        if self.profit_ratio is None or self.concentration_90 is None:
            return "筹码数据不完整"

        if self.source == "local_estimate_baostock":
            return "本地估算，仅反映近期成交，不能据此确定实际持仓"

        # 获利比例分析
        if self.profit_ratio >= 0.9:
            status_parts.append("获利盘极高(获利盘>90%)")
        elif self.profit_ratio >= 0.7:
            status_parts.append("获利盘较高(获利盘70-90%)")
        elif self.profit_ratio >= 0.5:
            status_parts.append("获利盘中等(获利盘50-70%)")
        elif self.profit_ratio >= 0.3:
            status_parts.append("套牢盘中等(套牢盘50-70%)")
        elif self.profit_ratio >= 0.1:
            status_parts.append("套牢盘较高(套牢盘70-90%)")
        else:
            status_parts.append("套牢盘极高(套牢盘>90%)")
        
        # 筹码集中度分析 (90%集中度 < 10% 表示集中)
        if self.concentration_90 < 0.08:
            status_parts.append("筹码高度集中")
        elif self.concentration_90 < 0.15:
            status_parts.append("筹码较集中")
        elif self.concentration_90 < 0.25:
            status_parts.append("筹码分散度中等")
        else:
            status_parts.append("筹码较分散")
        
        # 成本与现价关系
        if current_price > 0 and self.avg_cost > 0:
            cost_diff = (current_price - self.avg_cost) / self.avg_cost * 100
            if cost_diff > 20:
                status_parts.append(f"现价高于平均成本{cost_diff:.1f}%")
            elif cost_diff > 5:
                status_parts.append(f"现价略高于成本{cost_diff:.1f}%")
            elif cost_diff > -5:
                status_parts.append("现价接近平均成本")
            else:
                status_parts.append(f"现价低于平均成本{abs(cost_diff):.1f}%")
        
        return "，".join(status_parts)


class CircuitBreaker:
    """
    熔断器 - 管理数据源的熔断/冷却状态
    
    策略：
    - 连续失败 N 次后进入熔断状态
    - 熔断期间跳过该数据源
    - 冷却时间后自动恢复半开状态
    - 半开状态下单次成功则完全恢复，失败则继续熔断
    
    状态机：
    CLOSED（正常） --失败N次--> OPEN（熔断）--冷却时间到--> HALF_OPEN（半开）
    HALF_OPEN --成功--> CLOSED
    HALF_OPEN --失败--> OPEN
    """
    
    # 状态常量
    CLOSED = "closed"      # 正常状态
    OPEN = "open"          # 熔断状态（不可用）
    HALF_OPEN = "half_open"  # 半开状态（试探性请求）
    
    def __init__(
        self,
        failure_threshold: int = 3,       # 连续失败次数阈值
        cooldown_seconds: float = 300.0,  # 冷却时间（秒），默认5分钟
        half_open_max_calls: int = 1      # 半开状态最大尝试次数
    ):
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.half_open_max_calls = half_open_max_calls
        
        # probe_tokens 只保存当前轮次仍在途、需要核验归属的请求。
        self._states: Dict[str, Dict[str, Any]] = {}
        self._lock = RLock()
    
    def _get_state_locked(self, source: str) -> Dict[str, Any]:
        """获取或初始化数据源状态（调用方需持有锁）。"""
        if source not in self._states:
            self._states[source] = {
                'state': self.CLOSED,
                'failures': 0,
                'last_failure_time': 0.0,
                'half_open_calls': 0,
                'probe_tokens': set(),
            }
        return self._states[source]
    
    def is_available(self, source: str, *, probe_token: Optional[object] = None) -> bool:
        """
        检查数据源是否可用

        传入每次请求独有的 probe_token 时，归还名额或上报结果必须使用同一标识。
        返回 True 表示可以尝试请求
        返回 False 表示应跳过该数据源
        """
        with self._lock:
            state = self._get_state_locked(source)
            current_time = time.time()

            if state['state'] == self.OPEN:
                # 检查冷却时间
                time_since_failure = current_time - state['last_failure_time']
                cooldown = state.get('cooldown_seconds', self.cooldown_seconds)
                if time_since_failure >= cooldown:
                    # 冷却完成，进入半开状态（不预占名额，由 HALF_OPEN 分支统一管理）
                    state['state'] = self.HALF_OPEN
                    state['half_open_calls'] = 0
                    state['last_failure_time'] = current_time
                    logger.info(f"[CircuitBreaker] {source} cooldown complete, entering half-open state")
                    # Fall through to HALF_OPEN check below
                else:
                    remaining = cooldown - time_since_failure
                    logger.debug(f"[CircuitBreaker] {source} is open, remaining cooldown: {remaining:.0f}s")
                    return False

            if state['state'] == self.HALF_OPEN:
                if state['half_open_calls'] >= self.half_open_max_calls:
                    if current_time - state['last_failure_time'] < self.cooldown_seconds:
                        return False
                    # 超时重探：过期请求不再拥有新一轮的探测名额。
                    state['half_open_calls'] = 0
                    state['probe_tokens'].clear()
                    logger.info(f"[CircuitBreaker] {source} half-open probe timed out, re-probing")
                # 全部名额归还后，下次真正探测应有完整的超时窗口。
                if state['half_open_calls'] == 0:
                    state['last_failure_time'] = current_time
                state['half_open_calls'] += 1

            # CLOSED 请求也可能晚于熔断、恢复甚至下一轮探测才返回。
            if probe_token is not None:
                state['probe_tokens'].add(probe_token)
            return True

    def _consume_attempt_locked(self, source: str, probe_token: Optional[object]) -> Optional[Dict[str, Any]]:
        """在状态更新所持的锁内一次性核销请求；过期或已归还的请求不能再改变状态。"""
        if probe_token is None:
            return self._get_state_locked(source)  # 保留未使用请求标识的调用方式。
        state = self._states.get(source)
        if state is None or probe_token not in state['probe_tokens']:
            return None
        state['probe_tokens'].remove(probe_token)
        return state

    def release_unused_probe(self, source: str, probe_token: object) -> None:
        """归还本次请求未使用的半开名额，不重置失败计数，也不重新冷却。"""
        if probe_token is None:
            return
        with self._lock:
            state = self._consume_attempt_locked(source, probe_token)
            if state is not None and state['state'] == self.HALF_OPEN:
                state['half_open_calls'] -= 1

    def acquire_for_call(self, source: str, reservation: object) -> Optional[object]:
        """拿到调用锁后，原子地将排队名额换成本轮调用标识；未获准则返回 None。"""
        # 等锁期间可能熔断、恢复或已有其他探测者。只归还自己的旧名额，
        # 复用原有准入规则；同一把 RLock 保证归还和重新申请之间不会被抢占。
        with self._lock:
            self.release_unused_probe(source, reservation)
            token = object()
            return token if self.is_available(source, probe_token=token) else None

    def record_inconclusive(self, source: str, *, probe_token: Optional[object] = None) -> None:
        """记录不确定的探测结果（如返回 None）。

        仅影响 HALF_OPEN 状态：将其转回 OPEN 以便冷却后重新探测。
        CLOSED 状态下为空操作，不影响失败计数。
        """
        with self._lock:
            state = self._consume_attempt_locked(source, probe_token)
            if state is not None and state['state'] == self.HALF_OPEN and state['half_open_calls'] > 0:
                state['state'] = self.OPEN
                state['half_open_calls'] = 0
                state['probe_tokens'].clear()
                state['last_failure_time'] = time.time()
                logger.info(f"[CircuitBreaker] {source} half-open probe inconclusive, re-entering cooldown")

    def record_success(self, source: str, *, probe_token: Optional[object] = None) -> None:
        """记录成功请求"""
        with self._lock:
            state = self._consume_attempt_locked(source, probe_token)
            if state is None:
                return

            if state['state'] == self.HALF_OPEN:
                # 只有半开恢复才结束整轮探测；正常状态下其他并发请求仍有效。
                state['probe_tokens'].clear()
                logger.info(f"[CircuitBreaker] {source} half-open request succeeded, recovered")

            # 重置状态
            state['state'] = self.CLOSED
            state['failures'] = 0
            state['half_open_calls'] = 0

    def record_failure(self, source: str, error: Optional[str] = None, *,
                       probe_token: Optional[object] = None, cooldown_seconds: Optional[float] = None) -> None:
        """记录失败请求"""
        with self._lock:
            state = self._consume_attempt_locked(source, probe_token)
            if state is None:
                return
            current_time = time.time()

            state['cooldown_seconds'] = self.cooldown_seconds if cooldown_seconds is None else cooldown_seconds
            state['failures'] += 1
            state['last_failure_time'] = current_time

            if state['state'] == self.HALF_OPEN:
                # 半开状态下失败，继续熔断
                state['state'] = self.OPEN
                state['half_open_calls'] = 0
                state['probe_tokens'].clear()
                logger.warning(
                    f"[CircuitBreaker] {source} half-open request failed, "
                    f"keeping circuit open for {state['cooldown_seconds']}s"
                )
            elif state['failures'] >= self.failure_threshold:
                # 熔断前放行的在途请求不再有权结算后续探测。
                state['state'] = self.OPEN
                state['probe_tokens'].clear()
                logger.warning(
                    f"[CircuitBreaker] {source} failed {state['failures']} consecutive times, "
                    f"opening circuit (cooldown {state['cooldown_seconds']}s)"
                )
                if error:
                    logger.warning(f"[CircuitBreaker] Last error: {error}")
    
    def get_status(self) -> Dict[str, str]:
        """获取所有数据源状态"""
        with self._lock:
            return {source: info['state'] for source, info in self._states.items()}
    
    def reset(self, source: Optional[str] = None) -> None:
        """重置熔断器状态"""
        with self._lock:
            if source:
                if source in self._states:
                    del self._states[source]
            else:
                self._states.clear()


# 全局熔断器实例（实时行情专用）
_realtime_circuit_breaker = CircuitBreaker(
    failure_threshold=3,      # 连续失败3次熔断
    cooldown_seconds=300.0,   # 冷却5分钟
    half_open_max_calls=1
)

# 筹码接口熔断器（更保守的策略，因为该接口更不稳定）
_chip_circuit_breaker = CircuitBreaker(
    failure_threshold=2,      # 连续失败2次熔断
    cooldown_seconds=600.0,   # 冷却10分钟
    half_open_max_calls=1
)


def get_realtime_circuit_breaker() -> CircuitBreaker:
    """获取实时行情熔断器"""
    return _realtime_circuit_breaker


def get_chip_circuit_breaker() -> CircuitBreaker:
    """获取筹码接口熔断器"""
    return _chip_circuit_breaker
