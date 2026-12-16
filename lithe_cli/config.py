"""Configuration resolved from CLI flags, the environment, and a saved file.

Endpoint credentials follow the same convention as lithe's ``live_host``
example: ``LITHE_API_KEY`` / ``LITHE_BASE_URL`` / ``LITHE_MODEL``. There
is no default endpoint on purpose: the CLI refuses to run rather than
silently hitting some third-party URL. Resolution order is flag > env >
``$LITHE_HOME/config.json`` (written by the first-run wizard or
``lithe config``; mode 0600 since it holds the key). On an
interactive terminal a missing endpoint triggers the wizard instead of
the refusal — see :mod:`lithe_cli.setup`.

Capability flags (``--code`` is on only where bwrap really isolates it and
``--shell`` is off unless asked for; the analysis/ingress bundles below
default to ON and turn off with their ``--no-*`` flag or in-session
``/set``):

- ``--code``       ``run_code`` / ``run_file`` tools (bwrap when available,
                    passthrough otherwise); **on by default where bwrap
                    isolates the run, off where it would be a plain
                    subprocess with the user's authority** (see
                    :func:`code_default`); ``--code`` forces it on,
                    ``--no-code`` off;
- ``--shell``      native ``run_command`` (host permissions, not sandboxed,
                    not undoable); **off by default**;
- ``--download``   ``download_file`` (SSRF-guarded network fetch); on by
                    default, ``--no-download`` disables;
- ``--skills DIR`` a markdown skill library (``load_skill`` tool); defaults
                    to ``$LITHE_HOME/skills`` when that directory exists,
                    ``--skills ""`` disables it;
- ``--mcp SPEC``   external MCP servers (JSON array/object, or ``@file``);
                    env ``LITHE_MCP`` holds the same spec;
- ``--vision``     ``image_info`` + ``analyze_image`` (one vision call on
                    the main endpoint, memoized per file hash); on by
                    default, ``--no-vision`` disables;
- ``--document``   ``document_info`` + ``analyze_document`` (PDF/OOXML
                    reading on the main endpoint; the content-block dialect
                    comes from ``--document-format`` > the profile's
                    ``document_format`` field > the provider preset); on by
                    default, ``--no-document`` disables;
- ``--subagents``  delegate/delegate_parallel on the default roster; ON by
                    default — the roster reuses already-enabled tools only
                    (no new powers), so this is a spend selector, not a
                    security gate; ``--no-subagents`` disables.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .effort import cleaned

ENV_API_KEY = "LITHE_API_KEY"
ENV_BASE_URL = "LITHE_BASE_URL"
ENV_MODEL = "LITHE_MODEL"
ENV_HOME = "LITHE_HOME"
ENV_MCP = "LITHE_MCP"
ENV_PROFILE = "LITHE_PROFILE"
ENV_PROVIDER = "LITHE_PROVIDER"
ENV_TRANSPORT = "LITHE_TRANSPORT"
# Not endpoint config, but read next to it because both decide how a run
# starts: `1` forces the line-mode front-end on a TTY too (the `--plain`
# flag's env form), for launchers that cannot add flags.
ENV_PLAIN = "LITHE_PLAIN"

DEFAULT_USER = "cli"


@dataclass
class Config:
    """Everything one CLI invocation needs (endpoint, store, workspace)."""

    api_key: str | None = None
    base_url: str | None = None
    model: str | None = None
    # Which saved profile the endpoint came from (display / doctor / TUI);
    # None when the endpoint is env/flag-only or nothing is saved.
    profile: str | None = None
    # Optional vendor preset name (profile field "provider" or LITHE_PROVIDER):
    # fills base_url when unset and contributes LLMConfig defaults (transport,
    # extra_body, ...) under the user's explicit values. See lithe.bundles.providers.
    provider: str | None = None
    # Explicit document-block dialect for analyze_document:
    # --document-format flag > this field; the provider preset's
    # document_format fills in when neither is set (inside build_llm, so
    # in-session profile switches re-resolve it). None = not explicit.
    document_format: str | None = None
    # Capability bundles: the analysis/ingress ones default ON (--no-* to
    # disable); shell defaults OFF, and code — a direct `Config()` — does
    # too, while the CLI resolves it through code_default() (ON only where
    # bwrap isolates it) — see the module docstring for the per-flag
    # rationale.
    document: bool = True
    # Subagent delegation (kernel bundles.subagents): grants delegate /
    # delegate_parallel on the CLI's default roster. ON by default — the
    # roster only carries already-registered tools (delegation adds no new
    # powers; workers inherit the same sandbox, guards and budgets), so the
    # knob is a token-spend selector, not a security gate. --no-subagents
    # (or /set subagents off) opts out.
    subagents: bool = True
    # Run budgets (kernel AgentHost): the run ends with status
    # "budget_exceeded" once cumulative cost / tokens cross the cap. None
    # disables the cap.
    max_cost: float | None = None
    max_total_tokens: int | None = None
    # Sampling knobs forwarded to LLMConfig (None = endpoint default).
    temperature: float | None = None
    # Per-call output cap (LLMConfig.max_tokens); the run-level budget is
    # max_total_tokens above — different things despite similar names.
    max_tokens: int | None = None
    # Vendor request fields / headers (LLMConfig passthrough). Usually
    # contributed by a provider preset; a profile can carry its own for
    # gateways no preset knows.
    extra_body: dict | None = None
    default_headers: dict | None = None
    # Per-1M-token price table (LLMConfig.pricing): computes call cost on
    # endpoints that report no usage.cost, which is what makes max_cost
    # actually enforceable there. {"prompt": float, "completion": float,
    # "cached_prompt": float?}
    pricing: dict | None = None
    store_dir: Path = field(default_factory=lambda: default_store_dir())
    workspace_dir: Path = field(default_factory=lambda: Path.cwd())
    user_id: str = DEFAULT_USER
    stream: bool = False
    max_steps: int = 35
    context_window: int | None = None
    timeout: float = 180.0
    attempts: int = 2
    # Retry backoff bases (LLMConfig.sleep_429 / sleep_err): an immediate
    # duplicate request — the sleeps' 0.0 default — loses to the same
    # rate-limit that just refused the first one, burning the retry budget
    # of a transiently throttled gateway in milliseconds. Nonzero defaults
    # give the one automatic retry a real chance; a Retry-After header (when
    # the gateway sends one) always wins over the base.
    sleep_429: float = 2.0
    sleep_err: float = 1.0
    download: bool = True
    verbose: bool = False
    code: bool = False
    shell: bool = False
    skills_dir: Path | None = None
    mcp_spec: str | None = None
    mcp_servers: list = field(default_factory=list)
    # Workspace instruction file, injected into the system prompt: the
    # first of LITHE.md / AGENTS.md / CLAUDE.md at the workspace root unless
    # ``instructions_path`` names one; ``instructions`` False disables the
    # whole thing (``--no-instructions``). See agent.load_instructions.
    instructions: bool = True
    instructions_path: Path | None = None
    vision: bool = True
    color: bool | None = None
    # Keys fixed by flag/env this invocation: in-session profile switching
    # must not clobber them (CI pinning LITHE_MODEL stays pinned).
    pinned_keys: frozenset = frozenset()
    # Wire frontend: "chat" / "responses" / "messages", a vendor frontend's
    # name, or a custom LLMTransport instance (the injection point for
    # offline tests). A name is the host's explicit choice over the provider
    # preset's (--transport > LITHE_TRANSPORT > the profile field) — for an
    # endpoint that speaks another protocol than its preset assumes. None,
    # the default, leaves the choice to the preset, else to the kernel.
    transport: Any = None
    # Reasoning intensity, passed to the kernel's reasoning_effort — which
    # values the current model accepts is the endpoint's call. None sends
    # nothing. "off" is the user not asking the model to think: said in the
    # model's own spelling where its platform entry knows one (see
    # agent.build_llm), and otherwise nothing is sent. What the current
    # model may be asked for is lithe_cli.effort's to say.
    reasoning_effort: str | None = None

    @property
    def custom_transport(self) -> bool:
        """A transport *instance* stands in for the wire: no profile switch
        replaces it, and no endpoint is needed under it."""
        return self.transport is not None and not isinstance(self.transport, str)

    @property
    def has_endpoint(self) -> bool:
        if self.custom_transport:
            return True  # scripted/custom transport needs no endpoint
        return bool(self.api_key and self.base_url and self.model)


def lithe_home() -> Path:
    return Path(os.environ.get(ENV_HOME, "~/.lithe")).expanduser()


def default_store_dir() -> Path:
    return lithe_home() / "runs"


def default_skills_dir() -> Path:
    return lithe_home() / "skills"


def code_default() -> bool:
    """``run_code`` when nothing asked either way: ON only where bwrap would
    isolate it. Elsewhere the runner is a plain subprocess with the user's
    authority (``lithe.bundles.sandbox``), which stays opt-in — ``--code``
    or ``/set code on`` — so a fresh install never hands the model
    unsandboxed code execution over a workspace it was merely asked to read.
    That is also the verification loop's price on such hosts: tests, lint
    and type checks need an execution surface, so a coding session there
    wants ``--code`` (or ``--shell``) by choice."""
    return shutil.which("bwrap") is not None


def load_mcp_spec(raw: str) -> list:
    """Parse an MCP spec (raw JSON or ``@file``) into server configs.

    Raises SystemExit with a friendly message on a bad spec — config errors
    should stop the CLI before any run starts.
    """
    from lithe.bundles.mcp import parse_servers

    text = raw
    if raw.startswith("@"):
        path = Path(raw[1:]).expanduser()
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SystemExit(f"读取 MCP 配置文件失败：{path}（{exc}）") from exc
    try:
        return parse_servers(text)
    except (ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(
            f"MCP 配置解析失败：{exc}\n"
            "spec 应为 JSON 数组（stdio: command/env，http: url/headers），"
            '例如：--mcp \'[{"name":"fs","command":["npx","-y",'
            '"@modelcontextprotocol/server-filesystem","."]}]\''
        ) from exc


_ENDPOINT_KEYS = ("api_key", "base_url", "model")


def config_file() -> Path:
    """Where the wizard-saved profiles live (see :mod:`lithe_cli.profiles`)."""
    return lithe_home() / "config.json"


def load_saved_endpoint() -> dict:
    """Read the active profile's endpoint fields; {} if none.

    A corrupt file is treated as absent — a bad edit should cost the user
    one re-prompt, not a broken CLI.
    """
    from .profiles import ProfileStore

    endpoint = ProfileStore().endpoint()
    keys = (*_ENDPOINT_KEYS, "provider", "transport", "document_format")
    return {k: endpoint[k] for k in keys if endpoint.get(k)}


def _restrict_to_owner(path: Path, directory: bool = False) -> None:
    if os.name != "nt":
        try:
            path.chmod(0o700 if directory else 0o600)
        except OSError:
            pass
        return
    icacls = shutil.which("icacls")
    if not icacls:
        raise OSError("icacls is required to protect the saved API key on Windows")
    account = os.environ.get("USERDOMAIN")
    username = os.environ.get("USERNAME")
    owner = f"{account}\\{username}" if account and username else username
    if not owner:
        raise OSError("unable to determine current Windows account for API key ACL")
    permissions = f"{owner}:(OI)(CI)(F)" if directory else f"{owner}:(F)"
    try:
        reset = subprocess.run(
            [icacls, str(path), "/reset"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
        if reset.returncode:
            raise OSError(f"failed to reset access to {path}")
        result = subprocess.run(
            [icacls, str(path), "/inheritance:r", "/grant:r", permissions],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(f"failed to restrict access to {path}") from exc
    if result.returncode:
        raise OSError(f"failed to restrict access to {path}")


def save_endpoint(
    api_key: str,
    base_url: str,
    model: str,
    provider: str | None = None,
    name: str | None = None,
) -> Path:
    """Write the endpoint into a profile (creating ``default`` when no
    profile exists), preserving every other saved profile. *name* picks
    the profile (default: the active one); *provider* records the vendor
    preset the profile belongs to."""
    from .profiles import DEFAULT_PROFILE, ProfileStore

    store = ProfileStore()
    profile = name or store.active_name() or DEFAULT_PROFILE
    return store.upsert(profile, base_url, api_key, model, provider=provider)


def _flag_api_key(args: Any) -> str | None:
    """The key pinned by flags: ``--api-key`` > ``--api-key-file PATH`` >
    ``--api-key-env NAME``; None when no flag pins one.

    argv is visible in process listings and shell history; the file and
    env-name forms keep the secret out of both while still pinning it for
    this invocation. A file that cannot be read, or a variable that is not
    set, is a typo — it fails loudly instead of falling back to the saved
    profile's key.
    """
    direct: str | None = getattr(args, "api_key", None)
    if direct:
        return direct
    path = getattr(args, "api_key_file", None)
    if path:
        try:
            key = Path(path).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"无法读取 --api-key-file {path}：{exc}") from None
        if not key:
            raise SystemExit(f"--api-key-file {path} 是空文件。")
        return key
    var = getattr(args, "api_key_env", None)
    if var:
        key = os.environ.get(var, "").strip()
        if not key:
            raise SystemExit(
                f"--api-key-env 指向的环境变量 {var} 未设置或为空。")
        return key
    return None


def load_config(args: Any) -> Config:
    """Merge parsed argparse flags over environment defaults."""

    def g(name: str, default):
        return getattr(args, name, default)

    flag_key = _flag_api_key(args)
    store_dir = (
        Path(g("store", None)).expanduser() if g("store", None) else default_store_dir()
    )
    workspace_dir = (
        Path(g("workspace", None)).expanduser() if g("workspace", None) else Path.cwd()
    )
    skills = g("skills", None)
    if skills is not None and skills.strip():
        skills_dir: Path | None = Path(skills).expanduser()
    elif skills is not None:  # explicit "" → disabled
        skills_dir = None
    else:  # auto: $LITHE_HOME/skills when it exists
        cand = default_skills_dir()
        skills_dir = cand if cand.is_dir() else None

    mcp_raw = g("mcp", None) or os.environ.get(ENV_MCP)
    # Endpoint layer: flag > env > selected profile's fields, per key.
    # --profile / LITHE_PROFILE pick the profile (unknown name → hard exit).
    from .profiles import ProfileStore

    selected = g("profile", None) or os.environ.get(ENV_PROFILE)
    store = ProfileStore()
    saved = store.endpoint(selected) if (selected or store.names()) else {}
    active = store.active_name(selected) if selected else store.active_name()
    pinned = frozenset(
        k
        for k, flag, env in (
            ("api_key", flag_key, ENV_API_KEY),
            ("base_url", g("base_url", None), ENV_BASE_URL),
            ("model", g("model", None), ENV_MODEL),
            # LITHE_PROVIDER / --provider pin the vendor preset for this
            # invocation: in-session profile switching must not swap it out
            # from under a CI-pinned dialect.
            ("provider", g("provider", None), ENV_PROVIDER),
            ("transport", g("transport", None), ENV_TRANSPORT),
        )
        if flag or os.environ.get(env)
    )
    # Vendor preset (--provider flag > LITHE_PROVIDER > profile field,
    # matching the other endpoint pins): fills base_url when nothing
    # explicit set it — the preset's whole point — while every explicit
    # value stays untouched. An unknown name is a config typo: die
    # loudly like an unknown --profile, listing options.
    provider = (g("provider", None) or os.environ.get(ENV_PROVIDER)
                or saved.get("provider"))
    base_url = (
        g("base_url", None) or os.environ.get(ENV_BASE_URL)
        or saved.get("base_url")
    )
    if provider and not base_url:
        try:
            from lithe.bundles.providers import get_preset

            base_url = get_preset(provider).get("base_url")
        except ValueError as exc:
            # get_preset's message already lists the known providers.
            raise SystemExit(
                f"{exc}。可手写 base_url，或从上述 preset 中选择。"
            ) from exc
        if not base_url:
            raise SystemExit(
                f"provider {provider!r} 的 preset 未提供 base_url；"
                f"请在档案中手写 base_url。"
            )
    # Wire frontend (--transport flag > LITHE_TRANSPORT > profile field):
    # None leaves it to the provider preset, else to the kernel's default.
    # A name the kernel does not know is a typo: die loudly as an unknown
    # --provider does, naming every frontend there is.
    transport = (g("transport", None) or os.environ.get(ENV_TRANSPORT)
                 or saved.get("transport"))
    if transport is not None:
        transport = str(transport).strip()
        if not transport:
            transport = None
        else:
            from lithe.transports import make_transport

            try:
                make_transport(transport)
            except ValueError as exc:
                # make_transport's message already lists the accepted names.
                raise SystemExit(
                    f"{exc}。请修正 --transport / LITHE_TRANSPORT，"
                    f"或档案里的 transport 字段。"
                ) from exc
    # Reasoning effort: flag > saved profile field. "off" is kept as the
    # level it is — not asking the model to think — and build_llm says it
    # in the model's own spelling, or sends nothing. An unset word
    # ("default") is nothing set. An in-session /reasoning overrides both.
    effort = g("reasoning_effort", None) or saved.get("reasoning_effort")
    # Document dialect for analyze_document: flag > profile field. The
    # provider preset's default fills in inside build_llm (apply_preset
    # skips the None override), so in-session profile switches re-resolve.
    document_format = g("document_format", None) or saved.get("document_format")
    # run_code: the flag decides when given (--code / --no-code); otherwise
    # the host does (on only where bwrap isolates it).
    code = g("code", None)
    code = code_default() if code is None else bool(code)
    return Config(
        api_key=(flag_key or os.environ.get(ENV_API_KEY) or saved.get("api_key")),
        base_url=base_url,
        model=(g("model", None) or os.environ.get(ENV_MODEL) or saved.get("model")),
        profile=active,
        provider=provider,
        transport=transport,
        document_format=(document_format.strip()
                         if isinstance(document_format, str)
                         and document_format.strip() else None),
        document=g("document", True),
        subagents=g("subagents", True),
        max_cost=g("max_cost", None),
        max_total_tokens=g("max_total_tokens", None),
        temperature=(
            g("temperature", None) if g("temperature", None) is not None
            else saved.get("temperature")),
        max_tokens=(
            g("max_tokens", None) if g("max_tokens", None) is not None
            else saved.get("max_tokens")),
        extra_body=saved.get("extra_body"),
        default_headers=saved.get("default_headers"),
        pricing=saved.get("pricing"),
        reasoning_effort=cleaned(effort) if isinstance(effort, str) else None,
        store_dir=store_dir,
        workspace_dir=workspace_dir,
        user_id=g("user", None) or DEFAULT_USER,
        stream=g("stream", False),
        max_steps=g("max_steps", 35),
        context_window=g("context_window", None) or saved.get("context_window"),
        timeout=g("timeout", 180.0),
        attempts=g("attempts", 2),
        sleep_429=g("sleep_429", 2.0),
        sleep_err=g("sleep_err", 1.0),
        download=g("download", True),
        verbose=g("verbose", False),
        code=code,
        shell=g("shell", False),
        skills_dir=skills_dir,
        mcp_spec=mcp_raw,
        mcp_servers=load_mcp_spec(mcp_raw) if mcp_raw else [],
        instructions=g("instructions", True),
        instructions_path=(Path(g("instructions_path", None)).expanduser()
                           if g("instructions_path", None) else None),
        vision=g("vision", True),
        color=(True if g("color", False) else False if g("no_color", False) else None),
        pinned_keys=pinned,
    )


def require_endpoint(cfg: Config, interactive: bool = False) -> None:
    """Ensure an endpoint, launching the first-run wizard when it helps.

    ``interactive`` asks for the wizard; it still only runs on a TTY (both
    ends), so pipes, captures and CI keep the plain SystemExit.
    """
    if cfg.has_endpoint:
        return
    if interactive:
        from .setup import run_setup_wizard, stdin_is_interactive

        if stdin_is_interactive():
            saved = run_setup_wizard() or {}
            cfg.api_key = cfg.api_key or saved.get("api_key")
            cfg.base_url = cfg.base_url or saved.get("base_url")
            cfg.model = cfg.model or saved.get("model")
            # a wizard-configured provider takes effect this process: the
            # right transport/auth, not a chat-completions default until
            # the next invocation reads the profile back.
            cfg.provider = cfg.provider or saved.get("provider")
            if cfg.has_endpoint:
                return
    raise SystemExit(
        "缺少模型端点配置。两种方式任选：\n"
        "  1) 交互式（推荐）：运行 lithe config，按提示输入后保存到\n"
        f"     {config_file()}\n"
        "     可保存多个档案（provider），用 lithe config --use 切换。\n"
        "  2) 环境变量（或对应flag）：\n"
        f"     export {ENV_API_KEY}=sk-...\n"
        f"     export {ENV_BASE_URL}=https://your-endpoint/api/v1\n"
        f"     export {ENV_MODEL}=your-model\n"
        "本 CLI 不内置任何默认端点。"
    )
