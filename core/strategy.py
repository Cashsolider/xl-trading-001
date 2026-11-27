"""
xl-trading-001 - 极简三条件尾盘选股引擎 (core/strategy.py)
严格执行：
1. 股票池：沪深主板 + 创业板 + 科创板（剔除 ST/退市/北交所/停牌）
2. 三大条件：总市值 50~220 亿、换手率 3%~19%、股价 4~18 元
3. 剔除 14:30 已封死涨停或跌停的不可交易标的
4. 按换手率从高到低精选 Top N（默认 Top 3）并自动写入独立账本
"""
import logging
import os
import sys
import time
from typing import Any, Dict, List

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config
from core.data_fetcher import (
    DataFetcher,
    is_limit_down_sealed,
    is_limit_up_sealed,
    is_valid_a_share_symbol,
)
from core.verifier import SignalVerifier

logger = logging.getLogger("xl_strategy")


def filter_and_rank_candidates(
    raw_rows: List[Dict[str, Any]],
    quotes: Dict[str, Dict[str, Any]],
    top_n: int = Config.MAX_TOP_PICKS,
) -> List[Dict[str, Any]]:
    """
    核心纯函数过滤与排序逻辑：结合全市场快照与腾讯盘口数据做精确筛选。
    便于单元测试直接传入构造数据进行严谨验证。
    """
    picks: List[Dict[str, Any]] = []

    for row in raw_rows:
        sym = str(row.get("symbol") or "").lower()
        if not is_valid_a_share_symbol(sym):
            continue

        q = quotes.get(sym, {})
        name = str(q.get("name") or row.get("name") or "").strip()
        if not name:
            continue
        if Config.EXCLUDE_ST and ("ST" in name.upper() or "退" in name):
            continue

        # 优先使用腾讯实时接口返回的精确总市值、现价与换手率
        price = float(q.get("price") or row.get("price") or 0.0)
        turnover = float(q.get("turnover") or row.get("turnover") or 0.0)
        total_mv_yi = float(q.get("total_mv_yi") or row.get("total_mv_yi") or 0.0)
        circ_mv_yi = float(q.get("circ_mv_yi") or row.get("circ_mv_yi") or 0.0)
        pre_close = float(q.get("pre_close") or row.get("pre_close") or 0.0)
        pct_chg = float(q.get("pct_chg") if q.get("pct_chg") is not None else (row.get("pct_chg") or 0.0))
        amount = float(q.get("amount") or row.get("amount") or 0.0)
        limit_up = float(q.get("limit_up") or 0.0)

        # 停牌或零成交过滤
        if price <= 0 or turnover <= 0 or amount <= 0:
            continue

        # 严格校验三大核心条件
        if not (Config.MIN_TOTAL_MV_YI <= total_mv_yi <= Config.MAX_TOTAL_MV_YI):
            continue
        if not (Config.MIN_TURNOVER <= turnover <= Config.MAX_TURNOVER):
            continue
        if not (Config.MIN_PRICE <= price <= Config.MAX_PRICE):
            continue

        # 剔除尾盘封死涨停买不进、或封死跌停标的
        merged_quote = {
            "symbol": sym,
            "price": price,
            "pre_close": pre_close,
            "limit_up": limit_up,
            "limit_down": float(q.get("limit_down") or 0.0),
            "bid1_price": float(q.get("bid1_price") or 0.0),
            "bid1_vol": float(q.get("bid1_vol") or 0.0),
            "ask1_price": float(q.get("ask1_price") or 0.0),
            "ask1_vol": float(q.get("ask1_vol") or 0.0),
        }
        if Config.EXCLUDE_LIMIT_UP_ON_BUY and is_limit_up_sealed(merged_quote):
            continue
        if Config.EXCLUDE_LIMIT_DOWN_ON_BUY and is_limit_down_sealed(merged_quote):
            continue

        # 预计次日止损参考线（注：实盘次日会以当日官方 pre_close 为准）
        est_stop_loss = round(price * (1.0 + Config.HARD_STOP_LOSS), 2)

        picks.append({
            "symbol": sym,
            "code": sym[2:],
            "name": name,
            "price": round(price, 2),
            "pre_close": round(pre_close, 2),
            "pct_chg": round(pct_chg, 2),
            "turnover": round(turnover, 2),
            "total_mv_yi": round(total_mv_yi, 2),
            "circ_mv_yi": round(circ_mv_yi, 2),
            "amount_yi": round(amount / 100_000_000.0, 2),
            "limit_up": round(limit_up, 2) if limit_up > 0 else 0.0,
            "suggested_buy": round(price, 2),
            "est_stop_loss": est_stop_loss,
        })

    # 按换手率从高到低排序，同换手率按成交额降序
    picks.sort(key=lambda x: (x["turnover"], x["amount_yi"]), reverse=True)
    return picks[:max(1, top_n)]


class TailStrategyEngine:
    def __init__(self, fetcher: DataFetcher | None = None, verifier: SignalVerifier | None = None) -> None:
        self.fetcher = fetcher or DataFetcher()
        self.verifier = verifier or SignalVerifier(fetcher=self.fetcher)

    def run_strategy(
        self,
        top_n: int = Config.MAX_TOP_PICKS,
        auto_save: bool = True,
        check_trading_day: bool = True,
    ) -> Dict[str, Any]:
        """
        执行 14:30 三条件尾盘选股全流程：
        返回结构化结果 dict，便于 cli 与推送模块区分“非交易日跳过 / 今日无标的 / 成功选出”。
        """
        t0 = time.time()
        if check_trading_day and not self.fetcher.is_market_open_today():
            return {
                "is_trading_day": False,
                "total_matched": 0,
                "picks": [],
                "elapsed": round(time.time() - t0, 2),
                "message": "今日非 A 股交易日，自动跳过 14:30 扫盘。",
            }

        df_candidates = self.fetcher.fetch_market_candidates_by_turnover()
        if df_candidates.empty:
            return {
                "is_trading_day": True,
                "total_matched": 0,
                "picks": [],
                "elapsed": round(time.time() - t0, 2),
                "message": "全市场快照未命中任何候选标的。",
            }

        raw_rows = df_candidates.to_dict("records")
        symbols = [r["symbol"] for r in raw_rows]
        quotes = self.fetcher.fetch_tencent_quotes(symbols)

        # 全量精筛统计数量
        all_matched = filter_and_rank_candidates(raw_rows, quotes, top_n=len(raw_rows))
        top_picks = all_matched[:max(1, top_n)]

        if auto_save and top_picks:
            self.verifier.record_daily_picks(top_picks, total_matched=len(all_matched))

        return {
            "is_trading_day": True,
            "total_matched": len(all_matched),
            "picks": top_picks,
            "elapsed": round(time.time() - t0, 2),
            "message": f"全市场初筛 {len(raw_rows)} 只，精确符合 3 条件共 {len(all_matched)} 只，入选 Top {len(top_picks)}。",
        }
