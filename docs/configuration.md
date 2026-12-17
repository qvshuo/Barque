# 配置与运行规范

站点名称固定为 **Barque**，旧数据库中的冗余设置键会在初始化时自动清理。网页仅保留会影响个人使用习惯或通知投递的设置。

| 网页设置 | 默认值 | 说明 |
| --- | --- | --- |
| 时区 | `Asia/Shanghai` | 控制日期边界、账期计算与后台提醒时间 |
| Bark 推送地址 | 空（不发送） | 每个设备独立的 Bark HTTP(S) 推送端点 |
| 提醒时间 | `09:00` | 按配置时区安排每日提醒窗口 |
| 提前提醒天数 | `7` | 到期前 N 天进入即将到期状态并开始提醒 |

## 页面与交互

- **概览 `/`**（片段刷新 `X-Barque-Fragment: dashboard` + `ETag`/`304`）：按分类展示订阅、账期进度与人民币汇总，支持 1-RTT 标记/撤销本期已付，前台每 60 秒及窗口重新聚焦时自动同步。
- **订阅 `/?page=subscriptions`**：按分类内联编辑，直接增删及排序分类与订阅，统一保存生效；保存采用版本号乐观锁冲突检测。
- **设置 `/?page=settings`**：修改应用设置、使用草稿中的 Bark 地址即时测试通知，以及导入导出配置。
- **健康检查 `/health`**：公开只读接口，返回 `200 {"status": "ok"}`，供容器 `HEALTHCHECK` 使用。

## 固定行为

- **外观与站点信息**：名称固定为 Barque，内置 Logo，明暗主题始终跟随系统。
- **汇率同步与本位币**：通过 Frankfurter v1 同步所需支持币种（目录位于 `app/currencies.json`），按配置时区的自然日成功同步一次；本位币固定为 CNY，缺失或未知币种不阻断保存和续费提醒，但不计入人民币统计。
- **账期与通知去重**：支持「每 N 周 / 个月 / 季度 / 年」（`billing_interval` 1–100）计费周期，按原付款日期以纯整数日历算法自动推进，处理月末与闰年，并自动折算年均人民币支出；每个订阅仅在最终到期前于当前账期成功提醒一次，关闭提醒、标记本期已付或进入下一账期后互不干扰。
- **访问控制与会话**：密码通过环境变量 `BARQUE_PASSWORD` 注入；会话有效期 7 天，`BARQUE_PASSWORD` 变更时自动吊销所有旧会话；同一进程连续失败 10 次触发 60 秒滑动窗口限流。
- **存储与生命周期**：SQLite（默认 `/app/data/barque.sqlite3`，WAL 模式）为唯一持久化来源，保留 `settings`、`subscriptions`、`state`、`sessions`、`renewals`、`notification_attempts` 六张表。
- **配置备份**：`version: 1` JSON 文件（最大 2 MB），包含应用设置、分类及顺序与订阅列表，不包含已续费标记、通知记录、汇率缓存和会话。

## 通知重试与恢复

`notification_attempts` 记录账期键、状态（`pending` / `success` / `failed`）、尝试次数、更新时间、重试时间与错误信息。发送前先抢占 `pending` 租约（5 分钟），确认 Bark 返回 HTTP 2xx 且 JSON `code == 200` 后标记 `success`；失败后至少等待 60 秒在符合提醒条件的后续检查轮次重试。关闭提醒、标记已付或账期变更时不再继续投递，过期记录随调度清理。

## HTTPS 反向代理

直连 HTTP 默认不启用 `Secure` Cookie。当 HTTPS 终止于反向代理时，可设置 `BARQUE_TRUST_PROXY=1`（仅信任最近一层代理覆盖的 `X-Forwarded-Proto`）或设置 `BARQUE_SECURE_COOKIE=1` 强制开启 `Secure` Cookie。

## 开发与验证

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -v
.venv/bin/playwright install chromium
.venv/bin/python -W error::ResourceWarning -m tests.browser -v
.venv/bin/python tools/prepare_assets.py --check
.venv/bin/python -m pip check
.venv/bin/ruff check app tests tools
.venv/bin/ruff format --check app tests tools
```

修改 `app/client/app.js` 或 `app/client/app.css` 后运行 `.venv/bin/python tools/prepare_assets.py` 更新 `app/static/` 下对应的压缩及 `.gz` 产物；生产环境直接执行 `python -m app.main`（Waitress），不运行前端构建。
