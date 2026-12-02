"""rules（风控参数）的统一校验与合并。

API 层（``PUT /api/settings``）与数据层（``Database.update_account_settings``）
必须共用同一套规则：否则脚本/其它调用方直接写库就能绕过范围校验，
出现「界面拦住、代码放行」的不一致。

设计要点
--------
* **省略 = 不改**，``None`` = 恢复默认值（默认值由调用方传入，避免和 DB 循环依赖）。
* **严格类型**：``True``/``False`` 不能冒充数字；整数字段拒绝小数（如 ``1.5``）。
* ``global_rate_limit_per_min = 0`` 是**合法值**，表示「不限制」（与引擎、PROJECT.md 一致）。
* 校验失败统一抛 ``ValueError``（中文消息），由上层决定转成 422 还是直接冒泡。
"""

from __future__ import annotations

from typing import Any

#: ``dm_list_mode`` 的合法取值（与 ``Database`` 常量保持一致，测试里有等值断言）
DM_LIST_MODES: frozenset[str] = frozenset({"all", "whitelist", "blacklist"})

#: 必须是整数的字段
INT_FIELDS: tuple[str, ...] = ("history_turns", "global_rate_limit_per_min")

#: 必须是数字（int 或 float）的字段
NUMBER_FIELDS: tuple[str, ...] = (
    "debounce_seconds",
    "reply_delay_min_ms",
    "reply_delay_max_ms",
    "contact_cooldown_seconds",
    "p2_group_cooldown_seconds",
    "p2_judge_threshold",
)

#: 必须是布尔值的字段
BOOL_FIELDS: tuple[str, ...] = ("p2_group_judge_enabled", "auto_learn")

#: 必须是字符串数组的字段
LIST_FIELDS: tuple[str, ...] = ("sensitive_words",)

#: 必须是字符串的字段
STR_FIELDS: tuple[str, ...] = ("sensitive_fallback_reply", "non_text_fallback_reply", "webhook_secret", "outbound_webhook_url")


def _as_int(key: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} 必须是整数，不能用 true/false 代替")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{key} 必须是整数，不能传小数（收到 {value}）")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{key} 必须是整数")
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{key} 必须是整数") from exc
        if not number.is_integer():
            raise ValueError(f"{key} 必须是整数，不能传小数（收到 {value}）")
        return int(number)
    raise ValueError(f"{key} 必须是整数")


def _as_number(key: str, value: Any) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{key} 必须是数字，不能用 true/false 代替")
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{key} 必须是数字")
        try:
            return float(text)
        except ValueError as exc:
            raise ValueError(f"{key} 必须是数字") from exc
    raise ValueError(f"{key} 必须是数字")


def validate_and_merge_rules(
    current: dict[str, Any] | None,
    patch: dict[str, Any] | None,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    """把 ``patch`` 合并进 ``current`` 并做严格校验，返回一份完整 rules。

    未知键、类型不符、越界都会抛 ``ValueError``（消息为中文，可直接展示给用户）。
    """
    if patch is None:
        raise ValueError("rules 必须是对象")
    if not isinstance(patch, dict):
        raise ValueError("rules 必须是对象")

    known = set(defaults.keys())
    merged: dict[str, Any] = dict(defaults)
    merged.update(current or {})

    for key, value in patch.items():
        if key not in known:
            raise ValueError(f"未知的风控字段：{key}")
        merged[key] = defaults[key] if value is None else value

    mode = str(merged.get("dm_list_mode"))
    if mode not in DM_LIST_MODES:
        raise ValueError(f"dm_list_mode 必须是 {sorted(DM_LIST_MODES)} 之一")
    merged["dm_list_mode"] = mode

    for key in INT_FIELDS:
        merged[key] = _as_int(key, merged.get(key))

    for key in NUMBER_FIELDS:
        merged[key] = _as_number(key, merged.get(key))

    for key in BOOL_FIELDS:
        value = merged.get(key)
        if not isinstance(value, bool):
            raise ValueError(f"{key} 必须是布尔值（true/false）")

    for key in LIST_FIELDS:
        value = merged.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key} 必须是字符串数组")

    for key in STR_FIELDS:
        merged[key] = str(merged.get(key) or "")

    if merged["history_turns"] < 0:
        raise ValueError("history_turns 不能为负数")
    if merged["global_rate_limit_per_min"] < 0:
        raise ValueError("global_rate_limit_per_min 不能为负数（0 = 不限制）")
    for key in (
        "debounce_seconds",
        "reply_delay_min_ms",
        "reply_delay_max_ms",
        "contact_cooldown_seconds",
        "p2_group_cooldown_seconds",
    ):
        if merged[key] < 0:
            raise ValueError(f"{key} 不能为负数")
    if not (0.0 <= merged["p2_judge_threshold"] <= 1.0):
        raise ValueError("p2_judge_threshold 必须在 0~1 之间")
    if merged["reply_delay_min_ms"] > merged["reply_delay_max_ms"]:
        raise ValueError("reply_delay_min_ms 不能大于 reply_delay_max_ms")

    return merged


__all__ = [
    "DM_LIST_MODES",
    "validate_and_merge_rules",
]
