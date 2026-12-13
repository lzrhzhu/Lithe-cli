"""WorkbenchCore: construction, the event fan-out, and the session
lifecycle (open / switch / rename / delete) the frontends drive."""
from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable

from lithe.bundles import JsonlRunStore

from ..commands import ActionResult
from ..config import Config
from ..diag import log
from ..profiles import ProfileStore
from ..sessions import SessionManager


# What _emit hands a subscriber: (conversation id, event). Subscribers
# receive every id the emitter is passed (None included) and their return
# value is ignored, so any return type is fine.
Subscriber = Callable[[int | None, dict], object]
Approver = Callable[[str], Awaitable[bool]]


def _title_chars(row: dict) -> int:
    """A session title's *length*, for log lines only.

    A fresh session is auto-titled from its first task line
    (``sessions.auto_title``), so the title itself is task text as far as
    the log is concerned — and task text never reaches it (see
    :mod:`lithe_cli.diag`). The id lines a session up with ``/sessions``,
    the length tells a titled session from an untitled one.
    """
    return len(row.get("title") or "")


class WorkbenchCore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.profiles = ProfileStore()
        self.store = JsonlRunStore(cfg.store_dir)
        self.sessions = SessionManager(self.store, cfg.user_id)
        self.current: dict | None = None
        # Human-confirmation channel for destructive run_command calls
        # (kernel guard). Line-mode front-ends install a stdin y/n approver;
        # the Textual TUI installs a modal one. None → deny with guidance.
        self.approver: Approver | None = None
        self.turns: dict[int, dict] = {}
        self.subscribers: list[Subscriber] = []
        self._tool_names: list[str] | None = None

    # -- events ---------------------------------------------------------------

    def subscribe(self, fn: Subscriber) -> None:
        self.subscribers.append(fn)

    def _emit(self, conv_id: int | None, ev: dict) -> None:
        for fn in self.subscribers:
            try:
                fn(conv_id, ev)
            except Exception:  # noqa: BLE001 — a broken UI must not kill turns
                # swallowed on purpose, but no longer silently: the traceback
                # lands in the diagnostics log (LITHE_LOG) for later reading
                log.exception("事件订阅者抛出异常（已忽略，轮次继续）")

    def busy_ids(self) -> set[int]:
        return set(self.turns)

    def busy(self, conv_id: int | None = None) -> bool:
        cid = self._cid(conv_id)
        if cid is None:
            return bool(self.turns)
        return cid in self.turns

    def _cid(self, conv_id: int | None = None) -> int | None:
        if conv_id is not None:
            return conv_id
        return self.current["id"] if self.current else None

    # -- session lifecycle ------------------------------------------------------

    def _meta(self) -> dict:
        return {
            "workspace": str(self.cfg.workspace_dir.resolve()),
            "profile": self.cfg.profile,
            "model": self.cfg.model,
            "session_id": uuid.uuid4().hex,
        }

    def new_session(self, title: str | None = None) -> dict:
        self.current = self.sessions.new(title=title, meta=self._meta())
        log.info("新建会话 id=%s title_chars=%s",
                 self.current["id"], _title_chars(self.current))
        return self.current

    def wire_session_id(self, conv: dict) -> str:
        """The session's wire session id: one random value for its life.

        Every turn is a run of its own, and the kernel's fallback session
        identifier is the run's id — so without this each turn reached an
        endpoint as a new conversation. OpenCode Go keys its prompt cache
        by that identifier: the history every later turn replays was paid
        for in full again and again. The value goes to the kernel on
        ``AgentContext.extra["session_id"]`` (see
        :func:`lithe_cli.agent.execute`) and stays in the session's meta,
        so it survives restarts; subagents and the perception calls of a
        turn share it. Random, not the session's number: a third-party
        endpoint has no need to learn it. A session from before this
        existed gets its value on its first turn since.
        """
        meta = conv.get("meta")
        if not isinstance(meta, dict):
            meta = {}
            conv["meta"] = meta
        session_id = meta.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            session_id = uuid.uuid4().hex
            meta["session_id"] = session_id
            self.sessions.set_meta(conv["id"], {"session_id": session_id})
        return session_id

    def open(
        self,
        *,
        resume: str | None = None,
        continue_latest: bool = False,
        title: str | None = None,
    ) -> ActionResult:
        """Open the starting session (CLI entry); errors are SystemExit."""
        result = ActionResult()
        # ids and title lengths only — enough to line a session up with a
        # /sessions listing; the history itself stays out of the file
        if resume is not None:
            row, err = self.sessions.resolve_exact(resume)
            if row is None:
                raise SystemExit(err)
            self.current = row
            self.sync_session_pin()
            log.info("打开会话 id=%s title_chars=%s 来源=resume",
                     row["id"], _title_chars(row))
            result.say("dim", f"已恢复会话 #{row['id']} {row.get('title') or ''}")
        elif continue_latest:
            row = self.sessions.latest()
            if row is None:
                self.new_session(title)
                result.say("dim", "没有历史会话，已开始新会话")
            else:
                self.current = row
                self.sync_session_pin()
                log.info("打开会话 id=%s title_chars=%s 来源=continue",
                         row["id"], _title_chars(row))
                result.say(
                    "dim",
                    f"已继续最近会话 #{row['id']} {row.get('title') or ''}",
                )
        else:
            self.new_session(title)
        return result

    def _apply_endpoint(self, endpoint: dict) -> None:
        """Adopt a stored profile's fields onto ``cfg`` (endpoint truth).

        The pinnable endpoint keys (api_key / base_url / model / provider /
        transport) respect ``pinned_keys``; everything else the profile carries
        (dialect knobs, extra_body, pricing, ...) is copied verbatim and
        reset to None when the profile doesn't set it — switching profiles
        means switching truths, not layering one vendor's fields over
        another's endpoint. A profile without a model keeps the current
        one (the F7 form leaves the model optional, and hand-edited
        files may lack it too).
        """
        pinned = self.cfg.pinned_keys
        if "api_key" not in pinned:
            self.cfg.api_key = endpoint.get("api_key")
        if "base_url" not in pinned:
            base = endpoint.get("base_url")
            if not base and endpoint.get("provider"):
                # a preset-only profile stores an empty base_url; the
                # preset's official URL fills it at adopt time, matching
                # load_config's layering (switching must not blank the
                # endpoint the way a raw copy would).
                get_preset: Callable[[str], dict] | None
                try:
                    from lithe.bundles.providers import get_preset
                except ImportError:
                    get_preset = None
                if get_preset is not None:
                    try:
                        base = get_preset(endpoint["provider"]).get("base_url")
                    except ValueError:
                        base = None
            self.cfg.base_url = base
        if endpoint.get("model") and "model" not in pinned:
            self.cfg.model = endpoint["model"]
        if "provider" not in pinned:
            self.cfg.provider = endpoint.get("provider")
        # A transport *instance* is the host's own stand-in for the wire: a
        # profile's named frontend never replaces it.
        if "transport" not in pinned and not self.cfg.custom_transport:
            self.cfg.transport = endpoint.get("transport")
        self.cfg.document_format = endpoint.get("document_format")
        self.cfg.reasoning_effort = endpoint.get("reasoning_effort")
        self.cfg.context_window = endpoint.get("context_window")
        self.cfg.temperature = endpoint.get("temperature")
        self.cfg.max_tokens = endpoint.get("max_tokens")
        self.cfg.extra_body = endpoint.get("extra_body")
        self.cfg.default_headers = endpoint.get("default_headers")
        self.cfg.pricing = endpoint.get("pricing")

    def sync_session_pin(self) -> None:
        """A resumed session remembers its model/profile unless pinned.

        The session's own model pin (last model used in it) wins over the
        profile's default — switching model inside a session sticks across
        resumes even if the profile default says otherwise.
        """
        if self.current is None:
            return
        meta = self.current.get("meta") or {}
        pinned = self.cfg.pinned_keys
        if meta.get("profile") and "profile" not in pinned:
            try:
                endpoint = self.profiles.endpoint(meta["profile"])
            except SystemExit:  # profile deleted after the session ran
                endpoint = {}
            if endpoint:
                self._apply_endpoint(endpoint)
                self.cfg.profile = meta["profile"]
        if meta.get("model") and "model" not in pinned:
            self.cfg.model = meta["model"]

    def switch_session(self, ident: str) -> ActionResult:
        result = ActionResult(changed=True)
        row, err = self.sessions.resolve_exact(ident)
        if row is None:
            result.say("err", err)
            return result
        if self.current and row["id"] == self.current["id"]:
            result.say("dim", f"已在会话 #{row['id']} 中")
            return result
        self.current = row
        self.sync_session_pin()
        log.info("切换会话 id=%s title_chars=%s", row["id"], _title_chars(row))
        result.say(
            "dim",
            f"已切换到会话 #{row['id']} {row.get('title') or ''}"
            f"（{self.cfg.profile or 'env'} · {self.cfg.model}）",
        )
        result.overlay = "rebuild"  # TUI rebuilds the conversation pane
        return result

    def rename_session(self, title: str) -> ActionResult:
        result = ActionResult()
        if self.current is None:
            result.say("err", "当前没有会话")
            return result
        self.sessions.rename(self.current["id"], title)
        self.current["title"] = title
        result.say("dim", f"已重命名会话 #{self.current['id']} → {title}")
        result.changed = True
        return result

    def delete_session(self, ident: str) -> ActionResult:
        result = ActionResult()
        row, err = self.sessions.resolve_exact(ident)
        if row is None:
            result.say("err", err)
            return result
        self.sessions.delete(row["id"])
        log.info("删除会话 id=%s title_chars=%s", row["id"], _title_chars(row))
        if self.current and self.current["id"] == row["id"]:
            self.current = None
        result.say("dim", f"已删除会话 #{row['id']}（runs 保留，可 lithe log 查看）")
        result.changed = True
        return result

    def session_list(self) -> list[dict]:
        return self.sessions.list_sessions()
