"""DispatchMixin: the /command router - every slash command the frontends
accept resolves here to ActionResult values or awaitables."""
from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from ..agent import tool_names
from ..commands import ActionResult, help_text
from ..present import COPY_SCOPE_HELP, parse_copy_scope
from ..sessions import format_session_rows

if TYPE_CHECKING:
    from ..config import Config
    from ..profiles import ProfileStore


class DispatchMixin:
    # Provided by the classes the Workbench combines this mixin with
    # (WorkbenchCore / EndpointMixin / SettingMixin / TurnMixin). Annotations
    # only: no value, so nothing is added at runtime and the MRO keeps
    # resolving to the real members.
    cfg: Config
    profiles: ProfileStore
    _tool_names: list[str] | None
    _emit: Callable[[int | None, dict], None]
    _cid: Callable[..., int | None]
    _endpoint_dialect: Callable[[dict], str]
    busy: Callable[..., bool]
    busy_ids: Callable[[], set[int]]
    new_session: Callable[..., dict]
    rename_session: Callable[[str], ActionResult]
    session_list: Callable[[], list[dict]]
    switch_session: Callable[[str], ActionResult]
    set_profile: Callable[[str], ActionResult]
    set_model: Callable[..., ActionResult]
    set_reasoning: Callable[..., ActionResult]
    set_setting: Callable[..., ActionResult]
    settings_rows: Callable[[], list[dict]]
    model_entries: Callable[..., list[dict]]
    fetch_model_list: Callable[..., Coroutine[Any, Any, ActionResult]]
    _undo: Callable[[str | None], Coroutine[Any, Any, None]]

    # -- dispatch -----------------------------------------------------------------

    def dispatch(self, line: str) -> ActionResult:
        text = line.strip()
        if not text:
            return ActionResult()
        if not text.startswith("/"):
            if text in ("exit", "quit"):  # plain-REPL muscle memory
                return ActionResult(action="exit")
            if self.busy():
                out = ActionResult()
                out.say("warn", "本轮还在进行中，请等它结束或 Ctrl+C 取消")
                return out
            return ActionResult(action="submit", text=text)
        cmd, _, arg = text.partition(" ")
        cmd = cmd[1:].lower()
        arg = arg.strip()
        return self._dispatch(cmd, arg)

    def _dispatch(self, cmd: str, arg: str) -> ActionResult:
        result = ActionResult()
        if cmd in ("exit", "quit"):
            return ActionResult(action="exit")
        if cmd == "help":
            result.messages.extend(help_text())
            return result
        if cmd == "tools":
            if self._tool_names is None:
                self._tool_names = tool_names(self.cfg)
            result.say("dim", "已注册工具：" + "、".join(self._tool_names))
            return result
        if cmd == "new":
            row = self.new_session(arg or None)
            result.say("dim", f"已开始新会话 #{row['id']}（/resume 可切回）")
            result.changed = True
            result.overlay = "rebuild"
            return result
        if cmd == "rename":
            if not arg:
                result.say("err", "用法：/rename 标题")
                return result
            return self.rename_session(arg)
        if cmd in ("sessions", "resume") or cmd == "session":
            if arg and cmd == "resume":
                return self.switch_session(arg)
            rows = self.session_list()
            busy = self.busy_ids()
            for line in format_session_rows(rows, self._cid(), busy):
                result.say("dim", line)
            result.overlay = "sessions"
            return result
        if cmd == "model":
            if not arg:
                entries = self.model_entries()
                result.say("dim", f"当前：{self.cfg.profile or 'env'} · {self.cfg.model}")
                section = group = None
                for i, entry in enumerate(entries, 1):
                    # fav/recent heads render once per section; profile
                    # heads once per profile group
                    changed = ((entry["section"] != section)
                               if entry["section"] in ("fav", "recent")
                               else ((entry["section"], entry["group"])
                                     != (section, group)))
                    if changed:
                        section, group = entry["section"], entry["group"]
                        if section == "fav":
                            result.say("dim", "── ★ 常用 ──")
                        elif section == "recent":
                            result.say("dim", "── 最近 ──")
                        else:
                            try:
                                ep = self.profiles.endpoint(group)
                            except SystemExit:
                                ep = {}
                            dialect = self._endpoint_dialect(ep)
                            tag = f"（{dialect}）" if dialect else ""
                            result.say("dim", f"── {group}{tag} ──")
                    active = (entry["profile"] == self.cfg.profile
                              and entry["model"] == self.cfg.model)
                    mark = "●" if active else " "
                    star = "★" if entry["favorite"] else " "
                    label = (f"{entry['profile']}:{entry['model']}"
                             if section in ("fav", "recent")
                             else entry["model"])
                    result.say("dim", f" {mark} {i}. {star}{label}")
                if not any(e["section"] == "fav" for e in entries):
                    result.say("dim", "（/fav 档案:模型 收藏常用，列表顶部直达）")
                result.say("dim", "（/model 名称 或 档案:模型 或 序号；--save 存为档案默认）")
                result.overlay = "model"
                return result
            save = "--save" in arg
            name = arg.replace("--save", "").strip()
            return self.set_model(name, save=save)
        if cmd == "models":
            scope = "all" if arg.strip().lower() == "all" else "current"
            if scope == "all":
                result.say("dim", "正在并行拉取全部档案的模型列表…")
            else:
                result.say("dim", f"正在从 {self.cfg.base_url} 拉取模型列表…")
            result.awaitable = (lambda: self._fetch_and_report(scope))
            return result
        if cmd == "fav":
            return self.fav_command(arg)
        if cmd == "profile":
            if not arg:
                names = self.profiles.names()
                if not names:
                    result.say("dim", "没有已保存档案（lithe config 配置）")
                    return result
                for name in names:
                    mark = "*" if name == self.cfg.profile else " "
                    ep = self.profiles.masked(name)
                    dialect = self._endpoint_dialect(ep)
                    suffix = f"（{dialect} · key {ep.get('api_key')}）" \
                        if dialect else f"（key {ep.get('api_key')}）"
                    result.say(
                        "dim",
                        f"{mark} {name} · {ep.get('model')} @ {ep.get('base_url')}"
                        f"{suffix}",
                    )
                result.say("dim", "（/profile 名称 切换；provider/协议为 preset 推断，仅供识别）")
                return result
            return self.set_profile(arg)
        if cmd == "undo":
            result.awaitable = lambda: self._undo(arg or None)
            return result
        if cmd == "set":
            if not arg:
                for row in self.settings_rows():
                    value = row["value"]
                    shown = "on" if value is True else "off" \
                        if value is False or value is None else value
                    hint = "" if row["kind"] != "enum" \
                        else "（/reasoning 或 F6 调整）"
                    result.say("dim",
                               f"  {row['key']:<10} {str(shown):<6} "
                               f"{row['label']}{hint}")
                result.say("dim", "（/set 名称 on|off 或 /set 序号；数值项 /set 名称 值）")
                result.overlay = "set"
                return result
            key, _, value = arg.partition(" ")
            return self.set_setting(key, value)
        if cmd == "reasoning":
            save = "--save" in arg
            level = arg.replace("--save", "").strip()
            return self.set_reasoning(level, save=save)
        if cmd == "copy":
            copy_scope = parse_copy_scope(arg)
            if copy_scope is None:
                result.say("err", f"用法：/copy [{COPY_SCOPE_HELP}]"
                                  "（不写参数即最后一条回答）")
                return result
            result.copy_scope = copy_scope
            return result
        if cmd == "sidebar":
            result.toggle_sidebar = True
            return result
        result.say("err", f"未知命令 /{cmd}（/help 查看可用命令）")
        return result

    def fav_command(self, arg: str) -> ActionResult:
        """``/fav`` — the quick-switch lane across providers.

        Bare: list favorites as qualified refs (the same strings the ★
        section of ``/model`` numbers first). With a ``profile:model`` ref:
        toggle. The ref must name a saved profile — a typo'd favorite is an
        error, not silent garbage in the config.
        """
        result = ActionResult()
        arg = arg.strip()
        if not arg:
            favs = self.profiles.favorites()
            if not favs:
                result.say("dim", "还没有收藏（/fav 档案:模型 或选择器内 a 键收藏）")
                return result
            for i, ref in enumerate(favs, 1):
                profile, _, model = ref.partition(":")
                active = profile == self.cfg.profile and model == self.cfg.model
                result.say("dim",
                           f" {'●' if active else ' '} {i}. {ref}")
            result.say("dim", "（/model 序号直达；/fav 档案:模型 再执行一次即取消）")
            return result
        state = self.profiles.toggle_favorite(arg)
        if state is None:
            known = "、".join(self.profiles.names()) or "（无）"
            result.say("err", f"{arg!r} 不是可收藏的引用（用 档案:模型；"
                              f"已存档案：{known}）")
            return result
        profile, _, model = arg.partition(":")
        if state:
            result.say("ok", f"已收藏 {profile}:{model.strip()}（/model 列表顶部直达）")
        else:
            result.say("dim", f"已取消收藏 {profile}:{model.strip()}")
        return result

    async def _fetch_and_report(self, scope: str = "current") -> None:
        res = await self.fetch_model_list(scope)
        cid = self._cid() or -1
        for cls, text in res.messages:
            self._emit(cid, {"type": "command_output", "style": cls,
                             "text": text})
