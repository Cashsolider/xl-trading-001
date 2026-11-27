"""
xl-trading-001 核心单元测试：
1. 三大核心条件过滤（总市值 50~220亿、换手 3%~19%、股价 4~18元）、ST/北交所/封死涨停剔除、换手率降序 Top 3
2. 早盘盯盘判决（开盘跳空破前收 -3%、盘中破 -3%、10:00 未封板卖出、10:00 封死涨停继续持有）
3. 跨日连板后，次日严格以「前一日收盘价」为基准重算 -3% 止损线，并校验摩擦成本扣除
4. 空账本兼容性与 5m K 线离线补算流程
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


def test_filter_and_rank_three_conditions() -> None:
    """验证 3 条件精确过滤、封板剔除与按换手率降序取 Top 3"""
    raw_rows = [
        {"symbol": "sz000001", "name": "达标高换手", "price": 10.0, "turnover": 18.5, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sh600010", "name": "达标中换手", "price": 8.0, "turnover": 12.0, "total_mv_yi": 80.0, "amount": 3e8},
        {"symbol": "sz300100", "name": "达标创业板", "price": 15.0, "turnover": 9.0, "total_mv_yi": 150.0, "amount": 4e8},
        {"symbol": "sh688100", "name": "达标第4名", "price": 17.5, "turnover": 4.5, "total_mv_yi": 210.0, "amount": 2e8},
        {"symbol": "sz000002", "name": "市值过大", "price": 10.0, "turnover": 16.0, "total_mv_yi": 230.0, "amount": 5e8},
        {"symbol": "sz000003", "name": "换手过高", "price": 10.0, "turnover": 19.5, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000004", "name": "股价过低", "price": 3.99, "turnover": 15.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000005", "name": "ST风险股", "name": "*ST测试", "price": 6.0, "turnover": 15.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "bj830001", "name": "北交所股", "price": 10.0, "turnover": 15.0, "total_mv_yi": 100.0, "amount": 5e8},
        {"symbol": "sz000006", "name": "封死涨停买不进", "price": 11.0, "turnover": 18.9, "total_mv_yi": 100.0, "amount": 5e8},
    ]
    quotes = {
        "sz000001": {"name": "达标高换手", "price": 10.0, "pre_close": 9.8, "turnover": 18.5, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.78, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sh600010": {"name": "达标中换手", "price": 8.0, "pre_close": 7.9, "turnover": 12.0, "total_mv_yi": 80.0, "amount": 3e8, "limit_up": 8.69, "bid1_price": 8.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz300100": {"name": "达标创业板", "price": 15.0, "pre_close": 14.5, "turnover": 9.0, "total_mv_yi": 150.0, "amount": 4e8, "limit_up": 17.40, "bid1_price": 15.0, "bid1_vol": 100, "ask1_vol": 50},
        "sh688100": {"name": "达标第4名", "price": 17.5, "pre_close": 17.0, "turnover": 4.5, "total_mv_yi": 210.0, "amount": 2e8, "limit_up": 20.40, "bid1_price": 17.5, "bid1_vol": 100, "ask1_vol": 50},
        "sz000002": {"name": "市值过大", "price": 10.0, "pre_close": 9.8, "turnover": 16.0, "total_mv_yi": 230.0, "amount": 5e8, "limit_up": 10.78, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz000003": {"name": "换手过高", "price": 10.0, "pre_close": 9.8, "turnover": 19.5, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 10.78, "bid1_price": 10.0, "bid1_vol": 100, "ask1_vol": 50},
        "sz000004": {"name": "股价过低", "price": 3.99, "pre_close": 3.9, "turnover": 15.0, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 4.29, "bid1_price": 3.99, "bid1_vol": 100, "ask1_vol": 50},
        "sz000006": {"name": "封死涨停买不进", "price": 11.0, "pre_close": 10.0, "turnover": 18.9, "total_mv_yi": 100.0, "amount": 5e8, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 50000, "ask1_vol": 0},
    }

    picks = filter_and_rank_candidates(raw_rows, quotes, top_n=3)
    assert [p["symbol"] for p in picks] == ["sz000001", "sh600010", "sz300100"]


def test_seal_and_stop_loss_decisions() -> None:
    """验证 10:00 封板留仓、不封板卖出及前收 -3% 止损逻辑"""
    sig = {"symbol": "sz000001", "buy_price": 10.0, "last_close": 10.0}

    # 1. 09:35 盘中跌破前收 10.00 的 -3% (9.70)
    res_sl = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 9.95, "price": 9.68, "low": 9.68, "pre_close": 10.0, "limit_up": 11.0, "bid1_price": 9.68, "bid1_vol": 100, "ask1_vol": 10},
        now_hhmm="09:35",
        today_str="2026-11-27",
    )
    assert res_sl["action"] == "STOP_LOSS"
    assert res_sl["exit_price"] == 9.68

    # 2. 10:00 未封涨停（哪怕股价 10.99 但卖一还有挂单或未达涨停价）
    res_sell = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 10.2, "price": 10.85, "low": 10.1, "pre_close": 10.0, "limit_up": 11.0, "bid1_price": 10.84, "bid1_vol": 100, "ask1_vol": 20},
        now_hhmm="10:00",
        today_str="2026-11-27",
    )
    assert res_sell["action"] == "SELL_NOT_SEALED"
    assert res_sell["exit_price"] == 10.85

    # 3. 10:00 封死涨停
    res_seal = evaluate_tick_for_holding(
        sig,
        {"symbol": "sz000001", "open": 10.5, "price": 11.0, "low": 10.4, "pre_close": 10.0, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 80000, "ask1_vol": 0},
        now_hhmm="10:00",
        today_str="2026-11-27",
    )
    assert res_seal["action"] == "KEEP_SEALED"
    assert is_limit_up_sealed({"symbol": "sz000001", "price": 11.0, "limit_up": 11.0, "bid1_price": 11.0, "bid1_vol": 100, "ask1_vol": 0})


def test_multi_day_seal_prev_close_stop_loss_and_friction(tmp_path) -> None:
    """验证连板第 3 天严格按「前一日收盘价」-3% 止损，并正确扣除 FRICTION_COST"""
    signal_file = str(tmp_path / "signal_history.json")
    verifier = SignalVerifier(signal_file=signal_file)

    # 空账本统计验证
    empty_stats = verifier.get_performance_summary()
    assert empty_stats["closed_count"] == 0
    assert empty_stats["net_capital"] == 10000.0

    # 写入一笔首日 10.00 买入，第2天封涨停收 11.00，第3天以 pre_close=11.00 为基准触发 -3% (10.67) 止损
    with open(signal_file, "w", encoding="utf-8") as f:
        json.dump([{
            "id": "2026-11-25_sz000001",
            "strategy_name": "xl-trading-001",
            "rank": 1,
            "signal_date": "2026-11-25",
            "signal_time": "2026-11-25 14:30:00",
            "symbol": "sz000001",
            "code": "000001",
            "name": "测试连板",
            "buy_price": 10.0,
            "total_mv_yi": 100.0,
            "turnover": 12.0,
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
            # 第3天 pre_close=11.00，止损线 = 11.00 * 0.97 = 10.67
            return {
                "sz000001": {
                    "symbol": "sz000001",
                    "open": 10.80,
                    "price": 10.65,
                    "low": 10.65,
                    "pre_close": 11.00,
                    "limit_up": 12.10,
                    "bid1_price": 10.64,
                    "bid1_vol": 100,
                    "ask1_vol": 50,
                    "date": "2026-11-27",
                }
            }

    verifier.fetcher = MockFetcher()
    alerts = []
    res = verifier.run_morning_watch(
        alert_callback=lambda t, b: alerts.append((t, b)),
        now_fn=lambda: datetime.datetime(2026, 11, 27, 9, 35, 0),
        sleep_fn=lambda _: None,
    )

    assert len(res["closed_items"]) == 1
    assert len(alerts) == 1
    closed = res["closed_items"][0]
    assert closed["exit_price"] == 10.65
    # 毛收益 (10.65 - 10.0) / 10.0 = +6.50%，扣 0.30% 摩擦成本后净收益 = +6.20%
    assert closed["raw_pnl_pct"] == 6.5
    assert closed["net_pnl_pct"] == round(6.5 - Config.FRICTION_COST * 100.0, 2)

    stats = verifier.get_performance_summary()
    assert stats["closed_count"] == 1
    assert stats["net_win_count"] == 1


def test_simulate_5m_next_day_paths() -> None:
    """验证 5m 离线补算逻辑"""
    bars_seal = [
        {"open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5},
        {"open": 10.5, "high": 11.0, "low": 10.5, "close": 11.0},
    ]
    r1 = simulate_5m_next_day("sz000001", prev_close=10.0, morning_5m_bars=bars_seal, day_close=11.0)
    assert r1["action"] == "KEEP_SEALED"
    assert r1["next_prev_close"] == 11.0

    bars_sl = [
        {"open": 9.9, "high": 9.95, "low": 9.65, "close": 9.7},
    ]
    r2 = simulate_5m_next_day("sz000001", prev_close=10.0, morning_5m_bars=bars_sl, day_close=9.6)
    assert r2["action"] == "STOP_LOSS"
    assert r2["exit_price"] == 9.7
