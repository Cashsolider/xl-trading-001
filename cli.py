"""
xl-trading-001 - 命令行主入口 (cli.py)
支持：
- --scan         : 14:30 三条件全市场尾盘选股并存档推送
- --watch        : 09:28~10:00 早盘云端盯盘守卫（触发 -3% 止损预警 / 10:00 封板判决）
- --verify       : 离线/盘后基于 5m K 线补算遗留持仓
- --history      : 查看当前账本记录与净值统计
- --test-notify  : 测试 Email / Telegram 推送通道
"""
import argparse
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

project_root = os.path.dirname(os.path.abspath(__file__))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config
from core.notifier import Notifier
from core.strategy import TailStrategyEngine
from core.verifier import SignalVerifier


def run_scan_flow(
    top_n: int,
    auto_save: bool = True,
    check_trading_day: bool = True,
    confirm_minutes: int = Config.BUY_CONFIRM_MINUTES,
) -> None:
    """执行 14:50 尾盘扫盘流程（含买入延迟确认）"""
    engine = TailStrategyEngine()
    verifier = engine.verifier
    notifier = Notifier()

    # 扫盘前先检查并补算遗留的历史持仓，保证账本统计口径完整
    verifier.verify_pending_signals()

    res = engine.run_strategy(
        top_n=top_n,
        auto_save=auto_save,
        check_trading_day=check_trading_day,
        confirm_minutes=confirm_minutes,
    )
    print(f"[SCAN] {res['message']} (耗时 {res['elapsed']}s)")

    if not res["is_trading_day"]:
        return

    picks = res["picks"]
    for idx, p in enumerate(picks, 1):
        print(
            f"  [{idx}] {p['name']}({p['code']}) | 现价 {p['price']} 元 ({p['pct_chg']:+.2f}%) | "
            f"换手 {p['turnover']}% | 总市值 {p['total_mv_yi']} 亿 | 成交额 {p['amount_yi']} 亿"
        )

    stats = verifier.get_performance_summary()
    title, msg = notifier.build_scan_message(res, stats)
    notifier.send_all(title, msg)


def run_watch_flow() -> None:
    """执行早盘 09:28~10:00 云端盯盘守卫流程"""
    verifier = SignalVerifier()
    notifier = Notifier()

    res = verifier.run_morning_watch(alert_callback=notifier.send_all)
    print(f"[WATCH] {res['message']}")

    if not res["is_trading_day"] or not res["had_holdings"]:
        return

    # 如有在 10:00 之前未轮询完或历史遗留，再尝试补算一次
    verifier.verify_pending_signals()

    if res["closed_items"] or res["sealed_items"]:
        stats = verifier.get_performance_summary()
        title, msg = notifier.build_watch_summary_message(res, stats)
        notifier.send_all(title, msg)


def run_verify_flow() -> None:
    """执行离线 5m K 线补算复盘"""
    verifier = SignalVerifier()
    res = verifier.verify_pending_signals()
    stats = verifier.get_performance_summary()
    print(f"[VERIFY] {res['message']}")
    print(Notifier.format_stats_block(stats))


def run_history_flow() -> None:
    """打印当前持仓与历史闭环交割账本"""
    verifier = SignalVerifier()
    signals = verifier.load_signals()
    stats = verifier.get_performance_summary()

    print(f"=== {Config.STRATEGY_NAME} 交易账本 (共 {len(signals)} 条) ===")
    print(Notifier.format_stats_block(stats))
    print("-" * 60)
    for s in reversed(signals[-15:]):
        print(
            f"[{s['signal_date']}] {s['name']}({s['code']}) | 状态: {s['status']} | "
            f"买价: {s['buy_price']} | 换手: {s['turnover']}% | 总市值: {s['total_mv_yi']}亿"
        )
        print(f"   └ {s.get('outcome_desc', '')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="xl-trading-001 极简三条件尾盘策略")
    parser.add_argument("--scan", action="store_true", help="执行 14:30 尾盘三条件选股并存档")
    parser.add_argument("--watch", action="store_true", help="执行 09:28~10:00 早盘云端守卫")
    parser.add_argument("--verify", action="store_true", help="基于 5m K 线离线补算遗留持仓")
    parser.add_argument("--history", action="store_true", help="查看模拟账本记录与净值统计")
    parser.add_argument("--test-notify", action="store_true", help="测试 Email / Telegram 推送")
    parser.add_argument("--top", type=int, default=Config.MAX_TOP_PICKS, help=f"入选标的数量 (默认 {Config.MAX_TOP_PICKS})")
    parser.add_argument("--force", action="store_true", help="忽略交易日检查强制扫描（仅调试使用，跳过延迟等待）")
    parser.add_argument("--no-wait", action="store_true", help="跳过买入 5 分钟延迟确认直接出结果")
    args = parser.parse_args()

    if args.test_notify:
        notifier = Notifier()
        title = f"{Config.STRATEGY_TAG} 🔔 推送通道测试"
        body = (
            f"{Config.STRATEGY_NAME} 推送通道测试成功！\n"
            f"选股条件: 总市值 {Config.MIN_TOTAL_MV_YI}~{Config.MAX_TOTAL_MV_YI} 亿 | "
            f"换手率 {Config.MIN_TURNOVER}~{Config.MAX_TURNOVER}% | 股价 {Config.MIN_PRICE}~{Config.MAX_PRICE} 元 | "
            f"涨幅 {Config.MIN_PCT_CHG}~{Config.MAX_PCT_CHG}%\n"
            f"风控配置: 成本 {Config.HARD_STOP_LOSS * 100:.1f}% 止损（开盘 {Config.OPEN_CRASH_STOP_LOSS * 100:.1f}% 熔断） | "
            f"10:00 未封板卖出 | 摩擦成本 {Config.FRICTION_COST * 100:.2f}%"
        )
        ok = notifier.send_all(title, body)
        if not ok:
            print("⚠️ 未开启或未正确配置任何推送通道 (EMAIL_* / TG_*)。")
        return

    if args.watch:
        run_watch_flow()
        return

    if args.verify:
        run_verify_flow()
        return

    if args.history:
        run_history_flow()
        return

    # 默认或 --scan 均执行尾盘扫盘
    confirm_mins = 0 if (args.force or args.no_wait) else Config.BUY_CONFIRM_MINUTES
    run_scan_flow(
        top_n=args.top,
        auto_save=not args.force,
        check_trading_day=not args.force,
        confirm_minutes=confirm_mins,
    )


if __name__ == "__main__":
    main()
