"""The reasoning-effort control: what the current model may be asked for.

``/reasoning`` and the F6 picker used to offer one fixed list — ``off`` /
``minimal`` / ``low`` / ``medium`` / ``high`` — whoever the model was, and
to pass any other word through verbatim. The kernel's preset tables could
not carry a selector: an entry named only the levels that had been asked
of its endpoint, and most of them said nothing but ``off``. Since lithe
0.4.4 a model's entry carries a whole effort table — a knob and one cell
per tier — and ``effort_levels(provider, model)`` answers what a host may
ask for. This module reads that for the current endpoint, and offers the
fixed list again wherever nothing says: no provider preset, a model no
entry names, or a kernel from before the tables.

A level is a *tier*: the kernel's word, and what ``/reasoning`` takes.
``Level.word`` is what the model is asked instead where its platform
spells the tier otherwise — ``none`` for ``off``, or ``high`` for a
``medium`` the platform has no word of its own for. ``off`` has a third
state on a platform, ``OFF_NEVER``: the model cannot be switched off and
the kernel refuses the tier by name, so the control lists it as blocked
instead of letting a set succeed and send nothing.

Nothing here reaches the wire. What a cell sends is the kernel's
(``apply_preset`` lays it on in :func:`lithe_cli.agent.build_llm`); this
module reads the table and shapes the choice.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Config

# Every tier the kernel names, least to most intense: its four
# (EFFORT_TIERS) and the three a platform may carry past them.
TIERS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# What is offered where nothing says what the model takes.
DEFAULT_TIERS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high")
# The word that clears the knob: nothing is sent and the model follows
# its own default. ``off`` is a level of its own since lithe-cli 0.4.4.
UNSET = "default"
UNSET_WORDS = frozenset({"default", "auto", "unset", "clear", "默认"})
OFF_NOTE = "关闭思考"


@dataclass(frozen=True)
class Level:
    """One row of the control.

    ``tier`` is the kernel's word — the row's name, and what
    ``/reasoning`` takes. ``word`` is what the model is asked where its
    platform spells the tier otherwise (None: the tier's own word).
    ``note`` is what else is worth knowing before choosing it ("" when
    nothing is): what ``off`` means, a fold, an ``off`` that sends
    nothing, a knob that cannot tell one level from another. ``blocked``:
    the table names the tier but the model cannot be asked for it, and
    ``note`` then says why.
    """

    tier: str
    word: str | None = None
    note: str = ""
    blocked: bool = False


def _plain(tier: str) -> Level:
    """A tier offered on its own word, said in words only for ``off``."""
    return Level(tier, note=OFF_NOTE if tier == "off" else "")


@dataclass(frozen=True)
class Offer:
    """What ``/reasoning`` offers the current model, least to most intense.

    ``levels`` may be asked for; ``blocked`` is named by the model's
    table but the model refuses it; ``silent`` is named by the table with
    a cell that sends nothing, so asking it changes no request field.
    ``per_model`` is True when all this was read off the kernel for this
    model, False when the fixed list stands in; ``family_rule`` when the
    kernel answered from a preset's rule for a model family (no entry,
    and no table to read the cells off).
    """

    levels: tuple[Level, ...]
    blocked: tuple[Level, ...] = ()
    silent: tuple[str, ...] = ()
    per_model: bool = False
    family_rule: bool = False

    @property
    def offered(self) -> tuple[str, ...]:
        """The tiers of ``levels``, in order."""
        return tuple(level.tier for level in self.levels)

    def find(self, tier: str) -> Level | None:
        """The offered or blocked level named by *tier* (any case); None
        for a tier the model's table does not name."""
        key = (tier or "").strip().lower()
        for level in (*self.levels, *self.blocked):
            if level.tier == key:
                return level
        return None


@dataclass(frozen=True)
class Choice:
    """What :func:`resolve_level` made of a typed level: the knob's new
    value (None: cleared), a refusal that changes nothing, and what is
    worth saying beside the confirmation."""

    value: str | None
    error: str = ""
    notes: tuple[str, ...] = ()


def names(levels: tuple[Level, ...] | list[Level]) -> str:
    """The tiers of *levels*, as one ``a、b、c`` line."""
    return "、".join(level.tier for level in levels)


def _kernel() -> tuple[Any, dict, str] | None:
    """``(effort_levels, PRESETS, OFF_NEVER)`` of a kernel whose effort
    tables are one layer (lithe 0.4.4); None before it, where
    ``effort_levels`` named only the rows that had been asked of an
    endpoint — ``off`` alone for most models — and no selector could be
    built on it."""
    try:
        from lithe.bundles import providers
    except ImportError:  # pragma: no cover - lithe is a hard dependency
        return None
    module: Any = providers
    if not hasattr(module, "OFF_NEVER"):
        return None
    return module.effort_levels, module.PRESETS, module.OFF_NEVER


def _cells(presets: dict, provider: str, model: str) -> dict | None:
    """The model's effort table as the kernel publishes it — the
    ``effort`` of its entry in ``PRESETS`` — or None where the kernel
    answers from a family rule instead and keeps no table to read."""
    preset = presets.get((provider or "").strip().lower())
    entry = (preset.get("models") or {}).get(model) if isinstance(preset, dict) else None
    effort = entry.get("effort") if isinstance(entry, dict) else None
    return dict(effort) if isinstance(effort, dict) else None


def _level(knob: Any, tier: str, cell: Any) -> Level:
    """The offered *tier* with its cell read: what the model is asked,
    and what is worth knowing about it."""
    if tier == "off":
        if cell is None:
            return Level(tier, note=f"{OFF_NOTE}；不发字段，模型默认不思考")
        if knob == "enable_thinking":
            return Level(tier, note=OFF_NOTE)
        word = cell if isinstance(cell, str) and cell != tier else None
        return Level(tier, word, f"{OFF_NOTE}，发 {word}" if word else OFF_NOTE)
    if knob == "enable_thinking":
        return Level(tier, note="只开启思考，不分档")
    word = cell if isinstance(cell, str) and cell != tier else None
    return Level(tier, word, f"这个平台没有 {tier}，按 {word} 发" if word else "")


def effort_offer(cfg: Config) -> Offer:
    """What ``/reasoning`` may offer the endpoint ``cfg`` names.

    Read off the model's entry on its platform through the kernel's
    ``effort_levels``: the tiers it answers for, in order of intensity,
    each with its cell; the ``off`` a model cannot be switched off by
    (``OFF_NEVER``) as blocked; and the tiers whose cell sends nothing
    as silent. The fixed list (:data:`DEFAULT_TIERS`, ``per_model``
    False) wherever nothing says: no provider preset or no model, an
    unknown provider, a model no entry and no family rule names, or a
    kernel from before the one-layer tables.
    """
    fixed = Offer(tuple(_plain(tier) for tier in DEFAULT_TIERS))
    kernel = _kernel()
    provider, model = cfg.provider, cfg.model
    if kernel is None or not (provider and model):
        return fixed
    effort_levels, presets, off_never = kernel
    try:
        asked = effort_levels(provider, model)
    except ValueError:
        return fixed
    if not asked:
        return fixed
    cells = _cells(presets, provider, model)
    levels: list[Level] = []
    blocked: list[Level] = []
    silent: list[str] = []
    for tier in TIERS:
        if tier in asked:
            levels.append(_plain(tier) if cells is None
                          else _level(cells.get("knob"), tier, cells.get(tier)))
        elif cells is not None and tier in cells:
            cell = cells[tier]
            if cell == off_never:
                blocked.append(Level(tier, note="这个模型关不掉思考", blocked=True))
            elif cell is None:
                silent.append(tier)
    return Offer(tuple(levels), tuple(blocked), tuple(silent), True,
                 cells is None)


def resolve_level(cfg: Config, token: str) -> Choice:
    """What a typed level means for the endpoint ``cfg`` names.

    An unset word (:data:`UNSET_WORDS`) clears the knob. A tier the
    model's table offers is taken as the kernel spells it, with what its
    cell says worth knowing (a fold, an ``off`` sent in another word). A
    blocked tier is refused, naming the model and what it may be asked
    for; so is a silent one, which would change nothing on the wire. Any
    other word passes as given — which levels a model takes past its
    table is the endpoint's to say — said so where a table exists. With
    no table behind it every word passes as before.
    """
    token = (token or "").strip()
    if token.lower() in UNSET_WORDS:
        return Choice(None)
    offer = effort_offer(cfg)
    if not offer.per_model:
        low = token.lower()
        return Choice(low if low in TIERS else token)
    level = offer.find(token)
    if level is not None:
        if level.blocked:
            return Choice(cfg.reasoning_effort, error=(
                f"{cfg.model} 关不掉思考，没有 {level.tier} 这一档"
                f"（可要：{names(offer.levels)}）"))
        return Choice(level.tier, notes=(level.note,) if level.note else ())
    if token.lower() in offer.silent:
        return Choice(cfg.reasoning_effort, error=(
            f"{cfg.model} 的 {token} 档什么都不发（可要：{names(offer.levels)}）"))
    return Choice(token, notes=(
        f"{token} 不在 {cfg.model} 的档位表里，按原样发送；端点不认会回 400",))


def current_label(cfg: Config, *, brief: bool = False) -> str:
    """The stored level as the listings name it: ``默认（未设置）`` when
    nothing is set (``默认`` when *brief*), ``off（关闭思考）``, or the
    word as it was typed."""
    stored = (cfg.reasoning_effort or "").strip()
    if not stored:
        return "默认" if brief else "默认（未设置）"
    if stored.lower() == "off":
        return "off" if brief else f"off（{OFF_NOTE}）"
    return stored


def cleaned(value: str | None) -> str | None:
    """A level as it arrives from a flag, the environment or a profile
    field: stripped, and None for an unset word (:data:`UNSET_WORDS`) —
    ``--reasoning-effort default`` over a saved level clears it, the way
    ``/reasoning default`` does in-session."""
    text = (value or "").strip()
    return None if not text or text.lower() in UNSET_WORDS else text


def listing(cfg: Config, offer: Offer | None = None) -> list[tuple[str, str]]:
    """The ``/reasoning`` listing: the current level, one numbered row
    per choice (``0`` clears the knob), the blocked tiers under them, and
    where the list came from. A stored level the model cannot take
    (:func:`effort_notice`) is said under the current level — the listing
    is where the user looks to fix it."""
    offer = offer if offer is not None else effort_offer(cfg)
    active = (cfg.reasoning_effort or "").strip().lower() or UNSET
    rows: list[tuple[str, str]] = [("dim", f"当前推理强度：{current_label(cfg)}")]
    notice = effort_notice(cfg)
    if notice:
        rows.append(("warn", f"⚠ {notice}"))
    mark = "●" if active == UNSET else " "
    rows.append(("dim", f" {mark} 0. 默认  不发送，按模型自己的默认"))
    for i, level in enumerate(offer.levels, 1):
        mark = "●" if level.tier == active else " "
        note = f"  {level.note}" if level.note else ""
        rows.append(("dim", f" {mark} {i}. {level.tier}{note}"))
    for level in offer.blocked:
        current = "（当前设置）" if level.tier == active else ""
        rows.append(("dim", f"   ✗ {level.tier}  {level.note}{current}"))
    if offer.silent:
        rows.append(("dim", f"（{'、'.join(offer.silent)} 这几档什么都不发，不列）"))
    how = "/reasoning 级别 或 序号（0 为默认）；--save 存为档案默认"
    if offer.per_model:
        source = (f"{cfg.provider} 的预设对它这一族的规则" if offer.family_rule
                  else f"{cfg.model} 在 {cfg.provider} 的条目")
        rows.append(("dim", f"（档位来自 {source}；{how}）"))
    else:
        whose = f"{cfg.model} 在预设里没有条目，档位是通用列表、原样发送；" if cfg.model \
            else "档位是通用列表、原样发送；"
        rows.append(("dim", f"（{whose}{how}）"))
    return rows


def effort_notice(cfg: Config) -> str | None:
    """Why the stored level will not reach the model, or None.

    A level is set once and the model can change after it: a profile
    saved with ``off`` switched to a model that cannot be switched off,
    or to one whose entry sends nothing for the level. The kernel then
    sends nothing (:func:`lithe_cli.agent._effort_for`), so the model
    runs at its own default while the knob says otherwise. Said at the
    turn's start, where the user still sees it.
    """
    stored = (cfg.reasoning_effort or "").strip()
    if not stored:
        return None
    offer = effort_offer(cfg)
    if not offer.per_model:
        return None
    level = offer.find(stored)
    if level is None:
        if stored.lower() in offer.silent:
            return (f"推理强度 {stored}：{cfg.model} 的这一档什么都不发，"
                    f"本轮按模型默认（可要：{names(offer.levels)}；/reasoning 调整）")
        return None
    if level.blocked:
        return (f"推理强度 {level.tier}：{cfg.model} 关不掉思考，这一档不发送，"
                f"本轮按模型默认（可要：{names(offer.levels)}；/reasoning 调整）")
    return None
