"""EndpointMixin: everything that reads or writes the mutable endpoint
view - model / reasoning / profile switching, the profile form's save
paths, model listings, and the /models fetch."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from ..commands import ActionResult
from ..diag import log, safe_endpoint, safe_host
from .settings import REASONING_LEVELS

if TYPE_CHECKING:
    from ..config import Config
    from ..profiles import ProfileStore
    from ..sessions import SessionManager


class EndpointMixin:
    # Provided by the class the Workbench combines this mixin with
    # (WorkbenchCore / SettingMixin). Annotations only: no value, so nothing
    # is added at runtime and the MRO keeps resolving to the real methods.
    cfg: Config
    profiles: ProfileStore
    sessions: SessionManager
    current: dict | None
    _apply_endpoint: Callable[[dict], None]
    set_setting: Callable[..., ActionResult]

    def _fetch_models(self, endpoint: dict, timeout: float = 10.0) -> list[str] | None:
        """Fetch through the package attribute: tests monkeypatch
        lithe_cli.workbench.fetch_models_for."""
        from lithe_cli import workbench as wb

        return wb.fetch_models_for(endpoint, timeout)
    # -- model / profile --------------------------------------------------------

    def _endpoint_dialect(self, endpoint: dict) -> str:
        """``"zai · chat"``-style label for listings; "" when unknown.

        Provider comes from the profile field; a profile without one gets a
        display-only inference from matching a preset's base_url — shown,
        never written back (an inference is not truth).
        """
        provider, transport = endpoint.get("provider"), endpoint.get("transport")
        try:
            from lithe.bundles.providers import PRESETS, get_preset
        except ImportError:
            return ""
        if provider:
            try:
                transport = transport or get_preset(provider).get("transport")
            except ValueError:
                return f"{provider}（未知 preset）"
        else:
            for name, preset in PRESETS.items():
                if preset.get("base_url") and \
                        preset["base_url"] == endpoint.get("base_url"):
                    provider = name
                    transport = transport or preset.get("transport")
                    break
        if not provider:
            return ""
        return f"{provider} · {transport}" if transport else provider

    def recent_models(self, limit: int = 5) -> list[tuple[str, str]]:
        """Distinct ``(profile, model)`` pairs by session recency.

        Derived from conversation meta on the fly — zero sidecar state; the
        models a user actually switched through are exactly what they want
        one keystroke away.
        """
        seen: set[tuple[str, str]] = set()
        out: list[tuple[str, str]] = []
        for row in self.sessions.list_sessions(limit=50):
            meta = row.get("meta") or {}
            # a (profile, model) pair once both halves are non-empty
            pair = cast("tuple[str, str]",
                        (meta.get("profile"), meta.get("model")))
            if pair[0] and pair[1] and pair not in seen:
                seen.add(pair)
                out.append(pair)
        return out[:limit]

    def model_entries(self, *, fav_only: bool = False) -> list[dict]:
        """Ordered picker entries across every saved profile.

        Sections: ★常用 (favorites, qualified) → 最近 (recents not already
        favorited) → one group per profile (current first, its saved model
        + cached list). Each entry carries ``{profile, model, section,
        group, favorite}`` — ``section`` is the section kind
        (``fav``/``recent``/``profile``), ``group`` the header it renders
        under (profile name). Numbering follows this order, so the
        favorites are always the first few numbers — the whole point of
        the quick lane.

        The quick lanes and the profile groups are complementary views,
        **not** a partition: a model may appear as a qualified ref in
        ★常用/最近 *and* in its profile's group. The group is the
        provider's catalog and must stay complete — without this, any
        cached model that also sits in a favorite or a session-recent
        would be deduplicated out of its group, collapsing it to just
        the current model. Deduplication applies only inside the quick
        lanes (a favorited recent skips the 最近 row) and inside each
        group (the saved default vs the cached list).
        """
        favorites = set(self.profiles.favorites())
        entries: list[dict] = []

        def _add(profile: str, model: str, section: str) -> None:
            entries.append({"profile": profile, "model": model,
                            "section": section, "group": profile,
                            "favorite": f"{profile}:{model}" in favorites})

        quick: set[tuple[str, str]] = set()
        for ref in favorites:
            profile, _, model = ref.partition(":")
            _add(profile, model, "fav")
            quick.add((profile, model))
        if fav_only:
            return entries
        current_pair = (self.cfg.profile, self.cfg.model)
        for pair in self.recent_models():
            if pair in quick:
                continue
            if pair == current_pair:
                # the current model renders under its own profile group (●)
                # and every group row stays listed below — a duplicate in
                # 最近 is noise, not information.
                continue
            _add(pair[0], pair[1], "recent")
            quick.add(pair)
        current = self.cfg.profile
        names = [current] if current else []
        names += [n for n in self.profiles.names() if n != current]
        for name in names:
            try:
                ep = self.profiles.endpoint(name)
            except SystemExit:
                continue
            grouped: set[str] = set()
            catalog = ([ep["model"]] if ep.get("model") else []) \
                + list(ep.get("cached_models") or [])
            for m in catalog:
                if m in grouped:
                    continue
                grouped.add(m)
                _add(name, m, "profile")
        return entries

    def set_model(self, arg: str, *, save: bool = False) -> ActionResult:
        result = ActionResult(changed=True)
        if self.cfg.pinned_keys and "model" in self.cfg.pinned_keys:
            result.say("warn", "模型由 flag/环境变量钉住，本次运行不切换")
            return result
        name = arg.strip()
        # Qualified ref "profile:model": profile names cannot contain ":"
        # (model ids can — OpenRouter's "vendor/model"), so the first colon
        # splits unambiguously. An unknown prefix falls through as a bare
        # model name (custom endpoints may use colon-y ids).
        if name and ":" in name:
            prefix, _, rest = name.partition(":")
            if prefix in self.profiles.names() and rest:
                switch = self.set_profile(prefix)
                if switch.messages and switch.messages[0][0] == "err":
                    return switch
                result.messages.extend(switch.messages)
                name = rest
        if name.isdigit():
            idx = int(name) - 1
            entries = self.model_entries()
            if 0 <= idx < len(entries):
                entry = entries[idx]
                if entry["profile"] != self.cfg.profile:
                    switch = self.set_profile(entry["profile"])
                    result.messages.extend(switch.messages)
                name = entry["model"]
            else:
                result.say("err", f"序号超出范围（1–{len(entries)}）")
                return result
        if not name:
            result.say("err", "缺少模型名")
            return result
        self.cfg.model = name
        log.info("切换模型 %s", safe_endpoint(self.cfg))
        if save and self.cfg.profile:
            self.profiles.set_model(self.cfg.profile, name)
            result.say("ok", f"模型已切换为 {name}（已存为档案 {self.cfg.profile} 默认）")
        else:
            result.say("ok", f"模型已切换为 {name}，下一轮生效")
            if self.cfg.profile:
                result.say("dim", "（加 --save 可同时存为档案默认）")
        if self.current is not None:
            self.sessions.set_meta(self.current["id"], {"model": name})
        return result

    def set_reasoning(self, arg: str, *, save: bool = False) -> ActionResult:
        """``/reasoning`` — view / set the reasoning-effort knob.

        ``arg`` empty → listing + picker overlay; otherwise a level (or any
        verbatim token); ``off`` clears. ``--save`` persists to the profile.
        """
        result = ActionResult()
        arg = arg.strip()
        if not arg:
            current = self.cfg.reasoning_effort or "off"
            result.say("dim", f"当前推理强度：{current}")
            for i, level in enumerate(REASONING_LEVELS, 1):
                mark = "●" if level == current else " "
                result.say("dim", f" {mark} {i}. {level}")
            result.say("dim", "（/reasoning 级别 或 /reasoning 序号；off 是不要求思考；"
                              "--save 存为档案默认）")
            result.overlay = "reasoning"
            return result
        if arg.isdigit():
            idx = int(arg) - 1
            if not 0 <= idx < len(REASONING_LEVELS):
                result.say("err", f"序号超出范围（1–{len(REASONING_LEVELS)}）")
                return result
            arg = REASONING_LEVELS[idx]
        r = self.set_setting("reasoning-effort", arg)
        result.messages.extend(r.messages)
        if r.messages and r.messages[0][0] == "ok" and save:
            if self.cfg.profile:
                self.profiles.set_reasoning_effort(
                    self.cfg.profile, self.cfg.reasoning_effort)
                result.say("ok", f"（已存为档案 {self.cfg.profile} 默认）")
            else:
                result.say("dim", "（没有已保存档案，--save 未生效）")
        return result

    def set_profile(self, name: str) -> ActionResult:
        result = ActionResult(changed=True)
        try:
            endpoint = self.profiles.endpoint(name)
        except SystemExit as exc:
            result.say("err", str(exc.code))
            return result
        # Full endpoint truth: credentials + provider/dialect fields switch
        # together — swapping base_url while keeping the old provider's
        # preset would layer one vendor's transport over another's endpoint.
        self._apply_endpoint(endpoint)
        self.cfg.profile = name
        log.info("切换档案 %s", safe_endpoint(self.cfg))
        if self.current is not None:
            self.sessions.set_meta(
                self.current["id"], {"profile": name, "model": self.cfg.model}
            )
        dialect = self._endpoint_dialect(endpoint)
        model_note = self.cfg.model or "未设置模型"
        result.say(
            "ok", f"档案已切换为 {name}{f'（{dialect}）' if dialect else ''}"
            f" · {model_note}，下一轮生效"
        )
        return result

    def save_profile(self, name: str, provider: str, base_url: str,
                     api_key: str, model: str) -> ActionResult:
        """Create or overwrite a stored profile from form values (F7 表单).

        A *new* profile is switched to immediately — creating an endpoint
        in-session means using it now. Overwriting the *current* profile
        re-adopts its fields so provider/base_url edits take effect on
        the next turn; other profiles are saved without switching.
        ``provider == "none"`` (the form's sentinel) stores no preset and
        explicitly clears one the profile previously had. *model* is
        optional — a blank value stores no default and clears one the
        profile previously had (the ``/models`` listing fills the choice
        later), and switching keeps the session's current model alive.
        """
        result = ActionResult(changed=True)
        clean = (name or "").strip()
        provider = (provider or "").strip()
        provider = "" if provider.lower() in ("", "none", "off") else provider
        if not clean:
            result.say("err", "档案名不能为空")
            return result
        if not ((base_url or "").strip() and (api_key or "").strip()):
            result.say("err", "base_url / API key 均不能为空")
            return result
        existed = clean in self.profiles.names()
        had_provider = None
        if existed:
            try:
                had_provider = self.profiles.endpoint(clean).get("provider")
            except SystemExit:
                had_provider = None
        try:
            self.profiles.upsert(clean, base_url.strip(), api_key.strip(),
                                 model.strip(),
                                 provider=provider or None)
        except SystemExit as exc:
            result.say("err", str(exc.code))
            return result
        if not provider and had_provider:
            try:
                self.profiles.set_provider(clean, None)
            except ValueError:
                pass
        if not existed:
            switch = self.set_profile(clean)
            result.messages.extend(switch.messages)
            if not (model or "").strip():
                result.say("dim", "（档案未设默认模型：F4 或 /models 拉取列表后选择）")
            return result
        if clean == self.cfg.profile:
            try:
                self._apply_endpoint(self.profiles.endpoint(clean))
            except SystemExit:
                pass
            dialect = self._endpoint_dialect(
                {"provider": provider or None,
                 "base_url": base_url.strip()})
            result.say("ok", f"档案 {clean} 已更新"
                       f"{'（' + dialect + '）' if dialect else ''}，下一轮生效")
        else:
            result.say("ok", f"档案 {clean} 已保存（Enter 可切换）")
        return result

    def change_profile_provider(self, name: str, provider: str) -> ActionResult:
        """Swap a stored profile's provider preset (F7 › p).

        ``none``/``off``/empty clears it. When the profile is the current
        one, its fields are re-adopted so the transport/dialect change
        applies to the next turn.
        """
        result = ActionResult(changed=True)
        if name not in self.profiles.names():
            result.say("err", f"未知档案 {name}")
            return result
        try:
            self.profiles.set_provider(name, provider)
        except ValueError as exc:
            result.say("err", str(exc))
            return result
        raw = (provider or "").strip()
        if raw.lower() in ("", "none", "off"):
            result.say("ok", f"档案 {name} 已清除 provider（手写端点）")
        else:
            result.say("ok", f"档案 {name} provider → {raw.lower()}")
        if name == self.cfg.profile:
            try:
                self._apply_endpoint(self.profiles.endpoint(name))
            except SystemExit:
                pass
            result.say("dim", "下一轮生效")
        return result

    def delete_profile(self, name: str) -> ActionResult:
        """Remove a stored profile (F7 › d), favorites dying with it.

        Deleting the *current* profile falls back to the store's next
        active one (its endpoint truth re-adopted); when none remain the
        session keeps its endpoint fields with no profile name attached
        (env-style) — nothing interrupts a running turn.
        """
        result = ActionResult(changed=True)
        if name not in self.profiles.names():
            result.say("err", f"未知档案 {name}")
            return result
        self.profiles.delete(name)
        result.say("ok", f"档案 {name} 已删除")
        if name == self.cfg.profile:
            remaining = self.profiles.names()
            if remaining:
                switch = self.set_profile(
                    self.profiles.active_name() or remaining[0])
                result.messages.extend(switch.messages)
            else:
                self.cfg.profile = None
                result.say("dim", "没有其他档案；本会话沿用当前端点字段（env 模式）")
        return result

    async def fetch_model_list(self, scope: str = "current") -> ActionResult:
        """Fetch ``/models`` per protocol (see ``fetch_models_for``).

        ``current`` hits the effective endpoint; ``all`` fans out to every
        saved profile in parallel, caching each — the collision-safe
        cross-provider view: every model is displayed (and favoritable)
        as a qualified ``profile:model`` ref.
        """
        result = ActionResult(changed=True)
        if scope == "all":
            names = self.profiles.names()
            if not names:
                result.say("warn", "没有已保存档案（lithe config 配置）")
                return result
            pairs = []
            for name in names:
                try:
                    ep = self.profiles.endpoint(name)
                except SystemExit:
                    continue
                pairs.append((name, ep))
            # current profile first, the rest in saved order — the gather
            # list and the report loop must walk the same sequence.
            current = self.cfg.profile
            pairs.sort(key=lambda ne: ne[0] != current)
            fetched = await asyncio.gather(*[
                asyncio.to_thread(self._fetch_models, ep) for _name, ep in pairs
            ])
            for (name, _ep), models in zip(pairs, fetched, strict=True):
                if not models:
                    # host, never the URL (userinfo/path can carry tokens);
                    # fetch_models_for swallows the exception, so "failed
                    # or empty" is the most this can say
                    log.warning("拉取模型列表失败 profile=%s host=%s 原因=%s",
                                name, safe_host(_ep.get("base_url")),
                                "请求失败或返回空列表")
                    result.say("warn", f"✗ {name} 拉取失败或为空")
                    continue
                self.profiles.cache_models(name, models)
                preview = "、".join(f"{name}:{m}" for m in models[:6])
                more = f" …（共 {len(models)} 个）" if len(models) > 6 else ""
                result.say("ok", f"{name}：{preview}{more}")
            return result
        base_url, api_key = self.cfg.base_url, self.cfg.api_key
        if not (base_url and api_key):
            result.say("err", "当前没有可用的 base_url/api_key")
            return result
        # what the model calls will carry: the frontend in use (a profile's
        # or a flag's name — an injected transport instance is not one) and
        # the profile's extra headers, so the listing is asked the way they
        # are
        endpoint = {
            "base_url": base_url, "api_key": api_key,
            "provider": self.cfg.provider,
            "transport": (self.cfg.transport
                          if isinstance(self.cfg.transport, str) else None),
            "default_headers": self.cfg.default_headers,
        }
        models = await asyncio.to_thread(self._fetch_models, endpoint)
        if not models:
            log.warning("拉取模型列表失败 profile=%s host=%s 原因=%s",
                        self.cfg.profile or "env", safe_host(base_url),
                        "请求失败或返回空列表")
            result.say("warn", f"拉取失败或为空（{base_url}/models）")
            return result
        if self.cfg.profile:
            self.profiles.cache_models(self.cfg.profile, models)
        preview = "、".join(models[:8]) + ("…" if len(models) > 8 else "")
        result.say("ok", f"端点返回 {len(models)} 个模型：{preview}")
        result.say("dim", "（仅缓存进当前档案；/models all 并行刷新全部档案）")
        return result
