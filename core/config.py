"""
xl-trading-001 - 全局策略与系统配置模块 (core/config.py)
定义 3 条件尾盘选股阈值、早盘 10:00 封板/止损风控参数、摩擦成本与推送开关。
"""
import os


def _env_bool(key: str, default: bool = False) -> bool:
    """解析布尔型环境变量"""
    raw = os.getenv(key)
    if raw is None:
        return default
    return raw.strip().lower() in ("true", "1", "yes", "on")


def _env_float(key: str, default: float) -> float:
    """解析浮点型环境变量，异常时回退默认值"""
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _env_int(key: str, default: int) -> int:
    """解析整型环境变量，异常时回退默认值"""
    raw = os.getenv(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


class Config:
    # ==================== 1. 策略标识与股票池范围 ====================
    STRATEGY_NAME: str = "xl-trading-001"
    STRATEGY_TAG: str = "[XL-001]"

    # 仅保留沪深主板(60/00)、创业板(300/301)、科创板(688/689)，自动剔除北交所与 ST/退市
    EXCLUDE_ST: bool = True
    EXCLUDE_LIMIT_UP_ON_BUY: bool = True   # 14:30 买不进的涨停股自动剔除
    EXCLUDE_LIMIT_DOWN_ON_BUY: bool = True # 14:30 一字/封死跌停股自动剔除

    # ==================== 2. 核心选股与量价过滤条件 ====================
    MIN_TOTAL_MV_YI: float = _env_float("MIN_TOTAL_MV_YI", 50.0)   # 最低总市值（亿元）
    MAX_TOTAL_MV_YI: float = _env_float("MAX_TOTAL_MV_YI", 220.0)  # 最高总市值（亿元）
    MIN_TURNOVER: float = _env_float("MIN_TURNOVER", 15.0)         # 最低换手率（%）
    MAX_TURNOVER: float = _env_float("MAX_TURNOVER", 20.0)         # 最高换手率（%），目标 15% 左右换手股
    MIN_PRICE: float = _env_float("MIN_PRICE", 4.0)                # 最低股价（元）
    MAX_PRICE: float = _env_float("MAX_PRICE", 18.0)               # 最高股价（元）

    # 动量与形态健康度过滤
    MIN_PCT_CHG: float = _env_float("MIN_PCT_CHG", 0.0)            # 当日最低涨幅（%），剔除下跌阴线
    MAX_PCT_CHG: float = _env_float("MAX_PCT_CHG", 6.0)            # 当日最高涨幅（%），避免追高接盘
    MIN_CLOSE_POS: float = _env_float("MIN_CLOSE_POS", 0.60)       # 尾盘收盘位置 (close-low)/(high-low) >= 0.60
    MAX_5D_PCT_CHG: float = _env_float("MAX_5D_PCT_CHG", 12.0)     # 近5日累计涨幅上限（%），防高位接飞刀
    COOLDOWN_DAYS: int = _env_int("COOLDOWN_DAYS", 5)              # 同标的平仓后冷却交易日数
    ENABLE_TREND_FILTER: bool = _env_bool("ENABLE_TREND_FILTER", True)   # 要求收盘价站上 MA20 或 MA10>MA20
    ENABLE_INDEX_FILTER: bool = _env_bool("ENABLE_INDEX_FILTER", True)   # 大盘(sh000001)择时门控

    # 综合强度排序后入选前 N 只
    MAX_TOP_PICKS: int = _env_int("MAX_TOP_PICKS", 3)

    # ==================== 3. 资金仓位、盯盘与风控参数 ====================
    # 初始本金（默认 50,000 元）与单笔订单交易金额上限（默认 10,000 元，即单票 20% 仓位）
    INITIAL_CAPITAL: float = _env_float("INITIAL_CAPITAL", 50000.0)
    MAX_ORDER_AMOUNT: float = _env_float("MAX_ORDER_AMOUNT", 10000.0)
    # 止损基准：相对买入成本（连板后抬高至 max(buy_price, prev_close)）的跌幅阈值（默认 -4.5%）
    HARD_STOP_LOSS: float = _env_float("HARD_STOP_LOSS", -0.045)
    # 开盘跳空极端熔断止损线（09:30~09:35 缓冲期内仅跌破此线才立即砍仓）
    OPEN_CRASH_STOP_LOSS: float = _env_float("OPEN_CRASH_STOP_LOSS", -0.06)
    # 摩擦成本：双边综合成本（佣金 + 过户费 + 印花税 + 滑点），默认 0.3%
    FRICTION_COST: float = _env_float("FRICTION_COST", 0.003)

    # 交易日时间窗口（北京时间）
    WATCH_START_TIME: str = "09:28"        # 早盘守卫启动时间（等待 09:30 开盘）
    MARKET_OPEN_TIME: str = "09:30"        # 连续竞价开盘时间
    STOP_LOSS_ACTIVE_TIME: str = "09:35"   # 常规盘中硬止损生效时间（避开前5分钟集合竞价波动）
    SEAL_CHECK_TIME: str = "10:00"         # 封板判决时间点：10:00 前不封板就卖
    WATCH_POLL_SECONDS: int = _env_int("WATCH_POLL_SECONDS", 15)  # 早盘轮询间隔（秒）
    WATCH_MAX_MINUTES: int = _env_int("WATCH_MAX_MINUTES", 38)    # 守卫最大运行时长保护（分钟）

    BUY_TIME_START: str = "14:50"
    BUY_TIME_END: str = "14:55"
    # 买入延迟确认分钟数（尾盘初筛命中后，等待 N 分钟再次校验仍满足条件才确认买入；0 表示立即买入）
    BUY_CONFIRM_MINUTES: int = _env_int("BUY_CONFIRM_MINUTES", 5)
    BUY_CONFIRM_POLL_SECONDS: int = _env_int("BUY_CONFIRM_POLL_SECONDS", 15)

    # 考核进度目标样本数（参考用）
    TARGET_SAMPLES: int = _env_int("TARGET_SAMPLES", 50)

    # ==================== 4. 邮件 (Email SMTP) 推送配置 ====================
    EMAIL_ENABLE: bool = _env_bool("EMAIL_ENABLE", False)
    EMAIL_SMTP_HOST: str = os.getenv("EMAIL_SMTP_HOST", "smtp.gmail.com")
    EMAIL_SMTP_PORT: int = _env_int("EMAIL_SMTP_PORT", 465)
    EMAIL_SENDER: str = os.getenv("EMAIL_SENDER", "")
    EMAIL_AUTH_CODE: str = os.getenv("EMAIL_AUTH_CODE", "")
    EMAIL_RECEIVER: str = os.getenv("EMAIL_RECEIVER", "")

    # ==================== 5. Telegram Bot 推送配置 ====================
    TG_ENABLE: bool = _env_bool("TG_ENABLE", False)
    TG_BOT_TOKEN: str = os.getenv("TG_BOT_TOKEN", "")
    TG_CHAT_ID: str = os.getenv("TG_CHAT_ID", "")
    TG_PROXY: str = os.getenv("TG_PROXY", "")
