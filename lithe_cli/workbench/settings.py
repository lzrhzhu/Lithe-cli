"""The /set-able knobs: definitions and the SettingMixin that parses and
applies them on the shared Config. Order here is the /set display order;
kind drives parsing (bool toggles, int/float need a value, enum passes
verbatim with off = clear; the reasoning effort, the one enum, goes
through :mod:`lithe_cli.effort`, which knows what the current model may
be asked for)."""
from __future__ import annotations

from typing import TYPE_CHECKING

from ..commands import ActionResult
from ..effort import (
    DEFAULT_TIERS, UNSET, current_label, effort_offer, resolve_level)
from ..effort import names as level_names

if TYPE_CHECKING:
    from ..config import Config


# Session-adjustable settings for /set: (user key, cfg attr, label, kind).
# Order is the /set display order. Only per-turn assembly inputs belong
# here — workspace/store/user stay startup-level (session identity), and
# --mcp is process-scoped. `kind` drives parsing: bool accepts
# on/off/开/关 (bare invocation toggles); int/float require a value.
_SETTING_DEFS: list[tuple[str, str, str, str]] = [
    ("shell", "shell", "run_command（宿主 shell，不可撤销）", "bool"),
    ("code", "code", "run_code / run_file（沙箱 Python）", "bool"),
    ("vision", "vision", "image_info / analyze_image（图像理解）", "bool"),
    ("document", "document", "document_info / analyze_document（文档理解）", "bool"),
    ("download", "download", "download_file（网络下载）", "bool"),
    ("subagents", "subagents", "delegate / delegate_parallel（子代理委派）", "bool"),
    ("stream", "stream", "流式输出 token", "bool"),
    ("verbose", "verbose", "显示 usage / reasoning 事件", "bool"),
    ("max-steps", "max_steps", "工具循环步数上限（off = 不限）", "int"),
    ("timeout", "timeout", "单次模型调用超时（秒）", "float"),
    ("attempts", "attempts", "模型调用重试次数", "int"),
    ("sleep-429", "sleep_429", "429 重试退避基数（秒）", "float"),
    ("sleep-err", "sleep_err", "网络/5xx 重试退避基数（秒）", "float"),
    ("temperature", "temperature", "采样温度（off = 端点默认）", "float"),
    ("max-output-tokens", "max_tokens", "单次调用输出上限（off = 端点默认）", "int"),
    ("max-cost", "max_cost", "单轮成本预算 $（off = 不限）", "float"),
    ("max-tokens", "max_total_tokens", "单轮 token 预算（off = 不限）", "int"),
    ("reasoning-effort", "reasoning_effort",
     "推理强度（档位随当前模型，/reasoning 列出）", "enum"),
]
# Settings whose change alters the next turn's tool registry (vs. sampling
# or rendering knobs): flipping them invalidates the /tools cache.
_TOOL_AFFECTING = {"shell", "code", "vision", "document", "download",
                   "subagents"}
# Numeric knobs that accept "off"/"none" to clear back to None (unset —
# for the step budget, no cap), and (for temperature) a zero value.
_NULLABLE = {"temperature", "max-output-tokens", "max-cost", "max-tokens",
             "max-steps"}
_TRUTHY = {"on", "true", "1", "开"}
_FALSY = {"off", "false", "0", "关"}
# The reasoning levels offered where nothing says what the model takes;
# on a kernel with effort tables the offer follows the model's entry
# instead (lithe_cli.effort.effort_offer). Kept under its old name.
REASONING_LEVELS = DEFAULT_TIERS


def _shown(value: bool | str | int | float | None, kind: str) -> str:
    """A knob's value as the /set listings and messages print it."""
    if value is True:
        return "on"
    if value is False:
        return "off"
    if value is None:
        return "默认" if kind == "enum" else "off"
    return str(value)


class SettingMixin:
    # Provided by the class the Workbench combines this mixin with
    # (WorkbenchCore). Annotations only: no value, so nothing is added at
    # runtime and the MRO keeps resolving to the real attribute.
    cfg: Config
    _tool_names: list[str] | None

    # -- session-adjustable settings (/set) -------------------------------------

    def settings_rows(self) -> list[dict]:
        """Current values of the /set-able knobs, in display order.

        ``shown`` is the value as the listings print it (:func:`_shown`;
        for the reasoning effort an unset knob is 默认 — not ``off``,
        which has been a level of its own since 0.4.4).
        """
        rows = []
        for key, attr, label, kind in _SETTING_DEFS:
            value = getattr(self.cfg, attr)
            rows.append({"key": key, "label": label, "kind": kind,
                         "value": value, "shown": _shown(value, kind)})
        return rows

    def _setting_def(self, key: str) -> tuple[str, str, str, str] | None:
        """Resolve a /set argument (user key, underscore variant, or 序号)."""
        norm = key.strip().lower().replace("_", "-")
        for defn in _SETTING_DEFS:
            if defn[0] == norm:
                return defn
        if key.strip().isdigit():
            idx = int(key.strip()) - 1
            if 0 <= idx < len(_SETTING_DEFS):
                return _SETTING_DEFS[idx]
        return None

    def set_setting(self, key: str, value: str = "") -> ActionResult:
        """Flip one /set-able knob on the shared cfg; applies next turn.

        Booleans accept on/off (bare = toggle); numerics need a value.
        Tool-affecting flips invalidate the /tools cache; turning shell on
        restates its trust warning so the escalation is never silent.
        """
        result = ActionResult()
        defn = self._setting_def(key)
        if defn is None:
            names = "、".join(d[0] for d in _SETTING_DEFS)
            result.say("err", f"未知设置项 {key!r}（可用：{names}）")
            return result
        ukey, attr, label, kind = defn
        current = getattr(self.cfg, attr)
        # one variable for every kind: bool toggle, the reasoning effort
        # (a tier, a verbatim word, or None when cleared), parsed
        # int/float, or None for a cleared knob
        new: bool | str | int | float | None
        # what is worth saying beside the confirmation (the effort's fold
        # or spelling; nothing for the other kinds)
        notes: tuple[str, ...] = ()
        if kind == "bool":
            token = value.strip().lower()
            if not token:
                new = not current  # bare invocation toggles
            elif token in _TRUTHY:
                new = True
            elif token in _FALSY:
                new = False
            else:
                result.say("err", f"{ukey} 是开关：on / off（不带值则为切换）")
                return result
        elif kind == "enum":
            token = value.strip()
            if not token:
                offer = effort_offer(self.cfg)
                known = "、".join((UNSET, level_names(offer.levels)))
                result.say("err", f"用法：/reasoning 级别（{known}；当前 "
                                  f"{current_label(self.cfg, brief=True)}）")
                return result
            # "off" is the level it is — the user is not asking the model
            # to think — and build_llm says it in the model's own
            # spelling where its platform knows one, else sends nothing.
            # What the current model may be asked for, and what is refused
            # (a model that cannot be switched off), is effort's to say.
            choice = resolve_level(self.cfg, token)
            if choice.error:
                result.say("err", choice.error)
                return result
            new, notes = choice.value, choice.notes
        else:
            token = value.strip().lower()
            if not value.strip():
                result.say("err", f"用法：/set {ukey} 值（当前 {current}）")
                return result
            if token in ("off", "none") and ukey in _NULLABLE:
                new = None  # clear back to "unset / endpoint default"
            else:
                try:
                    new = int(value.strip()) if kind == "int" \
                        else float(value.strip())
                except ValueError:
                    result.say(
                        "err",
                        f"{ukey} 需要一个{'整数' if kind == 'int' else '数值'}"
                        "（off 清除）")
                    return result
                if ukey == "max-steps" and new == 0:
                    new = None  # 0 = no cap, the flag's spelling of off
                # positivity, except temperature where 0 is a valid setting
                if new is not None and ukey != "temperature" and (
                        kind == "int" and new < 1 or kind == "float" and new <= 0):
                    result.say("err", f"{ukey} 必须为正数")
                    return result
        if new == current:
            result.say("dim", f"{label}：已是 {_shown(new, kind)}")
            return result
        setattr(self.cfg, attr, new)
        if ukey in _TOOL_AFFECTING:
            self._tool_names = None  # /tools must re-derive the registry
            result.changed = True
        result.say("ok", f"{ukey}：{_shown(current, kind)} → {_shown(new, kind)}，"
                         f"下一轮生效")
        for note in notes:
            result.say("dim", f"（{note}）")
        if ukey == "shell" and new is True:
            result.say("warn", "run_command 以当前用户权限执行、非沙箱、结果不可撤销")
        elif ukey == "code" and new is True:
            result.say("dim", "（无 bubblewrap 的环境回退为非沙箱直通执行）")
        elif ukey == "subagents" and new is True:
            result.say("warn", "委派子代理会成倍放大 token 花费；并行子任务共享同一预算上限")
        return result
