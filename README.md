# xl-trading-001 · A股三条件尾盘选股与早盘云端守卫系统

## 一、策略规则

1. **股票池范围**：沪深主板（`60`/`00`）+ 创业板（`300`/`301`）+ 科创板（`688`/`689`），自动剔除 `ST` / `*ST` / 退市 / 停牌与北交所。
2. **三大硬性条件**：
   - 总市值：`50 ~ 220 亿元`
   - 换手率：`3% ~ 19%`
   - 股价：`4 ~ 18 元`
   - 自动剔除 14:30 已封死涨停或跌停的不可交易标的。
3. **排序与入选**：按**换手率从高到低**排序，每日精选 **Top 3**，14:30 存档并推送提醒。
4. **次日早盘守卫（09:28 ~ 10:00）**：
   - **止损规则**：盘中跌破**前一日收盘价 `-3%`**（含开盘低开）立即实时推送止损警报并结算；
   - **10:00 封板判定**：到达 `10:00` 仍未止损的持仓，若未封死涨停则立即推送卖出指令并按 `10:00` 现价平仓；若已封死涨停则顺延持仓至下一交易日继续按前一交易日收盘价 `-3%` 滚动守卫。
5. **摩擦成本核算**：默认配置双边综合摩擦成本 `0.3%`（`FRICTION_COST=0.003`），支持通过环境变量或 GitHub Repository Variables 调整。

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
| `FRICTION_COST` | `0.003` | 双边摩擦成本（`0.003` = `0.3%`） |
| `HARD_STOP_LOSS` | `-0.03` | 止损比例（`-0.03` = `-3%`） |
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
  2. `14:30`（尾盘三条件选股并推送）
