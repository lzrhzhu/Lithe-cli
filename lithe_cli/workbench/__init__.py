"""The Workbench: one orchestration object behind both frontends.

Owns the mutable endpoint view (``cfg``), the profile store, the session
manager and the running turns. Frontends (the plain REPL and the TUI) never
touch the run store or the kernel directly — they subscribe to events, call
:meth:`dispatch` for every input line, and render what comes back.

Turn model: one turn at a time per session; different sessions may run in
parallel. Switching away from a running session does *not* cancel it — the
task keeps writing into the store, ``busy_ids`` keeps its badge lit, and the
frontend replays the missed feed on switch-back. Model/profile switches edit
the shared ``cfg``; the next turn's ``build_llm`` snapshot picks them up
(turns already running keep their endpoint, like every mainstream CLI).

Event fan-out: subscribers receive ``(conv_id, event)``; kernel events pass
through untouched, plus two synthetic events ``session_busy`` /
``session_idle`` bracketing each turn.
"""
from __future__ import annotations

from ..profiles import fetch_models_for  # noqa: F401 - re-export; tests patch this name
from .core import WorkbenchCore
from .endpoints import EndpointMixin
from .settings import REASONING_LEVELS, SettingMixin  # noqa: F401 - REASONING_LEVELS re-export
from .turns import TurnMixin
from .dispatch import DispatchMixin


class Workbench(
    WorkbenchCore, EndpointMixin, TurnMixin, SettingMixin, DispatchMixin
):
    """See WorkbenchCore and the module docstring; the mixins carry the
    endpoint, turn, /set and dispatch surfaces."""
