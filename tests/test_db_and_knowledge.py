"""M1 tests: config, SQLite WAL schema, account_id isolation, Chinese FTS5, presets, and importer."""

from __future__ import annotations

import importlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.core.importer import ChatHistoryImporter
from app.db.database import DEFAULT_RULES, Database
from app.knowledge.presets import import_preset_pack, list_presets
from app.knowledge.provider import SQLiteKnowledgeProvider


def test_config_side_effect_free_and_env_getters(monkeypatch, tmp_path: Path) -> None:
    nonexistent_data = tmp_path / "lazy_data_dir"
    monkeypatch.setenv("WECHAT_AI_DATA_DIR", str(nonexistent_data))
    monkeypatch.setenv("WECHAT_AI_DB_PATH", str(nonexistent_data / "custom.db"))
    monkeypatch.setenv("WECHAT_AI_ADMIN_PASSWORD", "secret999")
    monkeypatch.setenv("WECHAT_AI_TOKEN_SECRET", "tokensecret123")
    monkeypatch.setenv("WECHAT_AI_DEFAULT_ACCOUNT_ID", "acct_custom")

    import app.config as cfg

    importlib.reload(cfg)
    assert not nonexistent_data.exists()
    assert cfg.get_data_dir() == nonexistent_data
    assert cfg.get_db_path() == nonexistent_data / "custom.db"
    assert cfg.get_admin_password() == "secret999"
    assert cfg.get_token_secret() == "tokensecret123"
    assert cfg.get_default_account_id() == "acct_custom"


def test_schema_wal_and_default_account_rules(db: Database, db_path: Path) -> None:
    assert db_path.exists()
    assert db.get_journal_mode() == "wal"

    with sqlite3.connect(db_path) as raw_conn:
        rows = raw_conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
        table_names = {r[0] for r in rows}

    expected_tables = {
        "accounts",
        "contacts",
        "messages",
        "knowledge_items",
        "knowledge_fts",
        "learning_candidates",
        "usage_logs",
    }
    assert expected_tables.issubset(table_names)

    acct = db.get_account("default_bot")
    assert acct is not None
    assert acct["account_id"] == "default_bot"
    assert acct["llm_mode"] == "mock"
    assert isinstance(acct["bot_aliases"], list) and len(acct["bot_aliases"]) > 0

    rules = acct["rules"]
    for key, val in DEFAULT_RULES.items():
        assert key in rules
    assert rules["dm_list_mode"] == "all"
    assert rules["history_turns"] == 12
    assert rules["debounce_seconds"] == 2.0
    assert rules["reply_delay_min_ms"] == 200
    assert rules["reply_delay_max_ms"] == 600
    assert rules["contact_cooldown_seconds"] == 3.0
    assert rules["global_rate_limit_per_min"] == 30
    assert isinstance(rules["sensitive_words"], list)
    assert rules["sensitive_fallback_reply"] == DEFAULT_RULES["sensitive_fallback_reply"]
    assert rules["non_text_fallback_reply"] == DEFAULT_RULES["non_text_fallback_reply"]
    assert rules["p2_group_judge_enabled"] is True
    assert rules["p2_judge_threshold"] == 0.65
    assert rules["p2_group_cooldown_seconds"] == 60.0
    assert rules["auto_learn"] is False
    assert rules["webhook_secret"] == ""
    assert rules["outbound_webhook_url"] == ""


def test_strict_account_id_isolation(
    db: Database, kb_provider: SQLiteKnowledgeProvider
) -> None:
    db.ensure_account("acct_a")
    db.ensure_account("acct_b")

    # Contacts isolation
    db.upsert_contact("acct_a", "wx_001", nickname="客户A")
    db.upsert_contact("acct_b", "wx_001", nickname="客户B")
    contacts_a = db.list_contacts("acct_a")
    contacts_b = db.list_contacts("acct_b")
    assert [c["nickname"] for c in contacts_a] == ["客户A"]
    assert [c["nickname"] for c in contacts_b] == ["客户B"]

    # Messages isolation
    db.add_message("acct_a", "wx_001", "user", "A账户消息")
    db.add_message("acct_b", "wx_001", "user", "B账户消息")
    msgs_a = db.get_messages("acct_a", "wx_001")
    msgs_b = db.get_messages("acct_b", "wx_001")
    assert [m["content"] for m in msgs_a] == ["A账户消息"]
    assert [m["content"] for m in msgs_b] == ["B账户消息"]

    # Knowledge & FTS5 isolation
    item_a = kb_provider.add_item("acct_a", "faq", "退货政策A", "A账户支持7天退货")
    item_b = kb_provider.add_item("acct_b", "faq", "退货政策B", "B账户不支持退货")
    assert [i["title"] for i in kb_provider.list_items("acct_a")] == ["退货政策A"]
    hits_a = kb_provider.search("acct_a", "退货")
    assert len(hits_a) == 1 and hits_a[0]["account_id"] == "acct_a"
    assert kb_provider.delete_item("acct_b", item_a["id"]) is False
    assert db.get_knowledge_item("acct_a", item_a["id"]) is not None
    assert db.get_knowledge_item("acct_b", item_b["id"]) is not None

    # Learning candidates isolation
    db.add_learning_candidate("acct_a", "wx_001", "A问题", "A回答")
    db.add_learning_candidate("acct_b", "wx_001", "B问题", "B回答")
    lc_a = db.list_learning_candidates("acct_a", status="pending")
    assert len(lc_a) == 1 and lc_a[0]["question"] == "A问题"

    # Usage logs isolation
    db.add_usage_log("acct_a", contact_id="wx_001", total_tokens=100, latency_ms=50)
    db.add_usage_log("acct_b", contact_id="wx_001", total_tokens=500, latency_ms=90)
    stats_a = db.get_usage_stats("acct_a")
    assert stats_a["total_messages"] == 1
    assert stats_a["total_tokens"] == 100


def test_fts5_chinese_and_special_char_search(
    kb_provider: SQLiteKnowledgeProvider,
) -> None:
    kb_provider.add_item(
        "default_bot",
        "faq",
        "退换货流程",
        "商品支持7天无理由退货退款，请联系售后提交单号",
        tags="售后,退货",
    )
    kb_provider.add_item(
        "default_bot",
        "faq",
        "发货时效",
        "每天16点前下单当天发货，默认发顺丰",
        tags="物流,快递",
    )
    kb_provider.add_item(
        "default_bot",
        "doc",
        "SKU-A100 蓝牙耳机",
        "型号 SKU-A100 活动价格199元包邮，支持C++协议SDK调试",
        tags="耳机,报价",
    )

    # 1-char Chinese query
    hits_1 = kb_provider.search("default_bot", "退")
    assert any(h["title"] == "退换货流程" for h in hits_1)

    # 2-char Chinese queries
    assert kb_provider.search("default_bot", "退换")[0]["title"] == "退换货流程"
    assert kb_provider.search("default_bot", "发货")[0]["title"] == "发货时效"
    assert kb_provider.search("default_bot", "价格")[0]["title"] == "SKU-A100 蓝牙耳机"

    # 3+ char Chinese queries
    assert kb_provider.search("default_bot", "退换货")[0]["title"] == "退换货流程"
    assert kb_provider.search("default_bot", "无理由")[0]["title"] == "退换货流程"

    # English / SKU / lowercase query
    assert kb_provider.search("default_bot", "SKU-A100")[0]["title"] == "SKU-A100 蓝牙耳机"
    assert kb_provider.search("default_bot", "sku")[0]["title"] == "SKU-A100 蓝牙耳机"

    # LIKE fallback for literal punctuation symbols like C++
    cpp_hits = kb_provider.search("default_bot", "C++")
    assert any(h["title"] == "SKU-A100 蓝牙耳机" for h in cpp_hits)

    # FTS5 special characters must not crash
    special_hits = kb_provider.search(
        "default_bot", "多少钱?? -优惠 * (限时) AND OR :"
    )
    assert isinstance(special_hits, list)

    quoted_hits = kb_provider.search(
        "default_bot", '"退换" * (测试) NOT NEAR'
    )
    assert any(h["title"] == "退换货流程" for h in quoted_hits)

    # Empty / punctuation-only queries
    assert kb_provider.search("default_bot", "") == []
    assert kb_provider.search("default_bot", "???") == []


def test_bm25_column_weighting(kb_provider: SQLiteKnowledgeProvider) -> None:
    kb_provider.add_item("default_bot", "doc", "普通说明", "这里正文提到优惠卷内容", tags="其他")
    kb_provider.add_item("default_bot", "doc", "优惠", "这里是专门介绍活动详情的正文", tags="活动")
    hits = kb_provider.search("default_bot", "优惠", top_k=5)
    assert len(hits) == 2
    assert hits[0]["title"] == "优惠"


def test_document_chunking_and_search_dual(
    kb_provider: SQLiteKnowledgeProvider,
) -> None:
    long_para = "这是非常详细的售后保障细则说明。" * 45  # > 600 chars
    md_text = f"# 产品介绍\n支持蓝牙5.3超低延迟连接。\n\n# 售后保障\n{long_para}\n"
    md_res = kb_provider.ingest_document(
        "default_bot", "guide.md", md_text, item_type="doc"
    )
    assert md_res["inserted"] >= 3
    assert len(kb_provider.search("default_bot", "售后保障")) >= 1

    txt_text = "\n\n".join(
        f"第{i}段物流说明信息，包含快递时效与签收核验指引。" for i in range(1, 30)
    ) + "\n\n最后一段保修卡补充内容。"
    txt_res = kb_provider.ingest_document(
        "default_bot", "manual.txt", txt_text, item_type="doc"
    )
    assert txt_res["inserted"] >= 2
    assert len(kb_provider.search("default_bot", "保修卡")) >= 1

    csv_bytes = "title,content\n会员积分,消费1元积1分\n发票申请,订单完成后可开电子发票".encode(
        "gb18030"
    )
    csv_res = kb_provider.ingest_document("default_bot", "policy.csv", csv_bytes)
    assert csv_res["inserted"] == 2
    assert len(kb_provider.search("default_bot", "发票")) >= 1

    json_bytes = json.dumps(
        [{"question": "质保多久", "answer": "整机质保一年"}],
        ensure_ascii=False,
    ).encode("utf-8")
    json_res = kb_provider.ingest_document("default_bot", "faq.json", json_bytes)
    assert json_res["inserted"] == 1
    assert len(kb_provider.search("default_bot", "质保")) >= 1

    with pytest.raises(ValueError):
        kb_provider.ingest_document("default_bot", "bad.pdf", b"%PDF-1.4")

    # search_dual strict type separation
    kb_provider.add_item("default_bot", "faq", "包邮政策", "订单满99元全国包邮")
    kb_provider.add_item("default_bot", "doc", "包邮偏远地区说明", "偏远地区满199元包邮")
    kb_provider.add_item("default_bot", "faq", "偏远包邮补充", "港澳台暂不参与包邮")
    kb_provider.add_item("default_bot", "style_pair", "这个包邮吗？", "亲，咱们满99元就全国包邮哦～")
    kb_provider.add_item("default_bot", "style_pair", "发新疆包邮吗？", "发新疆满199元也包邮哒！")
    kb_provider.add_item("default_bot", "style_pair", "单买一件包邮不", "单买凑够99元就能包邮啦～")

    faq_hits, style_hits = kb_provider.search_dual(
        "default_bot", "包邮", kb_top_k=2, style_top_k=2
    )
    assert 1 <= len(faq_hits) <= 2
    assert 1 <= len(style_hits) <= 2
    assert all(h["item_type"] in ("faq", "doc") for h in faq_hits)
    assert all(h["item_type"] == "style_pair" for h in style_hits)


def test_account_contact_candidate_and_rebuild_helpers(
    db: Database, kb_provider: SQLiteKnowledgeProvider
) -> None:
    from app.db.database import mask_api_key

    assert mask_api_key("") == ""
    assert mask_api_key("12345678") == "****"
    assert mask_api_key("sk-1234567890abcd") == "sk-1****abcd"

    updated = db.update_account_settings(
        "default_bot",
        llm_mode="openai",
        llm_api_key="sk-test-secret-key",
        rules={"debounce_seconds": 1.5},
    )
    assert updated["llm_mode"] == "openai"
    assert updated["llm_api_key"] == "sk-test-secret-key"
    assert updated["rules"]["debounce_seconds"] == 1.5
    assert updated["rules"]["history_turns"] == 12

    kept = db.update_account_settings("default_bot", llm_api_key=None)
    assert kept["llm_api_key"] == "sk-test-secret-key"
    cleared = db.update_account_settings("default_bot", llm_api_key="")
    assert cleared["llm_api_key"] == ""

    assert db.update_contact_settings("default_bot", "missing_cid", ai_paused=True) is None
    db.upsert_contact("default_bot", "wx_u1", nickname="用户1")
    c_upd = db.update_contact_settings(
        "default_bot", "wx_u1", list_type="whitelist", ai_paused=True
    )
    assert c_upd is not None and c_upd["list_type"] == "whitelist" and c_upd["ai_paused"] is True
    assert db.update_contact_summary("default_bot", "wx_u1", "关注蓝牙耳机价格") is True
    assert db.get_contact("default_bot", "wx_u1")["summary"] == "关注蓝牙耳机价格"

    db.add_message("default_bot", "wx_u1", "user", "第1句", created_at="2026-01-01T10:00:00Z")
    db.add_message("default_bot", "wx_u1", "assistant", "第2句", created_at="2026-01-01T10:01:00Z")
    db.add_message("default_bot", "wx_u1", "user", "第3句", created_at="2026-01-01T10:02:00Z")
    recent = db.get_recent_messages("default_bot", "wx_u1", limit=2)
    assert [m["content"] for m in recent] == ["第2句", "第3句"]
    assert db.get_last_assistant_message_time("default_bot", "wx_u1") == "2026-01-01T10:01:00Z"

    cand = db.add_learning_candidate("default_bot", "wx_u1", "发货地", "杭州仓发出")
    reviewed = db.update_learning_candidate_status("default_bot", cand["id"], "approved")
    assert reviewed is not None and reviewed["status"] == "approved" and reviewed["reviewed_at"] != ""

    kb_provider.add_item("default_bot", "faq", "测试重建", "重建全文索引验证")
    rebuilt = kb_provider.rebuild_fts("default_bot")
    assert rebuilt >= 1
    assert len(kb_provider.search("default_bot", "重建")) >= 1


def test_importer_txt_csv_json_dedup_and_style_pairs(
    db: Database,
    kb_provider: SQLiteKnowledgeProvider,
    importer: ChatHistoryImporter,
) -> None:
    db.update_account_settings("default_bot", bot_aliases=["小助手", "小蜜"])

    txt_log = "\n".join(
        [
            "[2026-01-01 10:00:00] 张三: 你好",
            "2026-01-01 10:00 小蜜: 您好，请问看中哪款？",
            "2026/1/1 10:01:00 张三: 我想问下A100",
            "现在有现货吗",
            "  备注: 颜色选黑色",
            "https://example.com/a100",
            "客服: 有的亲，今天下单明天发货",
        ]
    )
    res1 = importer.import_history(
        "default_bot",
        "wx_zhangsan",
        txt_log,
        fmt="auto",
        nickname="张三",
    )
    assert res1["inserted_messages"] == 4
    assert res1["skipped_duplicates"] == 0
    assert res1["extracted_style_pairs"] == 2
    assert res1["contact_id"] == "wx_zhangsan"

    msgs = db.get_messages("default_bot", "wx_zhangsan")
    assert len(msgs) == 4
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["sender_name"] == "小蜜"
    assert "我想问下A100\n现在有现货吗" in msgs[2]["content"]
    assert "https://example.com/a100" in msgs[2]["content"]

    style_items = kb_provider.list_items("default_bot", item_type="style_pair")
    assert any(
        "我想问下A100" in item["title"] and item["source"] == "history_import"
        for item in style_items
    )

    # Untimestamped TXT + noise filtering + deterministic repeat-import dedup
    untimed_txt = (
        "客户: 嗯\n"
        "客服: 好\n"
        "客户: 什么时候发货？\n"
        "客服: 当天17点前下单当天发哦\n"
    )
    u1 = importer.import_history("default_bot", "wx_untimed", untimed_txt)
    assert u1["inserted_messages"] == 4
    assert u1["skipped_duplicates"] == 0
    assert u1["extracted_style_pairs"] == 1

    u_styles = [
        i
        for i in kb_provider.list_items("default_bot", item_type="style_pair")
        if "wx_untimed" in i["tags"]
    ]
    assert len(u_styles) == 1
    assert u_styles[0]["title"] == "什么时候发货？"
    assert u_styles[0]["content"] == "当天17点前下单当天发哦"

    u2 = importer.import_history("default_bot", "wx_untimed", untimed_txt)
    assert u2["inserted_messages"] == 0
    assert u2["skipped_duplicates"] == 4
    assert u2["extracted_style_pairs"] == 0

    # CSV English headers + repeat dedup
    csv_en = (
        "contact_id,sender_name,role,content,created_at,is_group\n"
        "wx_csv1,李四,user,支持开发票吗？,2026-01-02 09:00:00,false\n"
        "wx_csv1,小助手,assistant,支持开电子普票和专票哦,2026-01-02 09:01:00,false\n"
    )
    c1 = importer.import_history("default_bot", "wx_csv1", csv_en)
    assert c1["inserted_messages"] == 2
    assert c1["extracted_style_pairs"] == 1
    c2 = importer.import_history("default_bot", "wx_csv1", csv_en)
    assert c2["inserted_messages"] == 0
    assert c2["skipped_duplicates"] == 2
    assert c2["extracted_style_pairs"] == 0

    # CSV Chinese headers
    csv_zh = (
        "发送人,内容,时间,角色\n"
        "王五,包邮吗请问,2026-01-03 11:00:00,客户\n"
        "客服,全场满99元顺丰包邮,2026-01-03 11:01:00,客服\n"
    )
    cz1 = importer.import_history("default_bot", "wx_csv_zh", csv_zh)
    assert cz1["inserted_messages"] == 2
    assert cz1["extracted_style_pairs"] == 1

    # JSON list + wrapper object + repeat dedup
    json_list = json.dumps(
        [
            {
                "sender_name": "赵六",
                "role": "user",
                "content": "保修期多久",
                "created_at": "2026-01-04 12:00:00",
            },
            {
                "sender_name": "我",
                "from_me": True,
                "content": "官方质保12个月呢",
                "created_at": "2026-01-04 12:01:00",
            },
        ],
        ensure_ascii=False,
    )
    jl1 = importer.import_history("default_bot", "wx_json_list", json_list)
    assert jl1["inserted_messages"] == 2
    assert jl1["extracted_style_pairs"] == 1
    jl2 = importer.import_history("default_bot", "wx_json_list", json_list)
    assert jl2["inserted_messages"] == 0
    assert jl2["skipped_duplicates"] == 2

    json_wrap = json.dumps(
        {
            "contact_id": "group_vip",
            "is_group": True,
            "messages": [
                {"sender_name": "群友甲", "content": "群主在不在呀"},
                {"sender_name": "AI客服", "content": "在的在的，有什么问题尽管说～"},
            ],
        },
        ensure_ascii=False,
    )
    jw1 = importer.import_history("default_bot", "group_vip", json_wrap)
    assert jw1["inserted_messages"] == 2
    assert jw1["extracted_style_pairs"] == 1
    grp_contact = db.get_contact("default_bot", "group_vip")
    assert grp_contact is not None and grp_contact["is_group"] is True

    # Invalid inputs raise ValueError
    for bad_raw, bad_fmt in [
        ("", "auto"),
        ("   \n  ", "auto"),
        ("{bad json", "auto"),
        ("a,b\n1,2", "csv"),
        ("客户: 你好", "xml"),
    ]:
        with pytest.raises(ValueError):
            importer.parse(bad_raw, fmt=bad_fmt)


def test_preset_packs_richness_and_idempotency(
    kb_provider: SQLiteKnowledgeProvider,
) -> None:
    presets = list_presets()
    preset_map = {p["id"]: p for p in presets}
    assert {"ecommerce_cs", "high_eq_group", "business_lead"}.issubset(
        preset_map.keys()
    )
    for pid in ("ecommerce_cs", "high_eq_group", "business_lead"):
        assert preset_map[pid]["count"] >= 8
        res1 = import_preset_pack(kb_provider, "default_bot", pid)
        assert res1["pack_id"] == pid
        assert res1["inserted"] >= 8
        assert res1["skipped"] == 0

        res2 = import_preset_pack(kb_provider, "default_bot", pid)
        assert res2["inserted"] == 0
        assert res2["skipped"] == res1["inserted"]

    faq_hits, style_hits = kb_provider.search_dual("default_bot", "退货")
    assert len(faq_hits) >= 1

    _, group_style_hits = kb_provider.search_dual("default_bot", "真人")
    assert len(group_style_hits) >= 1

    lead_faq_hits, lead_style_hits = kb_provider.search_dual("default_bot", "报价")
    assert len(lead_faq_hits) >= 1 or len(lead_style_hits) >= 1

    with pytest.raises(ValueError):
        import_preset_pack(kb_provider, "default_bot", "unknown_pack")


def test_regression_adversarial_edge_cases(
    db: Database,
    kb_provider: SQLiteKnowledgeProvider,
    importer: ChatHistoryImporter,
    monkeypatch,
) -> None:
    # 1. Single-digit minute/second timestamps (start of log and mixed)
    parsed_single = importer.parse("2026/1/1 9:5:01 客户: 你好在吗\n")
    assert len(parsed_single) == 1
    assert parsed_single[0].created_at == "2026-01-01T09:05:01Z"
    assert parsed_single[0].sender_name == "客户"
    assert parsed_single[0].content == "你好在吗"

    mixed_txt = (
        "[2026-01-01 10:00:00] 客户: 第一条\n"
        "2026/1/1 9:5:1 客服: 第二条单数分秒\n"
    )
    parsed_mixed = importer.parse(mixed_txt)
    assert len(parsed_mixed) == 2
    assert parsed_mixed[1].created_at == "2026-01-01T09:05:01Z"
    assert parsed_mixed[1].role == "assistant"

    # 2. NUL byte (\x00) must return [] instead of acting as LIKE wildcard
    kb_provider.add_item("default_bot", "faq", "秘密条目A", "仅供内部测试A")
    kb_provider.add_item("default_bot", "faq", "电子发票开具流程", "下单后可在订单页申请开具电子发票")
    assert kb_provider.search("default_bot", "\x00") == []
    assert kb_provider.search("default_bot", "  \x00  ") == []
    assert db.search_knowledge_like("default_bot", ["\x00"]) == []
    nul_suffix_hits = kb_provider.search("default_bot", "发票\x00")
    assert len(nul_suffix_hits) == 1 and nul_suffix_hits[0]["title"] == "电子发票开具流程"

    # 3. >950-char diverse Chinese query must retain and recall tail keyword "发票"
    diverse_prefix = "".join(chr(0x4E00 + i) for i in range(960))
    long_tail_query = diverse_prefix + "请问怎么开发票"
    assert len(long_tail_query) > 950
    tail_hits = kb_provider.search("default_bot", long_tail_query, top_k=5)
    assert any("电子发票" in h["title"] for h in tail_hits)

    # Also verify LIKE keyword fallback if FTS entries are missing
    with db.transaction() as conn:
        conn.execute("DELETE FROM knowledge_fts WHERE account_id = 'default_bot'")
    tail_like_hits = kb_provider.search("default_bot", long_tail_query, top_k=5)
    assert any("电子发票" in h["title"] for h in tail_like_hits)
    kb_provider.rebuild_fts("default_bot")

    # 4. C++ symbol recall must rank literal C++ match ahead of single-letter "Class C" distractors
    for idx in range(1, 6):
        kb_provider.add_item("default_bot", "doc", f"Class C 产品规格 {idx}", f"Class C 标准规格参数 {idx}")
    kb_provider.add_item("default_bot", "doc", "C++ 编程技术支持", "提供 C++ SDK 与接口调试指南")
    cpp_hits = kb_provider.search("default_bot", "C++", top_k=5)
    assert len(cpp_hits) >= 1
    assert cpp_hits[0]["title"] == "C++ 编程技术支持"

    # 5. CSV auto-detect with "name,message,time", malformed JSON array, and from_me=False
    csv_alias = (
        "name,message,time\n"
        "张三,你好请问在吗,2026-01-01 10:00:00\n"
        "客服,在的亲请问有什么可以帮您,2026-01-01 10:00:10\n"
    )
    assert importer.detect_format(csv_alias) == "csv"
    parsed_alias = importer.parse(csv_alias, fmt="auto")
    assert len(parsed_alias) == 2
    assert parsed_alias[0].sender_name == "张三"
    assert parsed_alias[0].content == "你好请问在吗"

    with pytest.raises(ValueError):
        importer.parse('[{"sender": "a", "content": "hi"', fmt="auto")

    json_from_me_false = json.dumps(
        [{"sender_name": "客服", "from_me": False, "content": "我是客户名字叫客服"}],
        ensure_ascii=False,
    )
    parsed_fmf = importer.parse(json_from_me_false, fmt="auto")
    assert len(parsed_fmf) == 1
    assert parsed_fmf[0].role == "user"

    # 6. host:port and unindented label continuation inside timestamped TXT
    hostport_txt = (
        "[2026-01-01 10:00:00] 客户: 请访问\n"
        "a.com:8080/path\n"
        "原因: 之前链接打不开\n"
        "[2026-01-01 10:00:10] 小助手: 好的我看看\n"
    )
    parsed_hp = importer.parse(hostport_txt)
    assert len(parsed_hp) == 2
    assert "a.com:8080/path" in parsed_hp[0].content
    assert "原因: 之前链接打不开" in parsed_hp[0].content

    # 7. Placeholder messages filtered out of style_pair extraction
    placeholder_txt = (
        "客户: [图片]\n"
        "客服: 收到图片了\n"
        "客户: [语音]\n"
        "客服: 好的我听一下\n"
        "客户: 多少钱包邮呀\n"
        "客服: 满99元全国包邮哦\n"
    )
    ph_res = importer.import_history("default_bot", "wx_placeholder", placeholder_txt)
    assert ph_res["extracted_style_pairs"] == 1
    ph_styles = [
        i
        for i in kb_provider.list_items("default_bot", item_type="style_pair")
        if "wx_placeholder" in i["tags"]
    ]
    assert len(ph_styles) == 1
    assert ph_styles[0]["title"] == "多少钱包邮呀"

    # 8. Single-FAQ JSON dict and >500-char empty Markdown heading chunking
    single_faq_bytes = json.dumps(
        {"question": "单条问题", "answer": "单条标准答案"},
        ensure_ascii=False,
    ).encode("utf-8")
    sf_res = kb_provider.ingest_document("default_bot", "single_faq.json", single_faq_bytes)
    assert sf_res["inserted"] == 1
    sf_hits = kb_provider.search("default_bot", "单条问题")
    assert any(h["title"] == "单条问题" and h["content"] == "单条标准答案" and h["item_type"] == "faq" for h in sf_hits)

    long_empty_md = f"# {'超长标题内容' * 100}\n"
    le_res = kb_provider.ingest_document("default_bot", "long_empty.md", long_empty_md)
    assert le_res["inserted"] >= 2
    le_items = [i for i in kb_provider.list_items("default_bot") if "long_empty" in i["tags"]]
    assert all(len(i["content"]) <= 500 for i in le_items)

    # 9. Dynamic WECHAT_AI_DEFAULT_ACCOUNT_ID consistency, whitespace normalization & SAVEPOINT rollback
    monkeypatch.setenv("WECHAT_AI_DEFAULT_ACCOUNT_ID", "env_bot_99")
    ensured_env = db.ensure_account()
    assert ensured_env["account_id"] == "env_bot_99"
    fetched_env = db.get_account()
    assert fetched_env is not None and fetched_env["account_id"] == "env_bot_99"

    db.upsert_contact("  acct_ws  ", "wx_ws", nickname="空格测试")
    assert db.get_contact("acct_ws", "wx_ws") is not None

    with db.transaction():
        db.upsert_contact("acct_ws", "wx_outer", nickname="外层保留")
        try:
            with db.transaction():
                db.upsert_contact("acct_ws", "wx_inner", nickname="内层回滚")
                raise RuntimeError("inner failure")
        except RuntimeError:
            pass
    assert db.get_contact("acct_ws", "wx_outer") is not None
    assert db.get_contact("acct_ws", "wx_inner") is None


def test_outer_transaction_rollback_over_nested_db_calls(
    db: Database, kb_provider: SQLiteKnowledgeProvider
) -> None:
    base_item = kb_provider.add_item("default_bot", "faq", "原版标题", "原版内容内容")

    # Subcase A: Uncaught outer exception after nested db.* writes rolls back everything
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.upsert_contact("default_bot", "wx_outer_abort", nickname="应回滚联系人")
            db.add_message("default_bot", "wx_outer_abort", "user", "应回滚消息")
            db.upsert_knowledge_fts(
                base_item["id"],
                "default_bot",
                "faq",
                "txrollbacknew",
                "txrollbacknew",
                "txrollbacknew",
            )
            raise RuntimeError("outer failure")

    assert db.get_contact("default_bot", "wx_outer_abort") is None
    assert db.get_messages("default_bot", "wx_outer_abort") == []
    assert kb_provider.search("default_bot", "txrollbacknew") == []
    assert any(h["id"] == base_item["id"] for h in kb_provider.search("default_bot", "原版"))
    assert db._tx_depth == 0
    assert db._conn.in_transaction is False

    # Subcase B: Inner caught SAVEPOINT rollback + subsequent uncaught outer exception
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.upsert_contact("default_bot", "wx_outer_before_sp", nickname="外层先写入")
            try:
                with db.transaction():
                    db.upsert_contact("default_bot", "wx_inner_caught_sp", nickname="内层捕获")
                    db.add_message("default_bot", "wx_outer_before_sp", "user", "内层消息")
                    raise ValueError("inner fail")
            except ValueError:
                pass
            raise RuntimeError("outer abort after inner caught")

    assert db.get_contact("default_bot", "wx_outer_before_sp") is None
    assert db.get_contact("default_bot", "wx_inner_caught_sp") is None
    assert db.get_messages("default_bot", "wx_outer_before_sp") == []
    assert db._tx_depth == 0
    assert db._conn.in_transaction is False

    # Subcase C: Outer commit preserves prior write while inner caught SAVEPOINT write stays rolled back
    with db.transaction():
        db.upsert_contact("default_bot", "wx_outer_commit", nickname="外层保留")
        db.add_message("default_bot", "wx_outer_commit", "user", "外层保留消息")
        try:
            with db.transaction():
                db.add_message("default_bot", "wx_outer_commit", "user", "内层回滚消息")
                raise ValueError("inner fail")
        except ValueError:
            pass

    assert db.get_contact("default_bot", "wx_outer_commit") is not None
    assert [m["content"] for m in db.get_messages("default_bot", "wx_outer_commit")] == ["外层保留消息"]
    assert db._tx_depth == 0
    assert db._conn.in_transaction is False


def test_long_chinese_query_recall_all_positions(
    db: Database, kb_provider: SQLiteKnowledgeProvider
) -> None:
    kb_provider.add_item("default_bot", "faq", "电子发票开具流程", "下单后可在订单页申请开具电子发票")
    for i in range(1, 7):
        kb_provider.add_item(
            "default_bot",
            "faq",
            f"请问怎么联系人工 {i}",
            f"请问怎么联系在线客服 {i}",
        )

    diverse = "".join(chr(0x4E00 + i) for i in range(980))

    for keyword in ("请问怎么开发票", "发票"):
        for pos in (0, 250, 500, 750, 950, 980):
            query = diverse[:pos] + keyword + diverse[pos:]
            assert len(query) >= 980
            hits = kb_provider.search("default_bot", query, top_k=5)
            assert any(h["title"] == "电子发票开具流程" for h in hits), (
                f"missed {keyword!r} at pos={pos}"
            )

    with db.transaction() as conn:
        conn.execute("DELETE FROM knowledge_fts WHERE account_id = 'default_bot'")
    mid_query = diverse[:500] + "请问怎么开发票" + diverse[500:]
    like_hits = kb_provider.search("default_bot", mid_query, top_k=5)
    assert any(h["title"] == "电子发票开具流程" for h in like_hits)
    kb_provider.rebuild_fts("default_bot")


def test_punctuation_adjacent_symbol_search(
    kb_provider: SQLiteKnowledgeProvider,
) -> None:
    for idx in range(1, 6):
        kb_provider.add_item("default_bot", "doc", f"Class C 产品规格 {idx}", f"Class C 标准规格参数 {idx}")
    kb_provider.add_item("default_bot", "doc", "C++ 编程技术支持", "提供 C++ SDK 与接口调试指南")
    kb_provider.add_item("default_bot", "doc", "C# 开发文档", "提供 C# 接口调用示例")
    kb_provider.add_item("default_bot", "doc", ".NET SDK 下载", "提供 .NET 8 运行时与 SDK 下载")

    cases = [
        ("C++。", "C++ 编程技术支持"),
        ("（C++）", "C++ 编程技术支持"),
        ("请问C#，支持吗？", "C# 开发文档"),
        ("你好？C++", "C++ 编程技术支持"),
        ("请问.NET！", ".NET SDK 下载"),
    ]
    for q, expected_title in cases:
        hits = kb_provider.search("default_bot", q, top_k=5)
        assert len(hits) >= 1 and hits[0]["title"] == expected_title, (
            f"failed for {q!r}: {hits}"
        )
