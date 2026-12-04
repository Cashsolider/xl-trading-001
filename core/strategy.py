"""
xl-trading-001 - 极简三条件尾盘选股引擎 (core/strategy.py)
严格执行：
1. 股票池：沪深主板 + 创业板 + 科创板（剔除 ST/退市/北交所/停牌）
2. 三大条件：总市值 50~220 亿、换手率 3%~19%、股价 4~18 元
3. 剔除 14:30 已封死涨停或跌停的不可交易标的
4. 按换手率从高到低精选 Top N（默认 Top 3）并自动写入独立账本
"""
import datetime
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Set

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
from core.verifier import SignalVerifier, get_beijing_now

logger = logging.getLogger("xl_strategy")


def filter_and_rank_candidates(
    raw_rows: List[Dict[str, Any]],
    quotes: Dict[str, Dict[str, Any]],
    top_n: int = Config.MAX_TOP_PICKS,
    cooldown_symbols: Optional[Set[str]] = None,
    trend_stats: Optional[Dict[str, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    核心纯函数过滤与排序逻辑：
    结合全市场快照、腾讯盘口与（可选）历史均线/冷却期做精确筛选，
    按「尾盘承接强度 + 温和换手健康度」综合评分排序。
    """
    picks: List[Dict[str, Any]] = []
    cooldown_set = cooldown_symbols or set()

    for row in raw_rows:
        sym = str(row.get("symbol") or "").lower()
        if not is_valid_a_share_symbol(sym):
            continue
        if sym in cooldown_set:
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
        high = float(q.get("high") or row.get("high") or 0.0)
        low = float(q.get("low") or row.get("low") or 0.0)

        # 停牌或零成交过滤
        if price <= 0 or turnover <= 0 or amount <= 0:
            continue

        # 严格校验基础区间条件
        if not (Config.MIN_TOTAL_MV_YI <= total_mv_yi <= Config.MAX_TOTAL_MV_YI):
            continue
        if not (Config.MIN_TURNOVER <= turnover <= Config.MAX_TURNOVER):
            continue
        if not (Config.MIN_PRICE <= price <= Config.MAX_PRICE):
            continue

        # 涨跌幅与尾盘形态健康度过滤（剔除下跌阴线、追高暴涨与长上影冲高回落）
        if not (Config.MIN_PCT_CHG <= pct_chg <= Config.MAX_PCT_CHG):
            continue

        if high > low > 0:
            close_pos = (price - low) / (high - low)
            if close_pos < Config.MIN_CLOSE_POS:
                continue
        else:
            close_pos = 0.7

        # 若传入日线趋势统计，校验均线与近5日累计涨幅（防高位接飞刀与阴跌股）
        if trend_stats is not None and sym in trend_stats:
            ts = trend_stats[sym]
            if ts.get("pct_5d", 0.0) > Config.MAX_5D_PCT_CHG:
                continue
            if Config.ENABLE_TREND_FILTER:
                ma10 = float(ts.get("ma10") or 0.0)
                ma20 = float(ts.get("ma20") or 0.0)
                if ma20 > 0 and price < ma20 and ma10 < ma20:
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

        # 综合强度评分：尾盘承接位置权重最高 + 温和涨幅 + 换手偏离5.5%惩罚
        score = round(close_pos * 40.0 + min(max(pct_chg, 0.0), 6.0) * 5.0 - abs(turnover - 5.5) * 2.0, 2)
        est_stop_loss = round(price * (1.0 + Config.HARD_STOP_LOSS), 2)
        # 按 100 股整数倍计算单笔不超过 MAX_ORDER_AMOUNT (5000元) 的买入股数与金额
        lots = int(Config.MAX_ORDER_AMOUNT // (price * 100.0)) if price > 0 else 0
        suggested_shares = max(0, lots) * 100
        order_amount = round(suggested_shares * price, 2)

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
            "close_pos": round(close_pos, 2),
            "score": score,
            "suggested_buy": round(price, 2),
            "suggested_shares": suggested_shares,
            "order_amount": order_amount,
            "est_stop_loss": est_stop_loss,
        })

    # 按综合评分降序排序，同分按成交额降序
    picks.sort(key=lambda x: (x["score"], x["amount_yi"]), reverse=True)
    return picks[:max(1, top_n)]


class TailStrategyEngine:
    def __init__(self, fetcher: DataFetcher | None = None, verifier: SignalVerifier | None = None) -> None:
        self.fetcher = fetcher or DataFetcher()
        self.verifier = verifier or SignalVerifier(fetcher=self.fetcher)

    def _get_cooldown_symbols(self) -> Set[str]:
        """从账本中提取近 COOLDOWN_DAYS 个自然日（约等于交易日缓冲）内出现过的标的"""
        if Config.COOLDOWN_DAYS <= 0:
            return set()
        cutoff = (get_beijing_now() - datetime.timedelta(days=Config.COOLDOWN_DAYS + 2)).strftime("%Y-%m-%d")
        signals = self.verifier.load_signals()
        return {
            str(s.get("symbol", "")).lower()
            for s in signals
            if str(s.get("signal_date", "")) >= cutoff or s.get("status") == "HOLDING"
        }

    def _is_index_tradable(self) -> bool:
        """大盘择时门控：上证指数同时跌破 MA10 与 MA20 时视为弱势下跌环境，空仓避险"""
        if not Config.ENABLE_INDEX_FILTER:
            return True
        df_idx = self.fetcher.get_kline_data("sh000001", scale=240, datalen=25)
        if df_idx is None or len(df_idx) < 20:
            return True
        closes = df_idx["close"].astype(float)
        cur = float(closes.iloc[-1])
        ma10 = float(closes.tail(10).mean())
        ma20 = float(closes.tail(20).mean())
        if cur < ma10 and cur < ma20:
            logger.info("大盘择时门控触发：上证 %.2f < MA10(%.2f) 且 < MA20(%.2f)，空仓观望。", cur, ma10, ma20)
            return False
        return True

    def _fetch_trend_stats(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """并发拉取候选股近 25 日日线，计算 MA10/MA20 与 5 日涨幅"""
        stats: Dict[str, Dict[str, Any]] = {}
        if not symbols:
            return stats

        def _calc_one(sym: str) -> tuple[str, Optional[Dict[str, Any]]]:
            df = self.fetcher.get_kline_data(sym, scale=240, datalen=25)
            if df is None or len(df) < 20:
                return sym, None
            closes = df["close"].astype(float)
            cur = float(closes.iloc[-1])
            ma10 = float(closes.tail(10).mean())
            ma20 = float(closes.tail(20).mean())
            base_5d = float(closes.iloc[-6]) if len(closes) >= 6 else float(closes.iloc[0])
            pct_5d = ((cur - base_5d) / base_5d * 100.0) if base_5d > 0 else 0.0
            return sym, {"ma10": ma10, "ma20": ma20, "pct_5d": pct_5d}

        with ThreadPoolExecutor(max_workers=12) as executor:
            futures = [executor.submit(_calc_one, s) for s in symbols]
            for fut in as_completed(futures):
                try:
                    sym, res = fut.result()
                    if res is not None:
                        stats[sym] = res
                except Exception:
                    continue
        return stats

    def run_strategy(
        self,
        top_n: int = Config.MAX_TOP_PICKS,
        auto_save: bool = True,
        check_trading_day: bool = True,
        confirm_minutes: int = Config.BUY_CONFIRM_MINUTES,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """
        执行 14:50 尾盘选股全流程（支持买入延迟确认）：
        初筛命中后若 confirm_minutes > 0，则等待对应分钟数并持续轮询最新盘口，
        满时间后仅对依然满足全部买入条件的标的确认买入并记账，不满足则剔除不操作。
        """
        t0 = now_fn()
        if check_trading_day and not self.fetcher.is_market_open_today():
            return {
                "is_trading_day": False,
                "total_matched": 0,
                "picks": [],
                "dropped_picks": [],
                "elapsed": round(now_fn() - t0, 2),
                "message": "今日非 A 股交易日，自动跳过尾盘扫盘。",
            }

        if not self._is_index_tradable():
            return {
                "is_trading_day": True,
                "total_matched": 0,
                "picks": [],
                "dropped_picks": [],
                "elapsed": round(now_fn() - t0, 2),
                "message": "上证指数处于 MA10/MA20 双均线下方弱势区，触发大盘择时避险，今日空仓观望。",
            }

        df_candidates = self.fetcher.fetch_market_candidates_by_turnover()
        if df_candidates.empty:
            return {
                "is_trading_day": True,
                "total_matched": 0,
                "picks": [],
                "dropped_picks": [],
                "elapsed": round(now_fn() - t0, 2),
                "message": "全市场快照未命中任何候选标的。",
            }

        raw_rows = df_candidates.to_dict("records")
        symbols = [r["symbol"] for r in raw_rows]
        quotes = self.fetcher.fetch_tencent_quotes(symbols)
        cooldown_symbols = self._get_cooldown_symbols()

        # 第一轮基础过滤
        preliminary = filter_and_rank_candidates(
            raw_rows, quotes, top_n=len(raw_rows), cooldown_symbols=cooldown_symbols
        )
        # 对初筛池并发拉取近 25 日均线与 5 日涨幅做趋势精筛（限制最多前 60 只以控制耗时）
        trend_targets = [p["symbol"] for p in preliminary[:60]]
        trend_stats = self._fetch_trend_stats(trend_targets)

        all_matched = filter_and_rank_candidates(
            raw_rows,
            quotes,
            top_n=len(raw_rows),
            cooldown_symbols=cooldown_symbols,
            trend_stats=trend_stats,
        )
        initial_picks = all_matched[:max(1, top_n)]

        if not initial_picks:
            return {
                "is_trading_day": True,
                "total_matched": 0,
                "picks": [],
                "dropped_picks": [],
                "elapsed": round(now_fn() - t0, 2),
                "message": f"全市场初筛 {len(raw_rows)} 只，量价趋势精筛命中 0 只，今日空仓观望。",
            }

        confirmed_picks = initial_picks
        dropped_picks: List[Dict[str, Any]] = []

        # 买入延迟确认机制：触发后等待 confirm_minutes 分钟，再次核对盘口仍满足条件才买入
        if confirm_minutes > 0:
            confirm_start = now_fn()
            target_seconds = confirm_minutes * 60.0
            initial_symbols = [p["symbol"] for p in initial_picks]
            raw_subset = [r for r in raw_rows if str(r.get("symbol") or "").lower() in set(initial_symbols)]
            logger.info(
                "[买入延迟确认] 初筛命中 %d 只 (%s)，进入 %d 分钟确认观察期...",
                len(initial_picks),
                ", ".join(p["code"] for p in initial_picks),
                confirm_minutes,
            )

            latest_quotes = quotes
            while True:
                elapsed_wait = now_fn() - confirm_start
                if elapsed_wait >= target_seconds:
                    latest_quotes = self.fetcher.fetch_tencent_quotes(initial_symbols) or latest_quotes
                    break
                remain = target_seconds - elapsed_wait
                sleep_fn(min(float(Config.BUY_CONFIRM_POLL_SECONDS), max(0.0, remain)))
                if now_fn() - confirm_start < target_seconds:
                    polled = self.fetcher.fetch_tencent_quotes(initial_symbols)
                    if polled:
                        latest_quotes = polled

            confirmed_picks = filter_and_rank_candidates(
                raw_subset,
                latest_quotes,
                top_n=len(initial_picks),
                cooldown_symbols=cooldown_symbols,
                trend_stats=trend_stats,
            )
            confirmed_syms = {p["symbol"] for p in confirmed_picks}
            dropped_picks = [p for p in initial_picks if p["symbol"] not in confirmed_syms]

        if auto_save and confirmed_picks:
            self.verifier.record_daily_picks(confirmed_picks, total_matched=len(all_matched))

        delay_note = (
            f"经 {confirm_minutes} 分钟延迟确认保留 {len(confirmed_picks)} 只（剔除 {len(dropped_picks)} 只）"
            if confirm_minutes > 0
            else f"入选 Top {len(confirmed_picks)}"
        )
        return {
            "is_trading_day": True,
            "total_matched": len(all_matched),
            "picks": confirmed_picks,
            "dropped_picks": dropped_picks,
            "elapsed": round(now_fn() - t0, 2),
            "message": f"全市场初筛 {len(raw_rows)} 只，量价趋势精筛命中 {len(all_matched)} 只，{delay_note}。",
        }
