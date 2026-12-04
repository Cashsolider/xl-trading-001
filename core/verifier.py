"""
xl-trading-001 - 早盘云端守卫与滚动复盘核算引擎 (core/verifier.py)
核心规则：
1. 次日 09:28 启动守卫，等待 09:30 开盘并持续盯盘至 10:00：
   - 相对「前一日收盘价」跌破 -3%（含跳空低开）立即触发止损推送并平仓；
   - 10:00 准点检测未止损标的：未封死涨停即推送卖出指令并按 10:00 现价平仓；
   - 10:00 已封死涨停则保持 HOLDING 持仓，顺延至下一交易日继续按同一规则滚动监控。
2. 独立结算每次闭环交易收益率，支持配置化的双边摩擦成本 (Config.FRICTION_COST)。
3. 提供离线/补算兜底 verify_pending_signals()，利用 5m K 线精确还原 09:30~10:00 路径。
"""
import datetime
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config
from core.data_fetcher import (
    DataFetcher,
    calc_limit_up_price,
    is_limit_up_sealed,
)

logger = logging.getLogger("xl_verifier")

SIGNAL_FILE = os.path.join(project_root, "signal_history.json")
BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))


def get_beijing_now() -> datetime.datetime:
    """获取当前北京时间 (UTC+8)"""
    return datetime.datetime.now(BEIJING_TZ)


def calc_stop_loss_price(prev_close: float, sl_pct: float = Config.HARD_STOP_LOSS) -> float:
    """按前一日收盘价计算当日 -3% 硬止损价"""
    if prev_close <= 0:
        return 0.0
    return round(prev_close * (1.0 + sl_pct), 2)


def evaluate_tick_for_holding(
    signal: Dict[str, Any],
    quote: Dict[str, Any],
    now_hhmm: str,
    today_str: str,
) -> Dict[str, Any]:
    """
    在早盘盯盘期间单次评估某个 HOLDING 持仓的实时状态：
    返回 action: 'HOLD' | 'STOP_LOSS' | 'SELL_NOT_SEALED' | 'KEEP_SEALED'
    """
    buy_price = float(signal["buy_price"])
    holding_days = int(signal.get("holding_days") or 1)
    seal_dates = list(signal.get("seal_dates") or [])
    prev_close = float(quote.get("pre_close") or signal.get("last_close") or buy_price)
    price = float(quote.get("price") or 0.0)
    low = float(quote.get("low") or 0.0)
    open_p = float(quote.get("open") or 0.0)

    if price <= 0:
        return {"action": "HOLD", "reason": "暂无有效实时成交价"}

    # 止损基准：首日严格以买入成本为准，连板锁利后抬高至 max(buy_price, prev_close)
    sl_base = max(buy_price, prev_close) if (seal_dates or holding_days > 1) else buy_price
    sl_price = calc_stop_loss_price(sl_base, Config.HARD_STOP_LOSS)
    crash_price = calc_stop_loss_price(sl_base, Config.OPEN_CRASH_STOP_LOSS)

    # 1. 开盘极端跳空熔断（<= -6% 才在 09:35 前立即止损，避免前5分钟集合竞价假摔洗盘）
    if open_p > 0 and open_p <= crash_price:
        return {
            "action": "STOP_LOSS",
            "exit_price": round(open_p, 2),
            "prev_close": prev_close,
            "stop_loss_price": crash_price,
            "reason": f"早盘极端低开触及基准 {sl_base:.2f} 元的 {Config.OPEN_CRASH_STOP_LOSS*100:.1f}% 熔断线 ({crash_price:.2f} 元)",
        }

    # 2. 09:35 后常规硬止损生效（默认 -4.5%）
    if now_hhmm >= Config.STOP_LOSS_ACTIVE_TIME:
        if price <= sl_price or (low > 0 and low <= sl_price):
            exit_price = price if price <= sl_price else sl_price
            return {
                "action": "STOP_LOSS",
                "exit_price": round(exit_price, 2),
                "prev_close": prev_close,
                "stop_loss_price": sl_price,
                "reason": f"盘中触及基准 {sl_base:.2f} 元的 {Config.HARD_STOP_LOSS*100:.1f}% 止损线 ({sl_price:.2f} 元)",
            }

    # 3. 到达 10:00 判定点：封死涨停继续留仓，未封死涨停即卖出
    if now_hhmm >= Config.SEAL_CHECK_TIME:
        if is_limit_up_sealed(quote):
            return {
                "action": "KEEP_SEALED",
                "prev_close": prev_close,
                "today_close": price,
                "limit_up": float(quote.get("limit_up") or calc_limit_up_price(prev_close, signal["symbol"])),
                "reason": f"10:00 前已封死涨停 ({price:.2f} 元)，继续持仓至下一交易日",
            }
        return {
            "action": "SELL_NOT_SEALED",
            "exit_price": round(price, 2),
            "prev_close": prev_close,
            "stop_loss_price": sl_price,
            "reason": f"10:00 未封死涨停，按现价 {price:.2f} 元卖出",
        }

    return {
        "action": "HOLD",
        "prev_close": prev_close,
        "stop_loss_price": sl_price,
        "current_price": round(price, 2),
        "reason": "盘中守卫正常观察中",
    }


def simulate_5m_next_day(
    symbol: str,
    buy_price: float,
    prev_close: float,
    morning_5m_bars: List[Dict[str, Any]],
    day_close: float,
    holding_days: int = 1,
    has_sealed_before: bool = False,
    sl_pct: float = Config.HARD_STOP_LOSS,
) -> Dict[str, Any]:
    """
    利用次日 09:30~10:00 的 5 分钟 K 线回溯判定当日结果：
    - 第 1 根 K 线（09:30~09:35）仅检查极端跳空熔断（-6%）；
    - 第 2 根起检查常规止损（-4.5%）；
    - 未止损且 10:00 收盘价未达到涨停价则按 10:00 收盘价卖出；
    - 10:00 收盘价达到涨停价则视为封板留仓。
    """
    sl_base = max(buy_price, prev_close) if (has_sealed_before or holding_days > 1) else buy_price
    sl_price = calc_stop_loss_price(sl_base, sl_pct)
    crash_price = calc_stop_loss_price(sl_base, Config.OPEN_CRASH_STOP_LOSS)
    limit_up = calc_limit_up_price(prev_close, symbol)

    for idx, bar in enumerate(morning_5m_bars):
        bo = float(bar["open"])
        bl = float(bar["low"])
        if idx == 0:
            if bo <= crash_price:
                return {
                    "action": "STOP_LOSS",
                    "exit_price": round(bo, 2),
                    "reason": f"开盘极端跳空触及 {Config.OPEN_CRASH_STOP_LOSS*100:.1f}% 熔断线 ({crash_price:.2f} 元)",
                }
            if len(morning_5m_bars) == 1 and bl <= sl_price:
                return {
                    "action": "STOP_LOSS",
                    "exit_price": round(sl_price, 2),
                    "reason": f"盘中触及基准 {sl_base:.2f} 元 {sl_pct*100:.1f}% 止损线 ({sl_price:.2f} 元)",
                }
            continue

        if bl <= sl_price:
            return {
                "action": "STOP_LOSS",
                "exit_price": round(sl_price, 2),
                "reason": f"早盘 5m 触及基准 {sl_base:.2f} 元 {sl_pct*100:.1f}% 止损线 ({sl_price:.2f} 元)",
            }

    bar_1000_close = float(morning_5m_bars[-1]["close"])
    if bar_1000_close >= limit_up - 0.005:
        return {
            "action": "KEEP_SEALED",
            "next_prev_close": round(day_close, 2),
            "reason": f"10:00 封板 ({bar_1000_close:.2f} 元 >= 涨停 {limit_up:.2f} 元)，顺延持有",
        }
    return {
        "action": "SELL_NOT_SEALED",
        "exit_price": round(bar_1000_close, 2),
        "reason": f"10:00 未封板，按 {bar_1000_close:.2f} 元结算卖出",
    }


class SignalVerifier:
    def __init__(self, signal_file: str = SIGNAL_FILE, fetcher: Optional[DataFetcher] = None) -> None:
        self.signal_file = signal_file
        self.fetcher = fetcher or DataFetcher()
        self._ensure_file_exists()

    def _ensure_file_exists(self) -> None:
        if not os.path.exists(self.signal_file):
            with open(self.signal_file, "w", encoding="utf-8") as f:
                json.dump([], f, ensure_ascii=False, indent=2)

    def load_signals(self) -> List[Dict[str, Any]]:
        try:
            with open(self.signal_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("读取 %s 失败: %s", self.signal_file, exc)
            return []

    def save_signals(self, signals: List[Dict[str, Any]]) -> None:
        with open(self.signal_file, "w", encoding="utf-8") as f:
            json.dump(signals, f, ensure_ascii=False, indent=2)

    def record_daily_picks(self, picks: List[Dict[str, Any]], total_matched: int = 0) -> int:
        """14:30 扫盘完成后记录今日 Top N 信号，状态初始化为 HOLDING"""
        if not picks:
            return 0

        signals = self.load_signals()
        now_bj = get_beijing_now()
        today_str = now_bj.strftime("%Y-%m-%d")
        now_time_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")

        added = 0
        for rank, p in enumerate(picks, 1):
            sig_id = f"{today_str}_{p['symbol']}"
            if any(s.get("id") == sig_id for s in signals):
                continue

            buy_p = float(p["suggested_buy"])
            shares = int(p.get("suggested_shares") or (int(Config.MAX_ORDER_AMOUNT // (buy_p * 100.0)) * 100 if buy_p > 0 else 0))
            order_amt = float(p.get("order_amount") or round(shares * buy_p, 2))
            record = {
                "id": sig_id,
                "strategy_name": Config.STRATEGY_NAME,
                "rank": rank,
                "total_matched_pool": total_matched,
                "signal_date": today_str,
                "signal_time": now_time_str,
                "symbol": p["symbol"],
                "code": p["code"],
                "name": p["name"],
                "buy_price": buy_p,
                "order_shares": shares,
                "order_amount": order_amt,
                "total_mv_yi": p["total_mv_yi"],
                "turnover": p["turnover"],
                "pct_at_signal": p["pct_chg"],
                "amount_yi": p["amount_yi"],
                "status": "HOLDING",
                "holding_days": 1,
                "last_checked_date": today_str,
                "last_close": p["suggested_buy"],  # 次日实盘守卫会优先取官方 pre_close
                "seal_dates": [],
                "exit_date": None,
                "exit_time": None,
                "exit_price": None,
                "exit_reason": None,
                "raw_pnl_pct": None,
                "friction_pct": round(Config.FRICTION_COST * 100.0, 2),
                "net_pnl_pct": None,
                "outcome": None,
                "outcome_desc": "待次日早盘 10:00 守卫验证",
            }
            signals.append(record)
            added += 1

        if added > 0:
            self.save_signals(signals)
        return added

    def _close_signal(
        self,
        sig: Dict[str, Any],
        exit_price: float,
        exit_reason: str,
        exit_date: str,
        exit_time_str: str,
    ) -> None:
        """统一结算平仓字段并扣除摩擦成本"""
        buy_price = float(sig["buy_price"])
        raw_ratio = (exit_price - buy_price) / buy_price if buy_price > 0 else 0.0
        friction = Config.FRICTION_COST
        net_ratio = raw_ratio - friction

        raw_pct = round(raw_ratio * 100.0, 2)
        net_pct = round(net_ratio * 100.0, 2)

        if net_pct > 0:
            outcome = "WIN"
            icon = "🟢"
        elif net_pct < 0:
            outcome = "LOSS"
            icon = "🔴"
        else:
            outcome = "FLAT"
            icon = "🟡"

        sig["status"] = "CLOSED"
        sig["exit_date"] = exit_date
        sig["exit_time"] = exit_time_str
        sig["exit_price"] = round(exit_price, 2)
        sig["exit_reason"] = exit_reason
        sig["raw_pnl_pct"] = raw_pct
        sig["friction_pct"] = round(friction * 100.0, 2)
        sig["net_pnl_pct"] = net_pct
        sig["outcome"] = outcome
        sig["outcome_desc"] = (
            f"{icon} {exit_reason} | 买 {buy_price:.2f} → 卖 {exit_price:.2f} | "
            f"毛收益 {raw_pct:+.2f}% / 扣费净收益 {net_pct:+.2f}%"
        )

    def get_active_holdings(self, today_str: Optional[str] = None) -> List[Dict[str, Any]]:
        """获取今日早盘需要盯盘处理的持仓（买入日或上次封板校验日早于今天）"""
        if today_str is None:
            today_str = get_beijing_now().strftime("%Y-%m-%d")
        signals = self.load_signals()
        return [
            s for s in signals
            if s.get("status") == "HOLDING" and str(s.get("last_checked_date", "")) < today_str
        ]

    def run_morning_watch(
        self,
        alert_callback: Optional[Callable[[str, str], None]] = None,
        now_fn: Callable[[], datetime.datetime] = get_beijing_now,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> Dict[str, Any]:
        """
        早盘云端实时守卫（09:28 ~ 10:00）：
        1. 非交易日或无待守卫持仓时直接返回，不空耗时长；
        2. 09:30 前静默等待开盘；
        3. 09:30 ~ 10:00 持续轮询持仓股，跌破前收 -3% 立即触发 alert_callback 推送并平仓；
        4. 10:00 准点做最终封板判决：未封死则平仓推送，封死则延续 HOLDING 至下一交易日。
        """
        now_bj = now_fn()
        today_str = now_bj.strftime("%Y-%m-%d")

        active_list = self.get_active_holdings(today_str=today_str)
        if not active_list:
            return {
                "is_trading_day": True,
                "had_holdings": False,
                "closed_items": [],
                "sealed_items": [],
                "message": "当前无跨夜待守卫持仓，早盘守卫自动跳过。",
            }

        # 等待到 09:30 开盘前至少做一次交易日检查（若 09:28 时指数尚未刷新，在 09:30 后复核）
        deadline = now_bj + datetime.timedelta(minutes=Config.WATCH_MAX_MINUTES)
        trading_confirmed = self.fetcher.is_market_open_today(today_str)

        signals = self.load_signals()
        target_ids = {s["id"] for s in active_list}
        closed_items: List[Dict[str, Any]] = []
        sealed_items: List[Dict[str, Any]] = []

        while True:
            now_bj = now_fn()
            hhmm = now_bj.strftime("%H:%M")
            now_time_str = now_bj.strftime("%Y-%m-%d %H:%M:%S")

            if not trading_confirmed and hhmm >= "09:31":
                trading_confirmed = self.fetcher.is_market_open_today(today_str)
                if not trading_confirmed:
                    return {
                        "is_trading_day": False,
                        "had_holdings": True,
                        "closed_items": [],
                        "sealed_items": [],
                        "message": "今日非 A 股交易日，早盘守卫自动退出。",
                    }

            if hhmm < Config.MARKET_OPEN_TIME:
                if now_bj >= deadline:
                    break
                sleep_fn(min(Config.WATCH_POLL_SECONDS, 15))
                continue

            pending_signals = [
                s for s in signals
                if s["id"] in target_ids and s.get("status") == "HOLDING"
                and str(s.get("last_checked_date", "")) < today_str
            ]
            if not pending_signals:
                break

            symbols = list({s["symbol"] for s in pending_signals})
            quotes = self.fetcher.fetch_realtime_quotes(symbols)
            changed = False

            for sig in pending_signals:
                q = quotes.get(sig["symbol"])
                if not q or q.get("date") != today_str:
                    continue

                decision = evaluate_tick_for_holding(sig, q, hhmm, today_str)
                action = decision["action"]

                if action == "STOP_LOSS":
                    self._close_signal(
                        sig,
                        exit_price=decision["exit_price"],
                        exit_reason=decision["reason"],
                        exit_date=today_str,
                        exit_time_str=now_time_str,
                    )
                    closed_items.append(dict(sig))
                    changed = True
                    if alert_callback:
                        alert_title = f"{Config.STRATEGY_TAG} 🔴 触发止损卖出: {sig['name']}({sig['code']})"
                        alert_body = (
                            f"标的: {sig['name']} ({sig['code']})\n"
                            f"触发时间: {now_time_str}\n"
                            f"买入价: {sig['buy_price']} 元 | 止损触发价: {sig['exit_price']} 元\n"
                            f"净收益(扣{sig['friction_pct']}%): {sig['net_pnl_pct']:+.2f}%\n"
                            f"原因: {decision['reason']}"
                        )
                        alert_callback(alert_title, alert_body)

                elif action == "SELL_NOT_SEALED":
                    self._close_signal(
                        sig,
                        exit_price=decision["exit_price"],
                        exit_reason=decision["reason"],
                        exit_date=today_str,
                        exit_time_str=now_time_str,
                    )
                    closed_items.append(dict(sig))
                    changed = True
                    if alert_callback:
                        alert_title = f"{Config.STRATEGY_TAG} 🟡 10:00未封板卖出: {sig['name']}({sig['code']})"
                        alert_body = (
                            f"标的: {sig['name']} ({sig['code']})\n"
                            f"判定时间: {now_time_str}\n"
                            f"买入价: {sig['buy_price']} 元 | 卖出价: {sig['exit_price']} 元\n"
                            f"净收益(扣{sig['friction_pct']}%): {sig['net_pnl_pct']:+.2f}%\n"
                            f"原因: {decision['reason']}"
                        )
                        alert_callback(alert_title, alert_body)

                elif action == "KEEP_SEALED":
                    sig["last_checked_date"] = today_str
                    sig["holding_days"] = int(sig.get("holding_days") or 1) + 1
                    sig["last_close"] = round(float(decision.get("limit_up") or decision["today_close"]), 2)
                    seals = list(sig.get("seal_dates") or [])
                    if today_str not in seals:
                        seals.append(today_str)
                    sig["seal_dates"] = seals
                    sig["outcome_desc"] = f"🔥 {today_str} 10:00 已封涨停，继续持仓第 {sig['holding_days']} 天"
                    sealed_items.append(dict(sig))
                    changed = True
                    if alert_callback:
                        alert_title = f"{Config.STRATEGY_TAG} 🔥 10:00封板留仓: {sig['name']}({sig['code']})"
                        alert_body = (
                            f"标的: {sig['name']} ({sig['code']})\n"
                            f"封板价格: {sig['last_close']} 元 | 持仓第 {sig['holding_days']} 天\n"
                            f"说明: 下一交易日早盘将继续以高水位基准做止损守卫。"
                        )
                        alert_callback(alert_title, alert_body)

            if changed:
                self.save_signals(signals)

            if hhmm >= Config.SEAL_CHECK_TIME or now_bj >= deadline:
                break

            sleep_fn(Config.WATCH_POLL_SECONDS)

        return {
            "is_trading_day": True,
            "had_holdings": True,
            "closed_items": closed_items,
            "sealed_items": sealed_items,
            "message": f"早盘守卫结束：卖出/止损 {len(closed_items)} 只，10:00 封板继续持有 {len(sealed_items)} 只。",
        }

    def verify_pending_signals(self) -> Dict[str, Any]:
        """
        离线/兜底复盘补算：针对早于今日仍处于 HOLDING 状态的记录，
        按历史 5m K 线（09:30~10:00）与日线逐日滚动推演至今日或闭环平仓。
        """
        signals = self.load_signals()
        today_str = get_beijing_now().strftime("%Y-%m-%d")
        targets = [
            s for s in signals
            if s.get("status") == "HOLDING" and str(s.get("last_checked_date", "")) < today_str
        ]
        if not targets:
            return {"verified_count": 0, "message": "当前暂无需要补算的持仓信号。"}

        verified_count = 0
        for sig in targets:
            symbol = sig["symbol"]
            df_day = self.fetcher.get_kline_data(symbol, scale=240, datalen=30)
            df_5m = self.fetcher.get_kline_data(symbol, scale=5, datalen=260)
            if df_day is None or df_day.empty:
                continue

            df_day = df_day.copy()
            df_day["date"] = df_day["day"].astype(str).str.slice(0, 10)
            last_checked = str(sig.get("last_checked_date") or sig["signal_date"])

            # 取信号买入日收盘价作为第一天的基准前收
            sig_day_row = df_day[df_day["date"] == sig["signal_date"]]
            if not sig_day_row.empty:
                prev_close = float(sig_day_row.iloc[0]["close"])
            else:
                prev_close = float(sig.get("last_close") or sig["buy_price"])

            after_days = df_day[df_day["date"] > last_checked].sort_values("date")
            for _, d_row in after_days.iterrows():
                d_str = str(d_row["date"])
                # 若当前是盘中（且未到今日收盘）不把未完成日线当作终盘
                if d_str >= today_str and get_beijing_now().strftime("%H:%M") < "10:05":
                    break

                morning_bars: List[Dict[str, Any]] = []
                if df_5m is not None and not df_5m.empty and "day" in df_5m.columns:
                    day_str_col = df_5m["day"].astype(str)
                    sub = df_5m[
                        (day_str_col.str.slice(0, 10) == d_str)
                        & (day_str_col.str.slice(11, 16) <= Config.SEAL_CHECK_TIME)
                    ]
                    if not sub.empty:
                        morning_bars = sub[["open", "high", "low", "close"]].to_dict("records")

                if not morning_bars:
                    morning_bars = [{
                        "open": float(d_row["open"]),
                        "high": float(d_row["high"]),
                        "low": float(d_row["low"]),
                        "close": float(d_row["close"]),
                    }]

                res = simulate_5m_next_day(
                    symbol=symbol,
                    buy_price=float(sig["buy_price"]),
                    prev_close=prev_close,
                    morning_5m_bars=morning_bars,
                    day_close=float(d_row["close"]),
                    holding_days=int(sig.get("holding_days") or 1),
                    has_sealed_before=bool(sig.get("seal_dates")),
                    sl_pct=Config.HARD_STOP_LOSS,
                )
                if res["action"] in ("STOP_LOSS", "SELL_NOT_SEALED"):
                    self._close_signal(
                        sig,
                        exit_price=res["exit_price"],
                        exit_reason=res["reason"],
                        exit_date=d_str,
                        exit_time_str=f"{d_str} 10:00:00",
                    )
                    verified_count += 1
                    break

                # 封板继续顺延
                sig["last_checked_date"] = d_str
                sig["holding_days"] = int(sig.get("holding_days") or 1) + 1
                prev_close = float(res["next_prev_close"])
                sig["last_close"] = round(prev_close, 2)
                seals = list(sig.get("seal_dates") or [])
                if d_str not in seals:
                    seals.append(d_str)
                sig["seal_dates"] = seals
                sig["outcome_desc"] = f"🔥 {d_str} 10:00 已封涨停，继续持仓第 {sig['holding_days']} 天"
                verified_count += 1

        if verified_count > 0:
            self.save_signals(signals)

        return {
            "verified_count": verified_count,
            "message": f"离线补算完成，更新 {verified_count} 次信号状态。",
        }

    def get_performance_summary(self) -> Dict[str, Any]:
        """汇总闭环交易战绩（基于 INITIAL_CAPITAL 本金与单笔 <= MAX_ORDER_AMOUNT 真实金额核算）"""
        signals = self.load_signals()
        closed = [s for s in signals if s.get("status") == "CLOSED"]
        holding = [s for s in signals if s.get("status") == "HOLDING"]

        friction = Config.FRICTION_COST
        target_samples = Config.TARGET_SAMPLES
        init_cap = Config.INITIAL_CAPITAL
        max_order = Config.MAX_ORDER_AMOUNT

        net_wins: List[float] = []
        net_losses: List[float] = []
        total_raw_pnl_rmb = 0.0
        total_net_pnl_rmb = 0.0

        for s in closed:
            buy_p = float(s.get("buy_price") or 0.0)
            exit_p = float(s.get("exit_price") or 0.0)
            if s.get("raw_pnl_pct") is not None:
                raw_ratio = float(s["raw_pnl_pct"]) / 100.0
            elif buy_p > 0 and exit_p > 0:
                raw_ratio = (exit_p - buy_p) / buy_p
            else:
                raw_ratio = 0.0

            net_ratio = raw_ratio - friction
            order_amt = float(s.get("order_amount") or 0.0)
            if order_amt <= 0 and buy_p > 0:
                lots = int(max_order // (buy_p * 100.0))
                order_amt = round(lots * 100 * buy_p, 2)
            order_amt = min(order_amt, max_order)

            total_raw_pnl_rmb += order_amt * raw_ratio
            total_net_pnl_rmb += order_amt * net_ratio

            if net_ratio > 0:
                net_wins.append(net_ratio * 100.0)
            elif net_ratio < 0:
                net_losses.append(abs(net_ratio * 100.0))

        raw_cap = round(init_cap + total_raw_pnl_rmb, 2)
        net_cap = round(init_cap + total_net_pnl_rmb, 2)

        cnt = len(closed)
        net_win_rate = round(len(net_wins) / cnt * 100.0, 1) if cnt > 0 else 0.0
        avg_net_win = round(sum(net_wins) / len(net_wins), 2) if net_wins else 0.0
        avg_net_loss = round(sum(net_losses) / len(net_losses), 2) if net_losses else 0.0
        pl_ratio = round(avg_net_win / avg_net_loss, 2) if avg_net_loss > 0 else (999.0 if net_wins else 0.0)

        return {
            "total_signals": len(signals),
            "closed_count": cnt,
            "holding_count": len(holding),
            "target_samples": target_samples,
            "progress_pct": round(cnt / target_samples * 100.0, 1) if target_samples > 0 else 0.0,
            "friction_pct": round(friction * 100.0, 2),
            "initial_capital": init_cap,
            "max_order_amount": max_order,
            "net_win_count": len(net_wins),
            "net_loss_count": len(net_losses),
            "net_win_rate": net_win_rate,
            "avg_net_win": avg_net_win,
            "avg_net_loss": avg_net_loss,
            "net_profit_loss_ratio": pl_ratio,
            "raw_capital": raw_cap,
            "net_capital": net_cap,
            "raw_return_pct": round((raw_cap - init_cap) / init_cap * 100.0, 2) if init_cap > 0 else 0.0,
            "net_return_pct": round((net_cap - init_cap) / init_cap * 100.0, 2) if init_cap > 0 else 0.0,
        }
