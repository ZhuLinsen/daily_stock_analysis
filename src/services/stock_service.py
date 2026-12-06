# -*- coding: utf-8 -*-
"""
===================================
股票数据服务层
===================================

职责：
1. 封装股票数据获取逻辑
2. 提供实时行情和历史数据接口
"""

import logging
import math
from datetime import datetime, timedelta
from typing import Optional, Dict, Any, List

from src.repositories.stock_repo import StockRepository

logger = logging.getLogger(__name__)


class StockService:
    """
    股票数据服务
    
    封装股票数据获取的业务逻辑
    """
    
    def __init__(self):
        """初始化股票数据服务"""
        self.repo = StockRepository()
    
    def get_realtime_quote(self, stock_code: str) -> Optional[Dict[str, Any]]:
        """
        获取股票实时行情
        
        Args:
            stock_code: 股票代码
            
        Returns:
            实时行情数据字典
        """
        try:
            # 调用数据获取器获取实时行情
            from data_provider.base import DataFetcherManager
            
            manager = DataFetcherManager()
            quote = manager.get_realtime_quote(stock_code)
            
            if quote is None:
                logger.warning(f"Failed to get realtime quote for {stock_code}")
                return None
            
            # UnifiedRealtimeQuote 是 dataclass，使用 getattr 安全访问字段
            # 字段映射: UnifiedRealtimeQuote -> API 响应
            # - code -> stock_code
            # - name -> stock_name
            # - price -> current_price
            # - change_amount -> change
            # - change_pct -> change_percent
            # - open_price -> open
            # - high -> high
            # - low -> low
            # - pre_close -> prev_close
            # - volume -> volume
            # - amount -> amount
            return {
                "stock_code": getattr(quote, "code", stock_code),
                "stock_name": getattr(quote, "name", None),
                "current_price": getattr(quote, "price", 0.0) or 0.0,
                "change": getattr(quote, "change_amount", None),
                "change_percent": getattr(quote, "change_pct", None),
                "open": getattr(quote, "open_price", None),
                "high": getattr(quote, "high", None),
                "low": getattr(quote, "low", None),
                "prev_close": getattr(quote, "pre_close", None),
                "volume": getattr(quote, "volume", None),
                "amount": getattr(quote, "amount", None),
                "update_time": datetime.now().isoformat(),
            }
            
        except ImportError:
            logger.warning("DataFetcherManager not found, using placeholder data")
            return self._get_placeholder_quote(stock_code)
        except Exception as e:
            logger.error(f"Failed to get realtime quote: {e}", exc_info=True)
            return None
    
    def get_history_data(
        self,
        stock_code: str,
        period: str = "daily",
        days: int = 30
    ) -> Dict[str, Any]:
        """
        获取股票历史行情
        
        Args:
            stock_code: 股票代码
            period: K 线周期 (daily/weekly/monthly)
            days: 获取天数
            
        Returns:
            历史行情数据字典
            
        Raises:
            ValueError: 当 period 不是 daily 时抛出（weekly/monthly 暂未实现）
        """
        # 验证 period 参数，只支持 daily
        if period != "daily":
            raise ValueError(
                f"暂不支持 '{period}' 周期，目前仅支持 'daily'。"
                "weekly/monthly 聚合功能将在后续版本实现。"
            )
        
        try:
            # 调用数据获取器获取历史数据
            from data_provider.base import DataFetcherManager
            
            manager = DataFetcherManager()
            df, source = manager.get_daily_data(stock_code, days=days)
            
            if df is None or df.empty:
                logger.warning(f"Failed to get historical data for {stock_code}")
                return {"stock_code": stock_code, "period": period, "data": []}
            
            # 获取股票名称
            stock_name = manager.get_stock_name(stock_code)

            ohlc_synthesized = bool(getattr(df, "attrs", {}).get("ohlc_synthesized", False))
            raw_adjustment = getattr(df, "attrs", {}).get("price_adjustment")
            if isinstance(raw_adjustment, str):
                normalized_adj = raw_adjustment.strip().lower()
                if normalized_adj in ("none", "unadjusted"):
                    price_adjustment = "unadjusted"
                elif normalized_adj in ("forward", "backward", "unknown"):
                    price_adjustment = normalized_adj
                else:
                    price_adjustment = None
            elif source in ("AlphaVantageFetcher", "TushareFetcher", "PytdxFetcher"):
                price_adjustment = "unadjusted"
            else:
                price_adjustment = None

            # 转换为响应格式
            data = []
            skipped = 0
            first_skipped = None
            for _, row in df.iterrows():
                date_val = row.get("date")
                if hasattr(date_val, "strftime"):
                    date_str = date_val.strftime("%Y-%m-%d")
                else:
                    date_str = str(date_val)
                
                close = float(row.get("close", 0))
                if ohlc_synthesized:
                    open_, high, low = 0.0, 0.0, 0.0
                else:
                    open_, high, low = (float(row.get(k, 0)) for k in ("open", "high", "low"))
                if not all(math.isfinite(v) for v in (close, open_, high, low)):
                    skipped += 1
                    first_skipped = first_skipped or date_str
                    continue

                data.append({
                    "date": date_str,
                    "open": open_,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": float(row.get("volume", 0)) if row.get("volume") else None,
                    "amount": float(row.get("amount", 0)) if row.get("amount") else None,
                    "change_percent": float(row.get("pct_chg", 0)) if row.get("pct_chg") else None,
                })

            if skipped:
                logger.warning(
                    "Skipped %d %s history rows with non-finite OHLC (first: %s)",
                    skipped, stock_code, first_skipped,
                )

            return {
                "stock_code": stock_code,
                "stock_name": stock_name,
                "period": period,
                "data": data,
                "price_adjustment": price_adjustment,
                "ohlc_synthesized": ohlc_synthesized,
            }
            
        except ImportError:
            logger.warning("DataFetcherManager not found, returning empty data")
            return {"stock_code": stock_code, "period": period, "data": []}
        except Exception as e:
            logger.error(f"Failed to get historical data: {e}", exc_info=True)
            return {"stock_code": stock_code, "period": period, "data": []}
    
    def _get_placeholder_quote(self, stock_code: str) -> Dict[str, Any]:
        """
        获取占位行情数据（用于测试）
        
        Args:
            stock_code: 股票代码
            
        Returns:
            占位行情数据
        """
        return {
            "stock_code": stock_code,
            "stock_name": f"股票{stock_code}",
            "current_price": 0.0,
            "change": None,
            "change_percent": None,
            "open": None,
            "high": None,
            "low": None,
            "prev_close": None,
            "volume": None,
            "amount": None,
            "update_time": datetime.now().isoformat(),
        }
