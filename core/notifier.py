"""
xl-trading-001 - 远程消息推送模块 (core/notifier.py)
支持 Email (SMTP) 与 Telegram Bot 推送，所有标题统一携带独立前缀 [XL-001]，
方便与现有 tail-trading-copt2 共用同一邮箱/TG 账号而互不混淆。
"""
import os
import smtplib
import sys
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any, Dict, List, Tuple

import requests

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config


class Notifier:
    def __init__(self) -> None:
        self.email_enable = Config.EMAIL_ENABLE
        self.tg_enable = Config.TG_ENABLE

    def send_telegram(self, title: str, text: str) -> bool:
        """通过 Telegram Bot 发送通知（纯文本格式避免标的特殊符号破坏 Markdown 解析）"""
        token = Config.TG_BOT_TOKEN.strip()
        chat_id = Config.TG_CHAT_ID.strip()
        proxy = Config.TG_PROXY.strip()

        if not token or not chat_id:
            return False

        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = {
            "chat_id": chat_id,
            "text": f"{title}\n\n{text}",
        }
        proxies = {"http": proxy, "https": proxy} if proxy else None

        try:
            resp = requests.post(url, json=payload, proxies=proxies, timeout=10)
            if resp.status_code == 200:
                print(f"[{title}] Telegram 推送成功！")
                return True
            print(f"Telegram 推送失败: HTTP {resp.status_code} - {resp.text}")
            return False
        except requests.RequestException as exc:
            print(f"Telegram 推送异常: {exc}")
            return False

    def send_email(self, title: str, content: str) -> bool:
        """通过 SMTP 发送 HTML 邮件（支持逗号/分号分隔多收件人）"""
        smtp_host = Config.EMAIL_SMTP_HOST.strip()
        smtp_port = Config.EMAIL_SMTP_PORT
        sender = Config.EMAIL_SENDER.strip()
        auth_code = Config.EMAIL_AUTH_CODE.strip()
        receiver_raw = Config.EMAIL_RECEIVER.strip()

        receivers = [
            addr.strip()
            for addr in receiver_raw.replace(";", ",").replace("；", ",").replace("，", ",").split(",")
            if addr.strip()
        ]
        if not (smtp_host and sender and auth_code and receivers):
            return False

        message = MIMEMultipart()
        message["From"] = Header(f"{Config.STRATEGY_NAME} <{sender}>", "utf-8")
        message["To"] = ", ".join(receivers)
        message["Subject"] = Header(title, "utf-8")

        html_content = f"""
        <html>
        <body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; line-height: 1.6; color: #1e293b; background: #f8fafc; padding: 20px;">
            <div style="max-width: 660px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 24px;">
                <h2 style="color: #0f172a; margin-top: 0; border-bottom: 2px solid #2563eb; padding-bottom: 8px;">{title}</h2>
                <div style="white-space: pre-wrap; font-size: 14px; background: #f1f5f9; padding: 16px; border-radius: 8px; border-left: 4px solid #2563eb;">
{content}
                </div>
                <p style="margin-top: 20px; font-size: 12px; color: #94a3b8; text-align: center;">
                    {Config.STRATEGY_NAME} · 市值{Config.MIN_TOTAL_MV_YI:g}-{Config.MAX_TOTAL_MV_YI:g}亿 / 换手{Config.MIN_TURNOVER:g}-{Config.MAX_TURNOVER:g}% / 股价{Config.MIN_PRICE:g}-{Config.MAX_PRICE:g}元 · 自动监控
                </p>
            </div>
        </body>
        </html>
        """
        message.attach(MIMEText(html_content, "html", "utf-8"))

        try:
            if smtp_port == 465:
                server = smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10)
            else:
                server = smtplib.SMTP(smtp_host, smtp_port, timeout=10)
                server.starttls()

            server.login(sender, auth_code)
            server.sendmail(sender, receivers, message.as_string())
            server.quit()
            print(f"[{title}] 邮件发送成功至 {', '.join(receivers)}！")
            return True
        except (smtplib.SMTPException, OSError) as exc:
            print(f"邮件发送失败: {exc}")
            return False

    def send_all(self, title: str, text: str) -> bool:
        """向所有已开启通道推送"""
        sent = False
        if self.email_enable and self.send_email(title, text):
            sent = True
        if self.tg_enable and self.send_telegram(title, text):
            sent = True
        return sent

    @staticmethod
    def build_scan_message(scan_res: Dict[str, Any], stats: Dict[str, Any]) -> Tuple[str, str]:
        """组装 14:30 选股通知正文"""
        picks: List[Dict[str, Any]] = scan_res.get("picks", [])
        total_matched = int(scan_res.get("total_matched") or 0)
        tag = Config.STRATEGY_TAG

        if not picks:
            title = f"{tag} ⚠️ 尾盘选股: 今日空仓观望"
            content = (
                f"{scan_res.get('message', '')}\n"
                f"当前选股阈值: 总市值 {Config.MIN_TOTAL_MV_YI}~{Config.MAX_TOTAL_MV_YI} 亿 | "
                f"换手率 {Config.MIN_TURNOVER}%~{Config.MAX_TURNOVER}% | "
                f"股价 {Config.MIN_PRICE}~{Config.MAX_PRICE} 元 | "
                f"涨幅 {Config.MIN_PCT_CHG}%~{Config.MAX_PCT_CHG}%"
            )
            return title, content

        names = " / ".join(f"{p['name']}({p['code']})" for p in picks)
        title = f"{tag} 🎯 尾盘精选 Top {len(picks)}: {names}"

        lines = [
            f"🎯 {Config.STRATEGY_NAME} · 尾盘选股结果 (全市场共命中 {total_matched} 只，按量价承接综合评分取 Top {len(picks)})",
            "═" * 38,
        ]
        for idx, p in enumerate(picks, 1):
            lines.append(f"【精选 {idx}】 {p['name']} ({p['code']})")
            lines.append(f"• 尾盘现价: {p['price']} 元 ({p['pct_chg']:+.2f}%) | 换手率: {p['turnover']}% | 综合分: {p.get('score', '-')}")
            lines.append(f"• 总市值: {p['total_mv_yi']} 亿 | 流通市值: {p['circ_mv_yi']} 亿 | 成交额: {p['amount_yi']} 亿")
            lines.append(
                f"• 买入建议: {p['suggested_buy']} 元 × {p.get('suggested_shares', 0)} 股 = "
                f"{p.get('order_amount', 0):.2f} 元 (单笔上限 {Config.MAX_ORDER_AMOUNT:g} 元)"
            )
            lines.append(
                f"• 纪律参考: 09:35 后跌破成本 {Config.HARD_STOP_LOSS*100:.1f}% 止损（开盘 {Config.OPEN_CRASH_STOP_LOSS*100:.1f}% 熔断）；10:00 前不封涨停即卖"
            )
            lines.append("─" * 38)

        lines.append(Notifier.format_stats_block(stats))
        return title, "\n".join(lines)

    @staticmethod
    def build_watch_summary_message(watch_res: Dict[str, Any], stats: Dict[str, Any]) -> Tuple[str, str]:
        """组装 10:00 早盘守卫结束战报"""
        closed_items = watch_res.get("closed_items", [])
        sealed_items = watch_res.get("sealed_items", [])
        tag = Config.STRATEGY_TAG
        title = f"{tag} 📊 早盘 10:00 守卫战报 (平仓 {len(closed_items)} / 封板留仓 {len(sealed_items)})"

        lines = [
            f"📊 {Config.STRATEGY_NAME} · 早盘 09:30~10:00 守卫总结",
            "═" * 38,
        ]
        for s in closed_items:
            lines.append(f"• {s['name']}({s['code']}): {s['outcome_desc']}")
        for s in sealed_items:
            lines.append(f"• {s['name']}({s['code']}): {s['outcome_desc']}")

        lines.append("─" * 38)
        lines.append(Notifier.format_stats_block(stats))
        return title, "\n".join(lines)

    @staticmethod
    def format_stats_block(stats: Dict[str, Any]) -> str:
        """格式化账本收益与摩擦成本统计块"""
        cnt = stats.get("closed_count", 0)
        holding_cnt = stats.get("holding_count", 0)
        friction_pct = stats.get("friction_pct", 0.3)
        init_cap = stats.get("initial_capital", Config.INITIAL_CAPITAL)
        max_order = stats.get("max_order_amount", Config.MAX_ORDER_AMOUNT)
        if cnt == 0:
            return (
                f"📈 模拟账本统计 (本金 {init_cap:,.0f} 元 | 单笔≤{max_order:,.0f} 元): "
                f"已闭环 0 笔 | 当前持仓 {holding_cnt} 笔 | 摩擦成本 {friction_pct}%"
            )
        return (
            f"📈 模拟账本统计 (扣 {friction_pct}% 双边摩擦成本):\n"
            f"• 已闭环 {cnt} 笔 (当前持仓 {holding_cnt} 笔)\n"
            f"• 净胜率: {stats['net_win_rate']}% ({stats['net_win_count']}胜 / {stats['net_loss_count']}负)\n"
            f"• 净盈亏比: {stats['net_profit_loss_ratio']} (均赢 +{stats['avg_net_win']}% vs 均亏 -{stats['avg_net_loss']}%)\n"
            f"• 模拟净值 ({init_cap:,.0f} 元起 | 单笔≤{max_order:,.0f}元): {stats['net_capital']} 元 (净收益 {stats['net_return_pct']:+}% | 无摩擦 {stats['raw_capital']} 元)"
        )
