"""
xl-trading-001 - 全市场行情与盘口抓取模块 (core/data_fetcher.py)
采用「新浪 hs_a 换手率降序分页粗筛 + 腾讯 qt.gtimg.cn 批量盘口/总市值/涨停价精校」双源架构，
兼顾全市场扫描速度（<3 秒）与海外 GitHub Actions 节点连通稳定性。
"""
import datetime
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import pandas as pd
import requests

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from core.config import Config

logger = logging.getLogger("xl_data_fetcher")
BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))


def is_valid_a_share_symbol(symbol: str) -> bool:
    """
    判断是否为有效目标板块股票代码：
    仅保留沪深主板(sh600/601/603/605, sz000/001/002/003)、创业板(sz300/301)、科创板(sh688/689)，
    自动排除北交所(bj/4/8/92)及指数/B股。
    """
    sym = symbol.strip().lower()
    if len(sym) != 8:
        return False
    prefix = sym[:5]
    if sym.startswith("sh"):
        return prefix in ("sh600", "sh601", "sh603", "sh605", "sh688", "sh689")
    if sym.startswith("sz"):
        return prefix in ("sz000", "sz001", "sz002", "sz003", "sz300", "sz301")
    return False


def get_board_limit_ratio(symbol: str) -> float:
    """根据股票代码前缀返回正常涨跌幅限制比例（主板 10%，创业板/科创板 20%）"""
    sym = symbol.strip().lower()
    if sym.startswith(("sz300", "sz301", "sh688", "sh689")):
        return 0.20
    return 0.10


def calc_limit_up_price(pre_close: float, symbol: str) -> float:
    """按 A 股四舍五入规则推算涨停价（优先使用腾讯实时返回的官方涨停价）"""
    if pre_close <= 0:
        return 0.0
    ratio = get_board_limit_ratio(symbol)
    return round(pre_close * (1.0 + ratio) + 1e-8, 2)


def is_limit_up_sealed(quote: Dict[str, Any]) -> bool:
    """
    判断个股当前是否处于封死涨停状态：
    1. 现价 >= 涨停价（允许 0.01 元精度容差），且买一价 >= 涨停价，且卖一挂单量 == 0；
    2. 若缺少买一/卖一盘口，则退化为现价 >= 涨停价且买一量 > 0。
    """
    price = float(quote.get("price") or 0.0)
    limit_up = float(quote.get("limit_up") or 0.0)
    if limit_up <= 0:
        pre_close = float(quote.get("pre_close") or 0.0)
        symbol = str(quote.get("symbol") or "")
        limit_up = calc_limit_up_price(pre_close, symbol)

    if price <= 0 or limit_up <= 0:
        return False

    # 现价必须达到涨停价
    if price < limit_up - 0.005:
        return False

    bid1_price = float(quote.get("bid1_price") or 0.0)
    ask1_vol = float(quote.get("ask1_vol") or 0.0)
    bid1_vol = float(quote.get("bid1_vol") or 0.0)

    if bid1_price > 0:
        return bid1_price >= (limit_up - 0.005) and ask1_vol <= 0 and bid1_vol > 0
    return ask1_vol <= 0


def is_limit_down_sealed(quote: Dict[str, Any]) -> bool:
    """判断个股当前是否封死跌停"""
    price = float(quote.get("price") or 0.0)
    limit_down = float(quote.get("limit_down") or 0.0)
    if price <= 0 or limit_down <= 0:
        return False
    if price > limit_down + 0.005:
        return False
    ask1_price = float(quote.get("ask1_price") or 0.0)
    bid1_vol = float(quote.get("bid1_vol") or 0.0)
    if ask1_price > 0:
        return ask1_price <= (limit_down + 0.005) and bid1_vol <= 0
    return bid1_vol <= 0


class DataFetcher:
    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.trust_env = False  # 避免环境代理干扰直连
        self.sina_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "http://finance.sina.com.cn/",
        }
        self.tencent_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Referer": "https://gu.qq.com/",
        }

    def is_market_open_today(self, today_str: Optional[str] = None) -> bool:
        """
        通过上证指数 (sh000001) 最新行情日期判断今日是否为 A 股交易日，
        无需手动维护年度法定节假日表。
        """
        if today_str is None:
            today_str = datetime.datetime.now(BEIJING_TZ).strftime("%Y-%m-%d")

        quotes = self.fetch_tencent_quotes(["sh000001"])
        q = quotes.get("sh000001")
        if q and q.get("date") == today_str:
            return True

        # 兜底新浪指数接口
        sina_q = self.fetch_sina_quotes(["sh000001"]).get("sh000001")
        if sina_q and sina_q.get("date") == today_str:
            return True
        return False

    def _fetch_sina_hs_a_page(self, page: int, num: int = 100) -> Optional[List[Dict[str, Any]]]:
        """拉取新浪沪深 A 股按换手率降序排列的单页数据"""
        url = (
            "http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={page}&num={num}&sort=turnoverratio&asc=0&node=hs_a"
        )
        for attempt in range(2):
            try:
                resp = self.session.get(url, headers=self.sina_headers, timeout=6)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list):
                        return data
            except requests.RequestException as exc:
                logger.debug("新浪第 %d 页请求异常(尝试 %d): %s", page, attempt + 1, exc)
        return None

    def fetch_market_candidates_by_turnover(self) -> pd.DataFrame:
        """
        基于新浪 hs_a 按换手率降序扫描全市场：
        - 跳过换手率 > MAX_TURNOVER 的前排页面；
        - 进入 [MIN_TURNOVER, MAX_TURNOVER] 区间后按板块、ST、价格、总市值过滤；
        - 当整页最后一只股票换手率已低于 MIN_TURNOVER 时立即终止翻页。
        """
        min_to = Config.MIN_TURNOVER
        max_to = Config.MAX_TURNOVER
        min_p = Config.MIN_PRICE
        max_p = Config.MAX_PRICE
        # 粗筛放宽 ±10% 市值容差，交由腾讯接口精准二次核对
        min_mv_loose = Config.MIN_TOTAL_MV_YI * 0.90
        max_mv_loose = Config.MAX_TOTAL_MV_YI * 1.10

        candidates: List[Dict[str, Any]] = []
        # 沪深 A 股总共约 5400 只，按换手率降序通常前 35 页即可扫完换手 >= 3% 的全部股票
        batch_size = 6
        max_pages = 56
        stop_scanning = False

        for start_page in range(1, max_pages + 1, batch_size):
            if stop_scanning:
                break
            pages = list(range(start_page, min(start_page + batch_size, max_pages + 1)))
            page_results: Dict[int, Optional[List[Dict[str, Any]]]] = {}

            with ThreadPoolExecutor(max_workers=batch_size) as executor:
                future_map = {executor.submit(self._fetch_sina_hs_a_page, p, 100): p for p in pages}
                for fut in as_completed(future_map):
                    p_idx = future_map[fut]
                    try:
                        page_results[p_idx] = fut.result()
                    except Exception as exc:
                        logger.warning("并发读取新浪第 %d 页异常: %s", p_idx, exc)
                        page_results[p_idx] = None

            for p_idx in pages:
                data = page_results.get(p_idx)
                if not data:
                    stop_scanning = True
                    break

                last_turnover = None
                for item in data:
                    try:
                        sym = str(item.get("symbol", "")).lower()
                        name = str(item.get("name", ""))
                        trade = float(item.get("trade") or 0.0)
                        turnover = float(item.get("turnoverratio") or 0.0)
                        mktcap_wan = float(item.get("mktcap") or 0.0)
                        nmc_wan = float(item.get("nmc") or 0.0)
                        amount = float(item.get("amount") or 0.0)
                        pct = float(item.get("changepercent") or 0.0)
                        settlement = float(item.get("settlement") or 0.0)
                        last_turnover = turnover

                        if turnover > max_to or turnover < min_to:
                            continue
                        if not is_valid_a_share_symbol(sym):
                            continue
                        if Config.EXCLUDE_ST and ("ST" in name.upper() or "退" in name):
                            continue
                        if trade <= 0 or not (min_p <= trade <= max_p):
                            continue

                        total_mv_yi = mktcap_wan / 10000.0
                        if not (min_mv_loose <= total_mv_yi <= max_mv_loose):
                            continue

                        candidates.append({
                            "symbol": sym,
                            "code": sym[2:],
                            "name": name,
                            "price": trade,
                            "pre_close": settlement,
                            "pct_chg": pct,
                            "turnover": turnover,
                            "total_mv_yi": round(total_mv_yi, 2),
                            "circ_mv_yi": round(nmc_wan / 10000.0, 2),
                            "amount": amount,
                        })
                    except (TypeError, ValueError):
                        continue

                if last_turnover is not None and last_turnover < min_to:
                    stop_scanning = True
                    break

        df = pd.DataFrame(candidates)
        if not df.empty:
            df = df.drop_duplicates(subset=["symbol"]).reset_index(drop=True)
        return df

    def fetch_tencent_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        通过腾讯 qt.gtimg.cn 批量获取实时盘口、精确总市值、官方涨停价/跌停价与交易日期。
        支持单批 60 只高速查询。
        """
        if not symbols:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        chunk_size = 60
        for i in range(0, len(symbols), chunk_size):
            chunk = symbols[i:i + chunk_size]
            url = f"http://qt.gtimg.cn/q={','.join(chunk)}"
            try:
                resp = self.session.get(url, headers=self.tencent_headers, timeout=6)
                if resp.status_code != 200:
                    continue
                text = resp.content.decode("gbk", errors="replace")
                for line in text.strip().split(";"):
                    line = line.strip()
                    if not line or '="' not in line:
                        continue
                    head, body = line.split('="', 1)
                    sym = head.replace("v_", "").strip().lower()
                    parts = body.rstrip('"').split("~")
                    if len(parts) < 49:
                        continue

                    name = parts[1].strip()
                    price = self._safe_float(parts[3])
                    pre_close = self._safe_float(parts[4])
                    open_p = self._safe_float(parts[5])
                    bid1_price = self._safe_float(parts[9])
                    bid1_vol = self._safe_float(parts[10])
                    ask1_price = self._safe_float(parts[19])
                    ask1_vol = self._safe_float(parts[20])
                    raw_dt = parts[30].strip()  # 形如 20261127104422
                    date_str = (
                        f"{raw_dt[:4]}-{raw_dt[4:6]}-{raw_dt[6:8]}"
                        if len(raw_dt) >= 8 and raw_dt[:8].isdigit()
                        else ""
                    )
                    time_str = (
                        f"{raw_dt[8:10]}:{raw_dt[10:12]}:{raw_dt[12:14]}"
                        if len(raw_dt) >= 14 and raw_dt[:14].isdigit()
                        else ""
                    )
                    pct_chg = self._safe_float(parts[32])
                    high = self._safe_float(parts[33])
                    low = self._safe_float(parts[34])
                    amount_wan = self._safe_float(parts[37])
                    turnover = self._safe_float(parts[38])
                    circ_mv_yi = self._safe_float(parts[44])
                    total_mv_yi = self._safe_float(parts[45])
                    limit_up = self._safe_float(parts[47])
                    limit_down = self._safe_float(parts[48])

                    results[sym] = {
                        "symbol": sym,
                        "code": sym[2:] if len(sym) == 8 else sym,
                        "name": name,
                        "price": price,
                        "pre_close": pre_close,
                        "open": open_p,
                        "high": high,
                        "low": low,
                        "bid1_price": bid1_price,
                        "bid1_vol": bid1_vol,
                        "ask1_price": ask1_price,
                        "ask1_vol": ask1_vol,
                        "pct_chg": pct_chg,
                        "turnover": turnover,
                        "amount": amount_wan * 10000.0,
                        "circ_mv_yi": circ_mv_yi,
                        "total_mv_yi": total_mv_yi,
                        "limit_up": limit_up,
                        "limit_down": limit_down,
                        "date": date_str,
                        "time": time_str,
                    }
            except requests.RequestException as exc:
                logger.warning("腾讯实时行情请求异常: %s", exc)
        return results

    def fetch_sina_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """新浪 hq.sinajs.cn 实时行情兜底接口（含买一/卖一盘口）"""
        if not symbols:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        chunk_size = 50
        for i in range(0, len(symbols), chunk_size):
            chunk = symbols[i:i + chunk_size]
            url = f"http://hq.sinajs.cn/list={','.join(chunk)}"
            try:
                resp = self.session.get(url, headers=self.sina_headers, timeout=5)
                if resp.status_code != 200:
                    continue
                text = resp.content.decode("gbk", errors="replace")
                for line in text.strip().split("\n"):
                    if not line or '="' not in line:
                        continue
                    head, body = line.split('="', 1)
                    sym = head.replace("var hq_str_", "").strip().lower()
                    raw_data = body.rstrip('";').split(",")
                    if len(raw_data) <= 31:
                        continue
                    pre_close = self._safe_float(raw_data[2])
                    price = self._safe_float(raw_data[3])
                    results[sym] = {
                        "symbol": sym,
                        "code": sym[2:] if len(sym) == 8 else sym,
                        "name": raw_data[0].strip(),
                        "open": self._safe_float(raw_data[1]),
                        "pre_close": pre_close,
                        "price": price,
                        "high": self._safe_float(raw_data[4]),
                        "low": self._safe_float(raw_data[5]),
                        "bid1_vol": self._safe_float(raw_data[10]),
                        "bid1_price": self._safe_float(raw_data[11]),
                        "ask1_vol": self._safe_float(raw_data[20]),
                        "ask1_price": self._safe_float(raw_data[21]),
                        "pct_chg": round((price - pre_close) / pre_close * 100.0, 2) if pre_close > 0 else 0.0,
                        "limit_up": calc_limit_up_price(pre_close, sym),
                        "date": raw_data[30].strip(),
                        "time": raw_data[31].strip(),
                    }
            except requests.RequestException as exc:
                logger.warning("新浪实时行情兜底请求异常: %s", exc)
        return results

    def fetch_realtime_quotes(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """优先腾讯盘口实时行情，缺失标的由新浪行情自动补齐"""
        quotes = self.fetch_tencent_quotes(symbols)
        missing = [s for s in symbols if s not in quotes]
        if missing:
            fallback = self.fetch_sina_quotes(missing)
            quotes.update(fallback)
        return quotes

    def get_kline_data(self, symbol: str, scale: int = 5, datalen: int = 260) -> Optional[pd.DataFrame]:
        """拉取单只股票 K 线（5m 或 240 日线），用于离线/漏盯盘时回溯补算"""
        url = (
            "http://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"CN_MarketData.getKLineData?symbol={symbol}&scale={scale}&ma=no&datalen={datalen}"
        )
        try:
            resp = self.session.get(url, headers=self.sina_headers, timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                if data and isinstance(data, list):
                    df = pd.DataFrame(data)
                    for col in ["open", "high", "low", "close", "volume"]:
                        if col in df.columns:
                            df[col] = df[col].astype(float)
                    return df
        except requests.RequestException as exc:
            logger.debug("K 线拉取失败 %s (scale=%s): %s", symbol, scale, exc)
        return None

    @staticmethod
    def _safe_float(val: Any) -> float:
        try:
            return float(val) if val not in (None, "") else 0.0
        except (TypeError, ValueError):
            return 0.0
