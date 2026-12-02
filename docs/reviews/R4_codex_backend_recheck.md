# R4 · Codex R1+R2 后端终审退回项 → 最终收口修复清单

审查人：Codex（结论：退回，主要功能已闭环，剩 6 项收口缺口）｜裁定：Antigravity｜执行：DeepSeek Harness
原则：**不削弱 tests/e2e 断言**；每项修完后补最小回归测试。

## 必修（共 6 项）

| # | 级别 | 位置 | 裁定与修复方案 |
|---|---|---|---|
| 1 | 严重 | `app/config.py`, `app/main.py`, `app/api/routes.py` | **非回环空 secret 防绕过**：webhook 入口除检查 `get_bind_host()` 外，同时检查 `request.client.host` 与 `Host` 头——只要**绑定位或请求来源任一为非回环地址**（非 `127.0.0.1`/`localhost`/`::1`/`testclient`）且 `webhook_secret` 为空，一律返回 **403**。补测：非回环 `client.host` + 空 secret → 403。 |
| 2 | 严重 | `app/api/routes.py`, `app/main.py` | **登录限流 + 外网默认密码保护**：给 `/api/auth/login` 与 `/api/auth/login-soft` 加按 IP 的失败次数限流（如每 60s 失败 > 15 次返回 429，成功重置，不影响正常 E2E）；非回环绑定且仍用默认密码 `admin123` 时启动告警并在非回环登录时拒绝（403，提示设置 `WECHAT_AI_ADMIN_PASSWORD`）。补测：连续错误密码触发 429。 |
| 3 | 一般 | `app/db/database.py`, `app/api/routes.py` | **API 与 DB 共享严格 rules validator + 允许限流 0**：抽出统一 `validate_and_merge_rules()` 供 API 与 `Database.update_account_settings` 共用；严格拒绝 `bool` 冒充 `int/float`、拒绝小数传给整数字段；**修正 `global_rate_limit_per_min = 0` 为合法值（0 = 不限制）**，与 engine 和 PROJECT.md 一致。补测：直接调 DB 传非法 rules 抛 `ValueError`；API 传 `global_rate_limit_per_min=0` 成功；传 `True` 或 `1.5` 给整数字段返回 422。 |
| 4 | 一般 | `app/api/routes.py`, `app/core/engine.py`, `app/main.py` | **后台 task 与 flush 生命周期收尾**：`app.state.bg_tasks` 集合保存出站回调 task（`add_done_callback(discard)`）；`engine.aclose()` 有界等待并取消在途 flush tasks；`main.py` lifespan shutdown 顺序：`await engine.aclose()` → 等待/取消 `bg_tasks` → 最后 `db.close()`。补测：shutdown 时在途任务干净收尾不报 DB-closed 错。 |
| 5 | 一般 | `app/core/engine.py` | **单飞锁引用计数回收**：`_contact_locks` 改为 `(lock, ref_count)`，在 `finally` 中 `ref_count -= 1`，归零即 `pop`，彻底移除私有 `lock._waiters` 依赖。补测：`_process_locked` 抛异常后 `_contact_locks` 被清空。 |
| 6 | 一般 | `app/main.py`, `app/api/routes.py` | **Webhook 非法字段 422**：`parse_inbound` 抛出的 `ValueError` 在 webhook 路由显式返回 422（先核对 `tests/e2e` 是否对其他路由硬断言了 400，不破坏既有 E2E）。 |

## 顺手采纳（3 行小改动）

- `app/core/importer.py`：先完成 `parse()` 与校验，再进入 `with db.transaction():` 写库，缩短写锁持有时间。
- `app/api/routes.py`：回调失败日志与 `usage_logs.reason` 仅记录脱敏 `host` + 异常类名 + 状态码，不记带 query 的完整 URL。
- `app/core/llm_client.py`：LLM 失败日志补充记录数值 `status_code`（仍不记响应正文/URL/Key）。

## 回报要求
完成 R3 + R4 后，跑全量 `pytest tests -q`，逐条列出 R3/R4 改动与新增测试，回报给我；我会请 Codex 终审签字并由我完成最终黑盒验收。
