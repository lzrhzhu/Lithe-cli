"""The copy layer of the Textual front-end: /copy scopes, the right-click
menu, file export, and the layered clipboard delivery."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from ..clipboard import deliver_clipboard, write_clipboard_file
from ..config import lithe_home
from ..present import (
    COPY_SCOPE_LABELS, COPY_SCOPES, describe_copy, feed_text,
)
from ..ttui_widgets import PickerModal

if TYPE_CHECKING:
    from textual.app import App

    from ..present import TuiState

    # Same TYPE_CHECKING-only App base as ttui/pickers.py (see the note
    # there): the runtime base stays `object`, so LitheApp's MRO
    # (LitheApp -> PickerMixin -> CopyMixin -> App) is untouched.
    _Base = App
else:
    _Base = object


class CopyMixin(_Base):
    # Provided by LitheApp (app.py). Annotations only: no value, so
    # nothing is added at runtime.
    state: TuiState
    _pending_selection: str
    _sync_feed: Callable[[], None]

    def _current_selection(self) -> str:
        """The terminal selection under the app - resolved through the
        package namespace so tests can patch lithe_cli.ttui.selected_text."""
        from lithe_cli import ttui as _pkg

        return _pkg.selected_text(self.screen, self)

    # -- copy ----------------------------------------------------------------------

    def _scope_text(self, scope: str) -> str:
        """The feed slice /copy hands to the clipboard (streaming included)."""
        return feed_text(self.state.feed, scope, extra=self.state.streaming)

    async def _copy_text(self, text: str, label: str) -> bool:
        """One copy through the layered channels (see lithe_cli.clipboard)."""
        ok, channel = await deliver_clipboard(text, app=self, home=lithe_home())
        if ok:
            self.state.say("ok", f"已复制{label}"
                                 f"（{describe_copy(text)} → {channel}）")
        else:
            self.state.say("err", f"复制{label}失败：{channel}")
        self._sync_feed()
        return ok

    async def _copy_scope(self, scope: str) -> bool:
        label = COPY_SCOPE_LABELS.get(scope, scope)
        text = self._scope_text(scope)
        if not text.strip():
            self.state.say("warn", f"没有可复制的{label}（对话还是空的）")
            self._sync_feed()
            return False
        return await self._copy_text(text, label)

    async def _copy_file(self) -> bool:
        """Export the whole conversation under $LITHE_HOME (no clipboard)."""
        text = self._scope_text("all")
        path = write_clipboard_file(text, lithe_home())
        if path is None:
            self.state.say("err", "导出失败：无法写入 $LITHE_HOME")
        else:
            self.state.say("ok", "已导出整段对话"
                                 f"（{describe_copy(text)}）→ {path}")
        self._sync_feed()
        return path is not None

    def open_copy_menu(self) -> None:
        """The right-click copy menu (also the app-level right-click hook)."""
        selection = self._current_selection()
        items: list[tuple[dict, str]] = []
        if selection:
            items.append(({"selection": True},
                          f"复制选中文本（{describe_copy(selection)}）"))
        for scope in COPY_SCOPES:
            items.append(({"scope": scope}, f"复制{COPY_SCOPE_LABELS[scope]}"))
        items.append(({"file": True}, "整段对话存为文件（$LITHE_HOME）"))
        # The modal takes the selection with it, so keep it here for the
        # callback instead of re-reading it after the dismiss.
        self._pending_selection = selection
        self.push_screen(
            PickerModal("复制", items, "Enter 复制 · Esc 关闭"),
            self._copy_picked,
        )

    def _copy_picked(self, result) -> None:
        if not result or result[0] != "select" or not result[1]:
            return
        payload = result[1]
        if payload.get("selection"):
            if self._pending_selection:
                asyncio.create_task(
                    self._copy_text(self._pending_selection, "选中文本"))
            return
        if payload.get("file"):
            asyncio.create_task(self._copy_file())
            return
        asyncio.create_task(self._copy_scope(payload.get("scope") or "last"))

    def on_mouse_down(self, event) -> None:
        """Right-click outside the conversation pane (header, sidebar,
        footer) gets the same copy menu — mouse reporting leaves the
        terminal's own menu unreachable in here."""
        if getattr(event, "button", 0) != 3:
            return
        if isinstance(self.screen, PickerModal):
            return
        self.open_copy_menu()
