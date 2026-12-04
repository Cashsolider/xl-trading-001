# xl-trading-001 · A股三条件尾盘选股与早盘云端守卫系统

## 一、策略规则

1. **股票池范围**：沪深主板（`60`/`00`）+ 创业板（`300`/`301`）+ 科创板（`688`/`689`），自动剔除 `ST` / `*ST` / 退市 / 停牌与北交所。
2. **量价与趋势过滤条件**：
   - 总市值：`50 ~ 220 亿元`，股价：`4 ~ 18 元`
   - 温和换手率：`3% ~ 9%`（剔除 15%~19% 高位派发股）
   - 当日涨幅：`0% ~ 6%`，且收盘位于日内振幅上沿 `>= 60%`（剔除下跌阴线与长上影冲高回落）
   - 趋势与冷却期：要求站上 `MA20`（或 `MA10 >= MA20`）、近 5 日累计涨幅 `<= 12%`、同一标的平仓后冷却 `5` 个交易日；上证指数同时跌破 `MA10/MA20` 时空仓避险。
   - 自动剔除尾盘已封死涨停或跌停的不可交易标的。
3. **排序与入选**：按**尾盘承接强度 + 温和换手健康度**综合评分排序，每日精选 **Top 3**，**14:50** 存档并推送提醒（避免 14:30~14:50 尾盘抛压）。
4. **早盘守卫（09:28 ~ 10:00）**：
   - **早盘缓冲与成本止损**：`09:30 ~ 09:35` 仅对极端跳空（`-6%`）熔断；`09:35` 后执行基于买入成本（连板后抬高至 `max(buy_price, prev_close)`）的 `-4.5%` 硬止损；
   - **10:00 封板判定**：到达 `10:00` 仍未止损的持仓，若未封死涨停则立即推送卖出指令并按 `10:00` 现价平仓；若已封死涨停则顺延持仓至下一交易日继续滚动守卫。
5. **资金、仓位与账本隔离**：默认初始本金 `50,000` 元（`INITIAL_CAPITAL=50000`），单笔订单交易金额严格不超过 `5,000` 元（`MAX_ORDER_AMOUNT=5000`，按 100 股整数倍计算），默认双边综合摩擦成本 `0.3%`（`FRICTION_COST=0.003`）。旧版实盘记录已归档至 `signal_history_v1_archive.json`，当前 `signal_history.json` 独立从零累积。

## 二、命令行使用

```bash
# 本地使用 uv 运行单元测试
uv run pytest

# 14:30 尾盘扫盘（加 --force 可在非交易日调试且不写入账本）
uv run python cli.py --scan

# 09:28~10:00 早盘云端守卫
uv run python cli.py --watch

# 离线 5m K 线补算遗留持仓
uv run python cli.py --verify

# 查看账本与收益统计
uv run python cli.py --history

# 测试邮件与 Telegram 推送
uv run python cli.py --test-notify
```

## 三、GitHub Actions + cron-job.org 部署配置

### 1. GitHub Repository Secrets（可从 `tail-trading-copt2` 直接复用）

| Secret 名称 | 说明 |
| :--- | :--- |
| `EMAIL_ENABLE` | `true` |
| `EMAIL_SMTP_HOST` | `smtp.gmail.com` 或 `smtp.qq.com` |
| `EMAIL_SMTP_PORT` | `465` |
| `EMAIL_SENDER` | 发件邮箱 |
| `EMAIL_AUTH_CODE` | 邮箱 16 位 SMTP 应用专用密码 |
| `EMAIL_RECEIVER` | 收件邮箱（多收件人用英文逗号分隔） |
| `TG_ENABLE` | `true` |
| `TG_BOT_TOKEN` | Telegram Bot Token |
| `TG_CHAT_ID` | 目标 Chat ID |
| `TG_PROXY` | **GitHub Actions 留空** |

### 2. GitHub Repository Variables（可选，不填则使用默认值）

| Variable 名称 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `INITIAL_CAPITAL` | `50000` | 账户初始本金（元） |
| `MAX_ORDER_AMOUNT` | `5000` | 单笔订单最大交易金额（元） |
| `FRICTION_COST` | `0.003` | 双边摩擦成本（`0.003` = `0.3%`） |
| `HARD_STOP_LOSS` | `-0.045` | 成本止损比例（`-0.045` = `-4.5%`） |
| `BUY_CONFIRM_MINUTES` | `5` | 尾盘选股触发后延迟确认分钟数 |
| `MAX_TOP_PICKS` | `3` | 每日精选标的数量 |

### 3. cron-job.org 两条定时任务（时区 `Asia/Shanghai`，周一至周五）

- **URL**：`https://api.github.com/repos/<owner>/xl-trading-001/actions/workflows/tail_trading.yml/dispatches`
- **Method**：`POST`
- **Body**：`{"ref": "main"}`
- **Headers**：
  - `Accept: application/vnd.github+json`
  - `X-GitHub-Api-Version: 2022-11-28`
  - `Content-Type: application/json`
  - `Authorization: Bearer <Fine-grained PAT>`（需为 `xl-trading-001` 授予 `Actions: Read and write`）
- **触发时间**：
  1. `09:28`（早盘云端盯盘至 `10:00`）
  2. `14:50`（尾盘量价趋势选股并推送）
