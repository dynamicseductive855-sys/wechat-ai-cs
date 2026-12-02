# 微信 AI 客服系统（wechat-ai-cs）

一个能在自己电脑上跑起来的「微信智能客服」小系统：读取聊天记录、学习你们的说话风格，
用大模型（或离线模拟）自动回复客户，并且带一个中文网页面板，点点鼠标就能用。

> 不需要会写代码。按下面的步骤做即可。

---

## 一、第一次使用（3 步）

1. 双击本目录里的 **`start.bat`**。
   - 脚本会自己检查 Python、创建 `.venv` 虚拟环境、安装依赖。
   - 首次启动约需 1~3 分钟（在装依赖），之后十几秒就好。
2. 浏览器会自动打开 <http://127.0.0.1:8000>（没打开就手动复制这个地址）。
3. 输入管理员密码登录。默认密码是 **`admin123`**。

> 想改密码：先关掉黑窗口，然后在启动前设置环境变量
> `set WECHAT_AI_ADMIN_PASSWORD=你的新密码`（或在系统环境变量里加一条），再运行 `start.bat`。

---

## 二、界面上有 5 个模块

| 模块 | 用来做什么 |
| --- | --- |
| 模拟微信聊天 | 不用真的连微信，先在网页里"假装"客户发消息，看看 AI 怎么回、依据是什么 |
| 客户与聊天记录 | 看所有客户、导入历史聊天记录（支持 txt / csv / json）、给客户单独设置名单与暂停 |
| 知识库与自学习 | 录入常见问答、一键导入行业预设包、检索知识、审核 AI 自己攒的"候补话术" |
| 人设与风控配置 | 设置客服人设、回复风格、敏感词、黑白名单、群聊规则、接口参数 |
| 通道接入与运营数据 | 配置 Webhook 通道，查看消息量、拦截量、回复率 |

---

## 三、两种回复模式

- **Mock（离线模拟）**：不联网、不花钱，直接用知识库和话术库拼回复。**建议先用它把话术调好。**
- **DeepSeek / OpenAI 兼容接口**：在「人设与风控配置」里填 `Base URL`、`模型名`、`API Key`，
  例如 `https://api.deepseek.com/v1` + `deepseek-chat`。填了 Key 才会真正调用大模型。

> Key 只保存在你本机的 `data/` 目录里，页面上永远只显示 `sk-****abcd` 这种掩码。

---

## 四、接入真实微信（可选）

系统本身不破解微信，只提供标准 Webhook：

- 入站地址：`POST http://127.0.0.1:8000/api/webhook/inbound`
- 如果配置了 `webhook_secret`，请求必须带请求头 `X-Webhook-Secret: <你的密钥>`
- 出站：填「出站 Webhook 地址」后，每条回复会**后台异步推送**到你的中转服务（带同一个密钥头；失败自动重试 3 次，仍失败只在运营数据里记一条「回调失败」，不会阻塞或骚扰客户）
- **安全提醒：默认只监听 `127.0.0.1`，本机之外访问不到。如果你把服务暴露到公网（`WECHAT_AI_HOST=0.0.0.0` 或用反向代理），必须先在「通道接入与运营数据」里设置 Webhook 密钥，否则入站回调会被直接拒绝（403），启动日志也会告警。**
- **对外部署必须改默认密码**：不设 `WECHAT_AI_ADMIN_PASSWORD` 时默认 `admin123`；一旦服务可被外部访问（绑定地址 / 来源地址 / `Host` 头任一非回环），仍用默认密码的登录会被拒绝（403）并在启动日志告警。
- **登录失败限流**：同一来源 IP 60 秒内失败 15 次后返回 429，窗口滚动恢复。
- **运行方式：只支持单进程单 worker**（限流窗口、群冷却、防抖缓冲都在内存里）。用 `--workers 2` 之类的多进程启动会让限流和防抖失效。

配合常见的中转工具（例如把企业微信/公众号消息转成 HTTP 的服务）即可上线。

### 4.1 如何接入真实微信 4.2 群聊（小号测试）

不想自己写中转服务时，仓库里带了一个现成的桥接器：它用开源库
[`wechatauto-replica`](https://github.com/fanyuantaier/wechatauto-replica)（Apache-2.0）
**只读**微信本机消息库、用 UI 自动化把回复打出去，所以：

> **务必用小号**。挂着微信的电脑就等于挂着这个机器人，账号风险由你承担。
> 桥接器不会改微信数据、不会绕过任何风控，也**不会**自动加好友/拉群。

**三步步：**

1. 装桥接依赖（只装进本项目 `.venv`，不动系统 Python）：

   ```bat
   .venv\Scripts\python.exe -m pip install wechatauto-replica
   .venv\Scripts\python.exe -c "import wechatauto; print(wechatauto.__file__)"
   ```

2. 填配置：复制 `bridge_config.example.json` 为 `bridge_config.json`，至少改这两项：

   ```json
   {
     "listen_chats": ["朋友测试群"],   // 要监听的群名（必须显式写，留空会拒绝启动）
     "bot_aliases": ["小助手"],         // 群里 @ 哪个名字算叫我；会自动加上小号昵称
     "api_base": "http://127.0.0.1:8000",
     "webhook_secret": "",              // 与服务端「通道接入」里配的密钥一致
     "dry_run": true,                   // 先 true 观摩，确认无误再改 false
     "http_timeout": 15                 // 调大模型最多等多少秒
   }
   ```

3. 启动：先确保 `start.bat` 已经把 AI 客服跑起来，再双击
   **`start_wechat_bridge.bat`**。想看 AI 会怎么回但先不发出去，用：

   ```bat
   start_wechat_bridge.bat --dry-run
   ```

**它内置的几条保护**（都是踩过的坑）：

| 保护 | 不做会怎样 |
|---|---|
| 只监听 `listen_chats` 里写的会话 | 机器人会对着你所有群、所有好友说话 |
| 跳过自己发的消息 | AI 回复→入库→再次触发→再回复，无限自激 |
| 群聊/私聊里认不出发送人就跳过（fail-closed） | 真实 SDK 没有 `is_self` 字段；私聊里拿会话 id 冒充发送人，遇到自己发的那条就是自己回自己 |
| 可重试失败抛给 SDK 做有限重试 | 回调不抛异常，SDK 就把水位推过去，这条消息再也没人管（静默丢消息） |
| 关机时先关重试闸门、等在途回调排空再落盘 | 关机瞬间还在重试会白等 3 轮；提前落盘会丢掉最后一条的处理结果 |
| 关机时没送出去的消息进 `pending_retries`，下次启动自动补发 | 闸门一关 SDK 就推进水位，这条消息重启后再也不会被吐出来（静默丢件） |
| 丢弃启动前的历史消息 | 刚启动就把群里几百条旧消息全回一遍 |
| 发送串行化（单锁） | `quick_send` 操作当前窗口，多群并发会错发到别的群 |
| 检查 `WxResponse.is_success` | UI 没找到窗口时其实没发出去，却当成已回复 |
| `external_message_id` 带分片 + 幂等 | `local_id` 只在分片内唯一，漏掉 `shard` 会跨分片撞车丢消息 |
| 默认 `dry_run=true` | 第一次就把没调好的话术发给真人 |

---

## 五、给开发者

```bash
.venv\Scripts\python.exe -m pytest tests -q                 # 单元测试
.venv\Scripts\python.exe -m pytest tests\e2e -q             # 黑盒 E2E（会自己起服务、开 Edge）
```

目录结构：

```
app/            后端（db 数据层 / knowledge 知识库 / core 引擎 / adapters 通道 / api 接口）
web/            纯 HTML+CSS+JS 控制台（零构建、零 CDN）
tests/          单元测试 + tests/e2e 黑盒验收
data/           运行后自动生成的数据库与配置（不要提交到 git）
docs/           需求/验收/审查文档 + 界面截图（screenshots/）
_debug_scripts/ 临时调试与截图脚本（按 AGENTS.md 约定，不放 docs/）
start.bat       一键启动（Windows）
```

技术栈：FastAPI + SQLite(FTS5) + httpx + 原生前端。

---

## 六、常见问题

- **双击 start.bat 闪一下就没了**：说明 Python 没装好，先在命令行执行 `py -3 --version` 看是否有输出。
- **浏览器打开是空白**：等 5 秒刷新；仍空白就看黑窗口里的报错。
- **回复很慢**：在「人设与风控配置」里把「回复延迟」调小，或先用 Mock 模式。
- **不想让它回某个人**：在「客户与聊天记录」里把该客户的「AI 暂停」打开。

---

## 界面速览（截图取自真实运行）

| 模块 | 截图 |
| --- | --- |
| 模拟微信聊天 + 思考依据 | `docs/screenshots/02-chat-debug.png` |
| 客户与聊天记录 | `docs/screenshots/03-contacts.png` |
| 知识库与自学习 | `docs/screenshots/04-knowledge.png` |
| 人设与风控配置 | `docs/screenshots/05-settings.png` |
| 通道接入与运营数据 | `docs/screenshots/06-channel.png` |
| 手机端（390×844） | `docs/screenshots/07-mobile-chat.png`、`docs/screenshots/08-mobile-knowledge.png` |

重新生成：

```
.\.venv\Scripts\python.exe _debug_scripts\capture_ui.py
```

## 自测

```
# 单测 + 117 个黑盒 E2E（共 278 个用例）
.\.venv\Scripts\python.exe -m pytest tests -q
```

- 单测：`test_db_and_knowledge.py`（13）、`test_engine_p0_p1_p2.py`（22）、`test_api_and_webhook.py`（43）、`test_review_r1_fixes.py`（19，幂等迁移/事务回滚/契约范围校验） + `test_review_r2_fixes.py`（13，R2 并发/隔离）+ `test_review_r3_fixes.py`（15，R3 前端/打包）
  - `test_review_r4_fixes.py`（18，R4 终审：对外暴露防护/登录限流与默认密码/共享 rules 校验/关闭顺序/锁回收/载荷 422）
  - `test_review_r5_fixes.py`（12，R5 签字前定点：login-soft 共用防护 / 回调脱敏 / 检索竞态 / 启动告警精准化）
- E2E：`tests/e2e/` 四个层级（117）
- 测试偏差（4 处，均有理由）见 `docs/TEST_DEVIATIONS.md`

### R2：并发与不可信内容隔离

- **去抖不悬挂**：同一联系人去抖窗口的 flush 任务由引擎持有，leader 用 `asyncio.shield()` 等待；
  leader 被取消不会连带取消 flush，pending 一定会被清理（异常时返回 `suppressed_reason="error"`）。
- **同一联系人单飞**：`(账号, 联系人)` 级别的 `asyncio.Lock` 覆盖「生成 → 落库 → 冷却 → 画像」整轮，
  并发消息排队进下一轮，不会出现两条并发回复。
- **限流不可穿透**：进入生成前用原子 `try_reserve()` 预占配额（无 `await` 间隙），异常或合规兜底会归还；
  `global_rate_limit_per_min = 0` 表示不限制。
- **不可信内容不进化 system**：知识库命中、优质话术、客户画像统一作为「参考资料」单独一条 user 消息，
  用 `<<<REF ... >>>` 定界并转义定界符字面量；system 只放人设与安全指令。`auto_learn` 默认关闭，
  自动吸收与人工提升都要过注入检测，成功入库记 `source`。
- **失败可观测且脱敏**：`EngineDebug.llm_mode`（`openai`/`mock`/`fallback`）与 `fallback_reason`
  （`no_api_key`/`timeout`/`network`/`http_4xx`/`http_5xx`/`bad_json`/`empty_content`/`error`）
  同步写入 `usage_logs`；日志只记异常类别与状态码，不记正文、URL、Key。

