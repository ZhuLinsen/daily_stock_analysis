# -*- coding: utf-8 -*-
"""
===================================
趋势交易分析器 - 基于用户交易理念
===================================

交易理念核心原则：
1. 严进策略 - 不追高，追求每笔交易成功率
2. 趋势交易 - MA5>MA10>MA20 多头排列，顺势而为
3. 效率优先 - 关注筹码结构好的股票
4. 买点偏好 - 在 MA5/MA10 附近回踩买入

技术标准：
- 多头排列：MA5 > MA10 > MA20
- 乖离率：(Close - MA5) / MA5 < 5%（不追高）
- 量能形态：缩量回调优先
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple
from enum import Enum

import pandas as pd
import numpy as np

from src.config import get_config
from src.utils.rsi import wilder_rsi
from src.schemas.decision_scale import signal_key_for_score

logger = logging.getLogger(__name__)

INSUFFICIENT_DATA_RISK_FACTOR = "数据不足，无法完成分析"
_TREND_DEFAULT_NUMERIC_FIELDS = (
    "current_price",
    "ma5",
    "ma10",
    "ma20",
    "ma60",
    "trend_strength",
    "signal_score",
    "bias_ma5",
    "bias_ma10",
    "bias_ma20",
    "volume_ratio_5d",
    "macd_dif",
    "macd_dea",
    "macd_bar",
    "rsi_6",
    "rsi_12",
    "rsi_24",
)
_TREND_NONEMPTY_TEXT_OR_COLLECTION_FIELDS = (
    "ma_alignment",
    "volume_trend",
    "volume_ratio_window",
    "macd_signal",
    "rsi_signal",
    "signal_reasons",
    "quant_factors",
    "resistance_levels",
    "support_levels",
)
_TREND_BOOL_FLAG_FIELDS = ("support_ma5", "support_ma10")
_TREND_ALL_SCHEMA_FIELDS = frozenset(
    {
        "code",
        "risk_factors",
        "trend_status",
        "volume_status",
        "volume_ratio_basis",
        "volume_ratio_session_date",
        "buy_signal",
        "macd_status",
        "rsi_status",
        "candlestick_patterns",
        *_TREND_DEFAULT_NUMERIC_FIELDS,
        *_TREND_NONEMPTY_TEXT_OR_COLLECTION_FIELDS,
        *_TREND_BOOL_FLAG_FIELDS,
    }
)


def _is_finite_nonzero_number(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        num = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num != 0.0


def _extract_trend_mapping(trend_result: Any) -> Optional[Mapping[str, Any]]:
    if trend_result is None:
        return None
    if isinstance(trend_result, Mapping):
        return trend_result
    to_dict = getattr(trend_result, "to_dict", None)
    if callable(to_dict):
        try:
            mapped = to_dict()
            if isinstance(mapped, Mapping):
                return mapped
        except Exception:
            return None
    if is_dataclass(trend_result) and not isinstance(trend_result, type):
        return {f.name: getattr(trend_result, f.name) for f in fields(trend_result)}
    return None


def is_trend_result_populated(trend_result: Any) -> bool:
    """Return True only when *trend_result* contains computed technical metrics.

    ``StockTrendAnalyzer.analyze()`` returns a non-None default all-zero
    ``TrendAnalysisResult`` with ``INSUFFICIENT_DATA_RISK_FACTOR`` when fewer
    than 20 bars are available. Treating that placeholder as ready data misleads
    callers (single-agent prompt injection and AnalysisContextPack technical
    availability).
    """
    data = _extract_trend_mapping(trend_result)
    if not data:
        return False

    risk_factors = data.get("risk_factors")
    has_insufficient_marker = isinstance(risk_factors, (list, tuple, set)) and (
        INSUFFICIENT_DATA_RISK_FACTOR in risk_factors
    )
    has_core_price_or_ma = any(
        _is_finite_nonzero_number(data.get(key))
        for key in ("current_price", "ma5", "ma10", "ma20", "ma60")
    )
    if has_insufficient_marker and not has_core_price_or_ma:
        return False

    if any(_is_finite_nonzero_number(data.get(key)) for key in _TREND_DEFAULT_NUMERIC_FIELDS):
        return True

    for key in _TREND_NONEMPTY_TEXT_OR_COLLECTION_FIELDS:
        val = data.get(key)
        if isinstance(val, str):
            if val.strip():
                return True
        elif val:
            return True

    if any(bool(data.get(key)) for key in _TREND_BOOL_FLAG_FIELDS):
        return True

    default_statuses = {
        "trend_status": {None, "", TrendStatus.CONSOLIDATION, TrendStatus.CONSOLIDATION.value},
        "volume_status": {None, "", VolumeStatus.NORMAL, VolumeStatus.NORMAL.value},
        "volume_ratio_basis": {None, "", "daily_5d"},
        "buy_signal": {None, "", BuySignal.WAIT, BuySignal.WAIT.value},
        "macd_status": {None, "", MACDStatus.BULLISH, MACDStatus.BULLISH.value},
        "rsi_status": {None, "", RSIStatus.NEUTRAL, RSIStatus.NEUTRAL.value},
    }
    for key, defaults in default_statuses.items():
        val = data.get(key)
        if val not in defaults:
            return True

    for key, val in data.items():
        if key not in _TREND_ALL_SCHEMA_FIELDS and val not in (None, "", False, 0, 0.0, [], {}):
            return True

    return False


class TrendStatus(Enum):
    """趋势状态枚举"""
    STRONG_BULL = "强势多头"      # MA5 > MA10 > MA20，且间距扩大
    BULL = "多头排列"             # MA5 > MA10 > MA20
    WEAK_BULL = "弱势多头"        # MA5 > MA10，但 MA10 < MA20
    CONSOLIDATION = "盘整"        # 均线缠绕
    WEAK_BEAR = "弱势空头"        # MA5 < MA10，但 MA10 > MA20
    BEAR = "空头排列"             # MA5 < MA10 < MA20
    STRONG_BEAR = "强势空头"      # MA5 < MA10 < MA20，且间距扩大


class VolumeStatus(Enum):
    """量能状态枚举"""
    HEAVY_VOLUME_UP = "放量上涨"       # 量价齐升
    HEAVY_VOLUME_DOWN = "放量下跌"     # 放量杀跌
    HEAVY_VOLUME_FLAT = "放量平盘"     # 放量持平（无涨跌方向）
    HEAVY_VOLUME = "显著放量"          # 放量但前收盘未核实（方向未知）
    SHRINK_VOLUME_UP = "缩量上涨"      # 无量上涨
    SHRINK_VOLUME_DOWN = "缩量回调"    # 缩量回调（好）
    SHRINK_VOLUME_FLAT = "缩量平盘"    # 缩量持平（无涨跌方向）
    SHRINK_VOLUME = "显著缩量"         # 缩量但前收盘未核实（方向未知）
    NORMAL = "量能正常"
    UNAVAILABLE = "盘中量能无法判断"


class BuySignal(Enum):
    """买入信号枚举"""
    STRONG_BUY = "强烈买入"       # 多条件满足
    BUY = "买入"                  # 基本条件满足
    HOLD = "持有"                 # 已持有可继续
    WAIT = "观望"                 # 等待更好时机
    SELL = "卖出"                 # 趋势转弱
    STRONG_SELL = "强烈卖出"      # 趋势破坏


class MACDStatus(Enum):
    """MACD状态枚举"""
    GOLDEN_CROSS_ZERO = "零轴上金叉"      # DIF上穿DEA，且在零轴上方
    GOLDEN_CROSS = "金叉"                # DIF上穿DEA
    BULLISH = "多头"                    # DIF>DEA>0
    CROSSING_UP = "上穿零轴"             # DIF上穿零轴
    CROSSING_DOWN = "下穿零轴"           # DIF下穿零轴
    BEARISH = "空头"                    # DIF<DEA<0
    DEATH_CROSS = "死叉"                # DIF下穿DEA


class RSIStatus(Enum):
    """RSI状态枚举"""
    OVERBOUGHT = "超买"        # RSI > 70
    STRONG_BUY = "强势买入"    # 50 < RSI < 70
    NEUTRAL = "中性"          # 40 <= RSI <= 60
    WEAK = "弱势"             # 30 < RSI < 40
    OVERSOLD = "超卖"         # RSI < 30


@dataclass
class TrendAnalysisResult:
    """趋势分析结果"""
    code: str
    
    # 趋势判断
    trend_status: TrendStatus = TrendStatus.CONSOLIDATION
    ma_alignment: str = ""           # 均线排列描述
    trend_strength: float = 0.0      # 趋势强度 0-100
    
    # 均线数据
    ma5: float = 0.0
    ma10: float = 0.0
    ma20: float = 0.0
    ma60: float = 0.0
    current_price: float = 0.0
    
    # 乖离率（与 MA5 的偏离度）
    bias_ma5: float = 0.0            # (Close - MA5) / MA5 * 100
    bias_ma10: float = 0.0
    bias_ma20: float = 0.0
    
    # 量能分析
    volume_status: VolumeStatus = VolumeStatus.NORMAL
    volume_ratio_5d: Optional[float] = 0.0  # 当日成交量/5日均量（盘中同期口径时为 RVOL at Time）
    volume_trend: str = ""           # 量能趋势描述
    volume_ratio_basis: str = "daily_5d"  # daily_5d | intraday_rvol_5d | intraday_unavailable
    volume_ratio_window: Optional[str] = None  # 例如 "09:30-11:15 ET"
    volume_ratio_session_date: Optional[str] = None  # 例如 "2026-12-16"（仅盘中口径设置）
    
    # 支撑压力
    support_ma5: bool = False        # MA5 是否构成支撑
    support_ma10: bool = False       # MA10 是否构成支撑
    resistance_levels: List[float] = field(default_factory=list)
    support_levels: List[float] = field(default_factory=list)

    # MACD 指标
    macd_dif: float = 0.0          # DIF 快线
    macd_dea: float = 0.0          # DEA 慢线
    macd_bar: float = 0.0           # MACD 柱状图
    macd_status: MACDStatus = MACDStatus.BULLISH
    macd_signal: str = ""            # MACD 信号描述

    # RSI 指标
    rsi_6: float = 0.0              # RSI(6) 短期
    rsi_12: float = 0.0             # RSI(12) 中期
    rsi_24: float = 0.0             # RSI(24) 长期
    rsi_status: RSIStatus = RSIStatus.NEUTRAL
    rsi_signal: str = ""              # RSI 信号描述

    # 买入信号
    buy_signal: BuySignal = BuySignal.WAIT
    signal_score: int = 0            # 综合评分 0-100
    signal_reasons: List[str] = field(default_factory=list)
    risk_factors: List[str] = field(default_factory=list)
    quant_factors: Optional[Dict[str, Any]] = None
    candlestick_patterns: List[Dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            'code': self.code,
            'trend_status': self.trend_status.value,
            'ma_alignment': self.ma_alignment,
            'trend_strength': self.trend_strength,
            'ma5': self.ma5,
            'ma10': self.ma10,
            'ma20': self.ma20,
            'ma60': self.ma60,
            'current_price': self.current_price,
            'bias_ma5': self.bias_ma5,
            'bias_ma10': self.bias_ma10,
            'bias_ma20': self.bias_ma20,
            'volume_status': self.volume_status.value,
            'volume_ratio_5d': self.volume_ratio_5d,
            'volume_trend': self.volume_trend,
            'support_ma5': self.support_ma5,
            'support_ma10': self.support_ma10,
            'buy_signal': self.buy_signal.value,
            'signal_score': self.signal_score,
            'signal_reasons': self.signal_reasons,
            'risk_factors': self.risk_factors,
            'macd_dif': self.macd_dif,
            'macd_dea': self.macd_dea,
            'macd_bar': self.macd_bar,
            'macd_status': self.macd_status.value,
            'macd_signal': self.macd_signal,
            'rsi_6': self.rsi_6,
            'rsi_12': self.rsi_12,
            'rsi_24': self.rsi_24,
            'rsi_status': self.rsi_status.value,
            'rsi_signal': self.rsi_signal,
        }
        if self.volume_ratio_basis and self.volume_ratio_basis != "daily_5d":
            payload['volume_ratio_basis'] = self.volume_ratio_basis
        if self.volume_ratio_window:
            payload['volume_ratio_window'] = self.volume_ratio_window
        if self.volume_ratio_session_date:
            payload['volume_ratio_session_date'] = self.volume_ratio_session_date
        if self.quant_factors is not None:
            payload['quant_factors'] = self.quant_factors
        if self.candlestick_patterns:
            from src.services.candlestick_evidence import normalize_candlestick_patterns

            normalized_cp = normalize_candlestick_patterns(self.candlestick_patterns)
            if normalized_cp:
                payload['candlestick_patterns'] = normalized_cp
        return payload


class StockTrendAnalyzer:
    """
    股票趋势分析器

    基于用户交易理念实现：
    1. 趋势判断 - MA5>MA10>MA20 多头排列
    2. 乖离率检测 - 不追高，偏离 MA5 超过 5% 不买
    3. 量能分析 - 偏好缩量回调
    4. 买点识别 - 回踩 MA5/MA10 支撑
    5. MACD 指标 - 趋势确认和金叉死叉信号
    6. RSI 指标 - 超买超卖判断
    """
    
    # 交易参数配置（BIAS_THRESHOLD 从 Config 读取，见 _generate_signal）
    VOLUME_SHRINK_RATIO = 0.7   # 缩量判断阈值（当日量/5日均量）
    VOLUME_HEAVY_RATIO = 1.5    # 放量判断阈值
    MA_SUPPORT_TOLERANCE = 0.02  # MA 支撑判断容忍度（2%）

    # MACD 参数（标准12/26/9）
    MACD_FAST = 12              # 快线周期
    MACD_SLOW = 26             # 慢线周期
    MACD_SIGNAL = 9             # 信号线周期

    # RSI 参数
    RSI_SHORT = 6               # 短期RSI周期
    RSI_MID = 12               # 中期RSI周期
    RSI_LONG = 24              # 长期RSI周期
    RSI_OVERBOUGHT = 70        # 超买阈值
    RSI_OVERSOLD = 30          # 超卖阈值
    
    def __init__(self):
        """初始化分析器"""
        pass
    
    def analyze(
        self,
        df: pd.DataFrame,
        code: str,
        *,
        pattern_bars: Optional[pd.DataFrame] = None,
        closed_through: Optional[date] = None,
        expected_sessions: Optional[Sequence[date]] = None,
    ) -> TrendAnalysisResult:
        """
        分析股票趋势
        
        Args:
            df: 包含 OHLCV 数据的 DataFrame
            code: 股票代码
            
        Returns:
            TrendAnalysisResult 分析结果
        """
        result = TrendAnalysisResult(code=code)

        if df is not None and not df.empty and "date" in df.columns:
            from src.core.intraday_volume import normalize_daily_bar_dates

            attrs_backup = dict(df.attrs)
            norm_dates = normalize_daily_bar_dates(df["date"])
            if not bool(norm_dates.notna().all()):
                df = df.loc[norm_dates.notna()].copy()
            if not df.empty:
                df = df.sort_values("date", key=normalize_daily_bar_dates).reset_index(drop=True)
            df.attrs.update(attrs_backup)

        if df is None or df.empty or len(df) < 20:
            if df is not None and not df.empty:
                self._apply_short_history_volume_context(df, result)
            logger.warning(f"{code} insufficient data for trend analysis")
            result.risk_factors.append(INSUFFICIENT_DATA_RISK_FACTOR)
            return result
        
        # 计算均线
        df = self._calculate_mas(df)

        # 计算 MACD 和 RSI
        df = self._calculate_macd(df)
        df = self._calculate_rsi(df)

        # 获取最新数据
        latest = df.iloc[-1]
        result.current_price = float(latest['close'])
        result.ma5 = float(latest['MA5'])
        result.ma10 = float(latest['MA10'])
        result.ma20 = float(latest['MA20'])
        result.ma60 = float(latest.get('MA60', 0))

        # 1. 趋势判断
        self._analyze_trend(df, result)

        # 2. 乖离率计算
        self._calculate_bias(result)

        # 3. 量能分析
        self._analyze_volume(df, result)

        # 4. 支撑压力分析
        self._analyze_support_resistance(df, result)

        # 5. MACD 分析
        self._analyze_macd(df, result)

        # 6. RSI 分析
        self._analyze_rsi(df, result)

        # 7. 生成买入信号
        self._generate_signal(result)

        # 8. 补充多因子量化指标（不改变既有 signal_score）
        try:
            from src.quant_factors import compute_quant_factors

            qf = compute_quant_factors(df, code)
            if qf.sufficient_data:
                result.quant_factors = qf.to_dict()
        except Exception as e:
            logger.warning(f"{code} quant factor computation failed: {e}")

        # 9. 补充近期已确认 K 线形态证据（严格独立于既有评分/信号）
        try:
            result.candlestick_patterns = self._detect_confirmed_patterns(
                df,
                pattern_bars=pattern_bars,
                closed_through=closed_through,
                expected_sessions=expected_sessions,
            )
        except Exception as e:
            logger.warning(f"{code} candlestick pattern detection failed: {e}")
            result.candlestick_patterns = []

        return result

    @staticmethod
    def _detect_confirmed_patterns(
        df: pd.DataFrame,
        *,
        pattern_bars: Optional[pd.DataFrame] = None,
        closed_through: Optional[date] = None,
        expected_sessions: Optional[Sequence[date]] = None,
    ) -> List[Dict[str, str]]:
        """Detect compact confirmed candlestick patterns without altering trend scoring.

        - When ``pattern_bars`` is explicitly supplied (live pipeline path), requires
          a verified ``closed_through`` date; unknown cutoff or empty bars fail closed.
        - Direct ``analyze(df, code)`` calls omit ``pattern_bars`` and remain 100%
          deterministic against the caller's DataFrame without consulting wall clocks.
        """
        from src.core.candlestick_patterns import (
            detect_candlestick_patterns,
            select_report_patterns,
        )

        if pattern_bars is not None:
            if closed_through is None or pattern_bars.empty:
                return []
            # When live pipeline explicitly supplies expected_sessions=[] (or fails to resolve),
            # fail closed only if caller explicitly requested session-grid enforcement.
            if expected_sessions is not None and len(expected_sessions) == 0:
                return []
            source_df = pattern_bars
            require_exact = True
        else:
            source_df = df
            require_exact = closed_through is not None

        hits = detect_candlestick_patterns(
            source_df,
            days=60,
            closed_through=closed_through,
            expected_sessions=expected_sessions,
            require_exact_closed_through=require_exact,
            min_bars=20,
        )
        return select_report_patterns(hits)
    
    def _calculate_mas(self, df: pd.DataFrame) -> pd.DataFrame:
        """计算均线"""
        df = df.copy()
        df['MA5'] = df['close'].rolling(window=5).mean()
        df['MA10'] = df['close'].rolling(window=10).mean()
        df['MA20'] = df['close'].rolling(window=20).mean()
        if len(df) >= 60:
            df['MA60'] = df['close'].rolling(window=60).mean()
        else:
            df['MA60'] = df['MA20']  # 数据不足时使用 MA20 替代
        return df

    def _calculate_macd(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算 MACD 指标

        公式：
        - EMA(12)：12日指数移动平均
        - EMA(26)：26日指数移动平均
        - DIF = EMA(12) - EMA(26)
        - DEA = EMA(DIF, 9)
        - MACD = (DIF - DEA) * 2
        """
        df = df.copy()

        # 计算快慢线 EMA
        ema_fast = df['close'].ewm(span=self.MACD_FAST, adjust=False).mean()
        ema_slow = df['close'].ewm(span=self.MACD_SLOW, adjust=False).mean()

        # 计算快线 DIF
        df['MACD_DIF'] = ema_fast - ema_slow

        # 计算信号线 DEA
        df['MACD_DEA'] = df['MACD_DIF'].ewm(span=self.MACD_SIGNAL, adjust=False).mean()

        # 计算柱状图
        df['MACD_BAR'] = (df['MACD_DIF'] - df['MACD_DEA']) * 2

        return df

    def _calculate_rsi(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算 RSI 指标（Wilder's EMA / SMMA 口径）

        公式：
        - avg_gain / avg_loss 以前 period 个涨跌幅的简单均值起算，再按 Wilder 递推（与 TA-Lib 一致）
        - RS = avg_gain / avg_loss
        - RSI = 100 - (100 / (1 + RS))
        """
        df = df.copy()

        for period in [self.RSI_SHORT, self.RSI_MID, self.RSI_LONG]:
            # 与选股、告警共用同一 Wilder RSI（src/utils/rsi.py），口径一致；
            # 预热期与无波动时为中性值 50。
            rsi = wilder_rsi(df['close'], period)

            # 添加到 DataFrame
            col_name = f'RSI_{period}'
            df[col_name] = rsi

        return df
    
    def _analyze_trend(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析趋势状态
        
        核心逻辑：判断均线排列和趋势强度
        """
        ma5, ma10, ma20 = result.ma5, result.ma10, result.ma20
        
        # 判断均线排列
        if ma5 > ma10 > ma20:
            # 检查间距是否在扩大（强势）
            prev = df.iloc[-5] if len(df) >= 5 else df.iloc[-1]
            prev_spread = (prev['MA5'] - prev['MA20']) / prev['MA20'] * 100 if prev['MA20'] > 0 else 0
            curr_spread = (ma5 - ma20) / ma20 * 100 if ma20 > 0 else 0
            
            if curr_spread > prev_spread and curr_spread > 5:
                result.trend_status = TrendStatus.STRONG_BULL
                result.ma_alignment = "强势多头排列，均线发散上行"
                result.trend_strength = 90
            else:
                result.trend_status = TrendStatus.BULL
                result.ma_alignment = "多头排列 MA5>MA10>MA20"
                result.trend_strength = 75
                
        elif ma5 > ma10 and ma10 <= ma20:
            result.trend_status = TrendStatus.WEAK_BULL
            result.ma_alignment = "弱势多头，MA5>MA10 但 MA10≤MA20"
            result.trend_strength = 55
            
        elif ma5 < ma10 < ma20:
            prev = df.iloc[-5] if len(df) >= 5 else df.iloc[-1]
            prev_spread = (prev['MA20'] - prev['MA5']) / prev['MA5'] * 100 if prev['MA5'] > 0 else 0
            curr_spread = (ma20 - ma5) / ma5 * 100 if ma5 > 0 else 0
            
            if curr_spread > prev_spread and curr_spread > 5:
                result.trend_status = TrendStatus.STRONG_BEAR
                result.ma_alignment = "强势空头排列，均线发散下行"
                result.trend_strength = 10
            else:
                result.trend_status = TrendStatus.BEAR
                result.ma_alignment = "空头排列 MA5<MA10<MA20"
                result.trend_strength = 25
                
        elif ma5 < ma10 and ma10 >= ma20:
            result.trend_status = TrendStatus.WEAK_BEAR
            result.ma_alignment = "弱势空头，MA5<MA10 但 MA10≥MA20"
            result.trend_strength = 40
            
        else:
            result.trend_status = TrendStatus.CONSOLIDATION
            result.ma_alignment = "均线缠绕，趋势不明"
            result.trend_strength = 50
    
    def _calculate_bias(self, result: TrendAnalysisResult) -> None:
        """
        计算乖离率
        
        乖离率 = (现价 - 均线) / 均线 * 100%
        
        严进策略：乖离率超过 5% 不追高
        """
        price = result.current_price
        
        if result.ma5 > 0:
            result.bias_ma5 = (price - result.ma5) / result.ma5 * 100
        if result.ma10 > 0:
            result.bias_ma10 = (price - result.ma10) / result.ma10 * 100
        if result.ma20 > 0:
            result.bias_ma20 = (price - result.ma20) / result.ma20 * 100
    
    @staticmethod
    def _compute_verified_price_diff(df: pd.DataFrame, *, code: str = "") -> Tuple[Optional[float], bool]:
        """Return ``(price_diff, latest_unclosed)`` using same-session ``pre_close`` or contiguous verified closes."""
        unclosed_cols = ("is_partial", "is_partial_bar", "is_estimated", "is_synthetic", "realtime_augmented")
        has_marker_cols = any(col in df.columns for col in unclosed_cols)
        latest = df.iloc[-1]
        latest_unclosed = False
        if has_marker_cols:
            from src.core.candlestick_patterns import _is_explicitly_unclosed_row

            latest_unclosed = _is_explicitly_unclosed_row(latest.to_dict(), df.columns)

        latest_close = latest.get("close") if hasattr(latest, "get") else None
        if latest_close is None or pd.isna(latest_close) or not math.isfinite(float(latest_close)):
            return None, latest_unclosed

        # Prefer authoritative same-session pre_close whenever present on the latest row so
        # a missing prior session bar in df never compares today's price against an older bar.
        raw_pre_close = latest.get("pre_close") if hasattr(latest, "get") else None
        if (
            raw_pre_close is not None
            and pd.notna(raw_pre_close)
            and math.isfinite(float(raw_pre_close))
            and float(raw_pre_close) > 0
        ):
            return float(latest_close) - float(raw_pre_close), latest_unclosed

        if len(df) >= 2:
            prev_row = df.iloc[-2]
            prev_unclosed = False
            if has_marker_cols:
                from src.core.candlestick_patterns import _is_explicitly_unclosed_row

                prev_unclosed = _is_explicitly_unclosed_row(prev_row.to_dict(), df.columns)
            prev_close = prev_row.get("close") if hasattr(prev_row, "get") else None
            if (
                not prev_unclosed
                and prev_close is not None
                and pd.notna(prev_close)
                and math.isfinite(float(prev_close))
                and float(prev_close) > 0
            ):
                if "date" in df.columns:
                    from datetime import timedelta
                    from data_provider.base import normalize_stock_code
                    from src.core.intraday_volume import normalize_daily_bar_dates
                    from src.core.trading_calendar import (
                        _XCALS_AVAILABLE,
                        get_exchange_sessions_in_range,
                        get_market_for_stock,
                    )

                    pair_dates = normalize_daily_bar_dates(pd.Series([prev_row.get("date"), latest.get("date")]))
                    if bool(pair_dates.notna().all()):
                        prev_d = pair_dates.iloc[0].date()
                        latest_d = pair_dates.iloc[1].date()
                        if latest_d <= prev_d:
                            return None, latest_unclosed
                        row_code = str(code or latest.get("code") or "").strip()
                        mkt = get_market_for_stock(normalize_stock_code(row_code)) if row_code else None
                        if _XCALS_AVAILABLE and mkt and (latest_d - prev_d).days > 1:
                            between = get_exchange_sessions_in_range(
                                mkt,
                                prev_d + timedelta(days=1),
                                latest_d - timedelta(days=1),
                            )
                            if between:
                                return None, latest_unclosed
                return float(latest_close) - float(prev_close), latest_unclosed

        return None, latest_unclosed

    @staticmethod
    def _resolve_row_session_date(df: pd.DataFrame, latest: Any, ctx_map: Optional[Mapping[str, Any]] = None) -> Optional[str]:
        if isinstance(ctx_map, Mapping):
            raw_sd = ctx_map.get("session_date")
            if isinstance(raw_sd, str) and len(raw_sd.strip()) >= 10:
                return raw_sd.strip()[:10]
            if isinstance(raw_sd, date):
                return raw_sd.isoformat()[:10]
        if "date" in df.columns and hasattr(latest, "get") and pd.notna(latest.get("date")):
            from src.core.intraday_volume import normalize_daily_bar_dates

            parsed = normalize_daily_bar_dates(pd.Series([latest.get("date")])).dropna()
            if not parsed.empty:
                return parsed.iloc[0].date().isoformat()
        return None

    def _apply_intraday_or_partial_volume(
        self,
        df: pd.DataFrame,
        result: TrendAnalysisResult,
        *,
        price_diff: Optional[float],
        latest_unclosed: bool,
    ) -> bool:
        """Apply intraday RVOL context or fail closed on an unaligned partial bar. Returns True if handled."""
        latest = df.iloc[-1]
        intraday_ctx = df.attrs.get("intraday_volume_context")
        if isinstance(intraday_ctx, Mapping):
            basis = str(intraday_ctx.get("basis") or "").strip()
            resolved_session_date = self._resolve_row_session_date(df, latest, intraday_ctx)
            if basis == "intraday_rvol_5d":
                raw_rvol = intraday_ctx.get("ratio")
                if (
                    isinstance(raw_rvol, (int, float))
                    and not isinstance(raw_rvol, bool)
                    and math.isfinite(float(raw_rvol))
                    and float(raw_rvol) >= 0.0
                ):
                    result.volume_ratio_5d = float(raw_rvol)
                    result.volume_ratio_basis = "intraday_rvol_5d"
                    raw_window = intraday_ctx.get("window_label")
                    result.volume_ratio_window = str(raw_window).strip() if raw_window else None
                    result.volume_ratio_session_date = resolved_session_date
                    window_note = (
                        f"（盘中同期 {result.volume_ratio_window}，相对过去5日同期均量 {result.volume_ratio_5d:.2f} 倍）"
                        if result.volume_ratio_window
                        else f"（盘中同期口径，相对过去5日同期均量 {result.volume_ratio_5d:.2f} 倍）"
                    )
                    if result.volume_ratio_5d >= self.VOLUME_HEAVY_RATIO:
                        if price_diff is None:
                            result.volume_status = VolumeStatus.HEAVY_VOLUME
                            result.volume_trend = f"盘中同期显著放量，前收盘价未核实{window_note}"
                        elif price_diff > 0:
                            result.volume_status = VolumeStatus.HEAVY_VOLUME_UP
                            result.volume_trend = f"盘中同期放量上涨，多头力量强劲{window_note}"
                        elif price_diff < 0:
                            result.volume_status = VolumeStatus.HEAVY_VOLUME_DOWN
                            result.volume_trend = f"盘中同期放量下跌，注意风险{window_note}"
                        else:
                            result.volume_status = VolumeStatus.HEAVY_VOLUME_FLAT
                            result.volume_trend = f"盘中同期放量平盘，多空分歧明显{window_note}"
                    elif result.volume_ratio_5d <= self.VOLUME_SHRINK_RATIO:
                        if price_diff is None:
                            result.volume_status = VolumeStatus.SHRINK_VOLUME
                            result.volume_trend = f"盘中同期显著缩量，前收盘价未核实{window_note}"
                        elif price_diff > 0:
                            result.volume_status = VolumeStatus.SHRINK_VOLUME_UP
                            result.volume_trend = f"盘中同期缩量上涨，上攻动能不足{window_note}"
                        elif price_diff < 0:
                            result.volume_status = VolumeStatus.SHRINK_VOLUME_DOWN
                            result.volume_trend = f"盘中同期缩量回调，洗盘特征明显（好）{window_note}"
                        else:
                            result.volume_status = VolumeStatus.SHRINK_VOLUME_FLAT
                            result.volume_trend = f"盘中同期缩量平盘，市场观望为主{window_note}"
                    else:
                        result.volume_status = VolumeStatus.NORMAL
                        result.volume_trend = f"盘中同期量能正常{window_note}"
                    return True
                basis = "intraday_unavailable"

            if basis == "intraday_unavailable":
                result.volume_ratio_5d = None
                result.volume_ratio_basis = "intraday_unavailable"
                result.volume_ratio_window = None
                result.volume_ratio_session_date = resolved_session_date
                result.volume_status = VolumeStatus.UNAVAILABLE
                result.volume_trend = "盘中量能无法判断（当前为未完成日线且缺少可对齐的历史同期分钟数据）"
                return True

        if latest_unclosed:
            result.volume_ratio_5d = None
            result.volume_ratio_basis = "intraday_unavailable"
            result.volume_ratio_window = None
            result.volume_ratio_session_date = self._resolve_row_session_date(df, latest)
            result.volume_status = VolumeStatus.UNAVAILABLE
            result.volume_trend = "盘中量能无法判断（当前为未完成日线且缺少可对齐的历史同期分钟数据）"
            return True

        return False

    def _apply_short_history_volume_context(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """Preserve intraday volume basis/guard on <20-bar histories so unaligned daily ratios never leak."""
        if df.attrs.get("volume_unverified"):
            result.volume_ratio_5d = None
            result.volume_trend = "成交量数据无法核实"
            return
        price_diff, latest_unclosed = self._compute_verified_price_diff(df, code=result.code)
        self._apply_intraday_or_partial_volume(
            df,
            result,
            price_diff=price_diff,
            latest_unclosed=latest_unclosed,
        )

    def _analyze_volume(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析量能

        偏好：缩量回调 > 放量上涨 > 缩量上涨 > 放量下跌
        """
        if df.attrs.get("volume_unverified"):
            result.volume_ratio_5d = None
            result.volume_trend = "成交量数据无法核实"
            return

        price_diff, latest_unclosed = self._compute_verified_price_diff(df, code=result.code)
        if self._apply_intraday_or_partial_volume(
            df,
            result,
            price_diff=price_diff,
            latest_unclosed=latest_unclosed,
        ):
            return

        if len(df) < 5:
            return

        prior_df = df.iloc[:-1]
        if any(
            col in prior_df.columns
            for col in ("is_partial", "is_partial_bar", "is_estimated", "is_synthetic", "realtime_augmented")
        ):
            from src.core.candlestick_patterns import _is_explicitly_unclosed_row

            keep_prior = [
                not _is_explicitly_unclosed_row(row, prior_df.columns)
                for row in prior_df.to_dict(orient="records")
            ]
            prior_df = prior_df if all(keep_prior) else prior_df.loc[keep_prior]
        if len(prior_df) < 5:
            result.volume_ratio_5d = None
            result.volume_trend = "量比暂无数据"
            return

        from data_provider.base import effective_volume_series

        eff_vol = effective_volume_series(df)
        latest_vol = eff_vol.iloc[-1]
        prior_eff_vol = eff_vol.loc[prior_df.index].tail(5)
        if pd.isna(latest_vol) or bool(prior_eff_vol.isna().any()):
            result.volume_ratio_5d = None
            result.volume_trend = "量比暂无数据"
            return

        vol_5d_avg = float(prior_eff_vol.mean())
        
        # An undefined ratio must not fall through as a zero-volume pullback.
        ratio = float(latest_vol) / vol_5d_avg if vol_5d_avg > 0 and math.isfinite(vol_5d_avg) else None
        if ratio is None or not math.isfinite(ratio):
            result.volume_ratio_5d = None
            result.volume_trend = "量比暂无数据"
            return
        result.volume_ratio_5d = ratio
        result.volume_ratio_basis = "daily_5d"
        result.volume_ratio_window = None
        result.volume_ratio_session_date = None
        
        # 量能状态判断
        if result.volume_ratio_5d >= self.VOLUME_HEAVY_RATIO:
            if price_diff is None:
                result.volume_status = VolumeStatus.HEAVY_VOLUME
                result.volume_trend = "显著放量，前收盘价未核实"
            elif price_diff > 0:
                result.volume_status = VolumeStatus.HEAVY_VOLUME_UP
                result.volume_trend = "放量上涨，多头力量强劲"
            elif price_diff < 0:
                result.volume_status = VolumeStatus.HEAVY_VOLUME_DOWN
                result.volume_trend = "放量下跌，注意风险"
            else:
                result.volume_status = VolumeStatus.HEAVY_VOLUME_FLAT
                result.volume_trend = "放量平盘，多空分歧明显"
        elif result.volume_ratio_5d <= self.VOLUME_SHRINK_RATIO:
            if price_diff is None:
                result.volume_status = VolumeStatus.SHRINK_VOLUME
                result.volume_trend = "显著缩量，前收盘价未核实"
            elif price_diff > 0:
                result.volume_status = VolumeStatus.SHRINK_VOLUME_UP
                result.volume_trend = "缩量上涨，上攻动能不足"
            elif price_diff < 0:
                result.volume_status = VolumeStatus.SHRINK_VOLUME_DOWN
                result.volume_trend = "缩量回调，洗盘特征明显（好）"
            else:
                result.volume_status = VolumeStatus.SHRINK_VOLUME_FLAT
                result.volume_trend = "缩量平盘，市场观望为主"
        else:
            result.volume_status = VolumeStatus.NORMAL
            result.volume_trend = "量能正常"
    
    def _analyze_support_resistance(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析支撑压力位
        
        买点偏好：回踩 MA5/MA10 获得支撑
        """
        price = result.current_price
        
        # 检查是否在 MA5 附近获得支撑
        if result.ma5 > 0:
            ma5_distance = abs(price - result.ma5) / result.ma5
            if ma5_distance <= self.MA_SUPPORT_TOLERANCE and price >= result.ma5:
                result.support_ma5 = True
                result.support_levels.append(result.ma5)
        
        # 检查是否在 MA10 附近获得支撑
        if result.ma10 > 0:
            ma10_distance = abs(price - result.ma10) / result.ma10
            if ma10_distance <= self.MA_SUPPORT_TOLERANCE and price >= result.ma10:
                result.support_ma10 = True
                if result.ma10 not in result.support_levels:
                    result.support_levels.append(result.ma10)
        
        # MA20 作为重要支撑
        if result.ma20 > 0 and price >= result.ma20:
            result.support_levels.append(result.ma20)
        
        # 近期高点作为压力
        if len(df) >= 20:
            recent_high = df['high'].iloc[-20:].max()
            if recent_high > price:
                result.resistance_levels.append(recent_high)

    def _analyze_macd(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析 MACD 指标

        核心信号：
        - 零轴上金叉：最强买入信号
        - 金叉：DIF 上穿 DEA
        - 死叉：DIF 下穿 DEA
        """
        if len(df) < self.MACD_SLOW:
            result.macd_signal = "数据不足"
            return

        latest = df.iloc[-1]
        prev = df.iloc[-2]

        # 获取 MACD 数据
        result.macd_dif = float(latest['MACD_DIF'])
        result.macd_dea = float(latest['MACD_DEA'])
        result.macd_bar = float(latest['MACD_BAR'])

        # 判断金叉死叉
        prev_dif_dea = prev['MACD_DIF'] - prev['MACD_DEA']
        curr_dif_dea = result.macd_dif - result.macd_dea

        # 金叉：DIF 上穿 DEA
        is_golden_cross = prev_dif_dea <= 0 and curr_dif_dea > 0

        # 死叉：DIF 下穿 DEA
        is_death_cross = prev_dif_dea >= 0 and curr_dif_dea < 0

        # 零轴穿越
        prev_zero = prev['MACD_DIF']
        curr_zero = result.macd_dif
        is_crossing_up = prev_zero <= 0 and curr_zero > 0
        is_crossing_down = prev_zero >= 0 and curr_zero < 0

        # 判断 MACD 状态
        if is_golden_cross and curr_zero > 0:
            result.macd_status = MACDStatus.GOLDEN_CROSS_ZERO
            result.macd_signal = "⭐ 零轴上金叉，强烈买入信号！"
        elif is_crossing_up:
            result.macd_status = MACDStatus.CROSSING_UP
            result.macd_signal = "⚡ DIF上穿零轴，趋势转强"
        elif is_golden_cross:
            result.macd_status = MACDStatus.GOLDEN_CROSS
            result.macd_signal = "✅ 金叉，趋势向上"
        elif is_death_cross:
            result.macd_status = MACDStatus.DEATH_CROSS
            result.macd_signal = "❌ 死叉，趋势向下"
        elif is_crossing_down:
            result.macd_status = MACDStatus.CROSSING_DOWN
            result.macd_signal = "⚠️ DIF下穿零轴，趋势转弱"
        elif result.macd_dif > 0 and result.macd_dea > 0:
            result.macd_status = MACDStatus.BULLISH
            result.macd_signal = "✓ 多头排列，持续上涨"
        elif result.macd_dif < 0 and result.macd_dea < 0:
            result.macd_status = MACDStatus.BEARISH
            result.macd_signal = "⚠ 空头排列，持续下跌"
        else:
            result.macd_status = MACDStatus.BULLISH
            result.macd_signal = " MACD 中性区域"

    def _analyze_rsi(self, df: pd.DataFrame, result: TrendAnalysisResult) -> None:
        """
        分析 RSI 指标

        核心判断：
        - RSI > 70：超买，谨慎追高
        - RSI < 30：超卖，关注反弹
        - 40-60：中性区域
        """
        if len(df) < self.RSI_LONG:
            result.rsi_signal = "数据不足"
            return

        latest = df.iloc[-1]

        # 获取 RSI 数据
        result.rsi_6 = float(latest[f'RSI_{self.RSI_SHORT}'])
        result.rsi_12 = float(latest[f'RSI_{self.RSI_MID}'])
        result.rsi_24 = float(latest[f'RSI_{self.RSI_LONG}'])

        # 以中期 RSI(12) 为主进行判断
        rsi_mid = result.rsi_12

        # 判断 RSI 状态
        if rsi_mid > self.RSI_OVERBOUGHT:
            result.rsi_status = RSIStatus.OVERBOUGHT
            result.rsi_signal = f"⚠️ RSI超买({rsi_mid:.1f}>70)，短期回调风险高"
        elif rsi_mid > 60:
            result.rsi_status = RSIStatus.STRONG_BUY
            result.rsi_signal = f"✅ RSI强势({rsi_mid:.1f})，多头力量充足"
        elif rsi_mid >= 40:
            result.rsi_status = RSIStatus.NEUTRAL
            result.rsi_signal = f" RSI中性({rsi_mid:.1f})，震荡整理中"
        elif rsi_mid >= self.RSI_OVERSOLD:
            result.rsi_status = RSIStatus.WEAK
            result.rsi_signal = f"⚡ RSI弱势({rsi_mid:.1f})，关注反弹"
        else:
            result.rsi_status = RSIStatus.OVERSOLD
            result.rsi_signal = f"⭐ RSI超卖({rsi_mid:.1f}<30)，反弹机会大"

    def _generate_signal(self, result: TrendAnalysisResult) -> None:
        """
        生成买入信号

        综合评分系统：
        - 趋势（30分）：多头排列得分高
        - 乖离率（20分）：接近 MA5 得分高
        - 量能（15分）：缩量回调得分高
        - 支撑（10分）：获得均线支撑得分高
        - MACD（15分）：金叉和多头得分高
        - RSI（10分）：超卖和强势得分高
        """
        score = 0
        reasons = []
        risks = []

        # === 趋势评分（30分）===
        trend_scores = {
            TrendStatus.STRONG_BULL: 30,
            TrendStatus.BULL: 26,
            TrendStatus.WEAK_BULL: 18,
            TrendStatus.CONSOLIDATION: 12,
            TrendStatus.WEAK_BEAR: 8,
            TrendStatus.BEAR: 4,
            TrendStatus.STRONG_BEAR: 0,
        }
        trend_score = trend_scores.get(result.trend_status, 12)
        score += trend_score

        if result.trend_status in [TrendStatus.STRONG_BULL, TrendStatus.BULL]:
            reasons.append(f"✅ {result.trend_status.value}，顺势做多")
        elif result.trend_status in [TrendStatus.BEAR, TrendStatus.STRONG_BEAR]:
            risks.append(f"⚠️ {result.trend_status.value}，不宜做多")

        # === 乖离率评分（20分，强势趋势补偿）===
        bias = result.bias_ma5
        if bias != bias or bias is None:  # NaN or None defense
            bias = 0.0
        base_threshold = get_config().bias_threshold

        # Strong trend compensation: relax threshold for STRONG_BULL with high strength
        trend_strength = result.trend_strength if result.trend_strength == result.trend_strength else 0.0
        if result.trend_status == TrendStatus.STRONG_BULL and (trend_strength or 0) >= 70:
            effective_threshold = base_threshold * 1.5
            is_strong_trend = True
        else:
            effective_threshold = base_threshold
            is_strong_trend = False

        if bias < 0:
            # Price below MA5 (pullback)
            if bias > -3:
                score += 20
                reasons.append(f"✅ 价格略低于MA5({bias:.1f}%)，回踩买点")
            elif bias > -5:
                score += 16
                reasons.append(f"✅ 价格回踩MA5({bias:.1f}%)，观察支撑")
            else:
                score += 8
                risks.append(f"⚠️ 乖离率过大({bias:.1f}%)，可能破位")
        elif bias < 2:
            score += 18
            reasons.append(f"✅ 价格贴近MA5({bias:.1f}%)，介入好时机")
        elif bias < base_threshold:
            score += 14
            reasons.append(f"⚡ 价格略高于MA5({bias:.1f}%)，可小仓介入")
        elif bias > effective_threshold:
            score += 4
            risks.append(
                f"❌ 乖离率过高({bias:.1f}%>{effective_threshold:.1f}%)，严禁追高！"
            )
        elif bias >= base_threshold and is_strong_trend:
            score += 10
            reasons.append(
                f"⚡ 强势趋势中乖离率偏高({bias:.1f}%)，可轻仓追踪"
            )
        else:
            score += 4
            risks.append(
                f"❌ 乖离率过高({bias:.1f}%>{base_threshold:.1f}%)，严禁追高！"
            )

        # === 量能评分（15分；盘中量能无法判断时跳过该项并按其余 85 分等比归一化到 100 分）===
        skip_volume_score = (
            result.volume_status == VolumeStatus.UNAVAILABLE
            or result.volume_ratio_basis == "intraday_unavailable"
        )
        if not skip_volume_score:
            volume_scores = {
                VolumeStatus.SHRINK_VOLUME_DOWN: 15,  # 缩量回调最佳
                VolumeStatus.HEAVY_VOLUME_UP: 12,     # 放量上涨次之
                VolumeStatus.NORMAL: 10,
                VolumeStatus.HEAVY_VOLUME_FLAT: 10,   # 平盘无涨跌方向，保持中性基础分
                VolumeStatus.SHRINK_VOLUME_FLAT: 10,  # 平盘无涨跌方向，保持中性基础分
                VolumeStatus.HEAVY_VOLUME: 10,        # 前收盘未核实，保持中性基础分
                VolumeStatus.SHRINK_VOLUME: 10,       # 前收盘未核实，保持中性基础分
                VolumeStatus.SHRINK_VOLUME_UP: 6,     # 无量上涨较差
                VolumeStatus.HEAVY_VOLUME_DOWN: 0,    # 放量下跌最差
            }
            vol_score = volume_scores.get(result.volume_status, 8)
            score += vol_score

            if result.volume_status == VolumeStatus.SHRINK_VOLUME_DOWN:
                reasons.append("✅ 缩量回调，主力洗盘")
            elif result.volume_status == VolumeStatus.HEAVY_VOLUME_DOWN:
                risks.append("⚠️ 放量下跌，注意风险")

        # === 支撑评分（10分）===
        if result.support_ma5:
            score += 5
            reasons.append("✅ MA5支撑有效")
        if result.support_ma10:
            score += 5
            reasons.append("✅ MA10支撑有效")

        # === MACD 评分（15分）===
        macd_scores = {
            MACDStatus.GOLDEN_CROSS_ZERO: 15,  # 零轴上金叉最强
            MACDStatus.GOLDEN_CROSS: 12,      # 金叉
            MACDStatus.CROSSING_UP: 10,       # 上穿零轴
            MACDStatus.BULLISH: 8,            # 多头
            MACDStatus.BEARISH: 2,            # 空头
            MACDStatus.CROSSING_DOWN: 0,       # 下穿零轴
            MACDStatus.DEATH_CROSS: 0,        # 死叉
        }
        macd_score = macd_scores.get(result.macd_status, 5)
        score += macd_score

        if result.macd_status in [MACDStatus.GOLDEN_CROSS_ZERO, MACDStatus.GOLDEN_CROSS]:
            reasons.append(f"✅ {result.macd_signal}")
        elif result.macd_status in [MACDStatus.DEATH_CROSS, MACDStatus.CROSSING_DOWN]:
            risks.append(f"⚠️ {result.macd_signal}")
        else:
            reasons.append(result.macd_signal)

        # === RSI 评分（10分）===
        rsi_scores = {
            RSIStatus.OVERSOLD: 10,       # 超卖最佳
            RSIStatus.STRONG_BUY: 8,     # 强势
            RSIStatus.NEUTRAL: 5,        # 中性
            RSIStatus.WEAK: 3,            # 弱势
            RSIStatus.OVERBOUGHT: 0,       # 超买最差
        }
        rsi_score = rsi_scores.get(result.rsi_status, 5)
        score += rsi_score

        if result.rsi_status in [RSIStatus.OVERSOLD, RSIStatus.STRONG_BUY]:
            reasons.append(f"✅ {result.rsi_signal}")
        elif result.rsi_status == RSIStatus.OVERBOUGHT:
            risks.append(f"⚠️ {result.rsi_signal}")
        else:
            reasons.append(result.rsi_signal)

        # === 综合判断 ===
        if skip_volume_score:
            score = min(100, max(0, int(round(score * 100 / 85))))
        result.signal_score = score
        result.signal_reasons = reasons
        result.risk_factors = risks

        # 生成买入信号（与 canonical decision scale 保持一致）
        score_signal = signal_key_for_score(score)
        if score_signal == "strong_buy" and result.trend_status in [TrendStatus.STRONG_BULL, TrendStatus.BULL]:
            result.buy_signal = BuySignal.STRONG_BUY
        elif score_signal in {"strong_buy", "buy"} and result.trend_status in [
            TrendStatus.STRONG_BULL,
            TrendStatus.BULL,
            TrendStatus.WEAK_BULL,
        ]:
            result.buy_signal = BuySignal.BUY
        elif score_signal in {"strong_buy", "buy"} and result.trend_status in [
            TrendStatus.CONSOLIDATION,
            TrendStatus.WEAK_BEAR,
        ]:
            result.buy_signal = BuySignal.WAIT
        elif score_signal == "watch":
            result.buy_signal = BuySignal.WAIT
        elif score_signal == "sell" or result.trend_status in [TrendStatus.BEAR, TrendStatus.STRONG_BEAR]:
            result.buy_signal = BuySignal.STRONG_SELL
        else:
            result.buy_signal = BuySignal.SELL
    
    def format_analysis(self, result: TrendAnalysisResult) -> str:
        """
        格式化分析结果为文本

        Args:
            result: 分析结果

        Returns:
            格式化的分析文本
        """
        ratio = result.volume_ratio_5d
        ratio_text = f"{ratio:.2f}" if ratio is not None else "暂无数据"
        if result.volume_ratio_basis == "intraday_rvol_5d":
            window_label = result.volume_ratio_window or "5日同期"
            volume_ratio_line = f"   盘中同期量比({window_label}): {ratio_text}"
        elif result.volume_ratio_basis == "intraday_unavailable":
            volume_ratio_line = "   盘中量比: 盘中量能无法判断"
        else:
            volume_ratio_line = f"   量比(vs5日): {ratio_text}"
        lines = [
            f"=== {result.code} 趋势分析 ===",
            f"",
            f"📊 趋势判断: {result.trend_status.value}",
            f"   均线排列: {result.ma_alignment}",
            f"   趋势强度: {result.trend_strength}/100",
            f"",
            f"📈 均线数据:",
            f"   现价: {result.current_price:.2f}",
            f"   MA5:  {result.ma5:.2f} (乖离 {result.bias_ma5:+.2f}%)",
            f"   MA10: {result.ma10:.2f} (乖离 {result.bias_ma10:+.2f}%)",
            f"   MA20: {result.ma20:.2f} (乖离 {result.bias_ma20:+.2f}%)",
            f"",
            f"📊 量能分析: {result.volume_status.value}",
            volume_ratio_line,
            f"   量能趋势: {result.volume_trend}",
            f"",
            f"📈 MACD指标: {result.macd_status.value}",
            f"   DIF: {result.macd_dif:.4f}",
            f"   DEA: {result.macd_dea:.4f}",
            f"   MACD: {result.macd_bar:.4f}",
            f"   信号: {result.macd_signal}",
            f"",
            f"📊 RSI指标: {result.rsi_status.value}",
            f"   RSI(6): {result.rsi_6:.1f}",
            f"   RSI(12): {result.rsi_12:.1f}",
            f"   RSI(24): {result.rsi_24:.1f}",
            f"   信号: {result.rsi_signal}",
            f"",
            f"🎯 操作建议: {result.buy_signal.value}",
            f"   综合评分: {result.signal_score}/100",
        ]

        if result.quant_factors:
            from src.quant_factors import format_quant_factors_summary

            qf_summary = format_quant_factors_summary(result.quant_factors)
            if qf_summary:
                lines.append("")
                lines.append("📐 量化多因子指标:")
                lines.append(qf_summary)

        if result.signal_reasons:
            lines.append("")
            lines.append("✅ 买入理由:")
            for reason in result.signal_reasons:
                lines.append(f"   {reason}")

        if result.risk_factors:
            lines.append("")
            lines.append("⚠️ 风险因素:")
            for risk in result.risk_factors:
                lines.append(f"   {risk}")

        return "\n".join(lines)


def analyze_stock(df: pd.DataFrame, code: str) -> TrendAnalysisResult:
    """
    便捷函数：分析单只股票
    
    Args:
        df: 包含 OHLCV 数据的 DataFrame
        code: 股票代码
        
    Returns:
        TrendAnalysisResult 分析结果
    """
    analyzer = StockTrendAnalyzer()
    return analyzer.analyze(df, code)


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.INFO)
    
    # 模拟数据测试
    import numpy as np
    
    dates = pd.date_range(start='2025-01-01', periods=60, freq='D')
    np.random.seed(42)
    
    # 模拟多头排列的数据
    base_price = 10.0
    prices = [base_price]
    for i in range(59):
        change = np.random.randn() * 0.02 + 0.003  # 轻微上涨趋势
        prices.append(prices[-1] * (1 + change))
    
    df = pd.DataFrame({
        'date': dates,
        'open': prices,
        'high': [p * (1 + np.random.uniform(0, 0.02)) for p in prices],
        'low': [p * (1 - np.random.uniform(0, 0.02)) for p in prices],
        'close': prices,
        'volume': [np.random.randint(1000000, 5000000) for _ in prices],
    })
    
    analyzer = StockTrendAnalyzer()
    result = analyzer.analyze(df, '000001')
    print(analyzer.format_analysis(result))
