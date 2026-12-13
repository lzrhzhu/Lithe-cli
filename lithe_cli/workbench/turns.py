"""TurnMixin: running turns (submit / run / cancel / steer) and undo.
One turn at a time per session; switching away never cancels - the task
keeps writing into the store and the frontend replays on switch-back."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, cast

from lithe import replay_messages

from ..agent import execute, undo_safely
from ..diag import log
from ..sessions import auto_title

if TYPE_CHECKING:
    from lithe.bundles import JsonlRunStore

    from ..config import Config
    from ..sessions import SessionManager
    from .core import Approver

# Replay bound for stored tool results. It must be at least as large as the
# biggest result the live loop sends, or the replayed turn differs from what
# the previous turn sent — and the first differing block ends the
# prompt-cache prefix, so every later user message re-pays the whole
# history at full input price. Since kernel 0.2.3 the runtime itself bounds
# every tool result at DEFAULT_TOOL_RESULT_CAP (40000) when it enters the
# conversation, which this equals; the literal stays because the CLI's
# dependency floor (0.2.2) still carries the kernel's old 8000 default,
# which rewrote nearly every file read of a coding session on replay.
_REPLAY_TOOL_RESULT_CAP = 40_000


class TurnMixin:
    # Provided by the class the Workbench combines this mixin with
    # (WorkbenchCore). Annotations only: no value, so nothing is added at
    # runtime and the MRO keeps resolving to the real members.
    cfg: Config
    sessions: SessionManager
    store: JsonlRunStore
    approver: Approver | None
    current: dict | None
    turns: dict[int, dict]
    _emit: Callable[[int | None, dict], None]
    _cid: Callable[..., int | None]
    new_session: Callable[..., dict]
    wire_session_id: Callable[[dict], str]

    # -- turns ------------------------------------------------------------------

    def history_rows(self, conv_id: int) -> list[dict]:
        return self.sessions.history(conv_id)

    async def _run_turn(self, conv: dict, task: str) -> None:
        cid = conv["id"]
        stop = asyncio.Event()
        # Steering inbox: texts submitted while this turn runs (see steer);
        # the kernel drains it at step boundaries and injects them as user
        # messages. The wrap-up step skips the drain — leftovers are
        # reported below instead of vanishing.
        inbox: asyncio.Queue = asyncio.Queue()
        handle = {"task": asyncio.current_task(), "stop": stop,
                  "inbox": inbox}
        existing = self.turns.get(cid)
        if existing is not None and existing.get("task") not in (None, handle["task"]):
            self._emit(cid, {"type": "error",
                             "message": "该会话已有进行中的轮次"})
            return
        self.turns[cid] = handle
        # auto-title a fresh session from its first task
        if (conv.get("title") or "新会话") == "新会话":
            title = auto_title(task)
            conv["title"] = title
            self.sessions.rename(cid, title)
        self._emit(cid, {"type": "session_busy", "conv_id": cid, "task": task})
        rid: str | None = None
        status: str | None = None
        # the task's length only — its text never reaches the log (see diag)
        log.info("轮次开始 session=%s task_chars=%s", cid, len(task))
        try:
            rows = self.history_rows(cid)
            history = (replay_messages(rows, tool_result_cap=_REPLAY_TOOL_RESULT_CAP)
                       if rows else None)
            rid, done, _ = await execute(
                self.cfg,
                task,
                history=history,
                conversation_id=cid,
                session_id=self.wire_session_id(conv),
                on_event=lambda ev: self._emit(cid, ev),
                stop=stop,
                inbox=inbox,
                approver=self.approver,
            )
            status = done.get("status")
            if self.current and self.current["id"] == cid:
                self.sessions.set_meta(
                    cid, {"model": self.cfg.model, "profile": self.cfg.profile}
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._emit(cid, {"type": "error", "message": f"运行出错：{exc}"})
            status = "failed"
        finally:
            self.turns.pop(cid, None)
            leftover = 0
            while not inbox.empty():
                try:
                    inbox.get_nowait()
                    leftover += 1
                except asyncio.QueueEmpty:
                    break
            if leftover:
                self._emit(cid, {
                    "type": "command_output", "style": "warn",
                    "text": f"（{leftover} 条运行中输入未能在本轮结束前注入，已丢弃）",
                })
            self._emit(cid, {"type": "session_idle", "conv_id": cid,
                             "run_id": rid, "status": status})
            # status None = cancelled before the kernel recorded one
            log.info("轮次结束 session=%s run=%s status=%s", cid, rid, status)

    async def submit(self, task: str) -> asyncio.Task | None:
        """Spawn a turn for the current session (TUI path)."""
        if self.current is None:
            self.new_session()
        # new_session() above just stored the row; mypy cannot see through
        # the call, hence the casts on every read of self.current
        cid = cast("dict", self.current)["id"]
        if cid in self.turns:
            self._emit(cid, {
                "type": "error", "message": "本轮还在进行中，请等它结束或 Ctrl+C 取消",
            })
            return None
        # reserve the slot immediately; _run_turn fills in task/stop
        self.turns[cid] = {"task": None, "stop": None}
        return asyncio.get_running_loop().create_task(
            self._run_turn(cast("dict", self.current), task)
        )

    async def run_turn(self, task: str) -> None:
        """Run one turn to completion (plain REPL path)."""
        if self.current is None:
            self.new_session()
        cid = cast("dict", self.current)["id"]
        if cid in self.turns:
            self._emit(cid, {
                "type": "error", "message": "本轮还在进行中，请等它结束或 Ctrl+C 取消",
            })
            return
        self.turns[cid] = {"task": None, "stop": None}
        try:
            await self._run_turn(cast("dict", self.current), task)
        finally:
            self.turns.pop(cid, None)

    def cancel(self, conv_id: int | None = None) -> bool:
        cid = self._cid(conv_id)
        if cid is None:
            return False
        handle = self.turns.get(cid)
        if handle and handle.get("stop") is not None:
            handle["stop"].set()
            return True
        return False

    def steer(self, text: str, conv_id: int | None = None) -> bool:
        """Queue a user text into the running turn's steering inbox.

        The kernel drains the inbox at step boundaries and injects each
        text as a user message (announced via ``user_injected`` events),
        so the model incorporates it on its next call. False when no turn
        is running for the session (the caller falls back to normal
        submit behavior).
        """
        if not text.strip():
            return False
        cid = self._cid(conv_id)
        if cid is None:
            return False
        handle = self.turns.get(cid)
        inbox = handle.get("inbox") if handle else None
        if inbox is None:
            return False
        inbox.put_nowait(text)
        return True

    # -- undo -------------------------------------------------------------------

    async def _undo(self, run_id: str | None) -> None:
        rid = run_id
        if rid is None:
            if self.current is None:
                self._emit(-1, {"type": "error", "message": "当前没有会话"})
                return
            # every closed run is undoable: one that failed or ran out of
            # budget after two writes left real edits behind too
            runs = [r for r in self.sessions.runs(self.current["id"])
                    if r.status != "running"]
            if not runs:
                self._emit(-1, {"type": "error",
                                "message": "当前会话还没有可撤销的 run"})
                return
            rid = runs[-1].run_id
        outcome = await undo_safely(self.cfg, rid, quiet=True)
        # counts only: held/errors carry file paths, which stay out of the log
        log.info("撤销 run=%s reverted=%s held=%s errors=%s",
                 rid, outcome.reverted, len(outcome.held), len(outcome.errors))
        run = self.store.get_run(rid, self.cfg.user_id)
        cid = (run.conversation_id if run is not None else None) or -1
        self._emit(cid, {"type": "undo_done", "run_id": rid,
                         "reverted": outcome.reverted,
                         "held": list(outcome.held),
                         "errors": list(outcome.errors),
                         "workspace_mismatch": outcome.workspace_mismatch,
                         "recorded_workspace": outcome.recorded_workspace})
