"""Host wiring: tools, store, LLM config, and the event renderer.

Everything here maps lithe's host contract onto CLI defaults:

- workspace — the sandboxed file root the agent reads/writes (``--workspace``,
  default the current directory);
- store — ``JsonlRunStore`` under ``~/.lithe/runs`` (``--store``), the
  kernel's zero-database default;
- tools — the workspace bundle (read/write/edit/list/search/glob +
  apply_patch) and todos, plus capabilities: ``--vision`` (image
  probe/analysis), ``--document`` (PDF/OOXML probe/analysis — dialect
  from ``--document-format`` > profile ``document_format`` > provider
  preset) and ``--download`` (SSRF-guarded network fetch) are ON by
  default (``--no-vision`` / ``--no-document`` / ``--no-download`` or
  in-session ``/set`` disable); the execution surfaces — ``--code``
  (Python under bwrap where installed, an unsandboxed subprocess
  elsewhere) and ``--shell`` (native host commands, screened by the
  dangerous-command guard) — are on by default too (``--no-code`` /
  ``--no-shell``), and let the agent run tests, lint and type checks
  after an edit; ``--skills`` (markdown skill library),
  ``--mcp`` (external MCP servers) and ``--subagents`` (kernel
  delegation on the CLI's default roster, on by default) complete the
  roster;
- instructions — the workspace's own conventions file (LITHE.md /
  AGENTS.md / CLAUDE.md, or ``--instructions PATH``) injected into every
  prompt, the orchestrator's and the subagents' alike
  (``--no-instructions`` disables);
- undo — the bundled tools register reverters, so ``lithe undo`` works with
  zero configuration.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lithe import AgentContext, LLMConfig, ToolRegistry
from lithe.bundles import (
    AgentHost,
    JsonlRunStore,
    JsonTodoStore,
    Workspace,
    undo_run,
)
from lithe.bundles.command import make_command_guard, register_command_tools
from lithe.bundles.download import register_download_tools
from lithe.bundles.patch import register_apply_patch_tool
from lithe.bundles.workspace import register_file_tools
from lithe.bundles.todos import register_todo_tools

from .config import Config
from .effort import effort_notice
from .ui import (
    BOLD,
    CYAN,
    DIM,
    GREEN,
    MAGENTA,
    RED,
    SUBAGENT_STATUS,
    YELLOW,
    display_width,
    truncate,
    tool_call_label,
    ui,
)

if TYPE_CHECKING:
    # annotation-only: the delegation bundle stays a lazy import like the
    # other capability bundles (it may never be needed in a session)
    from lithe.bundles.subagents import SubagentSpec

SYSTEM_PROMPT_BASE = (
    "你是运行在命令行里的助理，工作区是用户的当前目录。"
    "文件路径一律用工作区内的相对路径，不要用绝对路径或 ../ 指向工作区之外。\n"
    "用提供的文件工具完成任务：改文件前先读它，谨慎修改；"
    "修改已有文件时优先用 edit_file 或 apply_patch 做局部修改，"
    "仅在新建文件或确需整体重写时使用 write_file。\n"
    "工具调用失败时，先读返回的错误信息，修正参数后重试，不要原样重发。\n"
    "写代码前先弄清现有实现、调用方和仓库既有的做法，沿用其风格与既有的工具函数，"
    "只做任务需要的最小改动，不顺手重构无关代码；"
    "不要臆造不存在的库、函数或参数——不确定就先 search_files 或 read_file 确认。\n"
    "只有用户明确要求计划/跟踪，或任务确有多个需要追踪的独立阶段时才调用 update_todos；"
    "普通问答、解释、单步操作和小改动不创建待办。已有清单仅在用户继续相关工作时更新，无关请求保持不变；"
    "更新前读取并保留相关的现有任务，条数按实际步骤确定，不使用固定数量。\n"
    "汇报结果时保持简洁，使用与用户相同的语言（用户用中文就用中文，用英文就用英文）。"
)

# Workspace instruction files, in priority order. Peer coding agents inject
# a project's own conventions file (AGENTS.md and friends) into the system
# prompt; this CLI reads the same de-facto standards so a repo written for
# them works unchanged, with LITHE.md first as the tool's own override.
# The first EXISTING name wins: a repo carrying several keeps one source of
# truth instead of a merged, possibly contradictory pile.
INSTRUCTION_FILES = ("LITHE.md", "AGENTS.md", "CLAUDE.md")

# Cap on the injected text. A conventions file that goes on for megabytes
# is a dump, not guidance, and it would crowd the context window on every
# call of every turn — the tail is cut and the prompt says so.
INSTRUCTION_MAX_BYTES = 64 * 1024
_TRUNCATED_NOTE = "\n（文件较长，已截断）"


def instructions_source(cfg: Config) -> Path | None:
    """Which file the workspace instructions would be loaded from.

    None when ``--no-instructions`` is in effect or nothing qualifies. An
    explicit ``--instructions PATH`` wins even if it does not exist — the
    missing file is the loader's error to raise, not a reason to fall back
    on another file the user never named. A relative path resolves against
    the resolved workspace root (the one directory the CLI treats as
    "here"), not the process cwd, which may be anywhere.
    """
    if not cfg.instructions:
        return None
    root = cfg.workspace_dir.expanduser().resolve()
    if cfg.instructions_path is not None:
        path = cfg.instructions_path.expanduser()
        return path if path.is_absolute() else root / path
    for name in INSTRUCTION_FILES:
        candidate = root / name
        if candidate.is_file():
            return candidate
    return None


def load_instructions(cfg: Config) -> tuple[str | None, str | None]:
    """``(text, source_name)`` of the workspace instructions; ``(None,
    None)`` when there is nothing to inject.

    The two sources fail differently on purpose. An auto-discovered file
    that cannot be read or decoded is skipped: nobody asked for it, and a
    stray binary named AGENTS.md must not take the CLI down. An explicitly
    named file is config, and config errors fail loudly like the rest of
    this CLI — a typo'd ``--instructions`` path would otherwise run the
    whole session without the conventions the user believes are active.
    """
    source = instructions_source(cfg)
    if source is None:
        return None, None
    explicit = cfg.instructions_path is not None
    try:
        with source.open("rb") as fh:
            # one byte past the cap tells truncation apart from a file
            # that is exactly INSTRUCTION_MAX_BYTES long
            raw = fh.read(INSTRUCTION_MAX_BYTES + 1)
    except OSError as exc:
        if explicit:
            raise SystemExit(
                f"无法读取 --instructions 指定的文件 {source}：{exc}") from exc
        return None, None
    truncated = len(raw) > INSTRUCTION_MAX_BYTES
    body = raw[:INSTRUCTION_MAX_BYTES]
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        if truncated and exc.start >= INSTRUCTION_MAX_BYTES - 3:
            # the byte cap split a multi-byte character at the cut: drop
            # the partial tail, the rest decoded cleanly up to there
            text = body[:exc.start].decode("utf-8")
        elif explicit:
            raise SystemExit(
                f"--instructions 指定的文件 {source} 不是 UTF-8 编码"
                f"（第 {exc.start + 1} 字节起无法解码）。") from exc
        else:
            return None, None
    # Windows editors (Notepad) write a UTF-8 BOM; left in, it would open
    # the injected block with an invisible character. They also write
    # CRLF line endings — normalized so the prompt is all LF like the
    # rest of it.
    text = text.removeprefix("\ufeff").replace("\r\n", "\n")
    if not text.strip():
        return None, None  # an empty file carries no conventions
    if truncated:
        text += _TRUNCATED_NOTE
    return text, source.name


def instructions_block(cfg: Config) -> str | None:
    """The system-prompt block carrying the workspace instructions, or
    None when there is nothing to load.

    The header states where the rules come from and that the user's
    current request outranks them: a conventions file describes the
    project, it does not get to veto what the user asks for here and now.
    """
    text, name = load_instructions(cfg)
    if text is None:
        return None
    return (f"项目约定（来自工作区根目录的 {name}；"
            f"与用户本轮要求冲突时以用户为准）：\n{text.rstrip()}")


def todo_store_path(cfg: Config, conversation_id: int | None = None) -> Path:
    """Path for one conversation's task list (None is the non-session scope)."""
    workspace = str(cfg.workspace_dir.expanduser().resolve())
    scope_data: dict[str, Any] = {"user_id": str(cfg.user_id), "workspace": workspace}
    if conversation_id is not None:
        scope_data["conversation_id"] = conversation_id
    scope = json.dumps(
        scope_data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
    return cfg.store_dir.expanduser() / f"todos-{digest}.json"


def sandbox_backend() -> str:
    """bwrap when present (full isolation), else passthrough."""
    return "bwrap" if shutil.which("bwrap") else "passthrough"


def environment_facts(cfg: Config) -> str:
    """Env-fact lines for the system prompt (host, shell, workspace layout).

    The layout line exists because the dominant first-hour failures in a
    real delegation session were assumption mismatches, not tool bugs:
    git run at a workspace root that is not a repo while the real repos
    live in nested sub-directories, CI snippets with project-relative
    paths, a husk ``.venv`` guessed usable. A few dozen tokens of facts
    replace each of those wrong guesses (one failed round-trip apiece).
    The ``run_command`` hint rides along only when the shell capability
    is on, keeping the no-shell prompt free of the tool's name.
    """
    if sys.platform == "win32":
        if shutil.which("pwsh"):
            shell = "PowerShell 7+（pwsh）"
        elif shutil.which("powershell"):
            shell = "Windows PowerShell 5.1（无 &&，用 cmd1; if ($?) { cmd2 }）"
        else:
            shell = "cmd"
        facts = f"宿主环境：Windows，shell 为 {shell}。"
    else:
        facts = "宿主环境：Linux/macOS（POSIX shell）。"
    root = cfg.workspace_dir.expanduser().resolve()
    try:
        entries = sorted(
            (p for p in root.iterdir()
             if p.is_dir() and not p.name.startswith(".")),
            key=lambda p: p.name.lower())
    except OSError:
        return facts
    names = [p.name for p in entries[:10]]
    layout = "、".join(names) if names else "（空）"
    if len(entries) > 10:
        layout += f" 等 {len(entries)} 项"
    line = (f"工作区 {root}（"
            f"{'是' if (root / '.git').exists() else '不是'} git 仓库）"
            f"顶层目录：{layout}")
    repos = [p.name for p in entries if (p / ".git").exists()]
    if repos:
        line += f"；其中的独立 git 仓库：{'、'.join(repos)}"
    if cfg.shell:
        line += ("。对子项目执行命令用 run_command 的 cwd 参数指定目录"
                 "（区内自由、区外需用户审批），不要假设工作区根是仓库，"
                 "也不要在命令里拼接 cd")
    return facts + "\n" + line


def build_system_prompt(cfg: Config) -> str:
    """Base prompt plus one line per enabled capability, then the
    workspace instructions, then env facts.

    The instructions sit between the two because that is the reading
    order of decreasing authority: what the tool can do (fixed by the
    flags), how this project wants it done (the workspace's own rules),
    and the raw facts about the host the model reasons over last.
    """
    extras = []
    if cfg.code:
        extras.append("可以用 run_code 执行 Python 来验证想法、计算或测试。")
    if cfg.shell:
        extras.append("可以用 run_command 在主机上运行系统命令；命令有当前用户权限且副作用不可撤销，执行前先确认必要性。")
    if cfg.download:
        extras.append("可以用 download_file 下载网络文件到工作区。")
    if cfg.skills_dir is not None:
        extras.append("可以先 load_skill 查看可用技能并按需加载规范。")
    if cfg.document:
        extras.append("可以用 analyze_document 直接阅读 PDF/DOCX/XLSX/PPTX 文档并回答关于它的具体问题；"
                      "确定元信息（格式/页数）先用 document_info。")
    if cfg.subagents:
        extras.append("可以用 delegate 把独立子任务委派给子代理（可用名单见工具说明：检索/编码/操作），"
                      "互不依赖的子任务用 delegate_parallel 并行委派；"
                      "子代理与本对话共享预算，汇报时合并它们的结果。")
    if cfg.code or cfg.shell:
        # The verification loop is the point of an execution surface on a
        # coding turn: without it the model ships edits it never ran.
        verify_with = " / ".join(
            name for name, on in (("run_command", cfg.shell), ("run_code", cfg.code))
            if on)
        extras.append(f"改动代码后，用 {verify_with} 运行与改动直接相关的测试、lint 或类型检查，"
                      "按输出修正后再汇报；确实无法运行时，"
                      "在汇报里明确说明改动未经执行验证。")
    parts = [SYSTEM_PROMPT_BASE + "\n" + "\n".join(extras)]
    block = instructions_block(cfg)
    if block is not None:
        parts.append(block)
    parts.append(environment_facts(cfg))
    return "\n".join(parts)


def _effort_for(cfg: Config) -> str | None:
    """The reasoning effort to ask the model for.

    ``off`` is a word of this CLI's own: the user is not asking the model
    to think. A model whose platform entry knows how to say that is asked
    in its own spelling — the kernel's preset lays that cell on — and any
    other model is simply not asked: nothing is sent, as before. What a
    model may be asked for, and when it cannot be switched off at all, is
    :mod:`lithe_cli.effort`'s to say before the level is ever set.
    """
    effort = cfg.reasoning_effort
    if effort is None or effort.strip().lower() != "off":
        return effort
    if cfg.provider and cfg.model:
        import lithe.bundles.providers as providers

        # a kernel from before model entries has no such function: then no
        # row is there to lay on
        levels = getattr(providers, "effort_levels", None)
        if levels is None:
            return None
        try:
            if "off" in levels(cfg.provider, cfg.model):
                return "off"
        except ValueError:  # an unknown provider: apply_preset says so, with the list
            return None
    return None


def build_llm(cfg: Config) -> LLMConfig:
    """LLMConfig from the CLI config; a vendor preset (``provider``) acts as
    defaults under the user's explicit values: transport / extra_body /
    default_headers come from the preset unless the config says otherwise,
    and dict fields merge per key."""
    # LLMConfig kwargs; values come from Config fields of several types
    overrides: dict[str, Any] = {
        "model": cfg.model or "unused",
        "base_url": cfg.base_url or "unused",
        "api_key": cfg.api_key or "unused",
        "timeout": cfg.timeout,
        "attempts": cfg.attempts,
        "sleep_429": cfg.sleep_429,
        "sleep_err": cfg.sleep_err,
        "stream": cfg.stream,
        "context_window": cfg.context_window,
        "reasoning_effort": _effort_for(cfg),
        # Explicit dialect (flag/profile) overrides the preset default;
        # apply_preset skips the None override so the preset fills in.
        "document_format": cfg.document_format,
        # Sampling + vendor passthrough + pricing: None skips (preset may
        # fill extra_body/default_headers; dict fields merge per key with
        # the explicit value winning per key).
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "extra_body": cfg.extra_body,
        "default_headers": cfg.default_headers,
        "pricing": cfg.pricing,
    }
    # A frontend the host named — a profile's ``transport`` field, the flag,
    # the env — wins over the preset's; None leaves the preset's (the
    # kernel's default without a preset), and a custom transport instance
    # goes to the kernel as it is.
    if cfg.transport is not None:
        overrides["transport"] = cfg.transport
    if cfg.provider:
        from lithe.bundles.providers import apply_preset

        try:
            kwargs = apply_preset(cfg.provider, **overrides)
        except ValueError as exc:
            raise SystemExit(
                f"{exc}。请修正档案里的 provider 字段，或清除它。"
            ) from exc
        return LLMConfig(**kwargs)
    return LLMConfig(**overrides)


def build_registry(
    cfg: Config,
    approver: Callable[[str], Awaitable[bool]] | None = None,
    conversation_id: int | None = None,
) -> ToolRegistry:
    """Register the CLI's tool set against the configured workspace.

    ``approver`` is the human-confirmation channel for destructive
    ``run_command`` calls (the kernel guard's "approve" tier); without one
    those are denied with guidance instead of running silently.
    """
    reg = ToolRegistry()

    def workspace_for(ctx) -> Workspace:
        return Workspace(cfg.workspace_dir.resolve())

    register_file_tools(reg, workspace_for)
    register_apply_patch_tool(reg, workspace_for)
    todo_store = JsonTodoStore(todo_store_path(cfg, conversation_id))
    register_todo_tools(reg, lambda ctx: todo_store)
    if cfg.download:
        register_download_tools(reg, workspace_for)
    if cfg.code:
        from lithe.bundles.sandbox import CodeRunner, register_code_tools

        runner = CodeRunner(sys.executable, backend=sandbox_backend())
        # run_file on a downloaded script asks the same approver as a
        # destructive shell command (see register_code_tools).
        register_code_tools(reg, lambda ctx: str(cfg.workspace_dir.resolve()),
                            runner, approver=approver)
    if cfg.shell:
        from lithe.bundles.command import CommandRunner

        register_command_tools(
            reg, lambda ctx: cfg.workspace_dir.resolve(), CommandRunner(),
            approver=approver,
        )
        # Dangerous-command guard: catastrophic commands never run; the
        # destructive-but-scoped tier (rm -r <path>, git push --force,
        # sudo, ...) asks the approver first.
        reg.add_middleware(make_command_guard(approver))
    if cfg.skills_dir is not None:
        from lithe.bundles.skills import SkillLibrary, register_skill_tool

        register_skill_tool(reg, SkillLibrary(cfg.skills_dir))
    if cfg.vision:
        from lithe.bundles.images import register_image_tools

        register_image_tools(reg, workspace_for, llm_config=build_llm(cfg))
    if cfg.document:
        from lithe.bundles.documents import register_document_tools

        try:
            register_document_tools(
                reg, workspace_for, llm_config=build_llm(cfg),
                document_format=cfg.document_format)
        except ValueError as exc:
            raise SystemExit(
                f"{exc}。请修正 --document-format 或档案里的 document_format "
                f"字段。") from exc
    return reg


# The kernel's step budget for a turn with no cap. The kernel takes an int
# and counts ``range(1, max_steps + 1)`` — on every kernel the CLI runs
# against (lithe>=0.2.2) — so "no cap" is a count no turn reaches: the turn
# still ends by the model's answer, the stop handle, or a run budget.
UNLIMITED_STEPS = sys.maxsize


def step_budget(cfg: Config) -> int:
    """The ``max_steps`` the kernel is given: the configured cap, else
    :data:`UNLIMITED_STEPS`."""
    return cfg.max_steps if cfg.max_steps is not None else UNLIMITED_STEPS


def build_host(cfg: Config, reg: ToolRegistry) -> AgentHost:
    """Build the AgentHost; the store lands under cfg.store_dir."""
    store = JsonlRunStore(cfg.store_dir)
    prompt = build_system_prompt(cfg)
    return AgentHost(
        reg,
        build_llm(cfg),
        store,
        max_steps=step_budget(cfg),
        max_cost=cfg.max_cost,
        max_total_tokens=cfg.max_total_tokens,
        build_system_prompt=lambda ctx, mode, anchor: prompt,
    )


# -- subagent delegation (--subagents) ----------------------------------------
#
# The kernel's delegation bundle (lithe.bundles.subagents) is host data: a
# roster of SubagentSpecs + an engine over the host. The CLI's default roster
# filters each spec's tool list against what is actually registered, so a
# capability flag (--vision, --code, …) automatically shapes the workers.

_RESEARCHER_PROMPT = (
    "你是只读检索子代理。用文件/文档/图像工具查找、阅读并汇总信息，绝不修改、新建或删除任何文件。"
    "输出简明的发现清单，标注出处路径；找不到就如实说找不到。"
)
_CODER_PROMPT = (
    "你是编码子代理。先用只读工具了解现状，再做最小必要的修改"
    "（优先 edit_file / apply_patch 局部修改，仅新建文件或确需重写时用 write_file），"
    "可用 run_code 验证；完成后简述改了什么、为什么。"
)
_OPERATOR_PROMPT = (
    "你是操作子代理。用 run_command 执行命令、download_file 下载文件来完成指定操作。"
    "命令以当前用户权限运行且副作用不可撤销，执行前先确认必要性；输出关键结果与退出码。"
)


def subagent_prompt_builder(
    cfg: Config,
) -> Callable[[SubagentSpec, AgentContext], str]:
    """The engine's ``prompt_builder``: env facts, the workspace
    instructions, then the spec's own persona — the same for every worker.

    Subagents do not inherit the orchestrator's system prompt: the
    roster's spec prompts are all they see. Prepending the same env facts
    (platform, shell, nested-repo layout) keeps the operator from
    re-learning the workspace layout by failed guesses; prepending the
    project's conventions keeps the coder from writing code that obeys its
    persona and nothing else — a project whose AGENTS.md says "no
    comments, 4-space indent" must get that from its delegate too, or the
    orchestrator would have to redo the work. Both are read once here, at
    registration time (one file read per host build, not one per
    delegation).
    """
    facts = environment_facts(cfg)
    block = instructions_block(cfg)

    def build(spec: SubagentSpec, _ctx: AgentContext) -> str:
        parts = [facts]
        if block is not None:
            parts.append(block)
        parts.append(spec.prompt)
        return "\n\n".join(parts)

    return build


def register_subagents(cfg: Config, host: AgentHost, reg: ToolRegistry,
                        on_event=None):
    """Register delegate/delegate_parallel over the CLI's default roster.

    Must run after ``build_host`` (the engine shares the host's registry,
    store and LLM config — children inherit the endpoint, retry policy and
    budgets; parallel siblings share one live cost ceiling, kernel ≥0.1.0).
    ``on_event`` is the caller's event channel (the TUI's state folder, the
    workbench emitter); the kernel's ``on_subagent_event`` progress hook is
    wired onto it so live subagent heartbeats reach the same front-end as
    the orchestrator's own events. Without a channel (plain `lithe run`),
    they render through ``render_event`` directly.
    Returns the engine (roster inspection for hosts and tests).
    """
    from lithe.bundles.subagents import (
        SubagentEngine,
        SubagentRoster,
        SubagentSpec,
        register_delegate_tools,
    )

    available = set(reg.names())

    def pick(names: list[str]) -> list[str]:
        return [n for n in names if n in available]

    specs = [
        SubagentSpec(
            "researcher", "检索员",
            "只读检索：在工作区查找、阅读、汇总信息与文档（不修改文件）",
            pick(["read_file", "list_files", "search_files", "glob_files",
                  "image_info", "analyze_image",
                  "document_info", "analyze_document"]),
            _RESEARCHER_PROMPT, read_only=True),
        SubagentSpec(
            "coder", "编码员",
            "读写代码：定位、修改、验证工作区内的代码",
            pick(["read_file", "write_file", "edit_file", "apply_patch",
                  "list_files", "search_files", "glob_files",
                  "run_code", "run_file"]),
            _CODER_PROMPT),
    ]
    op_core = pick(["run_command", "download_file"])
    if op_core:
        specs.append(SubagentSpec(
            "operator", "操作员",
            "执行主机命令与网络下载等操作",
            op_core + pick(["read_file", "list_files"]),
            _OPERATOR_PROMPT))
    # A spec whose tool list filtered to nothing can do nothing meaningful;
    # researcher/coder always keep the ever-present file tools.
    specs = [s for s in specs if s.tools]
    roster = SubagentRoster(specs)

    async def forward_progress(_sub_ctx, ev: dict) -> None:
        # The kernel emits {"type": "subagent_progress", "agent": id,
        # "event": <thin runtime event>}; enrich it with the roster's
        # display name so front-ends can label lines without roster access.
        spec = roster.get(str(ev.get("agent") or ""))
        enriched = dict(ev)
        if spec is not None:
            enriched["display"] = spec.display
        if on_event is not None:
            on_event(enriched)
        else:
            render_event(enriched)

    engine = SubagentEngine(
        host, roster, on_subagent_event=forward_progress,
        # Subagents do not inherit the orchestrator's system prompt — the
        # roster's spec prompts are all they see; see subagent_prompt_builder.
        prompt_builder=subagent_prompt_builder(cfg),
    )
    register_delegate_tools(reg, engine, parallel=True)
    return engine


def tool_names(cfg: Config) -> list[str]:
    """Sorted tool names for /tools: the registry plus the delegation pair
    when enabled (registered later against the host, same names)."""
    names = sorted(build_registry(cfg).names())
    if cfg.subagents:
        names = sorted(names + ["delegate", "delegate_parallel"])
    return names


def _agent_label(ev: dict) -> str:
    """Display label for a delegation event: the roster display name, plus
    the delegation instance's short suffix when present. Same-agent parallel
    delegations (each its own instance, kernel >= 0.1.4) would otherwise be
    indistinguishable in the live feed."""
    who = str(ev.get("display") or ev.get("agent") or "?")
    inst = str(ev.get("instance") or "")
    if inst:
        who = f"{who}·{inst.rsplit(':', 1)[-1][:4]}"
    return who


def _render_subagent_progress(ev: dict) -> None:
    """Render one live subagent heartbeat: ``[检索员·a3f2] ⚒ read_file · …``.

    The kernel's progress hook caps text (300) and dumps ``tool_call`` args
    to a capped JSON string, so parse them back for the label. ``step``
    events are skipped — per-step chatter from every parallel worker is
    noise, the tool lines carry the substance.
    """
    who = _agent_label(ev)
    tag = ui.s(f"[{who}]", MAGENTA)
    inner = ev.get("event") or {}
    t = inner.get("type")
    room = max(8, ui.width - display_width(f"  [{who}] "))
    if t == "tool_call":
        name = str(inner.get("name") or "")
        args = inner.get("args")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {}
        args = args if isinstance(args, dict) else {}
        label = tool_call_label(name, args)
        detail = label[len(name):].strip(" ·") if label.startswith(name) else label
        shown = truncate(detail, max(8, room - display_width(name) - 4))
        print(f"  {tag} {ui.s('⚒', CYAN)} {ui.s(name, CYAN, BOLD)} "
              f"{ui.s(shown, DIM)}")
    elif t == "tool_result":
        ok = bool(inner.get("ok"))
        summary = str(inner.get("summary") or "").replace("\n", " ")
        if not ok and inner.get("error"):
            # Same rule as the orchestrator's failed calls: a bare
            # "参数错误" summary without the diagnostic tells nothing.
            detail = str(inner["error"]).replace("\n", " ")
            if detail and summary and (detail in summary or summary in detail):
                summary = detail if len(detail) > len(summary) else summary
            elif detail:
                summary = f"{summary} · {detail}" if summary else detail
        mark = ui.s("✓", GREEN) if ok else ui.s("✗", RED)
        print(f"  {tag} {mark} "
              f"{ui.s(truncate(summary, max(8, room - 4)), GREEN if ok else RED)}")
    elif t == "assistant":
        text = str(inner.get("text") or "").replace("\n", " ").strip()
        if text:
            print(f"  {tag} {ui.s(truncate(text, max(8, room - 2)), DIM)}")
    elif t == "error":
        msg = str(inner.get("message") or "").replace("\n", " ")
        print(f"  {tag} {ui.s('!', RED)} {ui.s(truncate(msg, max(8, room - 4)), RED)}")
    elif t == "cancelled":
        print(f"  {tag} {ui.s('~ 已取消', YELLOW)}")


def render_event(
    ev: dict,
    verbose: bool = False,
    stream: bool = False,
    pending: dict | None = None,
) -> None:
    """Render one runtime event onto the terminal.

    ``pending`` maps tool-call ids to their start time so results can show
    elapsed seconds. ``stream`` suppresses the full-text echo of the final
    answer when its tokens were already streamed.
    """
    t = ev.get("type")
    pending = pending if pending is not None else {}
    if t == "assistant_delta":
        ui.delta(ev.get("text", ""))
        pending["_deltas"] = pending.get("_deltas", 0) + 1
    elif t == "assistant":
        text = ev.get("text") or ""
        # Streaming already showed every token; echoing the whole answer
        # again would duplicate it.
        if text and not (stream and pending.get("_deltas")):
            ui.assistant(text)
    elif t == "tool_call":
        args = ev.get("args") or {}
        ui.tool_call(str(ev.get("name")), args)
        if ev.get("id") is not None:
            pending[ev["id"]] = time.monotonic()
    elif t == "tool_result":
        summary = (ev.get("summary") or "").replace("\n", " ")
        if not ev.get("ok") and ev.get("error"):
            # Failed calls carry the diagnostic in ``error``; the summary
            # alone ("参数错误") tells the user nothing actionable. When one
            # text already contains the other (common: summary is a prefix
            # of the error), show only the longer one instead of echoing.
            detail = str(ev["error"]).replace("\n", " ")
            if detail and summary and (detail in summary or summary in detail):
                summary = detail if len(detail) > len(summary) else summary
            elif detail:
                summary = f"{summary} · {detail}" if summary else detail
        started = pending.pop(ev.get("id"), None) if ev.get("id") else None
        elapsed = (time.monotonic() - started) if started is not None else None
        ui.tool_result(bool(ev.get("ok")), summary, elapsed)
    elif t == "todo_change":
        # update_todos replaced the list; print what it now contains —
        # the tool's own result line only reports the item count.
        ui.todo_change(ev.get("new") or [])
    elif t == "subagent_progress":
        # Live heartbeat from a running subagent (kernel on_subagent_event,
        # wired in register_subagents): each worker's tool calls and
        # outputs, labeled with its display name.
        _render_subagent_progress(ev)
    elif t == "subagent_start":
        # Emitted in ToolResult.ui after the delegation finished: the
        # per-agent record of what it was tasked with.
        who = _agent_label(ev)
        task = str(ev.get("task") or "").replace("\n", " ").strip()
        line = f"{who}：{truncate(task, max(8, ui.width - 14))}" if task else who
        print(f"  {ui.s('▸', MAGENTA)} {ui.s(line, MAGENTA)}")
    elif t == "subagent_end":
        who = _agent_label(ev)
        status = str(ev.get("status") or "")
        zh = SUBAGENT_STATUS.get(status, status or "?")
        color = (GREEN if status == "done"
                 else YELLOW if status in ("cancelled", "max_steps")
                 else RED) if status else None
        bits = [ui.s(zh, color) if color else zh]
        if ev.get("steps") is not None:
            bits.append(f"{ev['steps']} 步")
        if ev.get("changes"):
            bits.append(f"{ev['changes']} 处改动")
        print(f"  {ui.s('▪', MAGENTA)} {ui.s(who, MAGENTA, BOLD)} · "
              f"{' · '.join(bits)}")
    elif t == "error":
        ui.error(str(ev.get("message", "")))
    elif t == "cancelled":
        ui.warn("已取消")
    elif verbose and t == "usage":
        print(
            ui.usage(
                ev.get("prompt_tokens"),
                ev.get("completion_tokens"),
                ev.get("context_tokens"),
                ev.get("context_percent"),
            )
        )
    elif verbose and t == "reasoning":
        digest = (ev.get("summary") or "").replace("\n", " ")
        if digest:
            print(ui.reasoning(digest[:120]))


def interactive_approver() -> Callable[[str], Awaitable[bool]] | None:
    """A stdin y/n approver for interactive line-mode front-ends.

    Returns None on a non-TTY stdin (piped/scripted runs): nobody can
    answer, so the guard's destructive tier denies instead of hanging.
    """
    if not sys.stdin.isatty():
        return None

    async def approver(command: str) -> bool:
        from . import prompts

        preview = command if len(command) <= 90 else command[:87] + "..."
        return await asyncio.to_thread(
            prompts.yes_no, f"⚠ 破坏性命令需确认，允许执行：{preview}", False)

    return approver


async def execute(
    cfg: Config,
    task: str,
    history: list[dict] | None = None,
    run_id: str | None = None,
    on_event=None,
    stop=None,
    conversation_id: int | None = None,
    inbox=None,
    approver: Callable[[str], Awaitable[bool]] | None = None,
    session_id: str | None = None,
) -> tuple[str, dict, Any]:
    """Run one task end-to-end; returns (run_id, done_event, host).

    ``on_event`` (the full-screen TUI supplies one) receives every kernel
    event and silences the line-oriented printing below, including the
    footer — the caller renders from the events instead. ``stop`` is the
    kernel's cancellation handle, surfaced so Ctrl+C can cancel a turn
    without killing the process. ``conversation_id`` attaches the run to a
    stored session (kernel host already consumes ctx.extra). ``inbox`` is
    the steering channel: a queue of user texts the kernel drains at step
    boundaries and injects as user messages (see AgentRuntime.run).
    ``session_id`` is the conversation's wire session id, the value the
    kernel's fallback (this run's id) would hide: it goes on the context
    as ``extra["session_id"]``, where ``AgentHost.run`` picks it up for
    every model call of the run, subagents and perception calls included
    (see ``WorkbenchCore.wire_session_id``).
    """
    reg = build_registry(cfg, approver, conversation_id=conversation_id)
    host = build_host(cfg, reg)
    if cfg.subagents:
        register_subagents(cfg, host, reg, on_event=on_event)
    rid = run_id or uuid.uuid4().hex[:12]
    extra: dict[str, Any] = ({"conversation_id": conversation_id}
                             if conversation_id is not None else {})
    if session_id:
        extra["session_id"] = session_id
    ctx = AgentContext(run_id=rid, user_id=cfg.user_id, extra=extra)
    manager = None
    if cfg.mcp_servers:
        from lithe.bundles.mcp import MCPManager

        manager = MCPManager(cfg.mcp_servers)
        try:
            report = await manager.attach(reg)
        except Exception as exc:  # degrade gracefully, like the bundle
            ui.error(f"MCP attach 失败：{exc}")
            report = {}
        for name, res in report.items():
            if isinstance(res, list):
                print(ui.s(f"  ⚙ MCP {name}: {len(res)} 个工具", CYAN))
            else:
                ui.error(f"MCP {name}: {res}")
    notice = effort_notice(cfg)
    if notice:
        # The stored level cannot reach this model (a model switched to
        # after the level was set): said before the first token, on the
        # channel the front-end reads, instead of a silent default.
        if on_event is not None:
            on_event({"type": "command_output", "style": "warn", "text": notice})
        else:
            ui.warn(notice)
    ev: dict = {}
    pending: dict[str, float] = {}
    try:
        async for ev in host.run(ctx, task, history=history, stop=stop,
                                 inbox=inbox):
            if on_event is not None:
                on_event(ev)
            else:
                render_event(ev, cfg.verbose, cfg.stream, pending)
        if ev.get("type") == "done" and on_event is None:
            if cfg.stream and pending.get("_deltas"):
                print()  # close the streaming line before the footer
            ui.footer(ev)
    finally:
        if manager is not None:
            await manager.close()
    return rid, ev, host


class UndoOutcome:
    """What one undo did, and why — every branch the exit code tells apart.

    ``lithe undo`` used to print 「已撤销 N 个操作」 and exit 0 whatever
    happened: a mistyped run id, a reverter that failed, a file the user had
    edited since the run (silently overwritten), a run made in another
    directory (reverted against this one). Each of those is a field here.
    """

    EXIT_OK = 0
    EXIT_ERROR = 1        # reverter failures / unknown run
    EXIT_WRONG_DIR = 3    # the run belongs to another workspace (no --force)
    EXIT_NOTHING = 4      # nothing left to undo

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.found = True
        self.recorded_workspace: str | None = None
        self.workspace_mismatch = False
        self.dry_run = False
        self.planned: list[tuple[str, str]] = []     # (kind, target) to revert
        self.reverted = 0
        self.held: list[str] = []                    # guard reasons
        self.errors: list[str] = []                  # reverter / store failures

    @property
    def exit_code(self) -> int:
        if not self.found:
            return self.EXIT_ERROR
        if self.workspace_mismatch:
            return self.EXIT_WRONG_DIR
        if self.errors:
            return self.EXIT_ERROR
        if not self.dry_run and self.reverted == 0 and not self.held:
            return self.EXIT_NOTHING
        return self.EXIT_OK


def _undo_registry(cfg: Config, conversation_id: int | None = None) -> ToolRegistry:
    """Only the reverter-carrying tools: undo needs the workspace, patch and
    todo reverters and nothing else, so a broken endpoint (an unknown
    provider used to SystemExit out of build_llm) never blocks reverting
    files."""
    reg = ToolRegistry()

    def workspace_for(ctx) -> Workspace:
        return Workspace(cfg.workspace_dir.expanduser().resolve())

    register_file_tools(reg, workspace_for)
    register_apply_patch_tool(reg, workspace_for)
    register_todo_tools(
        reg, lambda ctx: JsonTodoStore(todo_store_path(cfg, conversation_id)))
    return reg


def _undo_host(cfg: Config, reg: ToolRegistry) -> AgentHost:
    """An AgentHost for undo: no model call is ever made, so the LLM config
    is a placeholder and the prompt is not built."""
    return AgentHost(reg, LLMConfig(model="undo", base_url="http://undo.invalid",
                                    api_key=""),
                     JsonlRunStore(cfg.store_dir))


_FILE_KINDS = ("file_write", "file_edit", "file_delete")


def _clobber_guard(ws: Workspace):
    """Hold back a file action whose target no longer holds what the run
    left there: reverters restore blindly, so a file the user edited after
    the run would be overwritten (or, for one the run created, deleted)
    without a word."""

    def guard(action) -> str | None:
        if action.kind not in _FILE_KINDS or action.new_value is None:
            return None
        try:
            current = ws.read(action.target)
        except (FileNotFoundError, PermissionError, UnicodeDecodeError, OSError):
            return None  # gone or unreadable: the reverter's own handling applies
        if current != str(action.new_value).replace("\r\n", "\n"):
            return "文件在 run 之后被改动过，未覆盖（--force 可强制回滚）"
        return None

    return guard


def _same_path(a: str, b: str) -> bool:
    """Two spellings of one directory? (sync: pathlib stays out of the async
    bodies, which ASYNC240 polices.)"""
    return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()


def _recorded_workspace(store: JsonlRunStore, run, user_id: str) -> str | None:
    """The workspace the run's session was opened in, when it recorded one
    (one-shot ``lithe run`` rows carry no session and so none)."""
    if run is None or run.conversation_id is None:
        return None
    conv = store.get_conversation(run.conversation_id, user_id) or {}
    meta = conv.get("meta") or {}
    recorded = meta.get("workspace")
    return str(recorded) if recorded else None


async def undo_safely(cfg: Config, run_id: str, *, quiet: bool = False,
                      dry_run: bool = False, force: bool = False) -> UndoOutcome:
    """Revert a run with the checks that make it safe to run blind.

    Order: the run must exist; its recorded workspace must be this one (a
    session opened elsewhere keeps workspace-relative targets, which here
    name unrelated files) unless ``force``; with ``dry_run`` nothing is
    touched and the plan is printed; otherwise every file action whose
    target changed since the run is held back (``force`` overrides), and
    every failure is reported instead of counted as success.
    """
    out = UndoOutcome(run_id)
    store = JsonlRunStore(cfg.store_dir)
    run = store.get_run(run_id, cfg.user_id)
    if run is None:
        out.found = False
        out.errors.append(f"找不到 run {run_id}（lithe runs 查看）")
        if not quiet:
            ui.error(out.errors[0])
        return out
    here = str(cfg.workspace_dir.expanduser().resolve())
    recorded = _recorded_workspace(store, run, cfg.user_id)
    out.recorded_workspace = recorded
    mismatch = (recorded is not None
                and await asyncio.to_thread(_same_path, recorded, here) is False)
    if mismatch:
        out.workspace_mismatch = True
        if not quiet:
            ui.error(f"run {run_id} 是在工作区 {recorded} 里执行的，"
                     f"而当前工作区是 {here}。它的改动按相对路径记录，"
                     f"在这里回滚会改到无关的文件。请到原工作区执行，"
                     f"或加 --force 确认要在这里回滚。")
        if not force:
            return out
        if not quiet:
            print(ui.s("已加 --force：按当前工作区回滚。", YELLOW))

    ws = Workspace(cfg.workspace_dir.expanduser().resolve())
    guard = _clobber_guard(ws)
    rows = store.list_actions(run_id, cfg.user_id, status_in=("applied", "approved"))
    # One verdict per action: the guard reads every target from disk, so
    # re-asking it for the held list (twice for a planned row, three times
    # for a held one) multiplied the I/O of a dry run over a long run —
    # and a file touched between two asks could land in both lists.
    verdicts = [(a, guard(a)) for a in rows]
    out.planned = [(a.kind, a.target) for a, reason in verdicts if reason is None]
    out.held = [f"{a.kind} {a.target}：{reason}"
                for a, reason in verdicts if reason is not None]
    if dry_run:
        out.dry_run = True
        if not quiet:
            print(ui.s(f"run {run_id} 将回滚 {len(out.planned)} 个操作，"
                       f"跳过 {len(out.held)} 个（未改动任何文件）：", CYAN))
            for kind, target in out.planned:
                print(f"  ✓ {kind} {target}")
            for reason in out.held:
                print(f"  · {reason}")
        return out
    if not rows:
        if not quiet:
            print(ui.s(f"· run {run_id} 没有可撤销的操作（已全部回滚或未改动文件）",
                       YELLOW))
        return out

    reg = _undo_registry(cfg, conversation_id=run.conversation_id)
    host = _undo_host(cfg, reg)
    report = await undo_run(host, run_id, cfg.user_id,
                            guard=None if force else guard)
    out.reverted = report.reverted
    out.held = list(report.skipped_reasons)
    out.errors = list(report.errors)
    if not quiet:
        if report.reverted:
            print(ui.s(f"✓ 已撤销 {report.reverted} 个操作（run {run_id}）", GREEN))
        for reason in out.held:
            print(ui.s(f"· 跳过 {reason}", YELLOW))
        for err in out.errors:
            ui.error(f"✗ {err}")
        if not report.reverted and not out.held and not out.errors:
            print(ui.s(f"· run {run_id} 没有可撤销的操作", YELLOW))
    return out


async def undo(cfg: Config, run_id: str, quiet: bool = False,
               force: bool = False) -> int:
    """Revert a run's mutations safely (see :func:`undo_safely`); returns how
    many actions were reverted."""
    outcome = await undo_safely(cfg, run_id, quiet=quiet, force=force)
    return outcome.reverted
