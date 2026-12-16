"""The picker overlay layer of the Textual front-end: every modal the app
opens - sessions / model / set / reasoning / endpoint pickers, the F7
profile form, their letter actions and picked-callbacks - lives on this
mixin."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from rich.markup import escape

from ..effort import UNSET, effort_offer
from ..ttui_widgets import (
    ConfirmModal, FormModal, HistoryInput, PickerModal,
)

if TYPE_CHECKING:
    from textual.app import App

    from ..config import Config
    from ..present import TuiState
    from ..workbench import Workbench

    # PickerMixin is combined with textual's App in LitheApp (MRO
    # LitheApp -> PickerMixin -> CopyMixin -> App). At runtime _Base is
    # `object`, so that MRO is untouched; only the type checker sees App as
    # the base, which keeps the inherited Textual members (push_screen,
    # screen, query_one) at their real, overloaded signatures instead of
    # hand-copied annotations on the mixin.
    _Base = App
else:
    _Base = object


class PickerMixin(_Base):
    # Provided by LitheApp (app.py) and the Workbench it owns. Annotations
    # only: no value, so nothing is added at runtime.
    wb: Workbench
    cfg: Config
    state: TuiState
    mode: str
    _model_fav_only: bool
    _refresh_meta: Callable[[], None]
    _refresh_chrome: Callable[[], None]
    _sync_feed: Callable[[], None]
    _activate: Callable[[int], None]

    # -- pickers -------------------------------------------------------------------

    def _open_picker(self, name: str) -> None:
        if name == "sessions":
            items: list[tuple[dict, str]] = []
            for row in self.wb.session_list():
                mark = "●" if row["id"] in self.wb.busy_ids() else (
                    "✓" if row.get("last_status") == "done" else "·")
                items.append((
                    {"conv_id": row["id"]},
                    f"#{row['id']} {mark} {row.get('n_runs', 0)}轮  "
                    f"{row.get('title') or '(无标题)'}",
                ))
            self.push_screen(PickerModal(
                "会话", items,
                "Enter 切换 · n 新建 · d 删除 · r 重命名 · Esc 关闭",
                letter_actions={"n": "_picker_new", "d": "_picker_delete",
                                "r": "_picker_rename"},
            ), self._sessions_picked)
        elif name == "model":
            items = []
            entries = self.wb.model_entries(fav_only=self._model_fav_only)
            section = group = None
            current = self.cfg.profile
            for entry in entries:
                # fav/recent heads render once per section; profile heads
                # once per profile group
                changed = ((entry["section"] != section)
                           if entry["section"] in ("fav", "recent")
                           else ((entry["section"], entry["group"])
                                 != (section, group)))
                if changed:
                    section, group = entry["section"], entry["group"]
                    if section == "fav":
                        head = "[dim]── ★ 常用 ──[/]"
                    elif section == "recent":
                        head = "[dim]── 最近 ──[/]"
                    else:
                        try:
                            ep = self.wb.profiles.endpoint(group)
                        except SystemExit:
                            ep = {}
                        dialect = self.wb._endpoint_dialect(ep)
                        tag = f"（{dialect}）" if dialect else ""
                        mark = "▶ " if group == current else ""
                        head = f"[dim]── {mark}{group}{tag} ──[/]"
                    items.append(({"kind": "head"}, head))
                active = (entry["profile"] == current
                          and entry["model"] == self.cfg.model)
                star = "★" if entry["favorite"] else " "
                label = (f"{entry['profile']}:{entry['model']}"
                         if section in ("fav", "recent") else entry["model"])
                items.append((
                    {"model": entry["model"], "profile": entry["profile"]},
                    f"{'[green]●[/] ' if active else ' '}{star} {label}",
                ))
            if not items:
                items.append(({"kind": "head"},
                              "[dim]（没有收藏；f 切回全量列表，行内 a 收藏）[/]"))
            self.push_screen(PickerModal(
                "模型", items,
                "Enter 切换 · a 收藏 · f 只看收藏 · s 存为默认 · r 拉取 · Esc 关闭",
                letter_actions={"s": "_picker_save_model",
                                "r": "_picker_fetch_models",
                                "a": "_picker_toggle_fav",
                                "f": "_picker_fav_filter"},
            ), self._model_picked)
        elif name == "set":
            items = []
            for row in self.wb.settings_rows():
                value = row["value"]
                if row["kind"] == "bool":
                    items.append((
                        {"key": row["key"]},
                        f"{'[green]●[/] ' if value else '○ '}"
                        f"{row['key']:<10} {row['shown']:<4}{row['label']}",
                    ))
                else:
                    items.append((
                        {"kind": "hint"},
                        f"  {row['key']:<10} {row['shown']!s:<6}{row['label']}"
                        f"（/set {row['key']} 值）",
                    ))
            self.push_screen(PickerModal(
                "运行设置", items,
                "空格 切换（不关闭）· Enter 切换并关闭 · 数值项用 /set 名称 值"
                " · Esc 关闭",
                live_toggle=self._toggle_setting_live,
            ), self._set_picked)
        elif name == "reasoning":
            # What the current model may be asked for (lithe_cli.effort):
            # the knob cleared first, then the levels least to most
            # intense, and a tier the model refuses under them — shown,
            # never silently missing, and refused by name if chosen.
            offer = effort_offer(self.cfg)
            active = (self.cfg.reasoning_effort or "").strip().lower() or UNSET
            title = "推理强度"
            if offer.per_model:
                title += f" · {escape(self.cfg.model or '')}"
            items = []
            mark = "[green]●[/] " if active == UNSET else " "
            items.append(({"level": UNSET},
                          f"{mark}默认  [dim]不发送，按模型自己的默认[/]"))
            for level in offer.levels:
                mark = "[green]●[/] " if level.tier == active else " "
                note = f"  [dim]{escape(level.note)}[/]" if level.note else ""
                items.append(({"level": level.tier}, f"{mark}{level.tier}{note}"))
            for level in offer.blocked:
                current = "（当前设置）" if level.tier == active else ""
                items.append((
                    {"level": level.tier, "blocked": True},
                    f"[dim]✗ {level.tier}  {escape(level.note)}{current}[/]",
                ))
            self.push_screen(PickerModal(
                title, items,
                "Enter 应用 · s 存为档案默认 · Esc 关闭",
                letter_actions={"s": "_picker_save_reasoning"},
            ), self._reasoning_picked)
        elif name == "endpoint":
            from ..profiles import masked_key
            from ..ui import truncate

            items = []
            current = self.cfg.profile
            for pname in self.wb.profiles.names():
                try:
                    ep = self.wb.profiles.endpoint(pname)
                except SystemExit:
                    continue
                mark = "[green]●[/]" if pname == current else " "
                dialect = self.wb._endpoint_dialect(ep) or "手写端点"
                url = truncate(ep.get("base_url") or "（preset 补齐）", 34)
                key = masked_key(ep.get("api_key") or "")
                items.append((
                    {"profile": pname},
                    f"{mark} {pname} · {ep.get('model') or '—'}\n"
                    f"    [dim]{dialect} · {url} · key {key}[/]",
                ))
            if not items:
                items.append((
                    {"kind": "head"},
                    "[dim]（没有已保存档案；n 新建）[/]",
                ))
            self.push_screen(PickerModal(
                "端点档案", items,
                "Enter 切换 · n 新建 · e 编辑 · p 改 provider · d 删除 · Esc 关闭",
                letter_actions={"n": "_picker_new_profile",
                                "e": "_picker_edit_profile",
                                "p": "_picker_profile_provider",
                                "d": "_picker_delete_profile"},
            ), self._endpoint_picked)

    def action_open_sessions(self) -> None:
        if self.mode == "chat" and not isinstance(self.screen, PickerModal):
            self._open_picker("sessions")

    def action_open_model(self) -> None:
        if not isinstance(self.screen, PickerModal):
            self._open_picker("model")

    def action_open_set(self) -> None:
        if not isinstance(self.screen, PickerModal):
            self._open_picker("set")

    def action_open_reasoning(self) -> None:
        if not isinstance(self.screen, PickerModal):
            self._open_picker("reasoning")

    def action_open_endpoint(self) -> None:
        if not isinstance(self.screen, PickerModal):
            self._open_picker("endpoint")

    def _endpoint_picked(self, result) -> None:
        if not result:
            return
        kind = result[0]
        if kind == "letter" and result[1]:
            getattr(self, result[1])(result[2])
            return
        if kind != "select" or not result[1]:
            return
        payload = result[1]
        if payload.get("kind") == "head":
            return
        r = self.wb.set_profile(payload["profile"])
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    # F7 表单：新建/编辑档案
    def _picker_new_profile(self, payload) -> None:
        self._open_profile_form(None)

    def _picker_edit_profile(self, payload) -> None:
        name = (payload or {}).get("profile")
        if not name:
            return
        self._open_profile_form(name)

    # F7 › d：删除档案（确认后）
    def _picker_delete_profile(self, payload) -> None:
        name = (payload or {}).get("profile")
        if not name:
            return
        self.push_screen(ConfirmModal(
            f"删除端点档案 {name}？保存的 key、默认模型与收藏一并移除",
            title="⚠ 删除端点档案",
        ), lambda ok: self._profile_delete_confirmed(name, ok))

    def _profile_delete_confirmed(self, name: str, ok: bool) -> None:
        if ok:
            r = self.wb.delete_profile(name)
            for cls, text in r.messages:
                self.state.say(cls, text)
            self._refresh_meta()
            self._refresh_chrome()
            self._sync_feed()
        self._open_picker("endpoint")  # reopened either way: list refreshes

    def _open_profile_form(self, edit_name: str | None) -> None:
        try:
            from lithe.bundles.providers import PRESETS, known_providers
        except ImportError:  # pragma: no cover - lithe is a hard dependency
            PRESETS = {}

            def known_providers() -> list[str]:
                return []

        provider_choices = ["none", *known_providers()]
        preset_urls = {n: p.get("base_url") or ""
                       for n, p in PRESETS.items()}
        ep: dict = {}
        if edit_name:
            try:
                ep = self.wb.profiles.endpoint(edit_name)
            except SystemExit:
                ep = {}

        def _on_change(field: str, value: str) -> None:
            if field != "provider":
                return
            # provider 换档时：base_url 为空或恰好是另一 preset 的官方
            # URL → 跟着换成新 preset 的；用户手写的路由不动。
            try:
                form = self.screen
                if not isinstance(form, FormModal):
                    return
                current = form.values().get("base_url") or ""
                if current and current not in preset_urls.values():
                    return
                form.set_value("base_url", preset_urls.get(value, ""))
            except Exception:
                pass

        fields: list[dict] = [
            {"name": "profile", "label": "档案名",
             "kind": "text", "default": edit_name or "",
             "placeholder": "如 zhipu / my-router"},
            {"name": "provider", "label": "Provider", "kind": "choice",
             "choices": provider_choices,
             "default": ep.get("provider") or "none"},
            {"name": "base_url", "label": "Base URL",
             "kind": "text", "default": ep.get("base_url") or "",
             "placeholder": "自建路由填自己的 URL"},
            {"name": "api_key", "label": "API key",
             "kind": "password", "default": ep.get("api_key") or ""},
            {"name": "model", "label": "模型",
             "kind": "text", "default": ep.get("model") or "",
             "required": False,
             "placeholder": "可留空；保存后 F4 或 /models 拉取再选"},
        ]
        self.push_screen(FormModal(
            "新建端点档案" if not edit_name else f"编辑档案 {edit_name}",
            fields,
            "Enter 下一项（末项保存）· Provider 行 Enter 换选项 · 模型可留空"
            "（之后 /models 拉取）· Esc 取消 · provider=none 时 base_url 自填",
            on_change=_on_change,
        ), self._profile_form_saved)

    def _profile_form_saved(self, result) -> None:
        if not result or result[0] != "submit":
            return
        v = result[1]
        r = self.wb.save_profile(
            v.get("profile", ""), v.get("provider", ""),
            v.get("base_url", ""), v.get("api_key", ""),
            v.get("model", ""))
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    # F7 › p：快改 provider 类型
    def _picker_profile_provider(self, payload) -> None:
        name = (payload or {}).get("profile")
        if not name:
            return
        try:
            from lithe.bundles.providers import known_providers
        except ImportError:  # pragma: no cover - lithe is a hard dependency
            def known_providers() -> list[str]:
                return []

        items: list[tuple[dict, str]] = []
        for choice in ["none", *known_providers()]:
            label = "none（手写端点）" if choice == "none" else choice
            items.append(({"provider": choice}, f" {label}"))
        self.push_screen(PickerModal(
            f"{name} 的 provider 类型", items,
            "Enter 应用 · Esc 取消",
        ), lambda r: self._provider_choice_picked(name, r))

    def _provider_choice_picked(self, name: str, result) -> None:
        if not result or result[0] != "select" or not result[1]:
            return
        r = self.wb.change_profile_provider(name, result[1]["provider"])
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    def _reasoning_picked(self, result) -> None:
        if not result or result[0] != "select" or not result[1]:
            return
        r = self.wb.set_reasoning(result[1]["level"])
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    def _picker_save_reasoning(self, payload) -> None:
        if not payload:
            return
        r = self.wb.set_reasoning(payload.get("level", ""), save=True)
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    def _toggle_setting_live(self, payload) -> str | None:
        """F5 picker's in-place toggle (space): flip the knob via the same
        bare ``set_setting`` call /set makes, refresh the chrome, and hand
        back the row's rebuilt label; hints are not toggleable."""
        if not payload or payload.get("kind") == "hint":
            return None
        r = self.wb.set_setting(payload["key"])  # bare value toggles booleans
        for cls, text in r.messages:
            self.state.say(cls, text)
        if r.changed:
            self._refresh_meta()
            self._refresh_chrome()
        self._sync_feed()
        row = next(row for row in self.wb.settings_rows()
                   if row["key"] == payload["key"])
        value = row["value"]
        shown = "on" if value else "off"
        return (f"{'[green]●[/] ' if value else '○ '}"
                f"{row['key']:<10} {shown:<4}{row['label']}")

    def _set_picked(self, result) -> None:
        if not result or result[0] != "select" or not result[1]:
            return
        payload = result[1]
        if payload.get("kind") == "hint":
            return
        r = self.wb.set_setting(payload["key"])  # bare value toggles booleans
        for cls, text in r.messages:
            self.state.say(cls, text)
        if r.changed:
            self._refresh_meta()
            self._refresh_chrome()
        self._sync_feed()

    def _sessions_picked(self, result) -> None:
        if not result:
            return
        kind = result[0]
        if kind == "select" and result[1]:
            r = self.wb.switch_session(str(result[1]["conv_id"]))
            for cls, text in r.messages:
                self.state.say(cls, text)
            # the switch (or an earlier session) guarantees a current row
            self._activate(cast("dict", self.wb.current)["id"])
        elif kind == "letter" and result[1]:
            getattr(self, result[1])(result[2])

    def _model_picked(self, result) -> None:
        if not result:
            return
        if result[0] == "letter" and result[1]:
            getattr(self, result[1])(result[2])
            return
        if result[0] != "select" or not result[1]:
            return
        payload = result[1]
        if payload.get("kind") == "head":
            return
        if payload.get("profile") and payload["profile"] != self.cfg.profile:
            r = self.wb.set_profile(payload["profile"])
            for cls, text in r.messages:
                self.state.say(cls, text)
        r = self.wb.set_model(payload["model"])
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    # picker letter actions (called after the modal dismissed itself)
    def _picker_new(self, payload) -> None:
        self.wb.new_session()
        self.state.say("dim", "已开始新会话（/resume 可切回）")
        self._activate(cast("dict", self.wb.current)["id"])

    def _picker_delete(self, payload) -> None:
        if not payload:
            return
        r = self.wb.delete_session(str(payload["conv_id"]))
        for cls, text in r.messages:
            self.state.say(cls, text)
        if self.wb.current is None:
            self.wb.new_session()
        self._activate(cast("dict", self.wb.current)["id"])

    def _picker_rename(self, payload) -> None:
        prompt = self.query_one("#prompt", HistoryInput)
        prompt.value = "/rename "
        prompt.focus()

    def _picker_save_model(self, payload) -> None:
        if not payload or payload.get("kind") == "head":
            return
        if payload.get("profile") and payload["profile"] != self.cfg.profile:
            r = self.wb.set_profile(payload["profile"])
            for cls, text in r.messages:
                self.state.say(cls, text)
        r = self.wb.set_model(payload["model"], save=True)
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._refresh_meta()
        self._refresh_chrome()
        self._sync_feed()

    def _picker_fetch_models(self, payload) -> None:
        asyncio.create_task(self.wb._fetch_and_report())

    def _picker_toggle_fav(self, payload) -> None:
        """Letter a: star/unstar the focused row, then reopen the picker so
        the ★ marks (and section membership) refresh in place."""
        if not payload or payload.get("kind") == "head":
            return
        ref = f"{payload['profile']}:{payload['model']}"
        r = self.wb.fav_command(ref)
        for cls, text in r.messages:
            self.state.say(cls, text)
        self._sync_feed()
        self._open_picker("model")

    def _picker_fav_filter(self, payload) -> None:
        """Letter f: collapse the (possibly huge) grouped list to the
        favorites lane and back."""
        self._model_fav_only = not self._model_fav_only
        self._open_picker("model")
