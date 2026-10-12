"""The full-screen front-end (Textual).

The only interactive UI: `lithe chat` / `lithe run` on an interactive
terminal always launch it; without a TTY `main` falls back to the plain
per-line REPL. Layout, modals, scrolling and repaint are Textual's.

What it builds on from :mod:`lithe_cli.present`: ``TuiState`` (kernel-event
folding, usage accounting), ``transcript_feed_lines`` (store → feed
rows). The conversation pane renders *from* the state's feed.

Input niceties: ``/``-commands complete inline (suggestions above the
prompt, Tab accepts the first), and ↑/↓ recall the persistent chat history
(shared with the plain REPL through prompt_toolkit's FileHistory store).

Copying: mouse reporting means the terminal's own drag-select and menu
never reach it, so the app brings its own — right-click opens a copy menu,
``/copy`` takes the whole conversation (or the last answer, the user's
lines, the tool output), and ``Ctrl+C`` copies a Textual text selection
when there is one before it falls back to cancel/exit. Delivery is
layered (platform tool → OSC 52 → file) in :mod:`lithe_cli.clipboard`;
Shift+drag still works in terminals that keep native selection.
"""
from __future__ import annotations

from .. import ttui_widgets as _widgets
from ..ttui_widgets import (  # noqa: F401 - re-exported surface
    ConfirmModal, PickerModal, SubagentCard, selected_text,
)
from ..ttui_render import (  # noqa: F401 - legacy re-export kept
    sidebar_markup as sidebar_markup,
)
from ..ui import fmt_duration as fmt_duration  # noqa: F401 - legacy re-export
from .app import LitheApp, run_textual_screen

__all__ = ["LitheApp", "run_textual_screen"]


def __getattr__(name: str):
    """Forward extracted widget names for existing `lithe_cli.ttui` users."""
    try:
        return getattr(_widgets, name)
    except AttributeError:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}") from None
