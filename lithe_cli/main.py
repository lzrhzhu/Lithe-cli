"""The `lithe` command-line entry point.

Subcommands:
  run TASK     one-shot task against the configured endpoint (`-` = stdin;
               --resume/-c appends a turn to a stored conversation)
  chat         interactive session (persistent, switchable conversations)
  sessions     list / rename / delete stored conversations
  models       list the endpoint's models (GET /models, per provider protocol)
  tools        list the tools this CLI registers
  runs         list stored runs
  log RUN_ID   show a stored run's messages and actions
  undo RUN_ID  revert a run's file/todo mutations
  doctor       show the effective configuration and capability status
  config       interactive endpoint setup (first-run wizard; --list/--use/--model)

Endpoint config: LITHE_API_KEY / LITHE_BASE_URL / LITHE_MODEL (flags
override env, env overrides the active profile in $LITHE_HOME/config.json —
see `lithe config --list`; --profile / LITHE_PROFILE pick another one).
On a TTY, run/chat with no endpoint at all launch the setup wizard
(--no-setup keeps the hard refusal for scripting). Storage lands in
~/.lithe/runs (LITHE_HOME to move it); the agent's workspace is the
current directory unless --workspace says else. `lithe chat` conversations
persist as kernel conversations: --continue resumes the latest, --resume
ID|标题 picks one, and inside the TUI F3/F4 switch session/model live.

Front-ends: run/chat open the full-screen Textual UI on a TTY and print
plain lines otherwise; `--plain` (LITHE_PLAIN=1) forces the lines, and
`run --resume` / `run -c` always use them (a scripted continuation must
look and exit the same on a TTY as on a pipe). `lithe run` maps the
turn's final status onto an exit code (ui.exit_code_for); runs/sessions/
log/models take `--json` for one machine-readable document on stdout.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from lithe import __version__ as lithe_version
from lithe.bundles import JsonlRunStore

from . import __version__
from . import prompts
from .cli_parser import build_parser
from .agent import build_registry, execute, render_event, sandbox_backend, undo_safely
from .config import ENV_PLAIN, Config, config_file, load_config, require_endpoint
from .diag import configure_logging
from .prompts import open_history
from .present import screen_supported
from .ui import BOLD, CYAN, GREEN, RED, YELLOW, configure, exit_code_for, truncate, ui

if TYPE_CHECKING:
    from io import TextIOWrapper

    from lithe import ToolSpec

    from .workbench import Workbench


def _cmd_tools(cfg: Config) -> int:
    reg = build_registry(cfg)
    rows = []
    for name in sorted(reg.names()):
        # the name came from reg.names(), so the lookup cannot miss
        spec = cast("ToolSpec", reg.spec(name))
        cat = spec.category.name if spec.category is not None else "?"
        desc = (spec.description or "").splitlines()[0]
        rows.append([name, cat.upper(), truncate(desc, 64)])
    print(ui.table(["tool", "category", "description"], rows))
    return 0


def _print_json(obj: Any) -> None:
    """The one `--json` document. ``ensure_ascii=False`` keeps Chinese
    titles readable, ``indent=2`` makes diffs of the output meaningful,
    and ``default=str`` turns any non-JSON-native store value into text
    instead of failing the dump on it."""
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _fail(text: str, as_json: bool = False) -> None:
    """A red diagnostic line. Under ``--json`` it goes to stderr: stdout
    must stay exactly one JSON document, so a consumer that parses it
    after a zero exit never trips over a prose line."""
    print(ui.s(text, RED), file=sys.stderr if as_json else sys.stdout)


def _run_fields(r) -> dict:
    """One stored run as the JSON-ready dict `runs --json` lists and
    `log --json` nests under ``run`` (the same fields in both places).
    The store stamps ``created_at`` / ``finished_at`` as epoch seconds and
    they are passed through as such; ``duration_s`` is their difference,
    None while a run is still open."""
    duration = (r.finished_at - r.created_at
                if r.created_at is not None and r.finished_at is not None
                else None)
    return {
        "run_id": r.run_id,
        "status": r.status,
        "steps": r.steps,
        "cost": r.cost,
        "model": r.model,
        "task": r.task,
        "created_at": r.created_at,
        "finished_at": r.finished_at,
        "conversation_id": r.conversation_id,
        "error": r.error,
        "duration_s": duration,
    }


def _cmd_runs(cfg: Config, limit: int, as_json: bool = False) -> int:
    store = JsonlRunStore(cfg.store_dir)
    runs = store.list_runs(cfg.user_id, limit=limit)
    if as_json:
        # Same order as the table (newest last), so the two outputs line up.
        _print_json([_run_fields(r) for r in reversed(runs)])
        return 0
    if not runs:
        print(ui.s(f"（{cfg.store_dir} 下没有 run 记录）", YELLOW))
        return 0
    from .ui import fmt_duration

    rows = []
    for r in reversed(runs):  # newest last, like a log
        task = (r.task or "").replace("\n", " ")
        duration = (fmt_duration(r.finished_at - r.created_at)
                    if r.created_at and r.finished_at else "—")
        rows.append([r.run_id, r.status, str(r.steps), f"{r.cost:.4f}",
                     duration, truncate(task, 60)])
    print(
        ui.table(
            ["run", "status", "steps", "cost", "time", "task"],
            rows,
            cell_styles=[ui.s, ui.status, ui.s, ui.s, ui.s, ui.s],
        )
    )
    return 0


def _cmd_log(cfg: Config, run_id: str, as_json: bool = False) -> int:
    store = JsonlRunStore(cfg.store_dir)
    run = store.get_run(run_id, cfg.user_id)
    if run is None:
        _fail(f"找不到 run {run_id}（user={cfg.user_id}）", as_json)
        return 1
    if as_json:
        _print_json({
            "run": _run_fields(run),
            "messages": store.messages_for_run(run_id, cfg.user_id),
            "actions": [{"id": a.id, "kind": a.kind, "target": a.target,
                         "status": a.status}
                        for a in store.list_actions(run_id, cfg.user_id)],
        })
        return 0
    from .ui import fmt_duration

    duration = (fmt_duration(run.finished_at - run.created_at)
                if run.created_at and run.finished_at else None)
    print(
        f"run {ui.s(run.run_id, CYAN)}  status={ui.status(run.status)}  "
        f"steps={run.steps}  model={run.model}"
        + (f"  耗时={duration}" if duration else "")
    )
    print(f"task: {run.task}")
    if run.error:
        print(ui.s(f"error: {run.error[:500]}", RED))
    if run.final:
        print(f"final: {run.final[:500]}")
    print(ui.section("messages"))
    for row in store.messages_for_run(run_id, cfg.user_id):
        role = row.get("role", "?")
        content = row.get("content") or ""
        calls = row.get("tool_calls")
        extra = ui.s(f" tool_calls={len(calls)}", CYAN) if calls else ""
        print(f"[{ui.role(role)}] {str(content)[:300]}{extra}")
    print(ui.section("actions"))
    actions = store.list_actions(run_id, cfg.user_id)
    if not actions:
        print("（无）")
    for a in actions:
        print(f"#{a.id} {a.kind:<14} {a.target:<40} {a.status}")
    return 0


def _cmd_sessions(cfg: Config, args: Any) -> int:
    from .sessions import SessionManager, format_session_rows

    mgr = SessionManager(JsonlRunStore(cfg.store_dir), cfg.user_id)
    if args.export:
        # Plain text on stdout, so a copy-and-paste workflow works outside
        # the full-screen UI too: `lithe sessions --export 12 | pbcopy`.
        from .present import feed_text, transcript_feed_lines

        row, err = mgr.resolve_exact(args.export)
        if row is None:
            print(ui.s(err, RED))
            return 1
        text = feed_text(
            transcript_feed_lines(mgr.history(row["id"])), "all"
        )
        if not text.strip():
            print(ui.s(f"会话 #{row['id']} 没有可导出的文本", YELLOW))
            return 1
        print(text)
        return 0
    if args.rename:
        ident, new_title = args.rename
        row, err = mgr.resolve_exact(ident)
        if row is None:
            print(ui.s(err, RED))
            return 1
        mgr.rename(row["id"], new_title)
        print(ui.s(f"✓ 会话 #{row['id']} → {new_title}", GREEN))
        return 0
    if args.delete:
        row, err = mgr.resolve_exact(args.delete)
        if row is None:
            print(ui.s(err, RED))
            return 1
        mgr.delete(row["id"])
        print(ui.s(f"✓ 已删除会话 #{row['id']}（runs 保留，lithe log 仍可查）", GREEN))
        return 0
    rows = mgr.list_sessions(limit=args.limit)
    if args.json:
        # Verbatim summary dicts: the store's shape is the contract, so a
        # consumer scripts against what `SessionManager.list_sessions()`
        # returns.
        _print_json(rows)
        return 0
    if not rows:
        print(ui.s(f"（{cfg.store_dir} 下没有会话记录）", YELLOW))
        return 0
    for line in format_session_rows(rows, None, set()):
        print(line)
    print(ui.s("（chat --resume ID 可继续某个会话）", YELLOW))
    return 0


def _cmd_models(cfg: Config, cached_only: bool = False, as_json: bool = False) -> int:
    """`lithe models`: the endpoint's model list, cached into the profile.

    The request follows the profile's provider protocol
    (:func:`lithe_cli.profiles.list_models`), and a failure prints that
    function's real reason: a 401 from a ``messages`` endpoint used to be
    reported as 「连不上」 because the old path only knew the Bearer
    header the endpoint never accepts. ``--json`` keeps stdout to the
    id list alone (the cache is still written); a failed fetch then puts
    the reason on stderr and the cached list on stdout, exit code 1.
    """
    from .profiles import ProfileStore, list_models

    if not (cfg.base_url and cfg.api_key):
        _fail("缺少 base_url/api_key，无法列出模型。", as_json)
        return 1
    store = ProfileStore()
    saved: dict = {}
    if cfg.profile:
        try:
            saved = store.endpoint(cfg.profile)
        except SystemExit:
            saved = {}  # the profile vanished since load_config: its keys still work
    cached = saved.get("cached_models")
    if cached_only:
        if as_json:
            _print_json(cached or [])
        else:
            for name in cached or []:
                print(name)
            if not cached:
                print(ui.s("（该档案还没有缓存的模型列表）", YELLOW))
        return 0 if cached else 1
    # default_headers come from the saved profile, not cfg: a gateway that
    # needs them for chat calls refuses a listing without them the same way.
    endpoint = {
        "base_url": cfg.base_url,
        "api_key": cfg.api_key,
        "provider": cfg.provider,
        "default_headers": saved.get("default_headers") or None,
    }
    models, reason = list_models(endpoint)
    if models is None:
        reason = reason or "拉取失败"
        if as_json:
            print(ui.s(reason, RED), file=sys.stderr)
            if cached:
                _print_json(cached)  # the same fallback the plain listing shows
        else:
            line = reason if reason.startswith("✗") else f"✗ {reason}"
            print(ui.s(line, RED))
            if cached:
                print(ui.s("（使用上次缓存：）", YELLOW))
                for name in cached:
                    print(name)
        return 1
    if as_json:
        _print_json(models)
    else:
        for name in models:
            print(name)
        if cfg.profile:
            print(ui.s(f"（已缓存到档案 {cfg.profile}，/model 与 F4 可离线选用）", YELLOW))
    if cfg.profile:
        store.cache_models(cfg.profile, models)
    return 0


def _cmd_doctor() -> int:
    from .config import default_skills_dir, load_saved_endpoint
    from .profiles import ProfileStore, masked_key

    class _Args:  # doctor reuses load_config over env-only defaults
        api_key = base_url = model = profile = store = workspace = user = None
        skills = mcp = None
        # capability attrs stay absent on purpose: getattr falls back to
        # load_config's defaults (the flag-less truth doctor should show)

    cfg = load_config(_Args())
    print(ui.s(f"lithe-cli {__version__}（lithe {lithe_version}）", CYAN, BOLD))

    if cfg.has_endpoint:
        endpoint = f"{cfg.model} @ {cfg.base_url}（key: {masked_key(cfg.api_key)}）"
    else:
        endpoint = ui.s(
            "未配置（run/chat 会进入交互设置，或先运行 lithe config）", RED
        )
    print(ui.kv("endpoint", endpoint))

    saved = load_saved_endpoint()
    if saved:
        state = f"已保存 {saved['model']} @ {saved['base_url']}"
    else:
        state = ui.s("未保存（lithe config 可交互配置）", YELLOW)
    print(ui.kv("config", f"{config_file()}（{state}）"))

    profiles = ProfileStore().names()
    if profiles:
        active = cfg.profile
        listing = "、".join(
            (ui.s(n, GREEN) if n == active else n) for n in profiles
        )
        print(ui.kv("profiles", f"{listing}（config --use 切换）"))
    else:
        print(ui.kv("profiles", "未保存（lithe config 配置）"))

    try:
        n_sessions = len(
            JsonlRunStore(cfg.store_dir).list_conversations(
                cfg.user_id, limit=10_000
            )
        )
        sessions_line = f"{n_sessions} 个会话（chat --continue / --resume）"
    except OSError as exc:
        sessions_line = ui.s(f"读取失败：{exc}", RED)
    print(ui.kv("sessions", sessions_line))

    try:
        n_runs = len(JsonlRunStore(cfg.store_dir).list_runs(cfg.user_id, limit=10_000))
        store_line = f"{cfg.store_dir}（{n_runs} 个 run）"
    except OSError as exc:
        store_line = ui.s(f"{cfg.store_dir}（读取失败：{exc}）", RED)
    print(ui.kv("store", store_line))
    print(ui.kv("workspace", str(cfg.workspace_dir)))

    backend = sandbox_backend()
    if backend == "bwrap":
        sandbox_line = ui.s("bwrap（隔离执行）", GREEN)
    else:
        sandbox_line = ui.s("passthrough（未找到 bwrap，无隔离）", RED)
    print(ui.kv("sandbox", sandbox_line + (
        "；run_code 已启用（--no-code 关闭）" if cfg.code
        else "；--code 启用 run_code")))
    command_line = "已启用（run_command 可执行主机命令）" if cfg.shell else "未启用（--shell 显式授权）"
    print(ui.kv("shell", command_line))
    caps = []
    caps.append("图像 ✓" if cfg.vision else "图像 ×")
    caps.append("文档 ✓" if cfg.document else "文档 ×")
    caps.append("下载 ✓" if cfg.download else "下载 ×")
    caps.append("委派 ✓" if cfg.subagents else "委派 ×")
    print(ui.kv("capabilities", " · ".join(caps)
                + "（默认开启；对应 --no-* flag 或会话内 /set 关闭）"))

    skills = default_skills_dir()
    if cfg.skills_dir is not None:
        print(ui.kv("skills", f"{cfg.skills_dir}（load_skill 已启用）"))
    elif skills.is_dir():
        print(ui.kv("skills", f"{skills} 目录存在但未加载（--skills 指定）"))
    else:
        print(ui.kv("skills", "未配置"))

    if cfg.mcp_servers:
        names = ", ".join(s.name for s in cfg.mcp_servers)
        print(ui.kv("mcp", f"{len(cfg.mcp_servers)} 个服务器：{names}"))
    else:
        print(ui.kv("mcp", "未配置（--mcp 或环境变量 LITHE_MCP）"))
    delegation = "已启用（delegate 可委派子代理，token 花费会放大；--no-subagents 关闭）" \
        if cfg.subagents else "未启用（--subagents 开启）"
    print(ui.kv("subagents", delegation))
    print(ui.kv("color", "on" if ui.color else "off"))
    return 0


def _cmd_undo(cfg: Config, args: Any) -> int:
    """Exit codes: 0 reverted (or dry run), 1 unknown run / reverter
    failures, 3 the run belongs to another workspace (no --force), 4 nothing
    to undo."""
    outcome = asyncio.run(undo_safely(cfg, args.run_id, dry_run=args.dry_run,
                                      force=args.force))
    return outcome.exit_code


def _cmd_run(cfg: Config, task: str) -> int:
    """`lithe run TASK` in line mode; the exit code is the turn's final
    status through :func:`lithe_cli.ui.exit_code_for` (0 done, 1 failed,
    2 cancelled, 3 max_steps, 4 budget_exceeded)."""
    from .agent import interactive_approver

    _, done, _ = asyncio.run(execute(cfg, task, approver=interactive_approver()))
    return exit_code_for(done.get("status"))


def _cmd_config(args: Any) -> int:
    """`lithe config`: inspect profiles or run the endpoint wizard."""
    from .config import load_saved_endpoint
    from .profiles import ProfileStore, masked_key
    from .setup import run_setup_wizard, stdin_is_interactive

    store = ProfileStore()
    if args.list:
        names = store.names()
        if not names:
            print(ui.s(
                f"（{config_file()} 尚未保存任何档案；"
                "不带参数运行本命令进入交互配置）", YELLOW))
            return 0
        active = store.active_name()
        for name in names:
            ep = store.masked(name)
            mark = "*" if name == active else " "
            prov = f" [{ep['provider']}]" if ep.get("provider") else ""
            print(
                f"{mark} {ui.s(name, CYAN)} · {ep.get('model', '—')} "
                f"@ {ep.get('base_url', '—')}（key {ep.get('api_key', '—')}）"
                f"{prov}"
            )
        print(ui.s("（* 为当前档案；config --use NAME 切换）", YELLOW))
        return 0
    if args.use:
        if store.set_active(args.use):
            print(ui.s(f"✓ 已切换档案：{args.use}", GREEN))
            return 0
        print(ui.s(f"未知档案 {args.use}（config --list 查看）", RED))
        return 1
    if args.model:
        active = store.active_name()
        if not active:
            print(ui.s("没有已保存档案，先运行 lithe config。", RED))
            return 1
        store.set_model(active, args.model)
        print(ui.s(f"✓ 档案 {active} 默认模型 → {args.model}", GREEN))
        return 0
    if args.provider:
        active = store.active_name()
        if not active:
            print(ui.s("没有已保存档案，先运行 lithe config。", RED))
            return 1
        try:
            store.set_provider(active, args.provider)
        except ValueError as exc:
            print(ui.s(str(exc), RED))
            return 1
        raw = args.provider.strip().lower()
        if raw in ("", "none", "off"):
            print(ui.s(f"✓ 档案 {active} 已清除 provider", GREEN))
        else:
            print(ui.s(f"✓ 档案 {active} provider → {args.provider}", GREEN))
        return 0

    saved = load_saved_endpoint()
    if args.show:
        if saved:
            masked = masked_key(saved.get("api_key"))
            print(ui.kv("config", str(config_file())))
            print(ui.kv("profile", str(store.active_name() or "—")))
            if saved.get("provider"):
                print(ui.kv("provider", saved["provider"]))
            if saved.get("transport"):
                print(ui.kv("transport", saved["transport"]))
            if saved.get("document_format"):
                print(ui.kv("document_format", saved["document_format"]))
            ep = store.endpoint()  # full dict: sampling/vendor/pricing fields
            if ep.get("context_window"):
                print(ui.kv("context_window", f"{ep['context_window']:,}"))
            if ep.get("temperature") is not None:
                print(ui.kv("temperature", ep["temperature"]))
            if ep.get("max_tokens"):
                print(ui.kv("max_tokens", f"{ep['max_tokens']:,}"))
            if ep.get("extra_body"):
                import json as _json

                print(ui.kv("extra_body",
                            _json.dumps(ep["extra_body"], ensure_ascii=False)))
            if ep.get("default_headers"):
                print(ui.kv("default_headers",
                            ",".join(ep["default_headers"])))
            if ep.get("pricing"):
                print(ui.kv("pricing", "、".join(
                    f"{k}=${v}/1M" for k, v in ep["pricing"].items())))
            print(ui.kv("base_url", saved["base_url"]))
            print(ui.kv("api_key", masked))
            print(ui.kv("model", saved["model"]))
        else:
            print(
                ui.s(
                    f"（{config_file()} 尚未创建；不带 --show 运行本命令进入交互配置）",
                    YELLOW,
                )
            )
        return 0
    if not stdin_is_interactive():
        print(
            ui.s(
                "交互配置需要终端（当前 stdin 不是 TTY）。\n"
                "请改用环境变量：LITHE_API_KEY / LITHE_BASE_URL / LITHE_MODEL。",
                RED,
            )
        )
        return 1
    return 0 if run_setup_wizard() is not None else 1


_STYLE_MAP = {"ok": GREEN, "warn": YELLOW, "err": RED}


def _print_result_messages(messages) -> None:
    for cls, text in messages:
        style = _STYLE_MAP.get(cls)
        print(ui.s(text, style) if style else text)


def _copy_plain(wb: Workbench, scope: str) -> None:
    """``/copy`` outside the full-screen UI: the store holds the text.

    The TUI copies from its live feed; the plain REPL rebuilds the same
    rows from the session transcript, so both frontends send identical
    text through the same layered :mod:`lithe_cli.clipboard` channels.
    """
    from .clipboard import deliver_clipboard
    from .present import COPY_SCOPE_LABELS, describe_copy, feed_text, \
        transcript_feed_lines

    label = COPY_SCOPE_LABELS.get(scope, scope)
    cid = wb.current["id"] if wb.current else None
    rows = wb.sessions.transcript(cid) if cid is not None else []
    text = feed_text(transcript_feed_lines(rows), scope)
    if not text.strip():
        print(ui.s(f"没有可复制的{label}（对话还是空的）", YELLOW))
        return
    ok, channel = asyncio.run(deliver_clipboard(text))
    if ok:
        print(ui.s(f"✓ 已复制{label}（{describe_copy(text)} → {channel}）", GREEN))
    else:
        print(ui.s(f"复制{label}失败：{channel}", RED))


def _line_renderer(wb: Workbench, cfg: Config) -> Callable[[int | None, dict], None]:
    """The line-mode event handler: what the plain REPL and ``run
    --resume`` print for each workbench event.

    One function for both paths so they cannot drift apart: the same tool
    call/result lines, the same ``command_output`` styling, the same undo
    report, and the same footer — including the newline that closes a
    streaming line before it. ``pending`` (tool-call start times, the
    streamed-delta flag) is per subscription, so a second front-end on the
    same bus keeps its own timing bookkeeping.
    """
    pending: dict[str, float] = {}

    def _on_event(cid: int | None, ev: dict) -> None:
        t = ev.get("type")
        if t in ("session_busy", "session_idle"):
            return
        if t == "command_output":
            _print_result_messages([(ev.get("style") or "", ev.get("text", ""))])
            return
        if t == "undo_done":
            if ev.get("workspace_mismatch"):
                print(ui.s(f"· 未撤销 run {ev.get('run_id')}：它是在另一个工作区"
                           f"（{ev.get('recorded_workspace')}）里执行的；"
                           f"请到原目录执行，或用 lithe undo {ev.get('run_id')} --force",
                           YELLOW))
                return
            print(ui.s(f"✓ 已撤销 {ev.get('reverted', 0)} 个操作"
                       f"（run {ev.get('run_id')}）", GREEN))
            for reason in ev.get("held") or ():
                print(ui.s(f"· 跳过 {reason}", YELLOW))
            for err in ev.get("errors") or ():
                ui.error(f"✗ 撤销失败 {err}")
            return
        render_event(ev, cfg.verbose, cfg.stream, pending)
        if t == "done":
            if cfg.stream and pending.get("_deltas"):
                print()  # close the streaming line before the footer
            ui.footer(ev)

    return _on_event


def _chat_loop(
    cfg: Config,
    resume: str | None = None,
    continue_latest: bool = False,
    title: str | None = None,
) -> int:
    """Plain (non-TTY) chat: same Workbench and commands as the full screen."""
    from .agent import interactive_approver
    from .workbench import Workbench

    wb = Workbench(cfg)
    wb.approver = interactive_approver()  # y/n on stdin when a TTY exists
    opening = wb.open(
        resume=resume, continue_latest=continue_latest, title=title
    )
    _print_result_messages(opening.messages)
    wb.subscribe(_line_renderer(wb, cfg))
    print(ui.banner(__version__, cfg.model or "(scripted)", str(cfg.workspace_dir)))
    input_history = open_history()  # FileHistory under $LITHE_HOME, shared runs
    while True:
        try:
            # prompt_toolkit owns the terminal: wide-char safe, paste-safe,
            # persistent history — never input()/readline
            line = prompts.chat_line(ui.prompt(), input_history).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        except UnicodeDecodeError:
            print(
                ui.s(
                    "\n（这行输入无法按 UTF-8 解码，已丢弃；"
                    "请把终端与 locale 设为 UTF-8（如 export LANG=C.UTF-8）后重试。）",
                    RED,
                )
            )
            continue
        if not line:
            continue
        try:
            r = wb.dispatch(line)
        except SystemExit as exc:
            print(ui.s(str(exc.code), RED))
            continue
        _print_result_messages(r.messages)
        if r.toggle_sidebar:
            print(ui.s("（纯文本模式没有侧栏；交互终端里按 F2）", YELLOW))
        if r.copy_scope:
            _copy_plain(wb, r.copy_scope)
        if r.action == "exit":
            break
        if r.awaitable is not None:
            asyncio.run(r.awaitable())
        if r.action == "submit":
            try:
                # One asyncio.run per turn: each run is self-contained, and the
                # blocking input() stays out of async context.
                asyncio.run(wb.run_turn(r.text))
            except KeyboardInterrupt:
                print("\n（已中断本轮；输入继续）")
                continue
    return 0


def _cmd_run_resume(
    cfg: Config,
    task: str,
    resume: str | None = None,
    continue_latest: bool = False,
) -> int:
    """``lithe run --resume ID|标题`` / ``run -c``: one turn of a stored
    conversation, always in line mode.

    A scripted continuation (a cron job appending to last night's session,
    an editor sending a follow-up) must print the same lines and exit with
    the same code on a TTY as on a pipe, so this path never opens the
    full-screen UI whatever ``screen_supported()`` says. The exit code is
    the turn's final status through :func:`lithe_cli.ui.exit_code_for`.
    """
    from .agent import interactive_approver
    from .workbench import Workbench

    wb = Workbench(cfg)
    wb.approver = interactive_approver()  # y/n on stdin when a TTY exists
    try:
        opening = wb.open(resume=resume, continue_latest=continue_latest)
    except SystemExit as exc:
        # The session manager's own wording ("找不到会话 …") is the diagnosis.
        print(ui.s(str(exc.code), RED))
        return 1
    _print_result_messages(opening.messages)
    status: dict[str, str | None] = {}

    def _record_status(cid: int | None, ev: dict) -> None:
        # session_idle is the workbench's "turn over" signal; it carries the
        # final status even when the run died before emitting a `done`.
        if ev.get("type") == "session_idle":
            status["value"] = ev.get("status")

    wb.subscribe(_line_renderer(wb, cfg))
    wb.subscribe(_record_status)
    asyncio.run(wb.run_turn(task))
    return exit_code_for(status.get("value"))


def _task_from_stdin() -> str | None:
    """``lithe run -``: the task is stdin in its entirety; None — after a
    red line — when there is nothing to run.

    A TTY means nobody piped anything in, and reading it would sit there
    blocking the terminal until a Ctrl+D the user has no reason to type.
    A blank pipe is almost always an upstream command that failed quietly
    (``make task.txt | lithe run -`` after a failed make): both refuse
    with the pipe syntax spelled out instead of running an empty task.
    """
    hint = "`-` 需要通过管道传入任务，例如 cat task.txt | lithe run -"
    stdin = sys.stdin
    isatty = getattr(stdin, "isatty", None)
    if isatty is not None and isatty():
        print(ui.s(hint, RED))
        return None
    try:
        text = stdin.read() if stdin is not None else ""
    except UnicodeDecodeError:
        # Same handling as a bad line in the plain REPL: say what to fix,
        # do not take the whole command down with a traceback.
        print(ui.s(
            "读取 stdin 失败：内容不是当前终端编码能解码的文本；"
            "请以 UTF-8 传入（如先执行 chcp 65001 或设置 PYTHONUTF8=1）。",
            RED,
        ))
        return None
    if not text.strip():
        print(ui.s(f"stdin 为空或只有空白。{hint}", RED))
        return None
    return text


def _plain_requested(args: Any) -> bool:
    """``--plain`` or ``LITHE_PLAIN=1``: the line-mode front-end, even on a
    TTY. An escape hatch for editors' embedded terminals, slow SSH links
    and anyone who does not want a full-screen UI; the env form serves
    launchers that cannot add a flag. Only run/chat define ``plain``."""
    if getattr(args, "plain", False):
        return True
    return os.environ.get(ENV_PLAIN, "").strip().lower() in ("1", "true", "yes", "on")


def _run_textual(cfg: Config, task: str | None, mode: str, args: Any) -> int:
    try:
        from .ttui import run_textual_screen
    except ImportError as exc:  # pragma: no cover - depends on install
        raise SystemExit(
            f"Textual 前端不可用（{exc}）。请 pip install textual 后重试。"
        ) from exc
    # run_textual_screen is sync: it drives its own asyncio.run inside.
    return run_textual_screen(cfg, task, mode, args)


def main(argv: list[str] | None = None) -> int:
    # GBK-era Windows: piped stdout uses the ANSI codepage, where glyphs
    # like ✓/✗ cannot encode. Degrade them to '?' instead of crashing the
    # whole command on a print (the interactive console is UTF-8 already,
    # so nothing changes there).
    for _stream in (sys.stdout, sys.stderr):
        try:
            # TextIO has no reconfigure; a real console stream is a
            # TextIOWrapper, anything else hits the AttributeError below
            cast("TextIOWrapper", _stream).reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    # LITHE_LOG: a rotating diagnostic log under $LITHE_HOME/logs — off
    # unless asked for, never raises, never carries keys or message text.
    configure_logging()
    args = build_parser().parse_args(argv)
    if args.command is None:
        build_parser().print_help()
        return 2
    try:
        return _dispatch(args)
    except KeyboardInterrupt:
        # Ctrl+C in line mode: the kernel already closed the run as
        # abandoned; the shell convention is one line and status 130, not a
        # traceback and an exit code indistinguishable from a failed task.
        print(ui.s("\n已中断。", YELLOW), file=sys.stderr)
        return 130


def _dispatch(args: Any) -> int:
    cfg = load_config(args)
    as_json = bool(getattr(args, "json", False))
    # `--json` promises a machine-readable stdout, so the flag outranks
    # --color and the TTY auto-detection: no escape code may reach it.
    configure(False if as_json else cfg.color)
    plain = _plain_requested(args)
    if args.command == "run":
        task = args.task
        if task == "-":
            # Read before any front-end choice (and before the endpoint
            # check, which may interview the user on a TTY): both the line
            # renderer and the full-screen UI take the task as a string.
            task = _task_from_stdin()
            if task is None:
                return 2
        require_endpoint(cfg, interactive=not args.no_setup)
        if args.resume or args.cont:
            return _cmd_run_resume(
                cfg, task, resume=args.resume, continue_latest=args.cont
            )
        if screen_supported() and not plain:
            return _run_textual(cfg, task, "run", args)
        return _cmd_run(cfg, task)
    if args.command == "chat":
        require_endpoint(cfg, interactive=not args.no_setup)
        if screen_supported() and not plain:
            return _run_textual(cfg, None, "chat", args)
        return _chat_loop(
            cfg,
            resume=args.resume,
            continue_latest=args.cont,
            title=args.title,
        )
    if args.command == "tools":
        return _cmd_tools(cfg)
    if args.command == "sessions":
        return _cmd_sessions(cfg, args)
    if args.command == "models":
        return _cmd_models(cfg, cached_only=args.cached, as_json=args.json)
    if args.command == "runs":
        return _cmd_runs(cfg, args.limit, as_json=args.json)
    if args.command == "log":
        return _cmd_log(cfg, args.run_id, as_json=args.json)
    if args.command == "undo":
        return _cmd_undo(cfg, args)
    if args.command == "doctor":
        return _cmd_doctor()
    if args.command == "config":
        return _cmd_config(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
