# R3 · Codex M4 前端/打包审查 + Antigravity 黑盒 UI 巡检 → 修复决议

审查人：Codex（白盒）+ Antigravity（黑盒截图巡检）｜裁定：Antigravity｜执行：DeepSeek Harness

## 必修（交互失效 & 功能缺口）

| # | 来源 | 位置 | 问题与修复裁定 |
|---|---|---|---|
| 1 | Codex + Antigravity | `web/app.js:914-934` | 预设包卡片误用 `pack_id`/`item_count`，导致显示 `0 条` 且点击导入失败。改用契约字段 `pack.id`、`pack.count`；同时给按钮加 `white-space: nowrap; flex-shrink: 0;` 修复“导/入”竖排换行（Antigravity 截图实测）。 |
| 2 | Codex | `web/app.js:1022-1030` | “清理试跑记录”按钮调用 `DELETE /api/history/dry-run` 返回 404。二选一：补一个带鉴权、限定当前 `account_id` 的 `DELETE /api/history/dry-run` 路由（仅清理 mock/试跑消息）并补单测，或移除该按钮。推荐**补齐路由**，方便小白清试跑数据。 |
| 3 | Codex | `web/index.html:183-238` | 知识库模块缺少文档上传控件（后端已支持 `.md/.txt/.csv/.json`）。补上文件选择 + 标签输入 + `FormData` 上传按钮，并展示切片入库数量/错误提示。 |
| 4 | Codex | `web/app.js:941-969` | 知识库检索无竞态保护，改用递增序号或 `AbortController` 丢弃过时响应。 |
| 5 | Codex | `web/app.js:114-135` | `apiForm` 遇到 401 未统一清 Token 并回登录页，抽出统一鉴权失败处理函数。 |
| 6 | Codex | `web/index.html:171` | 聊天记录导入选择器 `accept` 移除不支持的 `.md`（只保留 `.txt,.csv,.json`）。 |
| 7 | Codex | `web/index.html:336-337`、`README.md` | 出站回调文案由“同步推送”改为“后台异步推送（失败自动重试，可在用量日志查看）”；README 明确说明默认仅监听 `127.0.0.1` 本机回环，对外接入需经反向代理/隧道并配置密钥。 |

## 采纳（小改动顺手修）

| # | 裁定 |
|---|---|
| 8 | `start.bat`：pip 安装去掉 `-q`（保留失败时的报错上下文），检查 Python 版本提示与项目约定一致。 |
| 9 | `docs/capture_ui.py` 移到 `_debug_scripts/capture_ui.py`（遵守 `AGENTS.md`：临时调试/截图脚本放 `_debug_scripts/`，不要放 `docs/`）。 |
| 10 | `login-soft` 保留现状以免破坏零 console 报错的 E2E，但确保其限速/审计与 `/api/auth/login` 一致，并在注释标明仅供浏览器登录页使用。`localStorage` 保持不变以兼容 E2E 刷新持久化，不做破坏性改动。 |

## 回报要求
修完 R1 + R2 + R3 后，重新跑全量 `pytest tests -q`（含新增的 R1/R2/R3 回归测试），并重截 `04-knowledge.png` 确认预设包条数与按钮排版正常，把完整物理证据发给我。之后我会请 Codex 做最终白盒复审，我做最终黑盒验收。
