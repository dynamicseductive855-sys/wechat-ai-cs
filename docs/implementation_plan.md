# 微信 AI 客服系统 — 技术实现计划

## Goal Description

在 `d:\Agent协助区\wechat-ai-cs\` 目录下构建一套**面向商业化演进、对技术小白友好的微信 AI 客服系统**。

核心目标：
1. **通道完全解耦（零封号风险起步）**：采用标准 `ChannelAdapter` 架构，第一版内置**网页版微信模拟器**与**标准 HTTP Webhook 适配器**，并预留本机 PC Hook / UIA 适配接口；未来切换任何微信协议网关、PC 微信自动化或官方企业微信客服时，AI 核心零改动。
2. **三阶段能力完整设计（P0 → P1 → P2）**：
   - **P0（核心上岗）**：私聊自动回复（黑白名单 + 单人暂停）、群聊 `@` 回复、按客户/群友持久化长期聊天记录与多轮记忆、历史聊天记录导入（TXT/CSV/JSON）、拟人防抖合并/延迟/限流/合规安全过滤。
   - **P1（开箱知识库 + 话术风格模仿 + 边聊边学）**：
     - **内置现成模板包**：自带 3 套开箱即用的中文话术/FAQ 模板（通用客服话术、高情商朋友群聊/暖场模板、业务咨询接待模板），小白不用自己从零写话术。
     - **轻量知识库**：内嵌 `knowledge/` 模块（抽象 `KnowledgeProvider` 接口，SQLite FTS5 全文检索），支持文档上传与历史回复 Few-shot 风格检索。
     - **自学习提升闭环**：面向“在自己微信群里让朋友测试、越聊越聪明”的场景，支持自动提取群友记忆、后台一键「👍 收藏优质回复 / ✏️ 纠偏教它怎么回」、以及从真实群聊中自动提炼**学习候补池**（可一键批准入库或开启自动吸收，防被群友故意带偏）。
   - **P2（群聊免 `@` 智能插话）**：轻量级双阶段相关性裁判器 + 群冷却时间控制，只在高度确认有人提问或需要接话时才自动插话。
3. **商业级地基 + 小白一键使用**：Python 3.13 (FastAPI + SQLite) 前后端分离架构，核心数据表预留 `account_id` 多账号字段，内置管理台密码保护与调用量/Token 统计；提供双击即用的 `start.bat` 与全中文 Web 控制台。

---

## User Review Required

> [!IMPORTANT]
> **合规与风控说明**：本系统默认先在内置**本地模拟微信端**运行，开发与调教阶段 0 封号风险。后续当你对接真实第三方 Webhook 协议网关或本机 Hook 工具时，请务必遵守国家网络法律法规及平台服务条款；如需面向大量外部商家做商业 SaaS 售卖，建议最终接入企业微信「微信客服」等官方合规通道（本系统的 Adapter 架构已原生兼容）。

> [!NOTE]
> **大模型 API 密钥**：系统采用标准 OpenAI 兼容协议（支持 DeepSeek、豆包/火山方舟 Ark、通义千问、OpenAI、Ollama 等）。第一版同时内置 **Mock 离线演示模式**，即使暂未填写 API Key，你也可以先完整体验聊天模拟、记录导入、知识库检索、防抖和群聊裁判全流程，随时在网页后台填入真实 API Key 即可生效。

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Channels["通道适配层 (Channel Adapters)"]
        A1["Mock 模拟微信端<br/>(Web 聊天测试器)"]
        A2["Standard Webhook 适配器<br/>(对接协议网关/企微)"]
        A3["PC Hook / UIA 预留接口<br/>(可扩展插件)"]
    end

    subgraph Core["AI 客服核心引擎 (FastAPI)"]
        B1["消息防抖与路由<br/>(Debounce + 黑白名单 + 暂停)"]
        B2["P2 群聊免 @ 裁判器<br/>(相关性判定 + 群冷却)"]
        B3["上下文与记忆组装<br/>(长期聊天记录 + 客户档案)"]
        B4["知识库与话术检索<br/>(KnowledgeProvider: FAQ + 历史样例)"]
        B5["LLM 推理与合规护栏<br/>(OpenAI 兼容 + 安全过滤 + 限流)"]
    end

    subgraph Storage["本地持久化 (SQLite, 预留 account_id)"]
        C1[("聊天记录 & 客户表")]
        C2[("知识库 & FTS5 索引")]
        C3[("规则配置 & 用量审计")]
    end

    subgraph UI["中文 Web 管理后台 (前后端分离)"]
        D1["模拟微信测试 / 聊天记录导入 / 知识库 / 规则风控 / 统计"]
    end

    A1 & A2 & A3 <-->|"统一 Inbound/OutboundMessage"| B1
    B1 --> B2 --> B3 --> B4 --> B5
    B3 & B4 & B5 <--> C1 & C2 & C3
    UI <-->|"REST API + Token 鉴权"| Core
```

---

## Proposed Changes

项目全部文件严格收口在 `d:\Agent协助区\wechat-ai-cs\` 目录下，绝不污染工作区根目录。

### 1. 项目基础配置与一键启动层

#### [NEW] `d:\Agent协助区\wechat-ai-cs\requirements.txt`
- 依赖极简可控：`fastapi`, `uvicorn[standard]`, `pydantic`, `httpx`, `python-multipart`, `pytest`（全部纯 Python 或标准轮子，Python 3.13 零编译痛点）。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\start.bat`
- 面向技术小白的一键启动脚本：自动检测 `py -3` 创建 `.venv` 虚拟环境、安装依赖、启动 FastAPI 服务并自动打开浏览器访问 `http://127.0.0.1:8000`。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\README.md`
- 小白友好的使用说明：如何一键启动、如何填大模型 API Key、如何导入微信聊天记录、以及未来如何通过 Webhook 对接真实微信网关。

---

### 2. 数据模型与商业级存储层 (`app/db/`)

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\db\database.py`
- 基于 SQLite（启用 WAL 模式与 FTS5 全文检索），所有核心业务表均带 `account_id`（默认 `default_bot`），为未来多微信小号与迁移 PostgreSQL 打好地基。
- 核心表结构：
  - `accounts`：客服小号配置（人设 Prompt、LLM Base URL/Model/API Key、规则 JSON、风控参数、P2 群聊裁判参数）。
  - `contacts`：客户/群聊档案（`contact_id`, `nickname`, `is_group`, `list_type` [normal/whitelist/blacklist], `ai_paused`, `summary`, `last_active_at`）。
  - `messages`：完整聊天记录（`id`, `account_id`, `contact_id`, `sender_id`, `sender_name`, `role` [user/assistant/system], `msg_type` [text/image/voice/file], `content`, `media_url`, `is_mentioned`, `source` [realtime/imported], `created_at`）。
  - `knowledge_items` + `knowledge_fts`（FTS5 虚表）：知识库条目（`item_type`: `faq` / `doc` / `style_pair` 历史问答话术对，支持按关键词高效检索）。
  - `learning_candidates`：自学习候补池（记录从群聊/私聊中自动提炼出的问答对或群友记忆，状态 `pending` / `approved` / `rejected`，防群友瞎聊带偏，支持一键批准或自动吸收）。
  - `usage_logs`：商业审计与用量表（每次 AI 回复的模型、耗时、估算/实际 Token、触发状态、是否命中安全拦截）。

---

### 3. 通道适配层 (`app/adapters/`)

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\adapters\base.py`
- 定义统一数据协议 `InboundMessage`、`OutboundMessage`（含 `msg_type` 与 `media_url` 预留位）与抽象基类 `ChannelAdapter`。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\adapters\mock_adapter.py`
- 内置模拟微信适配器，与 Web 控制台的“模拟微信聊天”页面直连，记录并即时回显 AI 回复（含引用了哪些历史记录/知识库/裁判得分的调试信息）。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\adapters\webhook_adapter.py`
- 标准 HTTP Webhook 适配器：
  - 接收外部微信网关推送的 `POST /api/webhook/inbound`（支持 `X-Webhook-Secret` 签名校验）。
  - 回复时异步向配置的 `outbound_webhook_url` 发送标准 JSON 载荷。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\adapters\pc_hook_stub.py`
- 预留的本机 PC Hook / UIA 适配器模板与对接说明，展示只需实现 2 个方法即可接入本地客户端通道。

---

### 4. AI 客服核心与知识库层 (`app/core/` & `app/knowledge/`)

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\knowledge\provider.py`
- 抽象 `KnowledgeProvider` 接口及默认实现 `SQLiteKnowledgeProvider`：
  - 支持导入 Markdown/TXT/CSV/JSON 文档自动分块入库。
  - 支持从导入的微信历史聊天记录中**自动配对（客户提问 → 你的真实回复）**并存为 `style_pair`（话术风格库）。
  - 基于中文分词友好查询 + SQLite FTS5 排序，同时检索「业务知识 FAQ」和「最像当前场景的历史回复样例」。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\knowledge\presets.py`
- 内置 3 套开箱即用的中文话术与知识库预设模板包（一键导入，小白零门槛起步）：
  1. **通用电商/商品客服话术包**（问候、询价、催发货、退换货安抚、情绪降温和缓收尾等标准高情商话术）。
  2. **高情商微信群聊/朋友测试模板**（自然接梗、轻松幽默、不端着、避免机械“您好请问有什么可以帮您”的群聊风格样例）。
  3. **通用业务咨询与留资接待模板**（介绍服务、了解需求、引导加好友/留联系方式的柔和话术）。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\core\learner.py`
- 「边聊边学」自学习提升引擎（专为微信群朋友测试与长期演进设计）：
  - **自动群友/客户记忆沉淀**：每轮对话后自动提炼关键事实（称呼、偏好、刚聊的话题）更新到 `contacts.summary`。
  - **一键正向强化 & 纠偏教学**：对 AI 的任意回复支持「👍 收藏为优质话术」或「✏️ 填写更理想的回答」，立刻写入 `style_pair` 知识库，下一次遇到同类问题立即按新教法回复。
  - **自动学习候补池（防带偏机制）**：自动识别有价值的高频问答写入 `learning_candidates`；默认进候补池等你一键点「批准入库」，也可在设置里开启「自动学习模式」直接吸收。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\core\importer.py`
- 历史微信聊天记录解析器：支持主流导出格式（JSON、CSV、通用 TXT 聊天记录），去重写入 `messages` 表，并可一键勾选“同步提炼为话术风格库”。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\core\llm_client.py`
- 统一 OpenAI 兼容异步客户端（基于 `httpx`，零额外重依赖），支持：
  - 任意 OpenAI 兼容接口（DeepSeek / 豆包 Ark / 通义千问 / Ollama / OpenAI）。
  - 内置 `mock` 演示模式（无需 Key 也能基于检索到的知识库与历史记录生成结构化回复，方便初次上手和自动化测试）。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\core\guardrails.py`
- 合法合规安全过滤（违禁词/敏感词检测与礼貌拒答）+ 频率限制（单联系人冷却、每分钟全局上限）+ 拟人回复延迟计算。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\core\engine.py`
- 核心编排引擎（覆盖 P0 + P1 + P2）：
  - **消息防抖器（Debouncer）**：同一客户在配置窗口（如 2~5 秒）内连续发多条短消息时自动合并为一条语义完整的问题再回复。
  - **访问控制**：校验黑/白名单模式、单人暂停开关、非文字消息礼貌兜底回复。
  - **P2 群聊免 `@` 裁判器**：当群消息未 `@` 机器人且开启了“群聊智能插话”时，先检查群冷却时间与关键词/轻量裁判判定，高置信度才生成回复。
  - **Prompt 组装**：人设 System Prompt + 业务知识库命中片段 + 历史话术风格样例（Few-shot）+ 该客户长期历史对话上下文。

---

### 5. Web API 与前端中文控制台 (`app/api/` & `web/`)

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\main.py`
- FastAPI 主入口，挂载 API 路由与 `web/` 静态资源，内置简单的管理员密码登录（支持 `.env` 或首次配置，颁发 Session Token，兼顾小白省心与商业基础安全）。

#### [NEW] `d:\Agent协助区\wechat-ai-cs\app\api\routes.py`
- 完整 REST API：
  - 登录鉴权 `/api/auth/login`
  - 模拟微信发消息 & 拉取会话 `/api/mock/send`, `/api/contacts`, `/api/contacts/{id}/messages`, `/api/contacts/{id}/settings`
  - 历史聊天记录导入 `/api/import/chat-history`
  - 知识库增删查、一键导入预设话术模板包、检索测试 `/api/knowledge`, `/api/knowledge/presets`, `/api/knowledge/search`
  - 自学习与纠偏教学 `/api/learning/feedback`（点赞/纠偏入库）、`/api/learning/candidates`（查看/批准/忽略候补学习条目）
  - 系统设置（LLM、人设、黑白名单、风控、P2 群裁判、Webhook 配置）`/api/settings`
  - Webhook 接入入口 `/api/webhook/inbound`
  - 运营统计与审计日志 `/api/stats`

#### [NEW] `d:\Agent协助区\wechat-ai-cs\web\index.html` & `web\app.js` & `web\styles.css`
- 干净现代的**全中文单页管理后台**（纯 HTML/CSS/JS，零 Node 构建依赖，小白双击即开），包含 5 个核心模块：
  1. **模拟微信聊天**：左侧会话列表（支持新建模拟私聊/模拟微信群），中间仿微信气泡聊天区（群聊支持一键勾选 `@小号` 或普通发言测 P2 插话；每条 AI 回复旁提供「👍 收藏话术 / ✏️ 教它更好回答」按钮），右侧实时显示 AI 思考依据（命中的知识库、参考的历史话术、群裁判得分）。
  2. **客户与聊天记录**：管理黑白名单、一键暂停/恢复单个客户 AI 回复、查看自动沉淀的客户/群友记忆摘要、导入历史聊天记录（附带示例模板下载/一键填入示例数据）。
  3. **知识库与自学习中心**：一键导入内置 3 套现成话术模板包、新增/上传 FAQ 文档、管理话术风格库、审核「边聊边学」候补池（一键批准或忽略）、在线测试检索命中效果。
  4. **人设与风控配置**：配置大模型 API（附 DeepSeek/豆包/通义千问快捷预设按钮）、客服人设、防抖秒数、限流频率、敏感词、P2 群聊插话开关与冷却时间。
  5. **通道接入与运营数据**：查看今日消息量/回复率/Token 消耗/拦截日志，以及标准 Webhook 接入地址与测试工具。

---

## Verification Plan

### Automated Tests
在 `d:\Agent协助区\wechat-ai-cs\tests\` 中编写 `pytest` 自动化测试套件，覆盖以下核心链路：
1. `test_db_and_knowledge.py`：验证 SQLite 建表、多账号 `account_id` 隔离、知识库文档入库与 FTS5 检索、历史聊天记录导入与问答风格配对提取。
2. `test_engine_p0_p1_p2.py`：
   - **P0**：验证私聊黑白名单拦截、单人暂停开关、跨轮历史聊天记录上下文注入、多条消息防抖合并、非文字消息兜底回复、合规敏感词拦截与限流。
   - **P1**：验证命中知识库 FAQ 与历史话术风格样例正确注入 Prompt。
   - **P2**：验证群聊被 `@` 必回、未 `@` 时经裁判器判定业务问题才回复、闲聊不插话、以及群冷却期内不重复插话。
3. `test_api_and_webhook.py`：使用 FastAPI `TestClient` 验证登录鉴权、模拟微信收发消息 API、导入 API、知识库 API 以及标准 Webhook 签名校验与回调流程。

执行命令：
```powershell
cd d:\Agent协助区\wechat-ai-cs
.\.venv\Scripts\python.exe -m pytest -v
```

### Manual Verification
1. 运行服务并访问 `http://127.0.0.1:8000`，验证管理台登录与 5 个中文功能页加载正常、无控制台报错。
2. 在「客户与聊天记录」页面点击导入示例历史聊天记录（含真实客服口吻对话），确认历史记录与话术风格库入库成功。
3. 在「模拟微信聊天」页面分别测试：
   - 私聊连续发 2 条消息 → 验证防抖合并并结合历史上下文回复；
   - 微信群里发送普通闲聊 → 验证 P2 裁判不乱插话；发送业务咨询或 `@小号` → 验证正常回复并在右侧面板看到命中的知识库与参考话术。
4. 在「人设与风控配置」页面测试切换真实 OpenAI 兼容 API（如用户提供 Key）或保持 Mock 模式运行，验证配置持久化生效。
