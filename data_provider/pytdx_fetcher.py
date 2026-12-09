# -*- coding: utf-8 -*-
"""
===================================
PytdxFetcher - 通达信数据源 (Priority 2)
===================================

数据来源：通达信行情服务器（pytdx 库）
特点：免费、无需 Token、直连行情服务器
优点：实时数据、稳定、无配额限制

关键策略：
1. 多服务器自动切换
2. 连接超时自动重连
3. 失败后指数退避重试
"""

import errno
import logging
import re
import socket
import time
from contextlib import contextmanager
from threading import RLock
from typing import Dict, Generator, List, Optional, Tuple

import pandas as pd
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    before_sleep_log,
)

from .base import (
    BaseFetcher,
    DataFetchError,
    DataSourceUnavailableError,
    STANDARD_COLUMNS,
    is_bse_code,
    normalize_stock_code,
    _is_hk_market,
)
import os

logger = logging.getLogger(__name__)

_PYTDX_CONNECTION_COOLDOWN_SECONDS = 15.0

_TRANSIENT_SOCKET_ERRNOS = frozenset(
    err
    for err in (
        errno.ETIMEDOUT,
        errno.ECONNRESET,
        errno.ECONNREFUSED,
        errno.ECONNABORTED,
        errno.EPIPE,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EHOSTDOWN,
        errno.ENOTCONN,
    )
    if err is not None
)

_TRANSIENT_PYTDX_ERROR_NAMES = frozenset(
    {
        "TdxConnectionError",
        "SendRequestPkgFails",
        "ResponseRecvFails",
        "ResponseHeaderRecvFails",
    }
)


def _unwrap_transient_network_error(exc: BaseException) -> Optional[Exception]:
    """Extract a retryable ConnectionError/TimeoutError from pytdx wrapper errors."""
    seen: set[int] = set()
    stack: list[Optional[BaseException]] = [exc]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))

        if isinstance(current, TimeoutError):
            return current
        if isinstance(current, ConnectionError):
            return current
        if isinstance(current, (socket.gaierror, socket.herror)):
            return ConnectionError(str(current))
        if isinstance(current, OSError) and getattr(current, "errno", None) in _TRANSIENT_SOCKET_ERRNOS:
            return ConnectionError(str(current))
        if current.__class__.__name__ in _TRANSIENT_PYTDX_ERROR_NAMES:
            return ConnectionError(str(current))

        stack.append(getattr(current, "original_exception", None))
        stack.append(current.__cause__)
        stack.append(current.__context__)
    return None


def _parse_hosts_from_env() -> Optional[List[Tuple[str, int]]]:
    """
    从环境变量构建通达信服务器列表。

    优先级：
    1. PYTDX_SERVERS：逗号分隔 "ip:port,ip:port"（如 "192.168.1.1:7709,10.0.0.1:7709"）
    2. PYTDX_HOST + PYTDX_PORT：单个服务器
    3. 均未配置时返回 None（调用方使用 DEFAULT_HOSTS）
    """
    servers = os.getenv("PYTDX_SERVERS", "").strip()
    if servers:
        result = []
        for part in servers.split(","):
            part = part.strip()
            if ":" in part:
                host, port_str = part.rsplit(":", 1)
                host, port_str = host.strip(), port_str.strip()
                if host and port_str:
                    try:
                        result.append((host, int(port_str)))
                    except ValueError:
                        logger.warning(f"Invalid PYTDX_SERVERS entry: {part}")
            else:
                logger.warning(f"Invalid PYTDX_SERVERS entry (missing port): {part}")
        if result:
            return result

    host = os.getenv("PYTDX_HOST", "").strip()
    port_str = os.getenv("PYTDX_PORT", "").strip()
    if host and port_str:
        try:
            return [(host, int(port_str))]
        except ValueError:
            logger.warning(f"Invalid PYTDX_HOST/PYTDX_PORT: {host}:{port_str}")

    return None


def _is_us_code(stock_code: str) -> bool:
    """
    判断代码是否为美股
    
    美股代码规则：
    - 1-5个大写字母，如 'AAPL', 'TSLA'
    - 可能包含 '.'，如 'BRK.B'
    """
    code = stock_code.strip().upper()
    return bool(re.match(r'^[A-Z]{1,5}(\.[A-Z])?$', code))


class PytdxFetcher(BaseFetcher):
    """
    通达信数据源实现
    
    优先级：2（与 Tushare 同级）
    数据来源：通达信行情服务器
    
    关键策略：
    - 自动选择最优服务器
    - 连接失败自动切换服务器
    - 失败后指数退避重试
    
    Pytdx 特点：
    - 免费、无需注册
    - 直连行情服务器
    - 支持实时行情和历史数据
    - 支持股票名称查询
    """
    
    name = "PytdxFetcher"
    priority = int(os.getenv("PYTDX_PRIORITY", "2"))
    
    # 默认通达信行情服务器列表
    DEFAULT_HOSTS = [
        ("119.147.212.81", 7709),  # 深圳
        ("112.74.214.43", 7727),   # 深圳
        ("221.231.141.60", 7709),  # 上海
        ("101.227.73.20", 7709),   # 上海
        ("101.227.77.254", 7709),  # 上海
        ("14.215.128.18", 7709),   # 广州
        ("59.173.18.140", 7709),   # 武汉
        ("180.153.39.51", 7709),   # 杭州
    ]
    # Pytdx get_security_list returns at most 1000 items per page
    SECURITY_LIST_PAGE_SIZE = 1000
    
    def __init__(self, hosts: Optional[List[Tuple[str, int]]] = None):
        """
        初始化 PytdxFetcher

        Args:
            hosts: 服务器列表 [(host, port), ...]。若未传入，优先使用环境变量
                   PYTDX_SERVERS（ip:port,ip:port）或 PYTDX_HOST+PYTDX_PORT，
                   否则使用内置 DEFAULT_HOSTS。
        """
        if hosts is not None:
            self._hosts = hosts
        else:
            env_hosts = _parse_hosts_from_env()
            self._hosts = env_hosts if env_hosts else self.DEFAULT_HOSTS
        self._api = None
        self._connected = False
        self._current_host_idx = 0
        self._stock_list_cache = None  # 股票列表缓存
        self._stock_name_cache = {}    # 股票名称缓存 {code: name}
        self._cache_lock = RLock()
        self._unavailable_until = 0.0
        self._last_unavailable_reason = ""

    def _is_in_connection_cooldown(self) -> bool:
        return time.time() < self._unavailable_until

    def _mark_connection_cooldown(self, reason: str) -> None:
        self._unavailable_until = time.time() + _PYTDX_CONNECTION_COOLDOWN_SECONDS
        self._last_unavailable_reason = str(reason or "").strip()
        logger.info(
            "Pytdx connection failed, entering cooldown for %.0fs: %s",
            _PYTDX_CONNECTION_COOLDOWN_SECONDS,
            self._last_unavailable_reason or "unknown",
        )

    def is_available_for_request(self, capability: str = "") -> bool:
        return not self._is_in_connection_cooldown()
    
    def _get_pytdx(self):
        """
        延迟加载 pytdx 模块
        
        只在首次使用时导入，避免未安装时报错
        """
        try:
            from pytdx.hq import TdxHq_API
            return TdxHq_API
        except ImportError:
            logger.warning("pytdx is not installed, please run: pip install pytdx")
            return None
    
    @staticmethod
    def _handle_fetch_retry_exhausted(retry_state) -> None:
        """Mark connection cooldown once all transient retry attempts are exhausted and reraise."""
        fetcher = retry_state.args[0] if retry_state.args else None
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if isinstance(fetcher, PytdxFetcher) and isinstance(exc, (ConnectionError, TimeoutError)):
            fetcher._mark_connection_cooldown(str(exc) or "Pytdx 无法连接任何服务器")
        if exc is not None:
            raise exc
        raise DataFetchError("Pytdx 无法连接任何服务器")

    @contextmanager
    def _pytdx_session(self, *, defer_cooldown_on_transient: bool = False) -> Generator:
        """
        Pytdx 连接上下文管理器
        
        确保：
        1. 进入上下文时自动连接
        2. 退出上下文时自动断开
        3. 异常时也能正确断开
        
        使用示例：
            with self._pytdx_session() as api:
                # 在这里执行数据查询
        """
        if self._is_in_connection_cooldown():
            raise DataSourceUnavailableError(
                f"Pytdx temporarily unavailable: {self._last_unavailable_reason or 'connection cooldown'}"
            )

        TdxHq_API = self._get_pytdx()
        if TdxHq_API is None:
            raise DataFetchError("pytdx 库未安装")
        
        try:
            api = TdxHq_API(raise_exception=True)
        except TypeError:
            api = TdxHq_API()
        connected = False
        last_transient_error: Optional[Exception] = None
        
        try:
            # 尝试连接服务器（自动选择最优）
            for i in range(len(self._hosts)):
                host_idx = (self._current_host_idx + i) % len(self._hosts)
                host, port = self._hosts[host_idx]
                
                try:
                    if api.connect(host, port, time_out=5):
                        connected = True
                        self._current_host_idx = host_idx
                        logger.debug(f"Pytdx connected successfully: {host}:{port}")
                        break
                except Exception as e:
                    logger.debug(f"Pytdx connection to {host}:{port} failed: {e}")
                    transient = _unwrap_transient_network_error(e)
                    if transient is not None:
                        last_transient_error = transient
                    continue
            
            if not connected:
                if defer_cooldown_on_transient and last_transient_error is not None:
                    detail = str(last_transient_error).strip()
                    message = f"Pytdx 无法连接任何服务器: {detail}" if detail else "Pytdx 无法连接任何服务器"
                    if isinstance(last_transient_error, TimeoutError):
                        raise TimeoutError(message) from last_transient_error
                    raise ConnectionError(message) from last_transient_error
                self._mark_connection_cooldown("Pytdx 无法连接任何服务器")
                raise DataFetchError("Pytdx 无法连接任何服务器")
            
            yield api
            
        finally:
            # 确保断开连接
            try:
                api.disconnect()
                logger.debug("Pytdx connection closed")
            except Exception as e:
                logger.warning(f"Error disconnecting Pytdx: {e}")
    
    def _get_market_code(self, stock_code: str) -> Tuple[int, str]:
        """
        根据股票代码判断市场
        
        Pytdx 市场代码：
        - 0: 深圳
        - 1: 上海
        
        Args:
            stock_code: 股票代码
            
        Returns:
            (market, code) 元组
        """
        raw_code = stock_code.strip()
        upper = raw_code.upper()
        prefix, separator, suffix = raw_code.partition(".")
        if separator and prefix:
            prefix_upper = prefix.strip().upper()
            if prefix_upper in ('SH', 'SS'):
                normalized = normalize_stock_code(suffix.strip())
                if normalized.isdigit() and len(normalized) == 6:
                    return 1, normalized
            if prefix_upper == 'SZ':
                normalized = normalize_stock_code(suffix.strip())
                if normalized.isdigit() and len(normalized) == 6:
                    return 0, normalized

        code = normalize_stock_code(raw_code)

        if upper.startswith(('SH', 'SS')) or upper.endswith(('.SH', '.SS')):
            return 1, code
        if upper.startswith('SZ') or upper.endswith('.SZ'):
            return 0, code
        
        # 根据代码前缀判断市场
        # 上海：60xxxx, 68xxxx（科创板）, 51/52/56/58xxxx（上交所 ETF）
        # 深圳：00xxxx, 30xxxx（创业板）, 002xxx（中小板）, 15/16/18xxxx（深交所 ETF）
        if code.startswith(('60', '68', '51', '52', '56', '58')):
            return 1, code  # 上海
        else:
            return 0, code  # 深圳

    def _build_stock_list_cache(self, api) -> Dict[str, str]:
        """
        Build a full stock code -> name cache from paginated security lists.
        """
        stock_list: Dict[str, str] = {}

        for market in (0, 1):
            start = 0
            while True:
                stocks = api.get_security_list(market, start) or []
                for stock in stocks:
                    code = str(stock.get('code') or '').strip()
                    name = str(stock.get('name') or '').strip()
                    if code and name:
                        stock_list[code] = name

                if len(stocks) < self.SECURITY_LIST_PAGE_SIZE:
                    break

                start += self.SECURITY_LIST_PAGE_SIZE

        with self._cache_lock:
            self._stock_list_cache = stock_list
        return stock_list
    
    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type((ConnectionError, TimeoutError)),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        retry_error_callback=_handle_fetch_retry_exhausted.__func__,
    )
    def _fetch_raw_data(self, stock_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        """
        从通达信获取原始数据
        
        使用 get_security_bars() 获取日线数据
        
        流程：
        1. 检查是否为美股（不支持）
        2. 使用上下文管理器管理连接
        3. 判断市场代码
        4. 调用 API 获取 K 线数据
        """
        # 美股不支持，抛出异常让 DataFetcherManager 切换到其他数据源
        if _is_us_code(stock_code):
            raise DataFetchError(f"PytdxFetcher 不支持美股 {stock_code}，请使用 AkshareFetcher 或 YfinanceFetcher")

        # 港股不支持，抛出异常让 DataFetcherManager 切换到其他数据源
        if _is_hk_market(stock_code):
            raise DataFetchError(f"PytdxFetcher 不支持港股 {stock_code}，请使用 AkshareFetcher")

        # 北交所不支持，抛出异常让 DataFetcherManager 切换到其他数据源
        if is_bse_code(stock_code):
            raise DataFetchError(
                f"PytdxFetcher 不支持北交所 {stock_code}，将自动切换其他数据源"
            )
        
        market, code = self._get_market_code(stock_code)
        
        # 计算需要获取的交易日数量（估算）
        from datetime import datetime as dt
        start_dt = dt.strptime(start_date, '%Y-%m-%d')
        end_dt = dt.strptime(end_date, '%Y-%m-%d')
        days = (end_dt - start_dt).days
        count = min(max(days * 5 // 7 + 10, 30), 800)  # 估算交易日，最大 800 条
        
        logger.debug(f"Calling Pytdx get_security_bars(market={market}, code={code}, count={count})")
        
        with self._pytdx_session(defer_cooldown_on_transient=True) as api:
            try:
                # 获取日 K 线数据
                # category: 9-日线, 0-5分钟, 1-15分钟, 2-30分钟, 3-1小时
                data = api.get_security_bars(
                    category=9,  # 日线
                    market=market,
                    code=code,
                    start=0,  # 从最新开始
                    count=count
                )
                
                if data is None or len(data) == 0:
                    raise DataFetchError(f"Pytdx 未查询到 {stock_code} 的数据")
                
                # 转换为 DataFrame
                df = api.to_df(data)
                if df is None or df.empty or 'datetime' not in df.columns:
                    raise DataFetchError(f"Pytdx 未查询到 {stock_code} 的有效数据")
                
                # 过滤日期范围（pytdx 日线 datetime 常含 15:00，按自然日闭区间比较以免漏掉 end_date 当天；
                # 若批次含缺失或非法日历日期，拒绝整批以便数据源管理器故障转移，避免静默缺行）
                if df['datetime'].isna().any():
                    raise DataFetchError(f"Pytdx returned missing datetime values for {stock_code}")
                try:
                    parsed_dt = pd.to_datetime(df['datetime'], errors='raise')
                except Exception as e:
                    raise DataFetchError(f"Pytdx returned invalid datetime values for {stock_code}: {e}") from e
                if parsed_dt.isna().any():
                    raise DataFetchError(f"Pytdx returned invalid datetime values for {stock_code}")
                df['datetime'] = parsed_dt
                date_only = df['datetime'].dt.normalize()
                start_ts = pd.Timestamp(start_date).normalize()
                end_ts = pd.Timestamp(end_date).normalize()
                df = df[(date_only >= start_ts) & (date_only <= end_ts)].copy()
                
                return df
                
            except (DataFetchError, DataSourceUnavailableError, ConnectionError, TimeoutError):
                raise
            except Exception as e:
                transient = _unwrap_transient_network_error(e)
                if transient is not None:
                    raise transient from e
                raise DataFetchError(f"Pytdx 获取数据失败: {e}") from e
    
    def _normalize_data(self, df: pd.DataFrame, stock_code: str) -> pd.DataFrame:
        """
        标准化 Pytdx 数据
        
        Pytdx 返回的列名：
        datetime, open, high, low, close, vol, amount
        
        需要映射到标准列名：
        date, open, high, low, close, volume, amount, pct_chg
        """
        df = df.copy()
        
        # 列名映射
        column_mapping = {
            'datetime': 'date',
            'vol': 'volume',
        }
        
        df = df.rename(columns=column_mapping)

        if 'date' in df.columns:
            df = df.sort_values('date', ascending=True).reset_index(drop=True)

        for col in ('open', 'high', 'low', 'close', 'volume', 'amount'):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors='coerce')
        
        # 计算涨跌幅（pytdx 不返回涨跌幅，需要自己计算）
        from .base import derive_pct_chg_with_missing_dates

        pct_chg_missing_dates: frozenset[str] = frozenset()
        if 'pct_chg' not in df.columns and 'close' in df.columns:
            raw_pct_chg, pct_chg_missing_dates = derive_pct_chg_with_missing_dates(
                df.get('date'),
                df['close'],
            )
            df['pct_chg'] = raw_pct_chg.fillna(0.0).round(2)
        
        # 添加股票代码列
        df['code'] = stock_code
        
        # 只保留需要的列
        keep_cols = ['code'] + STANDARD_COLUMNS
        existing_cols = [col for col in keep_cols if col in df.columns]
        df = df[existing_cols]
        df.attrs['price_adjustment'] = 'unadjusted'
        if pct_chg_missing_dates:
            df.attrs['pct_chg_missing_dates'] = pct_chg_missing_dates
        
        return df
    
    def get_stock_name(self, stock_code: str) -> Optional[str]:
        """
        获取股票名称
        
        Args:
            stock_code: 股票代码
            
        Returns:
            股票名称，失败返回 None
        """
        # 港股、美股、北交所不支持
        if _is_hk_market(stock_code) or _is_us_code(stock_code) or is_bse_code(stock_code):
            return None

        market, code = self._get_market_code(stock_code)

        # 先检查缓存
        with self._cache_lock:
            if stock_code in self._stock_name_cache:
                return self._stock_name_cache[stock_code]
            if code in self._stock_name_cache:
                cached_name = self._stock_name_cache[code]
                self._stock_name_cache[stock_code] = cached_name
                return cached_name
        
        try:
            with self._pytdx_session() as api:
                # 获取股票列表（缓存）
                with self._cache_lock:
                    stock_list = self._stock_list_cache
                if stock_list is None:
                    stock_list = self._build_stock_list_cache(api)
                
                # 查找股票名称
                name = str((stock_list or {}).get(code) or '').strip()
                if name:
                    with self._cache_lock:
                        self._stock_name_cache[code] = name
                        self._stock_name_cache[stock_code] = name
                    return name
                
                # 尝试使用 get_finance_info
                finance_info = api.get_finance_info(market, code)
                if isinstance(finance_info, dict) and 'name' in finance_info:
                    fin_name = str(finance_info.get('name') or '').strip()
                    if fin_name:
                        with self._cache_lock:
                            self._stock_name_cache[code] = fin_name
                            self._stock_name_cache[stock_code] = fin_name
                        return fin_name
                
        except Exception as e:
            logger.debug(f"Pytdx failed to fetch stock name for {stock_code}: {e}")
        
        return None
    
    def get_realtime_quote(self, stock_code: str) -> Optional[dict]:
        """
        获取实时行情
        
        Args:
            stock_code: 股票代码
            
        Returns:
            实时行情数据字典，失败返回 None
        """
        if _is_hk_market(stock_code) or _is_us_code(stock_code):
            return None
        if is_bse_code(stock_code):
            raise DataFetchError(
                f"PytdxFetcher 不支持北交所 {stock_code}，将自动切换其他数据源"
            )
        try:
            market, code = self._get_market_code(stock_code)
            
            with self._pytdx_session() as api:
                data = api.get_security_quotes([(market, code)])
                
                if data and len(data) > 0:
                    quote = data[0]
                    return {
                        'code': stock_code,
                        'name': str(quote.get('name') or '').strip(),
                        'price': quote.get('price', 0),
                        'open': quote.get('open', 0),
                        'high': quote.get('high', 0),
                        'low': quote.get('low', 0),
                        'pre_close': quote.get('last_close', 0),
                        'volume': quote.get('vol', 0),
                        'amount': quote.get('amount', 0),
                        'bid_prices': [quote.get(f'bid{i}', 0) for i in range(1, 6)],
                        'ask_prices': [quote.get(f'ask{i}', 0) for i in range(1, 6)],
                    }
        except Exception as e:
            logger.warning(f"Pytdx failed to fetch realtime quote for {stock_code}: {e}")
        
        return None


if __name__ == "__main__":
    # 测试代码
    logging.basicConfig(level=logging.DEBUG)
    
    fetcher = PytdxFetcher()
    
    try:
        # 测试历史数据
        df = fetcher.get_daily_data('600519')  # 茅台
        print(f"获取成功，共 {len(df)} 条数据")
        print(df.tail())
        
        # 测试股票名称
        name = fetcher.get_stock_name('600519')
        print(f"股票名称: {name}")
        
        # 测试实时行情
        quote = fetcher.get_realtime_quote('600519')
        print(f"实时行情: {quote}")
        
    except Exception as e:
        print(f"获取失败: {e}")
