"""Workspace instruction files (LITHE.md / AGENTS.md / CLAUDE.md, or
``--instructions PATH``) injected into the orchestrator's and every
subagent's system prompt — offline: temp workspaces, no model call."""

from __future__ import annotations

from pathlib import Path

import pytest
from lithe import AgentContext
from lithe.bundles.subagents import SubagentSpec

from lithe_cli.agent import (
    INSTRUCTION_FILES,
    INSTRUCTION_MAX_BYTES,
    SYSTEM_PROMPT_BASE,
    build_registry,
    build_host,
    build_system_prompt,
    environment_facts,
    instructions_block,
    instructions_source,
    load_instructions,
    register_subagents,
    subagent_prompt_builder,
)
from lithe_cli.config import Config

from conftest import make_config

PERSONA = "你是编码子代理。只做最小必要的修改。"
TRUNCATED = "\n（文件较长，已截断）"


def _ws(root, *files: str) -> Config:
    """A config whose workspace root holds the named instruction files,
    each saying which file it is (so the loaded text names its source)."""
    ws = root / "ws"
    ws.mkdir(parents=True)
    cfg = Config(store_dir=root / "store", workspace_dir=ws)
    for name in files:
        (ws / name).write_text(f"规则来自 {name}\n", encoding="utf-8")
    return cfg


def _spec() -> SubagentSpec:
    return SubagentSpec("coder", "编码员", "读写代码", ["read_file"], PERSONA)


def _ctx() -> AgentContext:
    return AgentContext(run_id="r", user_id="u")


# -- auto-discovery ---------------------------------------------------------

def test_auto_discover_order_lithe_beats_agents_beats_claude(tmp_path):
    assert INSTRUCTION_FILES == ("LITHE.md", "AGENTS.md", "CLAUDE.md")
    cfg = _ws(tmp_path, "CLAUDE.md", "AGENTS.md", "LITHE.md")
    assert instructions_source(cfg) == cfg.workspace_dir.resolve() / "LITHE.md"
    assert load_instructions(cfg) == ("规则来自 LITHE.md\n", "LITHE.md")
    cfg = _ws(tmp_path / "two", "CLAUDE.md", "AGENTS.md")
    assert load_instructions(cfg) == ("规则来自 AGENTS.md\n", "AGENTS.md")
    cfg = _ws(tmp_path / "one", "CLAUDE.md")
    assert load_instructions(cfg) == ("规则来自 CLAUDE.md\n", "CLAUDE.md")


def test_no_instruction_file_means_no_block(tmp_path):
    cfg = _ws(tmp_path)
    assert instructions_source(cfg) is None
    assert load_instructions(cfg) == (None, None)
    assert instructions_block(cfg) is None
    assert "项目约定" not in build_system_prompt(cfg)


def test_a_directory_named_like_an_instruction_file_is_not_a_source(tmp_path):
    cfg = _ws(tmp_path)
    (cfg.workspace_dir / "AGENTS.md").mkdir()
    assert load_instructions(cfg) == (None, None)


# -- explicit --instructions PATH -------------------------------------------

def test_explicit_relative_path_resolves_against_the_workspace_root(
        tmp_path, monkeypatch):
    cfg = _ws(tmp_path, "AGENTS.md")  # would win auto-discovery
    (cfg.workspace_dir / "docs").mkdir()
    (cfg.workspace_dir / "docs" / "RULES.md").write_text(
        "显式路径的规则\n", encoding="utf-8")
    cfg.instructions_path = Path("docs/RULES.md")
    # the process cwd is somewhere else entirely: the workspace root, not
    # the cwd, is the directory the CLI treats as "here"
    monkeypatch.chdir(tmp_path)
    assert instructions_source(cfg) == \
        cfg.workspace_dir.resolve() / "docs" / "RULES.md"
    assert load_instructions(cfg) == ("显式路径的规则\n", "RULES.md")


def test_explicit_absolute_path_may_live_outside_the_workspace(tmp_path):
    cfg = _ws(tmp_path, "AGENTS.md")
    outside = tmp_path / "elsewhere" / "RULES.md"
    outside.parent.mkdir()
    outside.write_text("工作区之外的规则\n", encoding="utf-8")
    cfg.instructions_path = outside
    assert instructions_source(cfg) == outside
    assert load_instructions(cfg) == ("工作区之外的规则\n", "RULES.md")


def test_explicit_missing_file_fails_loudly(tmp_path):
    """A typo'd --instructions path is a config error: running a whole
    session without the conventions the user believes are active is worse
    than stopping now — so there is no silent fallback to AGENTS.md."""
    cfg = _ws(tmp_path, "AGENTS.md")
    cfg.instructions_path = Path("nope/RULES.md")
    with pytest.raises(SystemExit) as e:
        load_instructions(cfg)
    message = str(e.value.code)
    assert "nope" in message and str(cfg.workspace_dir.resolve()) in message
    with pytest.raises(SystemExit):
        build_system_prompt(cfg)  # a run never starts with the file missing


def test_explicit_non_utf8_file_fails_but_an_auto_discovered_one_is_skipped(
        tmp_path):
    cfg = _ws(tmp_path)
    (cfg.workspace_dir / "AGENTS.md").write_bytes(b"rules \x80\x81\xfe")
    assert load_instructions(cfg) == (None, None)  # nobody asked for it
    cfg.instructions_path = Path("AGENTS.md")
    with pytest.raises(SystemExit) as e:
        load_instructions(cfg)
    assert "UTF-8" in str(e.value.code) and "AGENTS.md" in str(e.value.code)


# -- the flag ----------------------------------------------------------------

def test_no_instructions_flag_beats_every_file(tmp_path):
    cfg = _ws(tmp_path, "LITHE.md", "AGENTS.md")
    cfg.instructions_path = Path("LITHE.md")
    cfg.instructions = False
    assert instructions_source(cfg) is None
    assert load_instructions(cfg) == (None, None)
    prompt = build_system_prompt(cfg)
    assert "项目约定" not in prompt and "规则来自" not in prompt
    # everything else about the prompt stands
    assert SYSTEM_PROMPT_BASE in prompt and "宿主环境" in prompt
    assert "项目约定" not in subagent_prompt_builder(cfg)(_spec(), _ctx())


# -- size cap, encoding ------------------------------------------------------

def test_long_file_is_capped_with_a_truncation_note(tmp_path):
    cfg = _ws(tmp_path, "AGENTS.md")
    target = cfg.workspace_dir / "AGENTS.md"
    target.write_text("x" * (INSTRUCTION_MAX_BYTES + 500), encoding="utf-8")
    text, name = load_instructions(cfg)
    assert name == "AGENTS.md"
    assert text == "x" * INSTRUCTION_MAX_BYTES + TRUNCATED
    assert len(text.encode("utf-8")) <= \
        INSTRUCTION_MAX_BYTES + len(TRUNCATED.encode("utf-8"))
    # exactly at the cap is a whole file, not a truncated one
    target.write_text("y" * INSTRUCTION_MAX_BYTES, encoding="utf-8")
    assert load_instructions(cfg) == ("y" * INSTRUCTION_MAX_BYTES, "AGENTS.md")
    # a multi-byte character split at the byte cap is dropped whole rather
    # than mangled into a replacement character
    target.write_bytes("中".encode() * (INSTRUCTION_MAX_BYTES // 3 + 1))
    text, _ = load_instructions(cfg)
    assert text == "中" * (INSTRUCTION_MAX_BYTES // 3) + TRUNCATED


def test_utf8_bom_is_stripped(tmp_path):
    cfg = _ws(tmp_path)
    (cfg.workspace_dir / "CLAUDE.md").write_bytes("\ufeff规则\n".encode("utf-8"))
    text, name = load_instructions(cfg)
    assert text == "规则\n" and name == "CLAUDE.md"


def test_empty_file_carries_no_block(tmp_path):
    cfg = _ws(tmp_path)
    (cfg.workspace_dir / "AGENTS.md").write_text("  \n", encoding="utf-8")
    assert load_instructions(cfg) == (None, None)
    assert instructions_block(cfg) is None


# -- where the text lands ------------------------------------------------------

def test_block_sits_between_capabilities_and_environment_facts(tmp_path):
    cfg = _ws(tmp_path, "AGENTS.md")
    cfg.code = True
    prompt = build_system_prompt(cfg)
    header = ("项目约定（来自工作区根目录的 AGENTS.md；"
              "与用户本轮要求冲突时以用户为准）：\n规则来自 AGENTS.md")
    assert header in prompt
    assert (prompt.index("可以用 run_code") < prompt.index("项目约定")
            < prompt.index("宿主环境"))
    # the block's own trailing newline is rstripped, so the facts line
    # follows it directly and the prompt still ends with the facts
    assert "规则来自 AGENTS.md\n宿主环境" in prompt
    # the same prompt as without the file, plus the block before the facts
    cfg.instructions = False
    plain = build_system_prompt(cfg)
    cfg.instructions = True
    facts = environment_facts(cfg)
    assert prompt == plain[:-len(facts)] + header + "\n" + facts


def test_subagent_prompt_builder_prepends_facts_and_instructions(tmp_path):
    """Subagents never see the orchestrator's system prompt: without the
    conventions prepended, a coder delegate writes code that obeys its
    persona and nothing else while the orchestrator follows AGENTS.md."""
    cfg = _ws(tmp_path, "AGENTS.md")
    cfg.shell = True
    build = subagent_prompt_builder(cfg)
    prompt = build(_spec(), _ctx())
    facts = environment_facts(cfg)
    assert prompt.startswith(facts)
    assert "规则来自 AGENTS.md" in prompt
    assert prompt == f"{facts}\n\n{instructions_block(cfg)}\n\n{PERSONA}"

    bare_cfg = _ws(tmp_path / "bare")
    bare = subagent_prompt_builder(bare_cfg)(_spec(), _ctx())
    assert bare == f"{environment_facts(bare_cfg)}\n\n{PERSONA}"
    assert "项目约定" not in bare


def test_registered_subagents_receive_the_project_conventions(tmp_path):
    cfg = make_config(tmp_path, [])
    cfg.subagents = True
    cfg.workspace_dir.mkdir(parents=True)
    (cfg.workspace_dir / "AGENTS.md").write_text("约定：先写测试\n", encoding="utf-8")
    reg = build_registry(cfg)
    host = build_host(cfg, reg)
    engine = register_subagents(cfg, host, reg)
    prompt = engine.system_prompt(engine.roster.get("coder"), _ctx())
    assert prompt.startswith(environment_facts(cfg))
    assert "约定：先写测试" in prompt


def test_answer_language_follows_the_user():
    """The tool is used by non-Chinese speakers too: the base prompt no
    longer pins the answer to Chinese, it follows the user's language."""
    assert "最后用简洁中文汇报结果" not in SYSTEM_PROMPT_BASE
    assert ("汇报结果时保持简洁，使用与用户相同的语言"
            "（用户用中文就用中文，用英文就用英文）。") in SYSTEM_PROMPT_BASE
