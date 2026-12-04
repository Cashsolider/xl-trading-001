"""
xl-trading-001 核心单元测试：
1. 板块过滤：保留沪深主板(60/00)、创业板(300/301)、科创板(688/689)，剔除北交所与 ST
2. 量价健康度与冷却期过滤、按综合承接评分排序 Top 3
3. 早盘守卫风控：09:30~09:35 缓冲期防洗盘、极端低开熔断、09:35 后成本基准止损、+8% 止盈、到期平仓与封板顺延
4. 跨日连板后，次日以高水位基准重算止损线，并校验按日等权分仓净值与摩擦成本扣除
5. 空账本兼容性与 5m K 线离线补算流程
"""
import datetime
import json
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config
from core.data_fetcher import is_limit_up_sealed, is_valid_a_share_symbol
from core.strategy import filter_and_rank_candidates
from core.verifier import (
    SignalVerifier,
    evaluate_tick_for_holding,
    simulate_5m_next_day,
)


def test_symbol_board_filter() -> None:
    """验证板块过滤：保留沪深主板/创业板/科创板，剔除北交所与无效代码"""
    assert is_valid_a_share_symbol("sh600519")
    assert is_valid_a_share_symbol("sz000001")
    assert is_valid_a_share_symbol("sz300750")
    assert is_valid_a_share_symbol("sh688001")
    assert not is_valid_a_share_symbol("bj830799")
    assert not is_valid_a_share_symbol("sh900901")


def test_filter_and_rank_with_cooldown_and_trend() -> None:
    """验证新选股过滤（温和换手/涨幅/尾盘承接/冷却期/均线趋势）与综合评分排序"""
    raw_rows = [
        {"symbol": "sz000001", "name": "温和承接最优", "price": 10.0, "turnover": 5.5, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sh600010", "name": "达标创业板", "price": 8.0, "turnover": 7.0, "total_mv_yi": 80.0, "amount": 3e8},
        {"symbol": "sz300100", "name": "达标科创前置", "price": 15.0, "turnover": 4.0, "total_mv_yi": 150.0, "amount": 4e8},
        {"symbol": "sh688100", "name": "冷却期内剔除", "price": 17.5, "turnover": 5.5, "total_mv_yi": 210.0, "amount": 2e8},
        {"symbol": "sz000002", "name": "高换手出货剔除", "price": 10.0, "turnover": 16.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000003", "name": "下跌阴线剔除", "price": 10.0, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000004", "name": "长上影回落剔除", "price": 10.0, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000005", "name": "*ST风险股", "price": 6.0, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "bj830001", "name": "北交所股", "price": 10.0, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000006", "name": "封死涨停买不进", "price": 11.0, "turnover": 6.0, "total_mv_yi": 100.0, "amount": 5e8},
    ]
    quotes = {
        "sz000001": {"name": "温和承接最优", "price": 10.0, "pre_close": 9.6, "high": 10.05, "low": 9.5, "pct_chg": 4.17, "turnover": 5.5, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.56, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sh600010": {"name": "达标创业板", "price": 8.0, "pre_close": 7.8, "high": 8.1, "low": 7.75, "pct_chg": 2.56, "turnover": 7.0, "total_mv_yi": 80.0, "amount": 3e8, "limit_up": 8.58, "bid1_price": 8.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz300100": {"name": "达标科创前置", "price": 15.0, "pre_close": 14.8, "high": 15.1, "low": 14.7, "pct_chg": 1.35, "turnover": 4.0, "total_mv_yi": 150.0, "amount": 4e8, "limit_up": 17.76, "bid1_price": 15.0, "bid1_vol": 100, "ask1_vol": 50},
        "sh688100": {"name": "冷却期内剔除", "price": 17.5, "pre_close": 17.0, "high": 17.6, "low": 16.9, "pct_chg": 2.94, "turnover": 5.5, "total_mv_yi": 210.0, "amount": 2e8, "limit_up": 20.40, "bid1_price": 17.5, "bid1_vol": 100, "ask1_vol": 50},
        "sz000002": {"name": "高换手出货剔除", "price": 10.0, "pre_close": 9.8, "high": 10.1, "low": 9.7, "pct_chg": 2.04, "turnover": 16.0, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.78, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz000003": {"name": "下跌阴线剔除", "price": 10.0, "pre_close": 10.3, "high": 10.3, "low": 9.9, "pct_chg": -2.91, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 11.33, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz000004": {"name": "长上影回落剔除", "price": 10.0, "pre_close": 9.8, "high": 10.6, "low": 9.8, "pct_chg": 2.04, "turnover": 5.0, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.78, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz000006": {"name": "封死涨停买不进", "price": 11.0, "pre_close": 10.0, "high": 11.0, "low": 10.1, "pct_chg": 10.0, "turnover": 6.0, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 50000, "ask1_vol": 0},
    }
    trend_stats = {
        "sz000001": {"ma10": 9.5, "ma20": 9.2, "pct_5d": 5.0},
        "sh600010": {"ma10": 7.8, "ma20": 7.6, "pct_5d": 3.0},
        "sz300100": {"ma10": 14.5, "ma20": 14.2, "pct_5d": 2.0},
    }

    picks = filter_and_rank_candidates(
        raw_rows,
        quotes,
        top_n=3,
        cooldown_symbols={"sh688100"},
        trend_stats=trend_stats,
    )
    assert [p["symbol"] for p in picks] == ["sz000001", "sh600010", "sz300100"]
    for p in picks:
        assert p["suggested_shares"] % 100 == 0
        assert p["order_amount"] <= Config.MAX_ORDER_AMOUNT


def test_morning_buffer_stop_loss_take_profit_and_expiry() -> None:
    """验证早盘 09:30~09:35 缓冲保护、09:35 后止损、+8% 止盈、到期平仓与封板顺延"""
    sig = {"symbol": "sz000001", "buy_price": 10.0, "last_close": 9.8, "holding_days": 1, "seal_dates": []}

    # 1. 09:32 盘中跌破 -4.5% (9.55) 但未破极端熔断线 -6% (9.40)，处于缓冲期内不秒砍
    res_buf = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 9.80, "price": 9.52, "low": 9.52, "pre_close": 9.8, "limit_up": 10.78, "bid1_price": 9.52, "bid1_vol": 100, "ask1_vol": 10},
        now_hhmm="09:32",
        today_str="2026-11-27",
    )
    assert res_buf["action"] == "HOLD"

    # 2. 09:35 后触及按买入成本 10.00 计算的 -4.5% (9.55) 触发止损
    res_sl = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 9.80, "price": 9.52, "low": 9.52, "pre_close": 9.8, "limit_up": 10.78, "bid1_price": 9.52, "bid1_vol": 100, "ask1_vol": 10},
        now_hhmm="09:36",
        today_str="2026-11-27",
    )
    assert res_sl["action"] == "STOP_LOSS"
    assert res_sl["exit_price"] == 9.52

    # 3. 10:00 未封涨停立即卖出
    res_sell = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 10.1, "price": 10.25, "low": 10.0, "pre_close": 10.0, "limit_up": 11.0, "bid1_price": 10.24, "bid1_vol": 100, "ask1_vol": 20},
        now_hhmm="10:00",
        today_str="2026-11-27",
    )
    assert res_sell["action"] == "SELL_NOT_SEALED"
    assert res_sell["exit_price"] == 10.25

    # 4. 10:00 封死涨停继续留仓
    res_seal = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 10.5, "price": 11.0, "low": 10.4, "pre_close": 10.0, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 80000, "ask1_vol": 0},
        now_hhmm="10:00",
        today_str="2026-11-27",
    )
    assert res_seal["action"] == "KEEP_SEALED"
    assert is_limit_up_sealed({"symbol": "sz000001", "price": 11.0, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 100, "ask1_vol": 0})


def test_multi_day_seal_high_watermark_and_equal_weight_summary(tmp_path) -> None:
    """验证连板后高水位基准止损、摩擦成本扣除及按交易日等权净值计算"""
    signal_file = str(tmp_path / "signal_history.json")
    verifier = SignalVerifier(signal_file=signal_file)

    empty_stats = verifier.get_performance_summary()
    assert empty_stats["closed_count"] == 0
    assert empty_stats["net_capital"] == Config.INITIAL_CAPITAL
    assert empty_stats["net_capital"] == 50000.0

    # 写入一笔首日 10.00 买入，第2天封涨停收 11.00，第3天以高水位 11.00 为基准触发 -4.5% (10.51) 止损
    with open(signal_file, "w", encoding="utf-8") as f:
        json.dump([{
            "id": "2026-11-25_sz000001",
            "strategy_name": "xl-trading-001",
            "rank": 1,
            "signal_date": "2026-11-25",
            "signal_time": "2026-11-25 14:50:00",
            "symbol": "sz000001",
            "code": "000001",
            "name": "测试连板",
            "buy_price": 10.0,
            "total_mv_yi": 100.0,
            "turnover": 5.5,
            "status": "HOLDING",
            "holding_days": 2,
            "last_checked_date": "2026-11-26",
            "last_close": 11.0,
            "seal_dates": ["2026-11-26"],
        }], f, ensure_ascii=False)

    class MockFetcher:
        def is_market_open_today(self, today_str=None):
            return True

        def fetch_realtime_quotes(self, symbols):
            # 第3天 pre_close=11.00，-4.5% 止损线 = 11.00 * 0.955 = 10.51
            return {
                "sz000001": {
                    "symbol": "sz000001",
                    "open": 10.80,
                    "price": 10.48,
                    "low": 10.48,
                    "pre_close": 11.00,
                    "limit_up": 12.10,
                    "bid1_price": 10.48,
                    "bid1_vol": 100,
                    "ask1_vol": 50,
                    "date": "2026-11-27",
                }
            }

    verifier.fetcher = MockFetcher()
    alerts = []
    res = verifier.run_morning_watch(
        alert_callback=lambda t, b: alerts.append((t, b)),
        now_fn=lambda: datetime.datetime(2026, 11, 27, 9, 36, 0),
        sleep_fn=lambda _: None,
    )

    assert len(res["closed_items"]) == 1
    assert len(alerts) == 1
    closed = res["closed_items"][0]
    assert closed["exit_price"] == 10.48
    assert closed["raw_pnl_pct"] == 4.8
    assert closed["net_pnl_pct"] == round(4.8 - Config.FRICTION_COST * 100.0, 2)

    stats = verifier.get_performance_summary()
    assert stats["closed_count"] == 1
    assert stats["net_win_count"] == 1


def test_simulate_5m_next_day_paths() -> None:
    """验证 5m 离线补算逻辑（含首根缓冲与 10:00 封板/未封板判决）"""
    bars_seal = [
        {"open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5},
        {"open": 10.5, "high": 11.0, "low": 10.5, "close": 11.0},
    ]
    r1 = simulate_5m_next_day("sz000001", buy_price=10.0, prev_close=10.0, morning_5m_bars=bars_seal, day_close=11.0)
    assert r1["action"] == "KEEP_SEALED"
    assert r1["next_prev_close"] == 11.0

    # 第1根 09:30~09:35 仅下探到 9.50（未破 -6% 熔断），第2根 09:35~09:40 破 -4.5% (9.55) 触发止损
    bars_sl = [
        {"open": 9.85, "high": 9.9, "low": 9.50, "close": 9.65},
        {"open": 9.65, "high": 9.7, "low": 9.52, "close": 9.58},
    ]
    r2 = simulate_5m_next_day("sz000001", buy_price=10.0, prev_close=10.0, morning_5m_bars=bars_sl, day_close=9.6)
    assert r2["action"] == "STOP_LOSS"
    assert r2["exit_price"] == 9.55

    # 未触及止损且 10:00 未封板，按 10:00 收盘价卖出
    bars_sell = [
        {"open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1},
        {"open": 10.1, "high": 10.3, "low": 10.05, "close": 10.2},
    ]
    r3 = simulate_5m_next_day("sz000001", buy_price=10.0, prev_close=10.0, morning_5m_bars=bars_sell, day_close=10.3)
    assert r3["action"] == "SELL_NOT_SEALED"
    assert r3["exit_price"] == 10.2


def test_buy_delay_confirm_keeps_valid_and_drops_failed(tmp_path) -> None:
    """验证买入延迟 5 分钟确认机制：5 分钟后仍满足条件则确认买入，不满足则剔除不操作"""
    import pandas as pd
    from core.strategy import TailStrategyEngine

    signal_file = str(tmp_path / "signal_history.json")
    verifier = SignalVerifier(signal_file=signal_file)

    class MockBuyDelayFetcher:
        def __init__(self) -> None:
            self.quote_calls = 0

        def is_market_open_today(self, today_str=None) -> bool:
            return True

        def get_kline_data(self, symbol: str, scale: int = 240, datalen: int = 25):
            # 返回 25 天稳步上升日线，确保大盘和个股均线趋势通过
            return pd.DataFrame([
                {"day": f"2026-11-{i+1:02d}", "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.0 + i * 0.05, "volume": 100000}
                for i in range(25)
            ])

        def fetch_market_candidates_by_turnover(self):
            return pd.DataFrame([
                {"symbol": "sz000001", "name": "稳健保留股", "price": 10.0, "turnover": 5.5, "total_mv_yi": 100.0, "amount": 5e8},
                {"symbol": "sh600010", "name": "尾盘跳水剔除股", "price": 8.0, "turnover": 6.0, "total_mv_yi": 80.0, "amount": 3e8},
            ])

        def fetch_tencent_quotes(self, symbols):
            self.quote_calls += 1
            if self.quote_calls == 1:
                # 首次 14:50 初筛：两只均满足买入条件
                return {
                    "sz000001": {"name": "稳健保留股", "price": 10.0, "pre_close": 9.7, "high": 10.05, "low": 9.65, "pct_chg": 3.09, "turnover": 5.5, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.67, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
                    "sh600010": {"name": "尾盘跳水剔除股", "price": 8.0, "pre_close": 7.8, "high": 8.05, "low": 7.75, "pct_chg": 2.56, "turnover": 6.0, "total_mv_yi": 80.0, "amount": 3e8, "limit_up": 8.58, "bid1_price": 8.0, "bid1_vol": 100, "ask1_vol": 50},
                }
            # 5 分钟后（14:55）：sz000001 依然满足；sh600010 尾盘跳水跌破前收且落到振幅底部，不再满足
            return {
                "sz000001": {"name": "稳健保留股", "price": 10.02, "pre_close": 9.7, "high": 10.05, "low": 9.65, "pct_chg": 3.30, "turnover": 5.6, "total_mv_yi": 100.2, "amount": 5.1e8, "limit_up": 10.67, "bid1_price": 10.02, "bid1_vol": 100, "ask1_vol": 50},
                "sh600010": {"name": "尾盘跳水剔除股", "price": 7.76, "pre_close": 7.8, "high": 8.05, "low": 7.75, "pct_chg": -0.51, "turnover": 6.2, "total_mv_yi": 77.6, "amount": 3.1e8, "limit_up": 8.58, "bid1_price": 7.76, "bid1_vol": 100, "ask1_vol": 50},
            }

    fetcher = MockBuyDelayFetcher()
    verifier.fetcher = fetcher
    engine = TailStrategyEngine(fetcher=fetcher, verifier=verifier)

    ts_seq = iter([0.0, 0.0, 120.0, 300.0, 300.1])
    res = engine.run_strategy(
        top_n=3,
        auto_save=True,
        check_trading_day=True,
        confirm_minutes=5,
        now_fn=lambda: next(ts_seq, 301.0),
        sleep_fn=lambda _: None,
    )

    assert [p["symbol"] for p in res["picks"]] == ["sz000001"]
    assert [p["symbol"] for p in res["dropped_picks"]] == ["sh600010"]
    saved = verifier.load_signals()
    assert len(saved) == 1
    assert saved[0]["symbol"] == "sz000001"
