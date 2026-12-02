"""微信 4.2 群聊桥接器的单元测试（全部用 Mock，不触碰真实微信）。"""

from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.bridges.wechatauto_bridge import (  # noqa: E402
    BridgeConfig,
    BridgeError,
    WechatautoBridge,
    ensure_example_config,
    extract_mention_alias,
    is_group_chat,
    map_msg_type,
)

GROUP_ID = "12345678@chatroom"
SELF_WXID = "wxid_me"


# --------------------------------------------------------------------------- #
# 测试替身
# --------------------------------------------------------------------------- #
class FakeDB:
    def __init__(self, *, self_info=None, nickname_map=None, group_map=None):
        self.wxid = SELF_WXID
        self._self_info = self_info or {
            "username": SELF_WXID,
            "nick_name": "小助手",
            "remark": "",
        }
        self._nickname_map = dict(nickname_map or {})
        self._group_map = dict(group_map or {})

    def get_self_info(self):
        return dict(self._self_info)

    def username_by_nickname(self, nickname):
        return self._nickname_map.get(nickname)

    def group_name_to_id(self, name):
        return self._group_map.get(name)

    def get_sessions(self, limit=200):
        return [{"username": GROUP_ID, "nick_name": "朋友测试群"}][:limit]


class FakeListener:
    def __init__(self):
        self.registered: dict[str, list] = {}
        self.started = False
        self.stopped = False

    def add_listener(self, chat_id, callback):
        self.registered.setdefault(chat_id, []).append(callback)

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def push(self, chat_id, msg):
        for callback in self.registered.get(chat_id, []):
            callback(msg, self)


class Recorder:
    def __init__(self, response=None, error=None):
        self.calls: list[tuple[str, dict, dict]] = []
        self._response = response if response is not None else {"ok": True, "replied": False}
        self._error = error

    def __call__(self, url, payload, headers):
        self.calls.append((url, payload, dict(headers)))
        if self._error is not None:
            raise self._error
        return dict(self._response)


class Sender:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def __call__(self, text, who=None):
        self.sent.append((text, who))
        return {"ok": True}


def make_bridge(tmp_path, *, config=None, db=None, listener=None, post=None, sender=None,
                started_at=1000.0, state_name="state.json", clock=None):
    cfg = config or BridgeConfig(
        api_base="http://127.0.0.1:8000",
        webhook_secret="secret-1",
        account_id="default_bot",
        listen_chats=["朋友测试群"],
        bot_aliases=["小助手"],
        poll_interval=1.5,
        dry_run=False,
    )
    bridge = WechatautoBridge(
        cfg,
        db=db or FakeDB(group_map={"朋友测试群": GROUP_ID}),
        listener=listener if listener is not None else FakeListener(),
        quick_send=sender if sender is not None else Sender(),
        http_post=post or Recorder(),
        clock=clock or (lambda: started_at),
        state_path=tmp_path / state_name,
    )
    bridge.bind_self_info(bridge._db.get_self_info())
    bridge.started_at = started_at
    return bridge


def group_msg(**overrides):
    msg = {
        "local_id": 42,
        "type": "文本",
        "sender_id": 7,
        "sender_username": "wxid_friend",
        "sender_name": "阿伟",
        "create_time": 2000,
        "content": "晚上一起吃饭吗",
        "sort_seq": 120,
        "shard": "message_0.db",
    }
    msg.update(overrides)
    return msg


# --------------------------------------------------------------------------- #
# 纯函数
# --------------------------------------------------------------------------- #
def test_map_msg_type_covers_required_kinds():
    assert map_msg_type(1) == "text"
    assert map_msg_type(3) == "image"
    assert map_msg_type(34) == "voice"
    assert map_msg_type(43) == "video"
    assert map_msg_type(49) == "file"


def test_map_msg_type_accepts_sdk_chinese_type_names():
    """wechatauto 1.3.0.2 的 Listener 回调里 type 是中文名，不是整数。"""

    assert map_msg_type("文本") == "text"
    assert map_msg_type("图片") == "image"
    assert map_msg_type("语音") == "voice"
    assert map_msg_type("视频") == "video"
    assert map_msg_type("文件/链接/卡片") == "file"


@pytest.mark.parametrize(
    "raw", ["系统消息", "动画表情", "位置", "音视频通话", "红包", "", "未知类型"]
)
def test_map_msg_type_skips_system_and_unknown_chinese_names(raw):
    assert map_msg_type(raw) is None


def test_map_msg_type_handles_wechat4_composite_codes():
    assert map_msg_type((57 << 32) | 49) == "file"
    assert map_msg_type((17 << 32) | 11000) is None


@pytest.mark.parametrize("raw", [10000, 11000, 10002, 50, 8594229559345, None, "abc"])
def test_map_msg_type_rejects_system_and_unknown(raw):
    assert map_msg_type(raw) is None


def test_is_group_chat_only_matches_chatroom():
    assert is_group_chat(GROUP_ID) is True
    assert is_group_chat("wxid_friend") is False
    assert is_group_chat("") is False


def test_extract_mention_uses_wechat_special_space():
    assert extract_mention_alias("@小助手\u2005你好", ["小助手"]) is True
    assert extract_mention_alias("@小助手 你好", ["小助手"]) is True
    assert extract_mention_alias("你好没有 at", ["小助手"]) is False


def test_extract_mention_does_not_match_longer_alias_prefix():
    # @小助手2 不是在叫"小助手"
    assert extract_mention_alias("@小助手2 你好", ["小助手"]) is False


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def test_config_load_rejects_empty_listen_chats_before_start(tmp_path):
    bridge = make_bridge(tmp_path, config=BridgeConfig(listen_chats=[], dry_run=False))
    with pytest.raises(BridgeError) as excinfo:
        bridge.run()
    assert "listen_chats" in str(excinfo.value)


def test_config_load_raises_with_hint_when_missing(tmp_path):
    target = tmp_path / "bridge_config.json"
    with pytest.raises(BridgeError) as excinfo:
        BridgeConfig.load(target)
    assert "bridge_config.json" in str(excinfo.value)


def test_config_load_never_writes_example_into_the_requested_path(tmp_path):
    """曾踩过：把模板写到用户指定的路径 → 下次启动直接拿 ["朋友测试群"] 连真微信。"""

    target = tmp_path / "bridge_config.json"
    with pytest.raises(BridgeError):
        BridgeConfig.load(target)
    assert not target.exists()


def test_config_load_reports_broken_json(tmp_path):
    target = tmp_path / "bridge_config.json"
    target.write_text("{not json", encoding="utf-8")
    with pytest.raises(BridgeError) as excinfo:
        BridgeConfig.load(target)
    assert "JSON" in str(excinfo.value)


def test_config_from_mapping_normalizes_types():
    cfg = BridgeConfig.from_mapping(
        {
            "api_base": "http://127.0.0.1:8000/",
            "listen_chats": "群A, 群B",
            "bot_aliases": ["小助手", "小助手", ""],
            "poll_interval": "2.5",
            "dry_run": "false",
        }
    )
    assert cfg.api_base == "http://127.0.0.1:8000"
    assert cfg.listen_chats == ["群A", "群B"]
    assert cfg.bot_aliases == ["小助手"]
    assert cfg.poll_interval == 2.5
    assert cfg.dry_run is False


def test_config_example_file_is_valid_json(tmp_path):
    path = ensure_example_config(tmp_path / "bridge_config.example.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["listen_chats"] == ["朋友测试群"]
    assert data["dry_run"] is True


# --------------------------------------------------------------------------- #
# 过滤：自己 / 历史 / 重复 / 类型
# --------------------------------------------------------------------------- #
def test_skips_own_messages(tmp_path):
    sender = Sender()
    post = Recorder({"ok": True, "replied": True, "reply": "好的"})
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    result = bridge.handle(group_msg(sender_username=SELF_WXID), GROUP_ID, "朋友测试群")

    assert result == {"skipped": "self"}
    assert post.calls == []
    assert sender.sent == []
    assert bridge.stats["skipped_self"] == 1


def test_skips_own_messages_by_is_self_flag(tmp_path):
    post = Recorder()
    bridge = make_bridge(tmp_path, post=post)
    assert bridge.handle(group_msg(is_self=True, sender_username=""), GROUP_ID)["skipped"] == "self"
    assert post.calls == []


def test_skips_messages_older_than_start(tmp_path):
    post = Recorder()
    bridge = make_bridge(tmp_path, post=post, started_at=5000.0)

    result = bridge.handle(group_msg(create_time=4999), GROUP_ID, "朋友测试群")

    assert result == {"skipped": "history"}
    assert post.calls == []
    assert bridge.stats["skipped_history"] == 1


def test_sent_type_messages_are_skipped_and_not_forwarded(tmp_path):
    post = Recorder()
    bridge = make_bridge(tmp_path, post=post)
    assert bridge.handle(group_msg(type=10000), GROUP_ID)["skipped"] == "type"
    assert post.calls == []


def test_duplicate_external_message_id_is_idempotent(tmp_path):
    sender = Sender()
    post = Recorder({"ok": True, "replied": True, "reply": "收到"})
    bridge = make_bridge(tmp_path, post=post, sender=sender)
    msg = group_msg()

    first = bridge.handle(msg, GROUP_ID, "朋友测试群")
    second = bridge.handle(msg, GROUP_ID, "朋友测试群")

    assert first["sent"] is True
    assert second == {"skipped": "duplicate"}
    assert len(post.calls) == 1
    assert sender.sent == [("收到", "朋友测试群")]


def test_dedupe_survives_restart(tmp_path):
    post = Recorder({"ok": True, "replied": False})
    bridge = make_bridge(tmp_path, post=post)
    bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    restarted = make_bridge(tmp_path, post=post, state_name="state.json")
    restarted.load_state()
    assert restarted.handle(group_msg(), GROUP_ID, "朋友测试群") == {"skipped": "duplicate"}
    assert len(post.calls) == 1


# --------------------------------------------------------------------------- #
# 转发与回复
# --------------------------------------------------------------------------- #
def test_forwards_envelope_to_inbound_webhook(tmp_path):
    post = Recorder({"ok": True, "replied": False})
    bridge = make_bridge(tmp_path, post=post)

    bridge.handle(group_msg(content="@小助手\u2005 在吗"), GROUP_ID, "朋友测试群")

    assert len(post.calls) == 1
    url, payload, headers = post.calls[0]
    assert url == "http://127.0.0.1:8000/api/webhook/inbound"
    assert headers["X-Webhook-Secret"] == "secret-1"
    assert payload["external_message_id"] == f"wx4:{GROUP_ID}:message_0.db:42"
    assert payload["metadata"]["shard"] == "message_0.db"
    assert payload["contact_id"] == GROUP_ID
    assert payload["contact_name"] == "朋友测试群"
    assert payload["sender_id"] == "wxid_friend"
    assert payload["is_group"] is True
    assert payload["is_mentioned"] is True
    assert payload["msg_type"] == "text"
    assert payload["timestamp"].endswith("Z")


def test_direct_message_is_not_mentioned(tmp_path):
    post = Recorder({"ok": True, "replied": False})
    bridge = make_bridge(tmp_path, post=post)
    bridge.handle(group_msg(content="@小助手\u2005 hi"), "wxid_friend", "阿伟")
    payload = post.calls[0][1]
    assert payload["is_group"] is False
    assert payload["is_mentioned"] is False


def test_dry_run_never_calls_quick_send(tmp_path):
    sender = Sender()
    post = Recorder({"ok": True, "replied": True, "reply": "我在的"})
    bridge = make_bridge(
        tmp_path,
        config=BridgeConfig(listen_chats=["朋友测试群"], dry_run=True),
        post=post,
        sender=sender,
    )

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["dry_run"] is True
    assert result["reply"] == "我在的"
    assert sender.sent == []
    assert bridge.stats["replied"] == 0


def test_reply_is_sent_once_through_single_sender(tmp_path):
    sender = Sender()
    post = Recorder({"ok": True, "replied": True, "reply": "好的，马上到"})
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result == {"ok": True, "replied": True, "sent": True, "reply": "好的，马上到"}
    assert sender.sent == [("好的，马上到", "朋友测试群")]


def test_no_reply_when_engine_says_not_replied(tmp_path):
    sender = Sender()
    post = Recorder({"ok": True, "replied": False, "reply": ""})
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["replied"] is False
    assert sender.sent == []


def test_post_failure_is_recorded_and_not_fatal(tmp_path):
    post = Recorder(error=RuntimeError("connection refused"))
    bridge = make_bridge(tmp_path, post=post)

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["ok"] is False
    assert "connection refused" in result["error"]
    assert bridge.stats["errors"] == 1
    # 失败不记入去重表，下一轮还能重试
    assert bridge._seen == {}


def test_send_failure_is_recorded_and_not_fatal(tmp_path):
    class Boom:
        def __call__(self, text, who=None):
            raise RuntimeError("window not found")

    bridge = make_bridge(
        tmp_path,
        post=Recorder({"ok": True, "replied": True, "reply": "x"}),
        sender=Boom(),
    )

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["ok"] is False
    assert result["sent"] is False
    assert "window not found" in result["error"]
    assert bridge.stats["errors"] == 1
    # 发送失败不能记入去重表，否则这条消息永远不会被重试
    assert bridge._seen == {}


def test_wxresponse_failure_is_treated_as_failed_send(tmp_path):
    """quick_send 真实返回 WxResponse；UI 找不到窗口时 is_success=False。"""

    try:
        from wechatauto.param import WxResponse
    except Exception:  # pragma: no cover - 没装 SDK 时退化成 dict 桩
        class WxResponse(dict):
            def __init__(self, status, message=""):
                super().__init__(status=status, message=message, data=None)

            @property
            def is_success(self):
                return self["status"] == "成功"

    class FailingSender:
        def __init__(self):
            self.calls = 0

        def __call__(self, text, who=None):
            self.calls += 1
            return WxResponse.failure("未找到聊天窗口") if hasattr(WxResponse, "failure") else WxResponse("失败", "未找到聊天窗口")

    sender = FailingSender()
    bridge = make_bridge(
        tmp_path,
        post=Recorder({"ok": True, "replied": True, "reply": "x"}),
        sender=sender,
    )

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["ok"] is False
    assert result["sent"] is False
    assert "未找到聊天窗口" in result["error"]
    assert bridge._seen == {}
    assert sender.calls == 1


def test_wxresponse_success_marks_sent(tmp_path):
    try:
        from wechatauto.param import WxResponse
    except Exception:  # pragma: no cover
        pytest.skip("wechatauto 未安装")

    bridge = make_bridge(
        tmp_path,
        post=Recorder({"ok": True, "replied": True, "reply": "x"}),
        sender=lambda text, who=None: WxResponse.success("ok"),
    )

    result = bridge.handle(group_msg(), GROUP_ID, "朋友测试群")

    assert result["sent"] is True
    assert len(bridge._seen) == 1


# --------------------------------------------------------------------------- #
# 真实 SDK 契约
# --------------------------------------------------------------------------- #
def real_sdk_msg(**overrides):
    """wechatauto 1.3.0.2 ``_msg_row_to_dict`` 的真实字段形状（中文 type、无 is_self）。"""

    msg = {
        "local_id": 9001,
        "type": "文本",
        "sender_id": 3,
        "sender_username": "wxid_friend",
        "create_time": 2000,
        "content": "在吗",
        "sort_seq": 777,
        "shard": "message_1.db",
    }
    msg.update(overrides)
    return msg


def test_real_sdk_message_shape_is_forwarded(tmp_path):
    post = Recorder({"ok": True, "replied": False})
    bridge = make_bridge(tmp_path, post=post)

    result = bridge.handle(real_sdk_msg(), GROUP_ID, "朋友测试群")

    assert result["ok"] is True
    payload = post.calls[0][1]
    assert payload["msg_type"] == "text"
    assert payload["external_message_id"] == f"wx4:{GROUP_ID}:message_1.db:9001"
    assert payload["sender_id"] == "wxid_friend"
    assert payload["is_group"] is True
    assert "is_self" not in payload


def test_same_local_id_in_different_shards_does_not_collide(tmp_path):
    post = Recorder({"ok": True, "replied": False})
    bridge = make_bridge(tmp_path, post=post)

    first = bridge.handle(real_sdk_msg(shard="message_0.db", local_id=7), GROUP_ID, "朋友测试群")
    second = bridge.handle(real_sdk_msg(shard="message_3.db", local_id=7), GROUP_ID, "朋友测试群")

    assert first["ok"] is True and second["ok"] is True
    assert len(post.calls) == 2
    ids = [call[1]["external_message_id"] for call in post.calls]
    assert len(set(ids)) == 2


def test_group_message_without_sender_username_fails_closed(tmp_path):
    post = Recorder({"ok": True, "replied": True, "reply": "x"})
    sender = Sender()
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    result = bridge.handle(
        real_sdk_msg(sender_username="", sender_id=42), GROUP_ID, "朋友测试群"
    )

    assert result == {"skipped": "unknown_sender"}
    assert post.calls == []
    assert sender.sent == []
    assert bridge.stats["skipped_unknown_sender"] == 1


def test_direct_message_without_sender_username_fails_closed(tmp_path):
    """私聊也不能拿 chat_id 冒充发送人：那条「私聊消息」可能是我自己发的。"""

    post = Recorder({"ok": True, "replied": True, "reply": "x"})
    sender = Sender()
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    result = bridge.handle(
        real_sdk_msg(sender_username="", sender_id=42), "wxid_friend", "阿伟"
    )

    assert result == {"skipped": "unknown_sender"}
    assert post.calls == []
    assert sender.sent == []
    assert bridge.stats["skipped_unknown_sender"] == 1


def test_callback_raises_on_post_failure_to_trigger_sdk_retry(tmp_path):
    """SDK 的 _run_callbacks 只有捕获异常才会重试；不抛就等于静默丢消息。"""

    def failing_post(*_args, **_kwargs):
        raise ConnectionError("工作台没启动")

    bridge = make_bridge(tmp_path, post=failing_post)
    callback = bridge._make_callback(GROUP_ID, "朋友测试群")

    with pytest.raises(RuntimeError) as excinfo:
        callback(real_sdk_msg(), None)

    assert "工作台没启动" in str(excinfo.value)
    assert bridge.stats["errors"] == 1


def test_callback_raises_on_send_failure_to_trigger_sdk_retry(tmp_path):
    class Boom:
        def __call__(self, text, who=None):
            raise RuntimeError("window not found")

    bridge = make_bridge(
        tmp_path,
        post=Recorder({"ok": True, "replied": True, "reply": "收到"}),
        sender=Boom(),
    )
    callback = bridge._make_callback(GROUP_ID, "朋友测试群")

    with pytest.raises(RuntimeError) as excinfo:
        callback(real_sdk_msg(), None)

    assert "window not found" in str(excinfo.value)


def test_callback_does_not_raise_for_skip_or_success(tmp_path):
    sender = Sender()
    bridge = make_bridge(
        tmp_path,
        post=Recorder({"ok": True, "replied": True, "reply": "收到"}),
        sender=sender,
    )
    callback = bridge._make_callback(GROUP_ID, "朋友测试群")

    # 1) 正常成功
    callback(real_sdk_msg(local_id=1), None)
    # 2) 自己发的（sender_username 命中自己）
    bridge.bind_self_info({"username": "wxid_me", "nick_name": "我"})
    callback(real_sdk_msg(local_id=2, sender_username="wxid_me"), None)
    # 3) 认不出发送人
    callback(real_sdk_msg(local_id=3, sender_username=""), None)
    # 4) 重复投递
    callback(real_sdk_msg(local_id=1), None)

    assert bridge.stats["skipped_self"] == 1
    assert bridge.stats["skipped_unknown_sender"] == 1
    assert bridge.stats["skipped_duplicate"] == 1


def test_run_waits_for_inflight_callbacks_before_saving(tmp_path):
    """shutdown 必须在途回调结束再落盘，否则最后一条的结果会被覆盖。"""

    import threading as _threading

    started = _threading.Event()
    release = _threading.Event()
    saved_after_release: list[bool] = []

    class SlowBridge(WechatautoBridge):
        def handle(self, msg, chat_id, chat_name=""):
            started.set()
            release.wait(5)
            return super().handle(msg, chat_id, chat_name)

        def save_state(self) -> None:
            saved_after_release.append(release.is_set())
            super().save_state()

    listener = FakeListener()
    bridge = SlowBridge(
        BridgeConfig(listen_chats=["朋友测试群"], dry_run=True),
        db=FakeDB(group_map={"朋友测试群": GROUP_ID}),
        listener=listener,
        http_post=Recorder({"ok": True, "replied": False}),
        clock=lambda: 1000.0,
        state_path=tmp_path / "state.json",
    )

    worker = _threading.Thread(
        target=bridge._make_callback(GROUP_ID, "朋友测试群"),
        args=(real_sdk_msg(), None),
        daemon=True,
    )
    worker.start()
    assert started.wait(5)

    def _stop_then_release() -> None:
        bridge.request_stop()
        _threading.Timer(0.2, release.set).start()

    _threading.Timer(0.1, _stop_then_release).start()

    assert bridge.run() == 0
    worker.join(timeout=10)

    assert worker.is_alive() is False
    assert bridge._inflight == 0
    # 所有落盘都发生在在途回调结束之后
    assert saved_after_release and all(saved_after_release)
    assert len(bridge._seen) == 1


def test_concurrent_callbacks_keep_state_consistent(tmp_path):
    """Listener 每个会话一条工作线程 → 并发写 _seen/stats/落盘必须安全。"""

    import threading as _threading

    post = Recorder({"ok": True, "replied": True, "reply": "好的"})
    sender = Sender()
    bridge = make_bridge(tmp_path, post=post, sender=sender)

    other_group = "87654321@chatroom"
    barrier = _threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(chat_id, base_local):
        try:
            barrier.wait(timeout=5)
            for offset in range(20):
                bridge.handle(
                    real_sdk_msg(local_id=base_local + offset, shard="message_0.db"),
                    chat_id,
                    chat_id,
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [
        _threading.Thread(target=worker, args=(GROUP_ID, 1)),
        _threading.Thread(target=worker, args=(other_group, 100)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(post.calls) == 40
    assert bridge.stats["forwarded"] == 40
    assert bridge.stats["replied"] == 40
    assert len(bridge._seen) == 40

    saved = json.loads(bridge.state_path.read_text(encoding="utf-8"))
    assert len(saved["seen"]) == 40
    assert not list(bridge.state_path.parent.glob("*.tmp"))


# --------------------------------------------------------------------------- #
# 启动流程
# --------------------------------------------------------------------------- #
def test_run_registers_only_configured_chats_and_stops_cleanly(tmp_path):
    listener = FakeListener()
    db = FakeDB(
        group_map={"朋友测试群": GROUP_ID},
        nickname_map={"阿伟": "wxid_friend"},
    )
    bridge = make_bridge(
        tmp_path,
        db=db,
        listener=listener,
        config=BridgeConfig(listen_chats=["朋友测试群", "阿伟"], dry_run=True),
    )
    bridge._stop_event.set()  # 让 run() 的等待循环立刻返回

    assert bridge.run() == 0

    assert set(listener.registered) == {GROUP_ID, "wxid_friend"}
    assert listener.started is True
    assert listener.stopped is True
    assert bridge.self_wxid == SELF_WXID
    assert "小助手" in bridge.self_names


def test_run_forwards_messages_through_listener_callback(tmp_path):
    listener = FakeListener()
    post = Recorder({"ok": True, "replied": True, "reply": "在"})
    bridge = make_bridge(
        tmp_path,
        listener=listener,
        post=post,
        config=BridgeConfig(
            listen_chats=["朋友测试群"], dry_run=False, webhook_secret=""
        ),
    )
    bridge._stop_event.set()
    bridge.run()

    listener.push(GROUP_ID, group_msg())

    assert len(post.calls) == 1
    assert post.calls[0][0].endswith("/api/webhook/inbound")


def test_resolve_chat_id_falls_back_to_raw_name(tmp_path):
    bridge = make_bridge(tmp_path, db=FakeDB())
    assert bridge.resolve_chat_id("不存在的群") == "不存在的群"


# --------------------------------------------------------------------------- #
# R8：直接用真实 SDK 的 Listener._run_callbacks 验证重试与关机语义
# --------------------------------------------------------------------------- #
def _real_listener(tmp_path, *, max_retries=2, retry_delay=0.01):
    wxdb = pytest.importorskip("wechatauto.db")

    class _DbStub:
        workdir = str(tmp_path)

    return wxdb.Listener(
        _DbStub(),
        interval=0.05,
        max_retries=max_retries,
        retry_delay=retry_delay,
        watermark_file="",
    )


def test_sdk_retries_callback_max_retries_times_then_gives_up(tmp_path):
    listener = _real_listener(tmp_path, max_retries=2, retry_delay=0.01)
    calls = []

    def always_fails(msg, _listener=None):
        calls.append(msg)
        raise RuntimeError("工作台没启动")

    assert listener._run_callbacks([always_fails], {"local_id": 1}) is False
    assert len(calls) == 3  # 1 次 + max_retries 2 次


def test_shutdown_flag_stops_further_sdk_retries(tmp_path):
    listener = _real_listener(tmp_path, max_retries=3, retry_delay=0.01)

    def failing_post(*_args, **_kwargs):
        raise ConnectionError("工作台没启动")

    bridge = make_bridge(tmp_path, post=failing_post)
    bridge._stopping.set()  # 模拟 shutdown 已开始

    ok = listener._run_callbacks(
        [bridge._make_callback(GROUP_ID, "朋友测试群")], real_sdk_msg()
    )

    # 关机时不再抛重试异常 → SDK 只跑 1 次就结束，不会再 sleep 重试
    assert ok is True
    assert bridge.stats["errors"] == 1
    assert bridge._seen == {}


def test_pending_retries_survive_shutdown_and_replay_on_next_start(tmp_path):
    """关机时没送出去的消息必须落盘，下次启动自动补发 —— 否则水位推进就静默丢了。"""

    listener = _real_listener(tmp_path, max_retries=3, retry_delay=0.01)

    def failing_post(*_args, **_kwargs):
        raise ConnectionError("工作台没启动")

    first = make_bridge(tmp_path, post=failing_post)
    first._stopping.set()  # 关机已开始

    ok = listener._run_callbacks(
        [first._make_callback(GROUP_ID, "朋友测试群")], real_sdk_msg()
    )

    # 关机时不抛（SDK 不再重试），但消息必须进续传队列
    assert ok is True
    assert first.stats["queued_pending"] == 1
    assert first._seen == {}
    saved = json.loads(first.state_path.read_text(encoding="utf-8"))
    assert len(saved["pending_retries"]) == 1
    entry = saved["pending_retries"][0]
    assert entry["external_message_id"] == f"wx4:{GROUP_ID}:message_1.db:9001"
    assert entry["chat_id"] == GROUP_ID
    assert entry["display_name"] == "朋友测试群"
    assert entry["msg"]["local_id"] == 9001

    # 下次启动：后端恢复、started_at 晚于该消息时间
    post = Recorder({"ok": True, "replied": False})
    second = make_bridge(tmp_path, post=post, started_at=9000.0)
    second.load_state()
    second.started_at = 9000.0
    assert len(second.pending_retries) == 1

    assert second.replay_pending_retries() == 1

    assert len(post.calls) == 1
    assert post.calls[0][1]["external_message_id"] == f"wx4:{GROUP_ID}:message_1.db:9001"
    assert len(second._seen) == 1
    assert second.pending_retries == []
    saved = json.loads(second.state_path.read_text(encoding="utf-8"))
    assert saved["pending_retries"] == []


def test_replay_keeps_pending_entry_when_backend_still_down(tmp_path):
    bridge = make_bridge(tmp_path)
    bridge._pending[f"wx4:{GROUP_ID}:message_1.db:9001"] = {
        "external_message_id": f"wx4:{GROUP_ID}:message_1.db:9001",
        "chat_id": GROUP_ID,
        "display_name": "朋友测试群",
        "msg": real_sdk_msg(),
    }

    def still_failing(*_args, **_kwargs):
        raise ConnectionError("还是没起来")

    bridge._http_post = still_failing
    assert bridge.replay_pending_retries() == 0
    assert len(bridge.pending_retries) == 1
