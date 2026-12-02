# R1 · Codex 契约与 M1 白盒审查 → 修复决议（Antigravity 裁定）

审查人：Codex（白盒）｜裁定：Antigravity｜执行：DeepSeek Harness
原则：**不削弱 tests/e2e 断言**；以下决议同步视为对 `docs/PROJECT.md` 契约的修订，请 DeepSeek 实现时一并把契约文字补进 PROJECT.md 的 Interface Contracts。

## 必修（M2 内完成）

| # | 级别 | 问题 | 裁定 |
|---|---|---|---|
| 1 | 严重 | `external_message_id` 无持久化，webhook 重投会重复回复/重复计费 | `messages` 增加 `channel`、`external_message_id` 列 + partial unique index `(account_id, channel, external_message_id) WHERE external_message_id IS NOT NULL AND external_message_id != ''`；`add_message` 支持并按其幂等；无外部 ID 的 mock/导入继续走内容哈希。重复 webhook 返回 200 + `{"duplicate": true}` 且**不再触发回复/不写 usage_log**。旧库启动时自动 `ALTER TABLE` 迁移。 |
| 2 | 严重 | 空 webhook secret 允许匿名 | 保留 E2E 要求的“空 secret 可用”（本地开发），但：① `start.bat`/默认 uvicorn **只绑定 127.0.0.1**；② 若启动 host 非回环地址（如 0.0.0.0）且 secret 为空，webhook 入口拒绝（403）并在启动日志告警；③ secret 比较用 `hmac.compare_digest`；④ README 与控制台“通道接入”页显著提示：对外暴露前必须设置 secret。 |
| 3 | 一般 | 去重先查后插，无 DB 级原子保障 | 增加唯一索引 `(account_id, contact_id, dedup_hash)`、knowledge `(account_id, dedup_hash)`（空 hash 用 partial index），写入改 `INSERT ... ON CONFLICT DO NOTHING` 并据 `rowcount` 判定 inserted。补一个双连接重复导入用例。 |
| 4 | 一般 | 历史导入无整体事务 | 解析校验完成后，联系人+消息+style_pair+FTS 在同一事务内提交；失败整体回滚。补故障注入回滚用例。 |
| 5 | 一般 | rules 缺取值范围 | 在 PROJECT.md canonical schema 写明范围：`llm_temperature∈[0,2]`、`p2_judge_threshold∈[0,1]`、`debounce_seconds≥0`、限流/冷却/历史轮数 ≥0 整数、`reply_delay_min≤reply_delay_max`、枚举字段取值；omitted=不改，null=恢复默认，未知字段 → 422。settings API 统一 422。 |
| 6 | 一般 | Adapter/Webhook JSON 未闭合 | 定义 envelope：inbound `{schema_version:"1", account_id?, channel, contact_id, contact_name?, sender_id?, sender_name?, is_group, is_mentioned, msg_type, content, media_url?, external_message_id?, timestamp?, metadata?}`；outbound callback `{schema_version:"1", account_id, channel, contact_id, content, msg_type, reply_to_external_id?, timestamp}`。可选字段统一用 `null`。callback 失败：记日志 + usage_log status=`callback_failed`，最多重试 2 次（指数退避），不阻塞入站响应。`metadata` 用 `Field(default_factory=dict)`。 |
| 7 | 一般 | REST 状态码过松 | 固定：401 未认证、403 已认证但禁止（含 webhook secret 错误→**401**，非回环+空 secret→403）、404 不存在、422 格式/范围错误。E2E 中接受 401/403 的断言保持不动（实现取确定值即可）。 |

## 采纳（低成本，顺手做）

| # | 裁定 |
|---|---|
| 8 | README 与 PROJECT.md 写明：当前为**单进程单 worker**部署，不支持多 worker。 |
| 9 | `WECHAT_AI_DB_PATH` 相对路径统一相对 `BASE_DIR` resolve，启动日志打印最终 DB 路径。 |
| 10 | `sanitize_fts_query` 默认 token 上限与 `MAX_SEARCH_TOKENS` 统一。 |

## 回报要求
修完后在 M2 证据里附：每条 # 对应的改动文件 + 新增/通过的测试名 + pytest 摘要。之后我会请 Codex 复审。
