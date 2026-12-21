"""The reasoning-effort control: what /reasoning offers the current model.

On a kernel with one-layer effort tables (lithe 0.4.4) the offer follows
the model's entry on its platform; before it, and wherever nothing says
what a model takes, the fixed list stands in. Offline throughout: the
kernel's own preset tables are the data, and no endpoint is asked.
"""

from __future__ import annotations

import asyncio

import pytest

from lithe_cli.config import Config
from lithe_cli.effort import effort_offer, listing, resolve_level
from lithe_cli.workbench import Workbench

from conftest import has_effort_tables, scripted_transport


needs_tables = pytest.mark.skipif(
    not has_effort_tables(), reason="needs a kernel with one-layer effort tables")

FIXED = ("off", "minimal", "low", "medium", "high")


def _wb(tmp_path, provider=None, model=None, **kw) -> Workbench:
    cfg = Config(store_dir=tmp_path / "store", workspace_dir=tmp_path / "ws",
                 transport=scripted_transport([{"content": "好。"}]),
                 provider=provider, model=model, **kw)
    return Workbench(cfg)


def _notices(wb: Workbench, task="你好") -> list[str]:
    seen: list[dict] = []
    wb.subscribe(lambda _cid, ev: seen.append(ev))
    wb.open()
    asyncio.run(wb.run_turn(task))
    return [ev["text"] for ev in seen
            if ev.get("type") == "command_output" and ev.get("style") == "warn"]


# --- the offer ------------------------------------------------------------------


@needs_tables
def test_offer_follows_the_model_s_entry_on_its_platform():
    offer = effort_offer(Config(provider="opencode_go", model="gpt-5.6-luna"))
    assert offer.per_model
    assert offer.offered == ("off", "low", "medium", "high")
    assert offer.blocked == () and offer.silent == ()
    off = offer.find("off")
    assert off is not None and off.word == "none"
    assert off.note == "关闭思考，发 none", "off 在这个平台上的写法跟着档位"
    assert offer.find("OFF").tier == "off", "档位词不分大小写"
    assert offer.find("minimal") is None, "条目没写的档位不在表里"


@needs_tables
def test_offer_is_ordered_by_intensity_and_names_every_extra_tier():
    """内核给的是按字母排的；控制项按强度排，平台多出的档位也在。"""
    offer = effort_offer(Config(provider="opencode_go", model="qwen3.8-flash"))
    assert offer.offered == ("off", "low", "medium", "high", "xhigh", "max")


@needs_tables
def test_offer_marks_the_off_a_model_cannot_be_switched_off_by():
    offer = effort_offer(Config(provider="opencode_go", model="glm-5.4"))
    assert offer.offered == ("low", "medium", "high")
    assert [level.tier for level in offer.blocked] == ["off"]
    assert offer.blocked[0].note == "这个模型关不掉思考"
    assert offer.find("off").blocked


@needs_tables
def test_offer_carries_the_platform_s_own_word_for_a_tier():
    """Kimi K3 没有 medium，medium 要的是 high；百炼的 qwen-plus 只认开关，各档相同。"""
    kimi = effort_offer(Config(provider="moonshot_cn", model="kimi-k3"))
    medium = kimi.find("medium")
    assert medium.word == "high" and "按 high 发" in medium.note
    assert kimi.find("low").word is None and kimi.find("low").note == ""
    assert kimi.find("off").word == "none"
    qwen = effort_offer(Config(provider="dashscope_beijing", model="qwen-plus"))
    assert qwen.offered == ("off", "minimal", "low", "medium", "high", "xhigh", "max")
    assert "不分档" in qwen.find("high").note
    assert qwen.find("off").word is None and "不发字段" in qwen.find("off").note


@needs_tables
def test_offer_names_the_tiers_whose_cell_sends_nothing_as_silent():
    offer = effort_offer(Config(provider="moonshot_cn", model="kimi-k2.6"))
    assert offer.offered == ("off",)
    assert offer.silent == ("low", "medium", "high")
    assert offer.blocked == ()


@needs_tables
def test_offer_answers_for_a_family_the_kernel_rules_on_without_a_table():
    offer = effort_offer(Config(provider="anthropic", model="claude-sonnet-4-6"))
    assert offer.per_model and offer.family_rule
    assert offer.offered == ("off", "low", "medium", "high", "xhigh", "max")
    assert offer.find("medium").word is None


@needs_tables
def test_offer_follows_a_preset_the_host_registered():
    """lithe 0.4.6 的 register_preset：宿主自己的端点注册进内核之后，读法与内置预设相同。"""
    import lithe.bundles.providers as providers

    register = getattr(providers, "register_preset", None)
    if register is None:
        pytest.skip("needs a kernel with register_preset (lithe 0.4.6)")
    register("cli_test_relay", {
        "transport": "responses",
        "models": {
            "m": {"effort": {
                "knob": "reasoning_effort", "off": "never",
                "low": "low", "medium": "high", "high": "high"}},
            # a bare switch: off is enable_thinking: false, and the levels
            # all ask the same thing
            "sw": {"effort": {
                "knob": "enable_thinking", "off": False,
                "low": True, "medium": True, "high": True}},
        },
    })
    try:
        offer = effort_offer(Config(provider="cli_test_relay", model="m"))
        assert offer.per_model and not offer.family_rule
        assert offer.offered == ("low", "medium", "high")
        assert offer.find("medium").word == "high"
        assert offer.find("off").blocked
        offer = effort_offer(Config(provider="cli_test_relay", model="sw"))
        assert offer.offered == ("off", "low", "medium", "high")
        assert offer.find("off").note == "关闭思考"
        assert offer.find("low").note == "只开启思考，不分档"
    finally:
        providers.PRESETS.pop("cli_test_relay", None)


@needs_tables
def test_offer_takes_the_provider_in_any_case():
    offer = effort_offer(Config(provider="OpenCode_Go", model="gpt-5.6-luna"))
    assert offer.per_model and offer.find("off").word == "none"


def test_offer_falls_back_to_the_fixed_list_where_nothing_says():
    for cfg in (Config(), Config(model="glm-4.6"), Config(provider="zai"),
                Config(provider="zai", model="glm-4v-flash"),  # an id no entry names
                Config(provider="no-such-provider", model="m")):
        offer = effort_offer(cfg)
        assert not offer.per_model and offer.offered == FIXED
        assert offer.blocked == () and offer.silent == ()
        assert offer.find("off").word is None


# --- a typed level --------------------------------------------------------------


def test_resolve_level_clears_the_knob_on_an_unset_word():
    for word in ("default", "默认", "AUTO", " unset "):
        assert resolve_level(Config(reasoning_effort="high"), word).value is None


def test_resolve_level_passes_words_through_verbatim_on_the_fixed_list():
    cfg = Config(model="glm-4.6")
    choice = resolve_level(cfg, "xhigh")
    assert (choice.value, choice.notes, choice.error) == ("xhigh", (), "")
    assert resolve_level(cfg, "none").value == "none"
    assert resolve_level(cfg, "High").value == "high", "档位词是内核的小写词"


@needs_tables
def test_resolve_level_takes_a_tier_in_the_model_s_own_spelling():
    cfg = Config(provider="opencode_go", model="gpt-5.6-luna")
    choice = resolve_level(cfg, "Off")
    assert choice.value == "off" and choice.notes == ("关闭思考，发 none",)
    choice = resolve_level(cfg, "high")
    assert (choice.value, choice.notes) == ("high", ())


@needs_tables
def test_resolve_level_refuses_what_the_model_cannot_be_asked_for():
    cfg = Config(provider="opencode_go", model="glm-5.4", reasoning_effort="high")
    choice = resolve_level(cfg, "off")
    assert choice.error and "关不掉思考" in choice.error
    assert "low、medium、high" in choice.error
    assert choice.value == "high", "拒绝时原值不动"
    choice = resolve_level(Config(provider="moonshot_cn", model="kimi-k2.6"), "high")
    assert choice.error and "什么都不发" in choice.error


@needs_tables
def test_resolve_level_sends_a_word_off_the_table_as_given_and_says_so():
    choice = resolve_level(Config(provider="opencode_go", model="gpt-5.6-luna"),
                           "minimal")
    assert choice.value == "minimal"
    assert choice.notes and "按原样发送" in choice.notes[0]


# --- the listing ----------------------------------------------------------------


def test_listing_numbers_the_choices_with_zero_for_the_cleared_knob():
    cfg = Config(reasoning_effort="low")
    rows = listing(cfg)
    text = "\n".join(t for _, t in rows)
    assert rows[0][1] == "当前推理强度：low"
    assert " 0. 默认" in text and " 1. off" in text and " ● 3. low" in text
    assert "通用列表" in text and "/reasoning 级别" in text


@needs_tables
def test_listing_shows_the_blocked_tier_under_the_offered_ones():
    text = "\n".join(t for _, t in listing(Config(provider="opencode_go", model="glm-5.4")))
    assert " 1. low" in text and " 3. high" in text and " 4." not in text
    assert "✗ off" in text and "关不掉思考" in text
    assert "来自 glm-5.4 在 opencode_go 的条目" in text


@needs_tables
def test_listing_says_when_the_stored_level_cannot_take():
    rows = listing(Config(provider="opencode_go", model="glm-5.4", reasoning_effort="off"))
    assert rows[0] == ("dim", "当前推理强度：off（关闭思考）")
    assert rows[1][0] == "warn" and "关不掉思考" in rows[1][1]
    assert "✗ off  这个模型关不掉思考（当前设置）" in "".join(t for _c, t in rows)
    text = "\n".join(t for _c, t in listing(Config(provider="moonshot_cn", model="kimi-k2.6")))
    assert "low、medium、high 这几档什么都不发，不列" in text
    text = "\n".join(t for _c, t in listing(
        Config(provider="anthropic", model="claude-sonnet-4-6")))
    assert "档位来自 anthropic 的预设对它这一族的规则" in text


# --- through the workbench ------------------------------------------------------


@needs_tables
def test_reasoning_sets_the_model_s_tiers_by_name_and_number(tmp_path):
    wb = _wb(tmp_path, "opencode_go", "gpt-5.6-luna")
    r = wb.dispatch("/reasoning 1")
    assert wb.cfg.reasoning_effort == "off"
    assert any("发 none" in t for _c, t in r.messages), "off 在这个平台上发的是 none"
    wb.dispatch("/reasoning 4")
    assert wb.cfg.reasoning_effort == "high"
    assert wb.dispatch("/reasoning 5").messages[0][0] == "err"
    r = wb.dispatch("/reasoning 0")
    assert wb.cfg.reasoning_effort is None
    assert "→ 默认" in r.messages[0][1]


@needs_tables
def test_reasoning_refuses_the_off_a_model_cannot_be_switched_off_by(tmp_path):
    wb = _wb(tmp_path, "opencode_go", "glm-5.4", reasoning_effort="high")
    r = wb.dispatch("/reasoning off")
    assert r.messages[0][0] == "err" and "关不掉思考" in r.messages[0][1]
    assert wb.cfg.reasoning_effort == "high"
    r = wb.dispatch("/reasoning default")
    assert wb.cfg.reasoning_effort is None and r.messages[0][0] == "ok"


@needs_tables
def test_chosen_tier_reaches_the_config_in_the_model_s_spelling(tmp_path):
    from lithe_cli.agent import build_llm

    wb = _wb(tmp_path, "opencode_go", "gpt-5.6-luna")
    wb.dispatch("/reasoning off")
    assert build_llm(wb.cfg).reasoning_effort == "none"
    wb.dispatch("/reasoning default")
    assert build_llm(wb.cfg).reasoning_effort is None


@needs_tables
def test_set_usage_and_listing_speak_of_the_model_s_tiers(tmp_path):
    wb = _wb(tmp_path, "opencode_go", "gpt-5.6-luna")
    r = wb.dispatch("/set reasoning-effort")
    assert "default、off、low、medium、high" in r.messages[0][1]
    assert "当前 默认" in r.messages[0][1]
    text = "".join(t for _c, t in wb.dispatch("/set").messages)
    assert "reasoning-effort 默认" in text, "没设置不再是 off"
    wb.dispatch("/set reasoning-effort high")
    text = "".join(t for _c, t in wb.dispatch("/set").messages)
    assert "reasoning-effort high" in text


@needs_tables
def test_reasoning_default_save_clears_the_profile_field(tmp_path, monkeypatch):
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    wb = _wb(tmp_path, "opencode_go", "gpt-5.6-luna")
    wb.profiles.upsert("go", "", "sk", "gpt-5.6-luna", provider="opencode_go")
    wb.cfg.profile = "go"
    wb.dispatch("/reasoning off --save")
    assert wb.profiles.endpoint("go")["reasoning_effort"] == "off"
    r = wb.dispatch("/reasoning default --save")
    assert "reasoning_effort" not in wb.profiles.endpoint("go")
    assert wb.cfg.reasoning_effort is None
    assert any("已存为档案 go 默认" in t for c, t in r.messages if c == "ok")


@needs_tables
def test_a_level_the_model_cannot_take_is_said_at_the_turn_s_start(tmp_path, monkeypatch):
    """档位设过之后模型还能换：换成关不掉思考的模型，off 发不出去，内核照旧什么都不发。
    要在轮次开始时说出来，而不是让模型按默认思考、设置里却写着 off。"""
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    notices = _notices(_wb(tmp_path, "opencode_go", "glm-5.4", reasoning_effort="off"))
    assert len(notices) == 1 and "关不掉思考" in notices[0]
    assert "可要：low、medium、high" in notices[0]
    notices = _notices(_wb(tmp_path, "moonshot_cn", "kimi-k2.6", reasoning_effort="high"))
    assert len(notices) == 1 and "什么都不发" in notices[0]


@needs_tables
def test_nothing_is_said_when_the_model_takes_the_level(tmp_path, monkeypatch):
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    assert _notices(_wb(tmp_path, "opencode_go", "gpt-5.6-luna", reasoning_effort="off")) == []
    assert _notices(_wb(tmp_path, "opencode_go", "glm-5.4", reasoning_effort="high")) == []


def test_nothing_is_said_on_the_fixed_list(tmp_path, monkeypatch):
    """预设里没有条目的模型照旧：off 什么都不发，也没有可对照的表，不出声。"""
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    assert _notices(_wb(tmp_path, "zai", "glm-4.6", reasoning_effort="off")) == []


def test_an_unset_word_on_the_flag_clears_a_saved_level(tmp_path, monkeypatch):
    """``--reasoning-effort default`` 盖过档案里存的档位，等于没设置——和会话里的
    ``/reasoning default`` 是同一个意思。"""
    from types import SimpleNamespace

    from lithe_cli.config import load_config
    from lithe_cli.profiles import ProfileStore

    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    for var in ("LITHE_API_KEY", "LITHE_BASE_URL", "LITHE_MODEL",
                "LITHE_PROFILE", "LITHE_PROVIDER", "LITHE_TRANSPORT"):
        monkeypatch.delenv(var, raising=False)
    store = ProfileStore()
    store.upsert("zai", "", "sk", "glm-4.6", provider="zai")
    store.set_reasoning_effort("zai", "high")
    assert load_config(SimpleNamespace(profile=None)).reasoning_effort == "high"
    args = SimpleNamespace(profile=None, reasoning_effort="default")
    assert load_config(args).reasoning_effort is None
    args.reasoning_effort = "off"
    assert load_config(args).reasoning_effort == "off"
