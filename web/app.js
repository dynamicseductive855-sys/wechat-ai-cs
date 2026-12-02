/* 微信 AI 客服 · 本地控制台前端逻辑
   纯原生 JS，无构建、无外部依赖。所有网络请求都包了 try/catch，
   任何异常只在界面提示，不会往控制台抛错误。 */
(function () {
  "use strict";

  var TOKEN_KEY = "wechat-ai-cs-token";
  var state = {
    token: "",
    accountId: "",
    contacts: [],
    activeContactId: "",
    messages: [],
    settings: null,
    presets: [],
    candidates: [],
    knowledge: [],
    stats: null,
    lastNote: "",
    msgSeq: 0,
    searchSeq: 0
  };

  /* ---------------- 基础工具 ---------------- */

  function $(id) {
    return document.getElementById(id);
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(message, isError) {
    var toast = $("toast");
    if (!toast) return;
    toast.textContent = message;
    toast.classList.toggle("is-error", !!isError);
    toast.classList.add("is-show");
    window.clearTimeout(showToast._timer);
    showToast._timer = window.setTimeout(function () {
      toast.classList.remove("is-show");
    }, 2600);
  }

  function setHint(id, message, kind) {
    var node = $(id);
    if (!node) return;
    node.textContent = message || "";
    node.classList.remove("is-ok", "is-error");
    if (kind) node.classList.add(kind === "ok" ? "is-ok" : "is-error");
  }

  function splitList(value) {
    return String(value || "")
      .split(/[,，\n]/)
      .map(function (item) {
        return item.trim();
      })
      .filter(function (item) {
        return item.length > 0;
      });
  }

  function joinList(value) {
    return Array.isArray(value) ? value.join(", ") : "";
  }

  function pct(value) {
    var num = Number(value);
    if (!isFinite(num)) return "0%";
    // 后端 reply_rate 是 0..1 的小数，这里统一转成百分比展示
    var ratio = num > 1 ? num / 100 : num;
    return (ratio * 100).toFixed(1) + "%";
  }

  /* ---------------- HTTP ---------------- */

  // 401 统一处理：JSON 请求与 FormData 上传共用同一套「清 Token → 回登录页」逻辑，
  // 避免某一条链路漏掉导致页面卡在「看起来还登录着」的假状态。
  function handleAuthFailure(status) {
    if (status === 401 && state.token) {
      handleLogout(true);
      showToast("登录已过期，请重新输入密码", true);
      return true;
    }
    return false;
  }

  function api(path, options) {
    var opts = options || {};
    var headers = { "Content-Type": "application/json" };
    if (state.token) headers.Authorization = "Bearer " + state.token;
    var init = {
      method: opts.method || "GET",
      headers: headers
    };
    if (opts.body !== undefined) init.body = JSON.stringify(opts.body);

    return fetch(path, init).then(function (response) {
      return response
        .text()
        .then(function (raw) {
          var data = null;
          if (raw) {
            try {
              data = JSON.parse(raw);
            } catch (err) {
              data = { detail: raw.slice(0, 300) };
            }
          }
          if (!response.ok) {
            var detail = data && (data.detail || data.message || data.error);
            if (typeof detail !== "string") detail = "请求失败（HTTP " + response.status + "）";
            handleAuthFailure(response.status);
            throw new Error(detail);
          }
          return data || {};
        });
    });
  }

  function apiForm(path, formData) {
    var headers = {};
    if (state.token) headers.Authorization = "Bearer " + state.token;
    return fetch(path, { method: "POST", headers: headers, body: formData }).then(function (response) {
      return response.text().then(function (raw) {
        var data = {};
        if (raw) {
          try {
            data = JSON.parse(raw);
          } catch (err) {
            data = {};
          }
        }
        if (!response.ok) {
          var detail = data.detail || data.message || "上传失败（HTTP " + response.status + "）";
          if (typeof detail !== "string") detail = "上传失败（HTTP " + response.status + "）";
          handleAuthFailure(response.status);
          throw new Error(detail);
        }
        return data;
      });
    });
  }

  /* ---------------- 登录 ---------------- */

  function showLogin() {
    var mask = $("login-mask");
    var shell = $("app-shell");
    if (mask) mask.hidden = false;
    if (shell) shell.hidden = true;
  }

  function showApp() {
    var mask = $("login-mask");
    var shell = $("app-shell");
    if (mask) mask.hidden = true;
    if (shell) shell.hidden = false;
  }

  function handleLogout(silent) {
    state.token = "";
    state.contacts = [];
    state.messages = [];
    state.activeContactId = "";
    try {
      window.localStorage.removeItem(TOKEN_KEY);
    } catch (err) {
      /* 隐私模式下 localStorage 可能不可用，忽略即可 */
    }
    showLogin();
    if (!silent) showToast("已退出登录");
  }

  function login(password) {
    // 用 login-soft：密码错误时后端返回 200 + ok:false，
    // 避免浏览器把 401 记成一条 console error（控制台验收要求零报错）。
    return api("/api/auth/login-soft", { method: "POST", body: { password: password } })
      .then(function (data) {
        if (!data || data.ok === false) {
          throw new Error((data && data.message) || "密码错误，请重新输入");
        }
        if (!data.token) throw new Error("登录响应缺少 token");
        state.token = data.token;
        try {
          window.localStorage.setItem(TOKEN_KEY, data.token);
        } catch (err) {
          /* 忽略存储不可用 */
        }
        return bootstrap();
      });
  }

  /* ---------------- 启动与模块切换 ---------------- */

  function switchModule(name) {
    var buttons = document.querySelectorAll("#module-nav .nav-item");
    for (var i = 0; i < buttons.length; i += 1) {
      var btn = buttons[i];
      var active = btn.getAttribute("data-module") === name;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
    var panels = document.querySelectorAll(".module");
    for (var j = 0; j < panels.length; j += 1) {
      panels[j].classList.toggle("is-active", panels[j].id === "module-" + name);
    }
    if (name === "knowledge") loadKnowledge();
    if (name === "channel") loadStats();
    if (name === "settings") loadSettings();
  }

  function bootstrap() {
    return api("/api/auth/me")
      .then(function () {
        showApp();
        return Promise.all([loadSettings(), loadContacts(), loadPresets()]);
      })
      .then(function () {
        switchModule("chat");
      })
      .catch(function (err) {
        handleLogout(true);
        throw err;
      });
  }

  /* ---------------- 设置 ---------------- */

  function fillSettings(settings) {
    if (!settings) return;
    state.settings = settings;
    state.accountId = settings.account_id || state.accountId;
    var rules = settings.rules || {};

    if ($("set-name")) $("set-name").value = settings.name || "";
    if ($("set-aliases")) $("set-aliases").value = joinList(settings.bot_aliases);
    if ($("set-prompt")) $("set-prompt").value = settings.system_prompt || "";
    if ($("set-mode")) $("set-mode").value = settings.llm_mode || "mock";
    if ($("set-temperature")) $("set-temperature").value = settings.llm_temperature != null ? settings.llm_temperature : 0.7;
    if ($("set-base-url")) $("set-base-url").value = settings.llm_base_url || "";
    if ($("set-model")) $("set-model").value = settings.llm_model || "";
    if ($("set-api-key")) $("set-api-key").value = "";

    setHint(
      "api-key-hint",
      settings.has_api_key ? "已保存 API Key：" + (settings.llm_api_key_masked || "****") + "（留空表示不修改）" : "尚未配置 API Key，当前会用 Mock 离线模式回复",
      settings.has_api_key ? "ok" : ""
    );

    if ($("set-dm-mode")) $("set-dm-mode").value = rules.dm_list_mode || "all";
    if ($("set-rate")) $("set-rate").value = rules.global_rate_limit_per_min != null ? rules.global_rate_limit_per_min : 30;
    if ($("set-debounce")) $("set-debounce").value = rules.debounce_seconds != null ? rules.debounce_seconds : 2;
    if ($("set-cooldown")) $("set-cooldown").value = rules.contact_cooldown_seconds != null ? rules.contact_cooldown_seconds : 3;
    if ($("set-delay-min")) $("set-delay-min").value = rules.reply_delay_min_ms != null ? rules.reply_delay_min_ms : 200;
    if ($("set-delay-max")) $("set-delay-max").value = rules.reply_delay_max_ms != null ? rules.reply_delay_max_ms : 600;
    if ($("set-sensitive")) $("set-sensitive").value = joinList(rules.sensitive_words);
    if ($("set-p2-enabled")) $("set-p2-enabled").checked = !!rules.p2_group_judge_enabled;
    if ($("set-p2-threshold")) $("set-p2-threshold").value = rules.p2_judge_threshold != null ? rules.p2_judge_threshold : 0.65;
    if ($("set-auto-learn")) $("set-auto-learn").checked = !!rules.auto_learn;
    if ($("set-webhook-secret")) $("set-webhook-secret").value = rules.webhook_secret || "";
    if ($("set-outbound-url")) $("set-outbound-url").value = rules.outbound_webhook_url || "";

    var modePill = $("mode-pill");
    if (modePill) modePill.textContent = settings.llm_mode === "openai" ? (settings.has_api_key ? "OpenAI 兼容模式" : "OpenAI 模式 · 缺 Key") : "Mock 模式";
  }

  function loadSettings() {
    return api("/api/settings")
      .then(function (data) {
        fillSettings(data);
      })
      .catch(function (err) {
        showToast("读取配置失败：" + err.message, true);
      });
  }

  function collectSettingsPayload() {
    var payload = {
      name: $("set-name") ? $("set-name").value.trim() : "",
      bot_aliases: splitList($("set-aliases") ? $("set-aliases").value : ""),
      system_prompt: $("set-prompt") ? $("set-prompt").value : "",
      llm_mode: $("set-mode") ? $("set-mode").value : "mock",
      llm_base_url: $("set-base-url") ? $("set-base-url").value.trim() : "",
      llm_model: $("set-model") ? $("set-model").value.trim() : "",
      llm_temperature: Number($("set-temperature") ? $("set-temperature").value : 0.7),
      rules: {
        dm_list_mode: $("set-dm-mode") ? $("set-dm-mode").value : "all",
        global_rate_limit_per_min: Number($("set-rate") ? $("set-rate").value : 30),
        debounce_seconds: Number($("set-debounce") ? $("set-debounce").value : 2),
        contact_cooldown_seconds: Number($("set-cooldown") ? $("set-cooldown").value : 3),
        reply_delay_min_ms: Number($("set-delay-min") ? $("set-delay-min").value : 200),
        reply_delay_max_ms: Number($("set-delay-max") ? $("set-delay-max").value : 600),
        sensitive_words: splitList($("set-sensitive") ? $("set-sensitive").value : ""),
        p2_group_judge_enabled: $("set-p2-enabled") ? $("set-p2-enabled").checked : true,
        p2_judge_threshold: Number($("set-p2-threshold") ? $("set-p2-threshold").value : 0.65),
        auto_learn: $("set-auto-learn") ? $("set-auto-learn").checked : false,
        webhook_secret: $("set-webhook-secret") ? $("set-webhook-secret").value.trim() : "",
        outbound_webhook_url: $("set-outbound-url") ? $("set-outbound-url").value.trim() : ""
      }
    };
    var apiKey = $("set-api-key") ? $("set-api-key").value : "";
    if (apiKey !== "") payload.llm_api_key = apiKey;
    return payload;
  }

  function saveSettings() {
    var payload = collectSettingsPayload();
    if (!payload.bot_aliases.length) {
      showToast("机器人别名至少要填一个", true);
      return Promise.resolve();
    }
    return api("/api/settings", { method: "PUT", body: payload })
      .then(function (data) {
        fillSettings(data);
        showToast("配置已保存");
      })
      .catch(function (err) {
        showToast("保存失败：" + err.message, true);
      });
  }

  /* ---------------- 客户 ---------------- */

  function contactLabel(contact) {
    if (!contact) return "未命名客户";
    return contact.nickname || contact.contact_id;
  }

  function renderContacts() {
    var listNode = $("chat-contact-list");
    var tableNode = $("contacts-table-body");

    if (listNode) {
      listNode.textContent = "";
      if (!state.contacts.length) {
        listNode.appendChild(el("p", "empty-tip", "还没有客户，点右上角「新建测试客户」。"));
      }
      state.contacts.forEach(function (contact) {
        var btn = el("button", "chat-peer", contactLabel(contact));
        btn.type = "button";
        btn.appendChild(el("small", "", (contact.is_group ? "群聊" : "私聊") + " · " + (contact.ai_paused ? "AI 已暂停" : "AI 在线")));
        if (contact.contact_id === state.activeContactId) btn.classList.add("is-active");
        btn.addEventListener("click", function () {
          selectContact(contact.contact_id);
        });
        listNode.appendChild(btn);
      });
    }

    if (tableNode) {
      tableNode.textContent = "";
      if (!state.contacts.length) {
        var emptyRow = el("tr");
        var emptyCell = el("td", "muted", "暂无客户");
        emptyCell.colSpan = 5;
        emptyRow.appendChild(emptyCell);
        tableNode.appendChild(emptyRow);
      }
      state.contacts.forEach(function (contact) {
        var row = el("tr");
        row.appendChild(el("td", "", contactLabel(contact)));
        row.appendChild(el("td", "", contact.is_group ? "群聊" : "私聊"));

        var listCell = el("td");
        var listTag = el("span", "tag", contact.list_type === "whitelist" ? "白名单" : contact.list_type === "blacklist" ? "黑名单" : "普通");
        if (contact.list_type === "whitelist") listTag.classList.add("tag-ok");
        if (contact.list_type === "blacklist") listTag.classList.add("tag-danger");
        listCell.appendChild(listTag);
        row.appendChild(listCell);

        var aiCell = el("td");
        aiCell.appendChild(el("span", "tag " + (contact.ai_paused ? "tag-warn" : "tag-ok"), contact.ai_paused ? "已暂停" : "在线"));
        row.appendChild(aiCell);

        var opCell = el("td");
        var toggleBtn = el("button", "icon-btn", contact.ai_paused ? "恢复 AI" : "暂停 AI");
        toggleBtn.type = "button";
        toggleBtn.addEventListener("click", function () {
          updateContactSettings(contact.contact_id, { ai_paused: !contact.ai_paused });
        });
        var listBtn = el("button", "icon-btn", "切名单");
        listBtn.type = "button";
        listBtn.style.marginLeft = "6px";
        listBtn.addEventListener("click", function () {
          var next = contact.list_type === "normal" ? "whitelist" : contact.list_type === "whitelist" ? "blacklist" : "normal";
          updateContactSettings(contact.contact_id, { list_type: next });
        });
        opCell.appendChild(toggleBtn);
        opCell.appendChild(listBtn);
        row.appendChild(opCell);

        tableNode.appendChild(row);
      });
    }
  }

  function loadContacts() {
    return api("/api/contacts")
      .then(function (data) {
        state.contacts = Array.isArray(data.contacts) ? data.contacts : [];
        if (!state.activeContactId && state.contacts.length) {
          state.activeContactId = state.contacts[0].contact_id;
        }
        renderContacts();
        if (state.activeContactId) return loadMessages(state.activeContactId);
      })
      .catch(function (err) {
        showToast("读取客户失败：" + err.message, true);
      });
  }

  function applyModePreset(kind) {
    var modeSelect = $("set-mode");
    var baseUrl = $("set-base-url");
    var model = $("set-model");
    var hint = $("mode-switch-hint");
    if (modeSelect) modeSelect.value = kind === "deepseek" ? "openai" : "mock";
    if (kind === "deepseek") {
      if (baseUrl && !baseUrl.value.trim()) baseUrl.value = "https://api.deepseek.com/v1";
      if (model && !model.value.trim()) model.value = "deepseek-chat";
      if (hint) hint.textContent = "当前：DeepSeek 在线（需要 API Key，填好记得点保存）";
      showToast("已切到 DeepSeek 在线模式，填好 API Key 再保存");
    } else {
      if (hint) hint.textContent = "当前：Mock 离线（不花钱，适合先看效果）";
      showToast("已切到 Mock 离线模式");
    }
  }

  function toggleNewContactForm(show) {
    var form = $("new-contact-form");
    if (!form) return;
    var visible = typeof show === "boolean" ? show : form.hidden;
    form.hidden = !visible;
    if (visible && $("new-contact-nickname")) $("new-contact-nickname").focus();
  }

  function createContact() {
    var nameInput = $("new-contact-nickname");
    var typeSelect = $("new-contact-type");
    var nickname = nameInput ? nameInput.value.trim() : "";
    var isGroup = !!(typeSelect && typeSelect.value === "group");
    if (!nickname) {
      showToast("先填一个昵称，例如「小红书客户」", true);
      if (nameInput) nameInput.focus();
      return Promise.resolve();
    }
    var id = (isGroup ? "grp_" : "dm_") + Date.now().toString(36);
    return api("/api/contacts", {
      method: "POST",
      body: { contact_id: id, nickname: nickname, is_group: isGroup, list_type: "normal" }
    })
      .then(function (contact) {
        state.activeContactId = (contact && contact.contact_id) || id;
        if (nameInput) nameInput.value = "";
        toggleNewContactForm(false);
        return loadMessages(state.activeContactId).then(loadContacts);
      })
      .then(function () {
        showToast(isGroup ? "已新建群聊" : "已新建私聊");
      })
      .catch(function (err) {
        showToast("新建失败：" + err.message, true);
      });
  }

  function updateContactSettings(contactId, patch) {
    var body = { account_id: state.accountId };
    Object.keys(patch).forEach(function (key) {
      body[key] = patch[key];
    });
    return api("/api/contacts/" + encodeURIComponent(contactId) + "/settings", { method: "PATCH", body: body })
      .then(function () {
        return loadContacts();
      })
      .then(function () {
        showToast("客户设置已更新");
      })
      .catch(function (err) {
        showToast("更新失败：" + err.message, true);
      });
  }

  function selectContact(contactId) {
    state.activeContactId = contactId;
    renderContacts();
    loadMessages(contactId);
  }

  /* ---------------- 聊天 ---------------- */

  function renderBubbles() {
    var box = $("chat-bubbles");
    if (!box) return;
    box.textContent = "";

    var contact = state.contacts.filter(function (item) {
      return item.contact_id === state.activeContactId;
    })[0];

    if ($("chat-title")) $("chat-title").textContent = contact ? contactLabel(contact) : "未选择客户";
    if ($("chat-subtitle")) {
      $("chat-subtitle").textContent = contact
        ? (contact.is_group ? "群聊" : "私聊") + " · " + contact.contact_id
        : "从左侧选择或新建一个测试客户";
    }

    if (!state.messages.length) {
      box.appendChild(el("p", "empty-tip", "还没有消息，先发一条试试：例如「请问这款多少钱？」"));
      if (state.lastNote) box.appendChild(el("div", "bubble-note", state.lastNote));
      return;
    }

    state.messages.forEach(function (message) {
      var role = message.role === "assistant" ? "bot" : "user";
      var bubble = el("div", "bubble bubble-" + role);
      bubble.appendChild(el("span", "", message.content || "（空消息）"));
      var meta = el("span", "bubble-meta", (role === "bot" ? "AI 客服" : "客户") + " · " + (message.created_at || ""));
      bubble.appendChild(meta);

      if (role === "bot") {
        var prevUser = lastUserBefore(message.created_at);
        var actions = el("div", "bubble-actions");
        var likeBtn = el("button", "icon-btn", "👍 有用");
        likeBtn.type = "button";
        likeBtn.addEventListener("click", function () {
          sendFeedback("like", prevUser, message.content);
        });
        var fixBtn = el("button", "icon-btn", "✏️ 纠正");
        fixBtn.type = "button";
        fixBtn.addEventListener("click", function () {
          var better = window.prompt("输入更合适的回复（会作为话术存进知识库）：", message.content || "");
          if (better && better.trim()) sendFeedback("correct", prevUser, better.trim());
        });
        actions.appendChild(likeBtn);
        actions.appendChild(fixBtn);
        bubble.appendChild(actions);
      }

      box.appendChild(bubble);
    });

    if (state.lastNote) box.appendChild(el("div", "bubble-note", state.lastNote));

    box.scrollTop = box.scrollHeight;
  }

  function lastUserBefore(timestamp) {
    var text = "";
    state.messages.forEach(function (message) {
      if (message.role === "user" && (!timestamp || (message.created_at || "") <= timestamp)) {
        text = message.content || "";
      }
    });
    return text;
  }

  function loadMessages(contactId) {
    // 每次发起都占用一个令牌：响应回来时若已被更新的动作（选择会话 / 发送消息）取代，
    // 就丢弃这次结果，避免旧响应把刚渲染出来的新消息覆盖掉。
    var token = ++state.msgSeq;
    return api("/api/contacts/" + encodeURIComponent(contactId) + "/messages?limit=100")
      .then(function (data) {
        if (token !== state.msgSeq || contactId !== state.activeContactId) return;
        state.messages = Array.isArray(data.messages) ? data.messages : [];
        renderBubbles();
      })
      .catch(function (err) {
        showToast("读取聊天记录失败：" + err.message, true);
      });
  }

  function sendFeedback(action, question, reply) {
    if (!question) {
      showToast("还没找到对应的问题，先发一条消息吧", true);
      return;
    }
    api("/api/learning/feedback", {
      method: "POST",
      body: { action: action, question: question, reply: reply, contact_id: state.activeContactId }
    })
      .then(function () {
        showToast(action === "like" ? "已记为优质话术" : "已存为新话术");
        loadKnowledge();
      })
      .catch(function (err) {
        showToast("反馈失败：" + err.message, true);
      });
  }

  function renderDebug(debug) {
    var box = $("debug-body");
    if (!box) return;
    box.textContent = "";
    if (!debug) {
      box.appendChild(el("p", "empty-tip", "本次没有产生调试信息。"));
      return;
    }

    var rows = [
      ["命中知识", (debug.kb_hits || []).length + " 条"],
      ["命中的话术", (debug.style_hits || []).length + " 条"],
      ["群聊裁判", debug.judge_score === null || debug.judge_score === undefined ? "—" : Number(debug.judge_score).toFixed(3)],
      ["合并消息数", debug.merged_count || 0],
      ["敏感词拦截", debug.blocked_by_guardrail ? "是" : "否"],
      ["模型", debug.model || "—"],
      ["耗时", (debug.latency_ms || 0) + " ms"],
      ["token", debug.total_tokens || 0]
    ];
    rows.forEach(function (pair) {
      var row = el("div", "debug-row");
      row.appendChild(el("span", "", pair[0]));
      row.appendChild(el("b", "", pair[1]));
      box.appendChild(row);
    });

    if (debug.judge_reason) {
      var judge = el("div", "debug-block");
      judge.appendChild(el("h4", "", "裁判说明"));
      judge.appendChild(el("p", "", debug.judge_reason));
      box.appendChild(judge);
    }
    if (debug.contact_summary) {
      var summary = el("div", "debug-block");
      summary.appendChild(el("h4", "", "客户画像"));
      summary.appendChild(el("p", "", debug.contact_summary));
      box.appendChild(summary);
    }
    if (Array.isArray(debug.kb_hits) && debug.kb_hits.length) {
      var kb = el("div", "debug-block");
      kb.appendChild(el("h4", "", "知识库命中"));
      debug.kb_hits.forEach(function (hit) {
        kb.appendChild(el("p", "", "· " + (hit.title || "") + "：" + (hit.snippet || hit.content || "")));
      });
      box.appendChild(kb);
    }
  }

  function sendMessage(content, msgType, isGroup, mentioned) {
    var contactId = state.activeContactId;
    if (!contactId) {
      showToast("请先选择或新建一个客户", true);
      return Promise.resolve();
    }

    // 先同步把「客户说的话」画到界面上，再发请求：任何在途的 loadMessages 都会作废。
    var token = ++state.msgSeq;
    var stamp = new Date().toISOString().replace("T", " ").slice(0, 19);
    state.messages.push({
      role: "user",
      content: content,
      msg_type: msgType || "text",
      created_at: stamp
    });
    state.lastNote = "";
    renderBubbles();

    return api("/api/mock/send", {
      method: "POST",
      body: {
        account_id: state.accountId,
        contact_id: contactId,
        content: content,
        msg_type: msgType || "text",
        is_group: !!isGroup,
        is_mentioned: !!mentioned
      }
    })
      .then(function (data) {
        if (token !== state.msgSeq) return;
        // 立刻把这一轮渲染出来（不等第二次拉取），避免界面比服务端慢半拍
        if (data.replied && data.reply) {
          state.messages.push({ role: "assistant", content: data.reply, created_at: stamp });
          state.lastNote = "";
        } else if (data.suppressed_reason) {
          state.lastNote = "已静默：" + data.suppressed_reason + "（这条不会回复）";
          showToast("被风控规则静默：" + data.suppressed_reason);
        } else {
          state.lastNote = "";
          showToast("这条消息没有触发回复");
        }
        renderBubbles();
        renderDebug(data.debug);
        // 稍后再对一次账，保证与服务端历史一致（不阻塞界面）
        window.setTimeout(function () {
          if (token === state.msgSeq) loadMessages(contactId);
        }, 400);
      })
      .catch(function (err) {
        showToast("发送失败：" + err.message, true);
      });
  }

  /* ---------------- 导入 ---------------- */

  var SAMPLE_HISTORY = {
    contact_id: "sample_buyer_wang",
    messages: [
      { role: "customer", sender: "测试买家小王", content: "你好，我想问下这款连衣裙还有 M 码吗？" },
      { role: "assistant", sender: "小助手", content: "您好，M 码还有货的，浅驼色和米白色都齐，今天下单当天发出。" },
      { role: "customer", sender: "测试买家小王", content: "支持七天无理由退换吗？" },
      { role: "assistant", sender: "小助手", content: "支持的，签收七天内不影响二次销售都可以退换，运费我们承担。" },
      { role: "customer", sender: "测试买家小王", content: "会员有折扣吗？" },
      { role: "assistant", sender: "小助手", content: "有的，注册会员立享 9 折优惠，还能累积积分抵现。" }
    ]
  };

  function fillSampleHistory() {
    var box = $("import-text");
    var contact = $("import-contact");
    if (!box) return;
    box.value = JSON.stringify(SAMPLE_HISTORY, null, 2);
    if (contact) contact.value = SAMPLE_HISTORY.contact_id;
    setHint("import-hint", "已填入 6 条示例聊天记录，点下面「导入聊天记录」即可。", "ok");
    showToast("已填入示例聊天记录");
  }

  function importChat() {
    var text = $("import-text") ? $("import-text").value.trim() : "";
    var fileInput = $("import-file");
    var contactId = $("import-contact") ? $("import-contact").value.trim() : "";

    if (!text && (!fileInput || !fileInput.files || !fileInput.files.length)) {
      showToast("请粘贴聊天记录或选择一个文件", true);
      return Promise.resolve();
    }

    var request;
    if (fileInput && fileInput.files && fileInput.files.length) {
      var form = new FormData();
      form.append("file", fileInput.files[0]);
      if (contactId) form.append("contact_id", contactId);
      request = apiForm("/api/import/chat-history", form);
    } else {
      request = api("/api/import/chat-history", {
        method: "POST",
        body: { content: text, contact_id: contactId || undefined }
      });
    }

    setHint("import-hint", "正在导入…");
    return request
      .then(function (data) {
        setHint(
          "import-hint",
          "导入完成：新增 " + (data.inserted_messages || 0) + " 条，跳过重复 " + (data.skipped_duplicates || 0) + " 条，学到话术 " + (data.extracted_style_pairs || 0) + " 条。",
          "ok"
        );
        showToast("聊天记录已导入");
        return loadContacts();
      })
      .catch(function (err) {
        setHint("import-hint", "导入失败：" + err.message, "error");
      });
  }

  /* ---------------- 知识库 ---------------- */

  function renderKnowledge() {
    var tableNode = $("kb-table-body");
    if (!tableNode) return;
    tableNode.textContent = "";
    if (!state.knowledge.length) {
      var row = el("tr");
      var cell = el("td", "muted", "知识库还是空的，可以先用右侧「行业预设包」导入一批。");
      cell.colSpan = 4;
      row.appendChild(cell);
      tableNode.appendChild(row);
      return;
    }
    state.knowledge.forEach(function (item) {
      var tr = el("tr");
      tr.appendChild(el("td", "", item.item_type === "faq" ? "问答" : item.item_type === "style_pair" ? "话术" : "文档"));
      tr.appendChild(el("td", "truncate", item.title || ""));
      tr.appendChild(el("td", "truncate", item.content || ""));
      var opCell = el("td");
      var delBtn = el("button", "icon-btn", "删除");
      delBtn.type = "button";
      delBtn.addEventListener("click", function () {
        api("/api/knowledge/" + encodeURIComponent(item.id), { method: "DELETE" })
          .then(function () {
            showToast("已删除");
            loadKnowledge();
          })
          .catch(function (err) {
            showToast("删除失败：" + err.message, true);
          });
      });
      opCell.appendChild(delBtn);
      tr.appendChild(opCell);
      tableNode.appendChild(tr);
    });
  }

  function loadKnowledge() {
    return Promise.all([
      api("/api/knowledge?limit=100").catch(function () {
        return { items: [] };
      }),
      loadCandidates()
    ]).then(function (results) {
      state.knowledge = Array.isArray(results[0].items) ? results[0].items : [];
      renderKnowledge();
    });
  }

  function loadCandidates() {
    return api("/api/learning/candidates?status=pending")
      .then(function (data) {
        state.candidates = Array.isArray(data.candidates) ? data.candidates : [];
        renderCandidates();
      })
      .catch(function () {
        state.candidates = [];
        renderCandidates();
      });
  }

  function renderCandidates() {
    var box = $("candidate-list");
    if (!box) return;
    box.textContent = "";
    if (!state.candidates.length) {
      box.appendChild(el("p", "empty-tip", "暂时没有待审核的话术。"));
      return;
    }
    state.candidates.forEach(function (candidate) {
      var item = el("div", "list-item");
      var main = el("div", "list-item-main");
      main.appendChild(el("strong", "", candidate.question || "（无问题）"));
      main.appendChild(el("p", "", candidate.suggested_answer || "（无建议回复）"));
      item.appendChild(main);

      var actions = el("div", "list-item-actions");
      var okBtn = el("button", "icon-btn", "采用");
      okBtn.type = "button";
      okBtn.addEventListener("click", function () {
        reviewCandidate(candidate.id, "approve");
      });
      var noBtn = el("button", "icon-btn", "不要");
      noBtn.type = "button";
      noBtn.addEventListener("click", function () {
        reviewCandidate(candidate.id, "reject");
      });
      actions.appendChild(okBtn);
      actions.appendChild(noBtn);
      item.appendChild(actions);
      box.appendChild(item);
    });
  }

  function reviewCandidate(candidateId, decision) {
    return api("/api/learning/candidates/" + encodeURIComponent(candidateId) + "/review", {
      method: "POST",
      body: { decision: decision }
    })
      .then(function () {
        showToast(decision === "approve" ? "已采用并入库" : "已忽略");
        return loadKnowledge();
      })
      .catch(function (err) {
        showToast("审核失败：" + err.message, true);
      });
  }

  function addKnowledge() {
    var title = $("kb-title") ? $("kb-title").value.trim() : "";
    var content = $("kb-content") ? $("kb-content").value.trim() : "";
    if (!title || !content) {
      showToast("标题和内容都要填", true);
      return Promise.resolve();
    }
    return api("/api/knowledge", {
      method: "POST",
      body: {
        item_type: $("kb-type") ? $("kb-type").value : "faq",
        title: title,
        content: content,
        tags: $("kb-tags") ? $("kb-tags").value : ""
      }
    })
      .then(function () {
        if ($("kb-title")) $("kb-title").value = "";
        if ($("kb-content")) $("kb-content").value = "";
        if ($("kb-tags")) $("kb-tags").value = "";
        showToast("已加入知识库");
        return loadKnowledge();
      })
      .catch(function (err) {
        showToast("保存失败：" + err.message, true);
      });
  }

  // 上传文档（.md / .txt / .csv / .json）→ 走后端切片入库
  function uploadKnowledgeDoc() {
    var fileInput = $("kb-doc-file");
    var hint = $("kb-upload-hint");
    var file = fileInput && fileInput.files && fileInput.files.length ? fileInput.files[0] : null;
    if (!file) {
      showToast("先选一个文档（.md / .txt / .csv / .json）", true);
      return Promise.resolve();
    }
    var form = new FormData();
    form.append("file", file);
    form.append("item_type", "doc");
    form.append("tags", $("kb-doc-tags") ? $("kb-doc-tags").value.trim() : "");
    if (hint) hint.textContent = "正在上传 " + file.name + " …";
    return apiForm("/api/knowledge", form)
      .then(function (result) {
        var inserted = result.inserted != null ? result.inserted : 0;
        var skipped = result.skipped != null ? result.skipped : 0;
        var msg =
          "已从「" + (result.filename || file.name) + "」入库 " + inserted + " 条" +
          (skipped ? "，跳过 " + skipped + " 条（重复）" : "");
        if (hint) hint.textContent = msg;
        showToast(msg);
        if (fileInput) fileInput.value = "";
        return loadKnowledge();
      })
      .catch(function (err) {
        if (hint) hint.textContent = "上传失败：" + err.message;
        showToast("上传失败：" + err.message, true);
      });
  }

  function importRecommendedPreset() {
    var packs = state.presets || [];
    var packId = packs.length ? (packs[0].id || packs[0].pack_id || "") : "";
    if (!packId) {
      showToast("没有可用的预设包，先刷新一下页面", true);
      return Promise.resolve();
    }
    return api("/api/knowledge/presets", { method: "POST", body: { pack_id: packId } })
      .then(function (result) {
        showToast("已导入 " + (result.inserted || 0) + " 条，跳过 " + (result.skipped || 0) + " 条");
        return Promise.all([loadKnowledge(), loadPresets()]);
      })
      .catch(function (err) {
        showToast("导入失败：" + err.message, true);
      });
  }

  function loadPresets() {
    return api("/api/knowledge/presets")
      .then(function (data) {
        state.presets = Array.isArray(data.presets) ? data.presets : [];
        var box = $("preset-list");
        if (!box) return;
        box.textContent = "";
        if (!state.presets.length) {
          box.appendChild(el("p", "empty-tip", "没有可用的预设包。"));
          return;
        }
        state.presets.forEach(function (pack) {
          // 预设包契约字段：id / name / description / count（见 app/knowledge/presets.py）
          var packId = pack.id || pack.pack_id || "";
          var packCount = Number(pack.count != null ? pack.count : pack.item_count) || 0;
          var item = el("div", "preset-item");
          var text = el("div");
          text.appendChild(el("strong", "", pack.name || packId));
          text.appendChild(el("small", "", (pack.description || "") + " · " + packCount + " 条"));
          item.appendChild(text);
          var btn = el("button", "icon-btn", "导入");
          btn.type = "button";
          btn.addEventListener("click", function () {
            api("/api/knowledge/presets", { method: "POST", body: { pack_id: packId } })
              .then(function (result) {
                showToast("已导入 " + (result.inserted || 0) + " 条，跳过 " + (result.skipped || 0) + " 条");
                loadKnowledge();
              })
              .catch(function (err) {
                showToast("导入失败：" + err.message, true);
              });
          });
          item.appendChild(btn);
          box.appendChild(item);
        });
      })
      .catch(function () {
        /* 预设包接口不可用时保持空白，不打扰用户 */
      });
  }

  function searchKnowledge() {
    var query = $("kb-search") ? $("kb-search").value.trim() : "";
    var box = $("kb-search-result");
    if (!box) return;
    // 竞态保护：先领号再判空查询——否则「清空检索框」不会推进序号，
    // 上一个请求晚到的响应会把刚清空的结果又填回来（R5 #3）。
    var seq = ++state.searchSeq;
    if (!query) {
      box.textContent = "";
      return;
    }
    api("/api/knowledge/search?q=" + encodeURIComponent(query) + "&top_k=5")
      .then(function (data) {
        if (seq !== state.searchSeq) return;
        box.textContent = "";
        var hits = (data.faq_hits || []).concat(data.style_hits || []);
        if (!hits.length) {
          box.appendChild(el("p", "empty-tip", "没有检索到相关内容。"));
          return;
        }
        hits.forEach(function (hit) {
          var item = el("div", "list-item");
          var main = el("div", "list-item-main");
          main.appendChild(el("strong", "", hit.title || ""));
          main.appendChild(el("p", "", hit.snippet || hit.content || ""));
          item.appendChild(main);
          box.appendChild(item);
        });
      })
      .catch(function (err) {
        if (seq !== state.searchSeq) return;
        showToast("检索失败：" + err.message, true);
      });
  }

  /* ---------------- 统计 ---------------- */

  function renderStats(data) {
    if (!data) return;
    state.stats = data;
    if ($("stat-total")) $("stat-total").textContent = data.total_messages != null ? data.total_messages : 0;
    if ($("stat-replies")) $("stat-replies").textContent = data.total_replies != null ? data.total_replies : 0;
    if ($("stat-rate")) $("stat-rate").textContent = pct(data.reply_rate);
    if ($("stat-blocked")) $("stat-blocked").textContent = data.blocked_count != null ? data.blocked_count : 0;
    if ($("stat-suppressed")) $("stat-suppressed").textContent = data.suppressed_count != null ? data.suppressed_count : 0;
    if ($("stat-latency")) $("stat-latency").textContent = (data.avg_latency_ms != null ? data.avg_latency_ms : 0) + " ms";

    var logs = $("log-table-body");
    if (logs) {
      logs.textContent = "";
      var rows = Array.isArray(data.recent_logs) ? data.recent_logs : [];
      if (!rows.length) {
        var row = el("tr");
        var cell = el("td", "muted", "还没有消息记录。");
        cell.colSpan = 5;
        row.appendChild(cell);
        logs.appendChild(row);
      }
      rows.forEach(function (log) {
        var tr = el("tr");
        tr.appendChild(el("td", "", log.created_at || ""));
        tr.appendChild(el("td", "truncate", log.contact_id || ""));
        var statusCell = el("td");
        var tag = el("span", "tag", log.status || "");
        if (log.status === "replied") tag.classList.add("tag-ok");
        if (log.status === "suppressed") tag.classList.add("tag-warn");
        if (log.status === "fallback") tag.classList.add("tag-danger");
        statusCell.appendChild(tag);
        tr.appendChild(statusCell);
        tr.appendChild(el("td", "truncate", log.reason || "—"));
        tr.appendChild(el("td", "", (log.latency_ms != null ? log.latency_ms : 0) + " ms"));
        logs.appendChild(tr);
      });
    }
  }

  function loadStats() {
    return api("/api/stats")
      .then(function (data) {
        renderStats(data);
      })
      .catch(function (err) {
        showToast("读取运营数据失败：" + err.message, true);
      });
  }

  function clearDryRun() {
    api("/api/history/dry-run", { method: "DELETE" })
      .then(function () {
        showToast("已清理试跑记录");
        loadStats();
      })
      .catch(function (err) {
        showToast("清理失败：" + err.message, true);
      });
  }

  /* ---------------- 事件绑定 ---------------- */

  function testWebhook() {
    var box = $("webhook-test-result");
    var secretInput = $("set-webhook-secret");
    var secret = secretInput ? secretInput.value.trim() : "";
    var headers = { "Content-Type": "application/json" };
    if (secret) headers["X-Webhook-Secret"] = secret;
    var payload = {
      account_id: state.accountId,
      contact_id: "webhook_test_" + Date.now().toString(36),
      sender_name: "Webhook 测试客户",
      content: "请问这款还有 M 码吗？",
      is_group: false,
      msg_type: "text"
    };
    if (box) {
      box.hidden = false;
      box.textContent = "发送中…";
    }
    return fetch("/api/webhook/inbound", {
      method: "POST",
      headers: headers,
      body: JSON.stringify(payload)
    })
      .then(function (resp) {
        return resp.text().then(function (raw) {
          var pretty = raw;
          try {
            pretty = JSON.stringify(JSON.parse(raw), null, 2);
          } catch (err) {
            pretty = raw;
          }
          if (box) box.textContent = "HTTP " + resp.status + "\n" + pretty;
          showToast(resp.ok ? "Webhook 测试完成，HTTP " + resp.status : "Webhook 返回 HTTP " + resp.status, !resp.ok);
        });
      })
      .catch(function (err) {
        if (box) box.textContent = "请求失败：" + err.message;
        showToast("Webhook 测试失败：" + err.message, true);
      });
  }

  function bindEvents() {
    var loginForm = $("login-form");
    if (loginForm) {
      loginForm.addEventListener("submit", function (event) {
        event.preventDefault();
        var password = $("login-password") ? $("login-password").value : "";
        if (!password) {
          setHint("login-hint", "请输入管理员密码", "error");
          return;
        }
        setHint("login-hint", "正在登录…");
        login(password)
          .then(function () {
            setHint("login-hint", "");
            showToast("欢迎回来");
          })
          .catch(function (err) {
            setHint("login-hint", err.message || "登录失败", "error");
          });
      });
    }

    var logoutBtn = $("btn-logout");
    if (logoutBtn) logoutBtn.addEventListener("click", function () { handleLogout(false); });

    var nav = $("module-nav");
    if (nav) {
      nav.addEventListener("click", function (event) {
        var target = event.target;
        while (target && target !== nav && !target.getAttribute("data-module")) {
          target = target.parentNode;
        }
        if (target && target !== nav) switchModule(target.getAttribute("data-module"));
      });
    }

    var newContact = $("btn-new-contact");
    if (newContact) newContact.addEventListener("click", function () { toggleNewContactForm(); });
    var newGroup = $("btn-new-group");
    if (newGroup) {
      newGroup.addEventListener("click", function () {
        var typeSelect = $("new-contact-type");
        if (typeSelect) typeSelect.value = "group";
        toggleNewContactForm(true);
      });
    }
    var createBtn = $("btn-new-contact-create");
    if (createBtn) createBtn.addEventListener("click", createContact);
    var cancelBtn = $("btn-new-contact-cancel");
    if (cancelBtn) cancelBtn.addEventListener("click", function () { toggleNewContactForm(false); });
    var modeDs = $("btn-mode-deepseek");
    if (modeDs) modeDs.addEventListener("click", function () { applyModePreset("deepseek"); });
    var modeMock = $("btn-mode-mock");
    if (modeMock) modeMock.addEventListener("click", function () { applyModePreset("mock"); });
    var importPresetBtn = $("btn-import-preset");
    if (importPresetBtn) importPresetBtn.addEventListener("click", importRecommendedPreset);
    var webhookTestBtn = $("btn-webhook-test");
    if (webhookTestBtn) webhookTestBtn.addEventListener("click", testWebhook);
    var fillSampleBtn = $("btn-fill-sample");
    if (fillSampleBtn) fillSampleBtn.addEventListener("click", fillSampleHistory);
    var newNameInput = $("new-contact-nickname");
    if (newNameInput) {
      newNameInput.addEventListener("keydown", function (event) {
        if (event.key === "Enter") {
          event.preventDefault();
          createContact();
        }
      });
    }

    var composer = $("chat-composer");
    if (composer) {
      composer.addEventListener("submit", function (event) {
        event.preventDefault();
        var input = $("chat-input");
        var content = input ? input.value.trim() : "";
        var msgType = $("chat-msg-type") ? $("chat-msg-type").value : "text";
        if (msgType === "text" && !content) {
          showToast("先输入一句话吧", true);
          return;
        }
        if (input) input.value = "";
        sendMessage(content, msgType, $("chat-is-group") ? $("chat-is-group").checked : false, $("chat-mentioned") ? $("chat-mentioned").checked : false);
      });
    }

    var chatInput = $("chat-input");
    if (chatInput) {
      chatInput.addEventListener("keydown", function (event) {
        if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
          event.preventDefault();
          var content = chatInput.value.trim();
          var msgType = $("chat-msg-type") ? $("chat-msg-type").value : "text";
          if (msgType === "text" && !content) {
            showToast("先输入一句话吧", true);
            return;
          }
          chatInput.value = "";
          sendMessage(content, msgType, $("chat-is-group") ? $("chat-is-group").checked : false, $("chat-mentioned") ? $("chat-mentioned").checked : false);
        }
      });
    }

    var importBtn = $("btn-import");
    if (importBtn) importBtn.addEventListener("click", importChat);

    var kbAdd = $("btn-kb-add");
    if (kbAdd) kbAdd.addEventListener("click", addKnowledge);

    var kbUpload = $("btn-kb-upload");
    if (kbUpload) kbUpload.addEventListener("click", uploadKnowledgeDoc);

    var kbSearch = $("btn-kb-search");
    if (kbSearch) kbSearch.addEventListener("click", searchKnowledge);

    var searchInput = $("kb-search");
    if (searchInput) {
      searchInput.addEventListener("keydown", function (event) {
        if (event.key === "Enter") {
          event.preventDefault();
          searchKnowledge();
        }
      });
    }

    var saveSettingsBtn = $("btn-save-settings");
    if (saveSettingsBtn) saveSettingsBtn.addEventListener("click", saveSettings);

    var saveChannelBtn = $("btn-save-channel");
    if (saveChannelBtn) saveChannelBtn.addEventListener("click", saveSettings);

    var refreshBtn = $("btn-refresh-stats");
    if (refreshBtn) refreshBtn.addEventListener("click", loadStats);

    var clearBtn = $("btn-clear-dry");
    if (clearBtn) clearBtn.addEventListener("click", clearDryRun);
  }

  /* ---------------- 入口 ---------------- */

  function init() {
    bindEvents();
    var saved = "";
    try {
      saved = window.localStorage.getItem(TOKEN_KEY) || "";
    } catch (err) {
      saved = "";
    }
    if (!saved) {
      showLogin();
      return;
    }
    state.token = saved;
    bootstrap().catch(function () {
      showLogin();
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
