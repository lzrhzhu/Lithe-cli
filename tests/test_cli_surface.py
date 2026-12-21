"""CLI surface: protocol-aware `models`, `run -` / `run --resume`, `--plain`,
`--json` and the `run` exit codes — all offline (scripted transport, temp
dirs, a fake urlopen)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from urllib.error import HTTPError, URLError

import pytest

from lithe_cli.config import Config
from lithe_cli.profiles import ProfileStore
from lithe_cli.ui import exit_code_for
from lithe_cli.workbench import Workbench

from conftest import _tc, make_config

WRITE_THEN_ANSWER = [
    {"tool_calls": [_tc("write_file", {"path": "a.txt", "content": "hi"}, "c1")]},
    {"content": "已写入 a.txt。"},
]
RUN_FIELDS = {
    "run_id", "status", "steps", "cost", "model", "task", "created_at",
    "finished_at", "conversation_id", "error", "duration_s",
}
ENV_KEYS = ("LITHE_API_KEY", "LITHE_BASE_URL", "LITHE_MODEL", "LITHE_PROFILE",
            "LITHE_PROVIDER", "LITHE_PLAIN")
MODELS_URL = "https://z.example/api/models"


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _http_error(code, msg="err"):
    """An HTTPError as urllib raises it. The BytesIO body matters on 3.10,
    where an fp-less HTTPError answers every attribute lookup with KeyError."""
    return HTTPError(MODELS_URL, code, msg, {}, io.BytesIO())


def _refused_redirect():
    import lithe_cli.profiles as profiles

    # _CredentialGuard's own shape: the refusal text travels in ``reason``
    return HTTPError(MODELS_URL, 302, f"{profiles.REDIRECT_REFUSED} (evil.example)",
                     {}, io.BytesIO())


class _Resp:
    """A canned urlopen response (the context-manager protocol)."""

    def __init__(self, payload=None, raw=None):
        self.raw = raw if raw is not None else json.dumps(payload).encode()

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Stdin:
    def __init__(self, text="", tty=False):
        self._text, self._tty = text, tty

    def isatty(self):
        return self._tty

    def read(self):
        return self._text


class _BadStdin:
    def isatty(self):
        return False

    def read(self):
        raise UnicodeDecodeError("utf-8", b"\xe5", 0, 1,
                                 "invalid continuation byte")


class _Recorder:
    """Scripted transport that also records every call's messages."""

    def __init__(self, responses):
        self.it = iter(responses)
        self.calls: list[dict] = []

    async def complete(self, client, **kw):
        self.calls.append(kw)
        r = next(self.it)
        return {"content": r.get("content", ""),
                "tool_calls": r.get("tool_calls", []),
                "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                          "total_tokens": 120}}


class _Forever:
    """A model that never stops calling tools (drives max_steps)."""

    async def complete(self, client, **kw):
        return {"content": "",
                "tool_calls": [_tc("read_file", {"path": "a.txt"}, "c9")],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                          "total_tokens": 15}}


class _Empty:
    """A model that answers nothing at all (drives empty_response)."""

    async def complete(self, client, **kw):
        return {"content": "", "tool_calls": [], "usage": {}}


def _hermetic(tmp_path, monkeypatch):
    """Profiles under tmp_path; no endpoint env leaking in from the shell."""
    monkeypatch.setenv("LITHE_HOME", str(tmp_path))
    for var in ENV_KEYS:
        monkeypatch.delenv(var, raising=False)


def _raising(error):
    """A urlopen stand-in that raises *error*."""
    def fake(req, timeout=10.0):
        raise error
    return fake


def _replying(payload=None, raw=None):
    """A urlopen stand-in that answers a canned body."""
    resp = _Resp(payload, raw)
    return lambda req, timeout=10.0: resp


def _fake_urlopen(monkeypatch, response=None, error=None):
    """Replace profiles.urlopen; returns what the request carried."""
    import lithe_cli.profiles as profiles

    seen = {}

    def fake(req, timeout=10.0):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.headers.items()}
        if error is not None:
            raise error
        return response if response is not None else _Resp(
            {"data": [{"id": "glm-4.6"}, {"id": "glm-4.5-air"}]})

    monkeypatch.setattr(profiles, "urlopen", fake)
    return seen


def _drive_main(cfg, monkeypatch):
    """`main([...])` builds *cfg* (scripted transport) instead of a real
    endpoint config, so the run / resume paths execute offline."""
    from lithe_cli import main as main_mod

    monkeypatch.setattr(main_mod, "load_config", lambda args: cfg)
    return main_mod


def _tui_spy(monkeypatch, main_mod):
    """Record (and short-circuit) the full-screen path."""
    calls = []
    monkeypatch.setattr(
        main_mod, "_run_textual",
        lambda cfg, task, mode, args: calls.append((task, mode)) or 7,
    )
    return calls


def _sessions(tmp_path, n=1):
    """*n* stored conversations, each with one finished turn."""
    wb = Workbench(make_config(tmp_path, WRITE_THEN_ANSWER * n))
    ids = []
    for i in range(n):
        wb.open(title=f"会话 {i}")
        ids.append(wb.current["id"])
        asyncio.run(wb.run_turn(f"任务 {i}"))
    return ids


def _continuation_cfg(tmp_path, transport, **kw):
    return Config(store_dir=tmp_path / "store", workspace_dir=tmp_path / "ws",
                  transport=transport, **kw)


# --------------------------------------------------------------------------- #
# A. protocol-aware `lithe models`
# --------------------------------------------------------------------------- #

def test_models_subcommand_authenticates_per_provider_protocol(
        tmp_path, monkeypatch, capsys):
    """A messages-transport profile must not be sent a Bearer header: the
    endpoint answers 401 to it, and the old path blamed the connection."""
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    ProfileStore().upsert("claude", "https://api.anthropic.com/v1", "sk-ant",
                          "claude-sonnet-4", provider="anthropic")
    seen = _fake_urlopen(monkeypatch, _Resp({"data": [
        {"id": "claude-sonnet-4"}, {"id": "claude-opus-4"}]}))

    assert main(["models", "--profile", "claude"]) == 0
    out = capsys.readouterr().out
    assert "claude-sonnet-4" in out and "claude-opus-4" in out
    assert seen["url"].endswith("/models?limit=1000")
    assert seen["headers"]["x-api-key"] == "sk-ant"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert "authorization" not in seen["headers"]


def test_models_subcommand_names_a_refused_key(tmp_path, monkeypatch, capsys):
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    store = ProfileStore()
    store.upsert("zhipu", "https://z.example/api", "sk-z", "glm-4.6")
    store.cache_models("zhipu", ["glm-4.6"])
    _fake_urlopen(monkeypatch, error=_http_error(401, "Unauthorized"))

    assert main(["models", "--profile", "zhipu"]) == 1
    out = capsys.readouterr().out
    assert "拒绝" in out and "401" in out
    assert "连不上" not in out
    assert "glm-4.6" in out  # the cached fallback listing stays


def test_models_subcommand_names_an_unreachable_host(tmp_path, monkeypatch,
                                                     capsys):
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    ProfileStore().upsert("zhipu", "https://z.example/api", "sk-z", "glm-4.6")
    _fake_urlopen(monkeypatch, error=OSError("down"))

    assert main(["models", "--profile", "zhipu"]) == 1
    assert "连不上 z.example" in capsys.readouterr().out


def test_models_subcommand_merges_profile_default_headers(tmp_path, monkeypatch,
                                                          capsys):
    """A gateway that needs extra headers on chat calls needs them on the
    listing too; a stale credential among them must never win."""
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    store = ProfileStore()
    store.upsert("gw", "https://gw.example/api", "sk-gw", "m")
    data = store.load()
    data["profiles"]["gw"]["default_headers"] = {"X-Tenant": "acme",
                                                 "authorization": "stale"}
    store._save(data)
    seen = _fake_urlopen(monkeypatch)

    assert main(["models", "--profile", "gw"]) == 0
    assert seen["headers"]["x-tenant"] == "acme"
    assert seen["headers"]["authorization"] == "Bearer sk-gw"


def test_models_request_merges_default_headers_under_the_auth_headers():
    from lithe_cli.profiles import models_request, user_agent

    name = {"User-Agent": user_agent()}
    # chat family: Bearer wins over a same-name header of any case
    _, headers = models_request({
        "base_url": "https://z.example/api", "api_key": "sk",
        "default_headers": {"X-Title": "lithe", "AUTHORIZATION": "nope"},
    })
    assert headers == {"X-Title": "lithe", "Authorization": "Bearer sk", **name}

    # messages family: the same rule for x-api-key / anthropic-version
    _, headers = models_request({
        "base_url": "https://api.anthropic.com/v1", "api_key": "sk-a",
        "provider": "anthropic",
        "default_headers": {"X-Title": "lithe", "x-api-key": "nope",
                            "Anthropic-Version": "0000-00-00"},
    })
    assert headers == {"X-Title": "lithe", "x-api-key": "sk-a",
                       "anthropic-version": "2023-06-01", **name}

    # absent / empty / non-string entries change nothing
    for extra in (None, {}, {"n": 1}, "nope"):
        _, headers = models_request({"base_url": "https://x/api",
                                     "api_key": "k",
                                     "default_headers": extra})
        assert headers == {"Authorization": "Bearer k", **name}


def test_models_subcommand_introduces_the_cli(tmp_path, monkeypatch, capsys):
    """`lithe models` 发出去的请求里有 CLI 的名字：urllib 默认的 Python-urllib 不再裸奔。"""
    from lithe_cli import __version__
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    ProfileStore().upsert("zhipu", "https://z.example/api", "sk-z", "glm-4.6")
    seen = _fake_urlopen(monkeypatch)

    assert main(["models", "--profile", "zhipu"]) == 0
    assert seen["headers"]["user-agent"] == f"lithe-cli/{__version__}"


@pytest.mark.parametrize("make, reason", [
    (lambda: OSError("down"), "连不上 z.example"),
    (lambda: URLError("no route"), "连不上 z.example"),
    (lambda: TimeoutError(), "连不上 z.example"),
    (lambda: _http_error(401, "Unauthorized"), "端点拒绝了该 key（HTTP 401）"),
    (lambda: _http_error(403, "Forbidden"), "端点拒绝了该 key（HTTP 403）"),
    (lambda: _http_error(500, "Oops"), "HTTP 500"),
    (lambda: _http_error(404, "NF"), "HTTP 404"),
])
def test_list_models_names_the_failure(monkeypatch, make, reason):
    import lithe_cli.profiles as profiles

    endpoint = {"base_url": "https://z.example/api", "api_key": "sk"}
    monkeypatch.setattr(profiles, "urlopen", _raising(make()))
    assert profiles.list_models(endpoint) == (None, reason)


def test_list_models_body_and_credential_failures(monkeypatch, capsys):
    import lithe_cli.profiles as profiles

    endpoint = {"base_url": "https://z.example/api", "api_key": "sk"}

    monkeypatch.setattr(profiles, "urlopen",
                        _replying({"data": [{"id": "a"}, "b"]}))
    assert profiles.list_models(endpoint) == (["a", "b"], None)
    monkeypatch.setattr(profiles, "urlopen", _replying({"oops": 1}))
    assert profiles.list_models(endpoint) == (None, "响应不是模型列表")
    monkeypatch.setattr(profiles, "urlopen", _replying(raw=b"<html>login</html>"))
    assert profiles.list_models(endpoint) == (None, "响应不是模型列表")
    monkeypatch.setattr(profiles, "urlopen", _replying({"data": []}))
    assert profiles.list_models(endpoint) == (None, "端点返回的模型列表为空")

    # a refused redirect is the credential guard's own warning
    monkeypatch.setattr(profiles, "urlopen", _raising(_refused_redirect()))
    ids, reason = profiles.list_models(endpoint)
    assert ids is None
    assert MODELS_URL in reason and "拒绝跟随" in reason
    assert capsys.readouterr().err == "", "list_models itself prints nothing"

    assert profiles.list_models({"base_url": "", "api_key": ""}) == (
        None, "缺少 base_url/api_key")


def test_fetch_models_wrappers_keep_their_contract(monkeypatch, capsys):
    """`fetch_models` / `fetch_models_for` still return a bare id list or
    None — never a raise — and still announce a refused redirect."""
    import lithe_cli.profiles as profiles
    from lithe_cli.profiles import fetch_models, fetch_models_for

    ids = ["glm-4.6", "glm-4.5-air"]
    endpoint = {"base_url": "https://z.example/api", "api_key": "sk"}
    monkeypatch.setattr(profiles, "urlopen",
                        _replying({"data": [{"id": i} for i in ids]}))
    assert fetch_models("https://z.example/api", "sk") == ids
    assert fetch_models_for(endpoint) == ids

    for error in (OSError("no route"), _http_error(500, "Oops"),
                  _http_error(401, "Unauthorized")):
        monkeypatch.setattr(profiles, "urlopen", _raising(error))
        assert fetch_models("https://z.example/api", "sk") is None
        assert fetch_models_for(endpoint) is None
    for payload in ({"oops": 1}, {"data": []}):
        monkeypatch.setattr(profiles, "urlopen", _replying(payload))
        assert fetch_models("https://z.example/api", "sk") is None
        assert fetch_models_for(endpoint) is None
    assert fetch_models_for({"base_url": "", "api_key": ""}) is None

    monkeypatch.setattr(profiles, "urlopen", _raising(_refused_redirect()))
    assert fetch_models("https://z.example/api", "sk") is None
    assert "拒绝跟随" in capsys.readouterr().err
    assert fetch_models_for(endpoint) is None
    assert "拒绝跟随" in capsys.readouterr().err


def test_models_json_prints_only_the_list_and_still_caches(
        tmp_path, monkeypatch, capsys):
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    ProfileStore().upsert("zhipu", "https://z.example/api", "sk-z", "glm-4.6")
    _fake_urlopen(monkeypatch)
    args = ["models", "--json", "--profile", "zhipu"]
    ids = ["glm-4.6", "glm-4.5-air"]

    assert main(args) == 0
    out = capsys.readouterr().out
    assert json.loads(out) == ids
    assert "已缓存" not in out and "\x1b[" not in out
    assert ProfileStore().endpoint("zhipu")["cached_models"] == ids

    # failure: the reason goes to stderr, the cached fallback is the document
    _fake_urlopen(monkeypatch, error=_http_error(401, "Unauthorized"))
    assert main(args) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == ids
    assert "拒绝" in captured.err and "401" in captured.err

    # --cached --json: the same list, no note
    assert main(["models", "--cached", "--json", "--profile", "zhipu"]) == 0
    assert json.loads(capsys.readouterr().out) == ids


# --------------------------------------------------------------------------- #
# B. `lithe run -`
# --------------------------------------------------------------------------- #

def test_run_dash_reads_the_task_from_stdin(tmp_path, monkeypatch, capsys):
    cfg = make_config(tmp_path, WRITE_THEN_ANSWER)
    main_mod = _drive_main(cfg, monkeypatch)
    monkeypatch.setattr(sys, "stdin", _Stdin("把 a.txt 写为 hi\n"))

    assert main_mod.main(["run", "-"]) == 0
    out = capsys.readouterr().out
    assert "已写入 a.txt。" in out
    assert out.strip().splitlines()[-1].startswith("── done")
    assert (cfg.workspace_dir / "a.txt").read_text(encoding="utf-8") == "hi"


def test_run_dash_refuses_a_tty_and_a_blank_pipe(tmp_path, monkeypatch, capsys):
    main_mod = _drive_main(Config(store_dir=tmp_path / "s",
                                  workspace_dir=tmp_path), monkeypatch)
    # No endpoint on purpose: the `-` refusal must come before the endpoint
    # check, which would otherwise interview a TTY user with the wizard.
    monkeypatch.setattr(sys, "stdin", _Stdin(tty=True))
    assert main_mod.main(["run", "-"]) == 2
    out = capsys.readouterr().out
    assert "管道" in out and "cat task.txt | lithe run -" in out

    monkeypatch.setattr(sys, "stdin", _Stdin("  \n\t\n"))
    assert main_mod.main(["run", "-"]) == 2
    assert "lithe run -" in capsys.readouterr().out

    monkeypatch.setattr(sys, "stdin", _BadStdin())
    assert main_mod.main(["run", "-"]) == 2
    assert "UTF-8" in capsys.readouterr().out

    # a task that is only `-` by accident still runs as text
    cfg = make_config(tmp_path, [{"content": "好的。"}])
    main_mod = _drive_main(cfg, monkeypatch)
    monkeypatch.setattr(sys, "stdin", _Stdin("真实任务"))
    assert main_mod.main(["run", "-"]) == 0
    assert "好的。" in capsys.readouterr().out


def test_run_dash_feeds_the_full_screen_path_too(tmp_path, monkeypatch):
    """stdin is read before the front-end is chosen, so the TUI gets the
    task as a string exactly like the line renderer."""
    main_mod = _drive_main(make_config(tmp_path, []), monkeypatch)
    monkeypatch.setattr(sys, "stdin", _Stdin("从管道来的任务"))
    monkeypatch.setattr(main_mod, "screen_supported", lambda: True)
    calls = _tui_spy(monkeypatch, main_mod)

    assert main_mod.main(["run", "-"]) == 7
    assert calls == [("从管道来的任务", "run")]


# --------------------------------------------------------------------------- #
# C. `lithe run --resume` / `-c`
# --------------------------------------------------------------------------- #

def test_run_resume_appends_a_turn_in_line_mode(tmp_path, monkeypatch, capsys):
    ids = _sessions(tmp_path)
    tr = _Recorder([{"content": "接着上次的做完。"}])
    main_mod = _drive_main(_continuation_cfg(tmp_path, tr), monkeypatch)
    monkeypatch.setattr(main_mod, "screen_supported", lambda: True)  # a TTY
    calls = _tui_spy(monkeypatch, main_mod)

    assert main_mod.main(["run", "--resume", str(ids[0]), "继续"]) == 0
    assert calls == [], "run --resume never opens the full-screen UI"
    out = capsys.readouterr().out
    assert f"已恢复会话 #{ids[0]}" in out
    assert "接着上次的做完。" in out
    assert out.strip().splitlines()[-1].startswith("── done")
    # the stored conversation was replayed into the new turn's prompt (the
    # kernel appends the new answer to the same list after the call)
    turns = [(m["role"], m.get("content")) for m in tr.calls[0]["messages"]
             if m.get("role") in ("user", "assistant")]
    assert ("user", "任务 0") in turns and ("assistant", "已写入 a.txt。") in turns
    assert turns.index(("user", "继续")) > turns.index(("assistant", "已写入 a.txt。"))
    runs = Workbench(Config(store_dir=tmp_path / "store")).sessions.runs(ids[0])
    assert len(runs) == 2


def test_run_continue_appends_to_the_latest_session(tmp_path, monkeypatch,
                                                    capsys):
    ids = _sessions(tmp_path, n=2)
    tr = _Recorder([{"content": "再来一轮。"}])
    main_mod = _drive_main(_continuation_cfg(tmp_path, tr), monkeypatch)
    monkeypatch.setattr(main_mod, "screen_supported", lambda: True)
    _tui_spy(monkeypatch, main_mod)

    assert main_mod.main(["run", "-c", "再来一轮"]) == 0
    out = capsys.readouterr().out
    assert f"已继续最近会话 #{ids[1]}" in out
    assert "再来一轮。" in out
    assert ("user", "再来一轮") in [(m["role"], m.get("content"))
                                  for m in tr.calls[0]["messages"]]

    # by title prefix, with the task on stdin
    monkeypatch.setattr(sys, "stdin", _Stdin("管道里的后续\n"))
    tr = _Recorder([{"content": "收到。"}])
    main_mod = _drive_main(_continuation_cfg(tmp_path, tr), monkeypatch)
    assert main_mod.main(["run", "--resume", "会话 0", "-"]) == 0
    assert f"已恢复会话 #{ids[0]}" in capsys.readouterr().out
    assert any(m.get("role") == "user" and "管道里的后续" in (m.get("content") or "")
               for m in tr.calls[0]["messages"])


def test_run_continue_with_no_history_starts_a_new_session(tmp_path, monkeypatch,
                                                           capsys):
    tr = _Recorder([{"content": "第一次。"}])
    main_mod = _drive_main(_continuation_cfg(tmp_path, tr), monkeypatch)

    assert main_mod.main(["run", "-c", "全新任务"]) == 0
    out = capsys.readouterr().out
    assert "没有历史会话，已开始新会话" in out and "第一次。" in out


def test_run_resume_unknown_session_fails_loudly(tmp_path, monkeypatch, capsys):
    main_mod = _drive_main(_continuation_cfg(tmp_path, _Recorder([])),
                           monkeypatch)

    assert main_mod.main(["run", "--resume", "不存在的", "任务"]) == 1
    out = capsys.readouterr().out
    assert "找不到会话" in out
    assert "──" not in out, "nothing ran"


# --------------------------------------------------------------------------- #
# D. `--plain` / LITHE_PLAIN
# --------------------------------------------------------------------------- #

def test_run_plain_flag_forces_line_mode_on_a_tty(tmp_path, monkeypatch,
                                                  capsys):
    cfg = make_config(tmp_path, WRITE_THEN_ANSWER)
    main_mod = _drive_main(cfg, monkeypatch)
    monkeypatch.setattr(main_mod, "screen_supported", lambda: True)
    calls = _tui_spy(monkeypatch, main_mod)

    assert main_mod.main(["run", "把 a.txt 写为 hi"]) == 7  # default: TUI
    assert len(calls) == 1
    assert main_mod.main(["run", "--plain", "把 a.txt 写为 hi"]) == 0
    assert len(calls) == 1, "--plain must not reach the full-screen path"
    assert "已写入 a.txt。" in capsys.readouterr().out


def test_lithe_plain_env_forces_line_mode_for_run_and_chat(tmp_path, monkeypatch):
    main_mod = _drive_main(make_config(tmp_path, WRITE_THEN_ANSWER),
                           monkeypatch)
    monkeypatch.setattr(main_mod, "screen_supported", lambda: True)
    calls = _tui_spy(monkeypatch, main_mod)
    chats = []
    monkeypatch.setattr(main_mod, "_chat_loop",
                        lambda cfg, **kw: chats.append(kw) or 0)

    monkeypatch.setenv("LITHE_PLAIN", "1")
    assert main_mod.main(["run", "把 a.txt 写为 hi"]) == 0
    assert main_mod.main(["chat", "--title", "t"]) == 0
    assert chats == [{"resume": None, "continue_latest": False, "title": "t"}]
    assert calls == []

    monkeypatch.setenv("LITHE_PLAIN", "0")
    assert main_mod.main(["chat"]) == 7
    assert len(calls) == 1


def test_help_documents_the_new_flags(tmp_path, monkeypatch, capsys):
    _hermetic(tmp_path, monkeypatch)
    from lithe_cli.main import main

    for command, needles in (
        ("run", ("--plain", "LITHE_PLAIN", "--resume", "stdin", "--continue")),
        ("chat", ("--plain", "LITHE_PLAIN")),
        ("runs", ("--json",)),
        ("sessions", ("--json",)),
        ("log", ("--json",)),
        ("models", ("--json",)),
    ):
        with pytest.raises(SystemExit) as e:
            main([command, "--help"])
        assert e.value.code == 0
        out = capsys.readouterr().out
        for needle in needles:
            assert needle in out, f"{command} --help lacks {needle}"


# --------------------------------------------------------------------------- #
# E. `--json`
# --------------------------------------------------------------------------- #

def test_runs_json_lists_run_dicts(tmp_path, monkeypatch, capsys):
    from lithe_cli.agent import execute
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    cfg = make_config(tmp_path, WRITE_THEN_ANSWER)
    rid, _, _ = asyncio.run(execute(cfg, "把 a.txt 写为 hi"))
    capsys.readouterr()

    assert main(["runs", "--json", "--store", str(cfg.store_dir)]) == 0
    out = capsys.readouterr().out
    assert "\x1b[" not in out and "没有 run 记录" not in out
    rows = json.loads(out)
    assert [r["run_id"] for r in rows] == [rid]
    assert set(rows[0]) == RUN_FIELDS
    row = rows[0]
    assert row["status"] == "done" and row["task"] == "把 a.txt 写为 hi"
    assert row["steps"] == 2 and row["error"] is None
    assert isinstance(row["duration_s"], float) and row["duration_s"] >= 0
    # the store's own epoch-second stamps, passed through untouched
    assert isinstance(row["created_at"], float) and isinstance(row["finished_at"], float)
    assert row["duration_s"] == pytest.approx(row["finished_at"] - row["created_at"])

    # an empty store is an empty document, not a note
    assert main(["runs", "--json", "--store", str(tmp_path / "empty")]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_sessions_json_is_the_raw_summary_list(tmp_path, monkeypatch, capsys):
    from lithe.bundles import JsonlRunStore
    from lithe_cli.main import main
    from lithe_cli.sessions import SessionManager

    _hermetic(tmp_path, monkeypatch)
    ids = _sessions(tmp_path, n=2)
    cfg = make_config(tmp_path, [])
    expected = SessionManager(JsonlRunStore(cfg.store_dir), cfg.user_id).list_sessions(limit=30)

    assert main(["sessions", "--json", "--store", str(cfg.store_dir)]) == 0
    out = capsys.readouterr().out
    assert "\x1b[" not in out and "chat --resume" not in out
    assert json.loads(out) == expected
    assert [r["id"] for r in expected] == sorted(ids, reverse=True)

    assert main(["sessions", "--json", "--store", str(tmp_path / "empty")]) == 0
    assert json.loads(capsys.readouterr().out) == []


def test_log_json_nests_run_messages_and_actions(tmp_path, monkeypatch, capsys):
    from lithe_cli.agent import execute
    from lithe_cli.main import main

    _hermetic(tmp_path, monkeypatch)
    cfg = make_config(tmp_path, WRITE_THEN_ANSWER)
    rid, _, _ = asyncio.run(execute(cfg, "把 a.txt 写为 hi"))
    capsys.readouterr()
    args = ["log", "--json", "--store", str(cfg.store_dir)]

    assert main([*args, rid]) == 0
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    doc = json.loads(out)
    assert set(doc) == {"run", "messages", "actions"}
    assert doc["run"]["run_id"] == rid and set(doc["run"]) == RUN_FIELDS
    assert [m["role"] for m in doc["messages"]] == [
        "user", "assistant", "tool", "assistant"]
    assert {a["kind"] for a in doc["actions"]} == {"file_write"}
    assert all(set(a) == {"id", "kind", "target", "status"} for a in doc["actions"])

    # a missing run: exit 1, stdout stays empty, the reason is on stderr
    assert main([*args, "nope"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "找不到" in captured.err


def test_json_flag_forces_color_off(tmp_path, monkeypatch):
    from lithe_cli import main as main_mod
    from lithe_cli import ui as ui_mod

    _hermetic(tmp_path, monkeypatch)
    args = ["--store", str(tmp_path / "s"), "--color"]
    try:
        assert main_mod.main(["runs", "--json", *args]) == 0
        assert ui_mod.ui.color is False
        assert main_mod.main(["runs", *args]) == 0
        assert ui_mod.ui.color is True, "--color alone still wins"
    finally:
        ui_mod.configure(False)


def test_json_flag_exists_only_on_inspecting_subcommands():
    from lithe_cli.cli_parser import build_parser

    parser = build_parser()
    for command, extra in (("runs", []), ("sessions", []), ("models", []),
                           ("log", ["x"])):
        assert parser.parse_args([command, "--json", *extra]).json is True
    for command, extra in (("run", ["t"]), ("chat", []), ("tools", []),
                           ("undo", ["x"]), ("doctor", []), ("config", [])):
        assert not hasattr(parser.parse_args([command, *extra]), "json")
        with pytest.raises(SystemExit) as e:
            parser.parse_args([command, "--json", *extra])
        assert e.value.code == 2


# --------------------------------------------------------------------------- #
# F. exit codes
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("status, code", [
    ("done", 0),
    ("failed", 1), ("empty_response", 1), ("abandoned", 1), ("running", 1),
    ("something-new", 1), ("", 1), (None, 1),
    ("cancelled", 2),
    ("max_steps", 3),
    ("budget_exceeded", 4),
])
def test_exit_code_table(status, code):
    assert exit_code_for(status) == code


def test_cmd_run_exit_code_follows_the_final_status(tmp_path, monkeypatch):
    from lithe_cli import main as main_mod

    cfg = make_config(tmp_path, [])

    def fake_execute(status):
        async def run(cfg, task, approver=None):
            return "rid", {"status": status}, None
        return run

    for status in ("done", "failed", "cancelled", "max_steps",
                   "budget_exceeded", "empty_response", "abandoned", None):
        monkeypatch.setattr(main_mod, "execute", fake_execute(status))
        assert main_mod._cmd_run(cfg, "t") == exit_code_for(status)


def test_cmd_run_exit_codes_through_a_scripted_transport(tmp_path):
    from lithe_cli.main import _cmd_run

    over_budget = make_config(tmp_path, WRITE_THEN_ANSWER)
    over_budget.max_total_tokens = 100  # the scripted usage reports 120/call
    assert _cmd_run(over_budget, "写 a.txt") == 4

    endless = make_config(tmp_path / "steps", [])
    endless.transport, endless.max_steps = _Forever(), 3
    assert _cmd_run(endless, "读 a.txt") == 3

    mute = make_config(tmp_path / "empty", [])
    mute.transport = _Empty()
    assert _cmd_run(mute, "t") == 1

    assert _cmd_run(make_config(tmp_path / "ok", WRITE_THEN_ANSWER), "写 a.txt") == 0


def test_a_long_turn_is_no_longer_stopped_at_35_steps(tmp_path, capsys):
    """The step cap used to be 35 by default: a longer turn ended with
    status max_steps (exit 3) and the kernel's "已达到最大步数" text. The
    cap is opt-in now — a model that reads a file 60 times and then
    answers finishes with status done, and an explicit cap still ends it."""
    from lithe_cli.main import _cmd_run

    responses = [
        *({"tool_calls": [_tc("read_file", {"path": "a.txt"}, f"c{i}")]}
          for i in range(60)),
        {"content": "读完了。"},
    ]
    cfg = make_config(tmp_path, responses)
    cfg.workspace_dir.mkdir(parents=True)
    (cfg.workspace_dir / "a.txt").write_text("x", encoding="utf-8")
    assert _cmd_run(cfg, "读 a.txt") == 0
    assert "steps 61" in capsys.readouterr().out

    capped = make_config(tmp_path / "capped", responses)
    capped.max_steps = 35  # the same turn under the old default
    capped.workspace_dir.mkdir(parents=True)
    (capped.workspace_dir / "a.txt").write_text("x", encoding="utf-8")
    assert _cmd_run(capped, "读 a.txt") == 3


def test_run_resume_exit_code_budget_exceeded(tmp_path, monkeypatch, capsys):
    ids = _sessions(tmp_path)
    # a tool call first: the budget cut happens after a step that would
    # continue, exactly like the one-shot budget test
    tr = _Recorder([{"tool_calls": [_tc("write_file", {"path": "b.txt",
                                                       "content": "x"}, "c9")]}])
    cfg = _continuation_cfg(tmp_path, tr, max_total_tokens=100)
    main_mod = _drive_main(cfg, monkeypatch)

    assert main_mod.main(["run", "--resume", str(ids[0]), "继续"]) == 4
    out = capsys.readouterr().out
    assert "budget_exceeded" in out, "the same footer the plain REPL prints"


def test_run_resume_exit_code_cancelled(tmp_path, monkeypatch, capsys):
    """Ctrl+C in the line renderer sets the turn's stop handle; the scripted
    twin here cancels on the first tool call."""
    ids = _sessions(tmp_path)  # before the patch: these turns must finish
    import lithe_cli.workbench as workbench_mod

    class _CancelOnFirstCall(Workbench):
        def subscribe(self, fn):
            def wrapper(cid, ev):
                fn(cid, ev)
                if ev.get("type") == "tool_call":
                    self.cancel()
            super().subscribe(wrapper)

    monkeypatch.setattr(workbench_mod, "Workbench", _CancelOnFirstCall)
    cfg = _continuation_cfg(tmp_path, _Forever())
    main_mod = _drive_main(cfg, monkeypatch)

    assert main_mod.main(["run", "--resume", str(ids[0]), "继续"]) == 2
    assert "cancelled" in capsys.readouterr().out


def test_line_renderer_is_one_shared_handler(capsys):
    """The REPL and `run --resume` subscribe the same function: styled
    command_output, no busy/idle chatter, and the footer last."""
    from lithe_cli.main import _line_renderer

    on_event = _line_renderer(None, Config())
    on_event(1, {"type": "session_busy", "conv_id": 1})
    on_event(1, {"type": "command_output", "style": "warn", "text": "（提示）"})
    on_event(1, {"type": "assistant", "text": "回答"})
    on_event(1, {"type": "done", "status": "done", "steps": 1, "tokens": 120,
                 "duration_s": 1.5})
    on_event(1, {"type": "session_idle", "conv_id": 1, "status": "done"})
    out = capsys.readouterr().out
    assert "（提示）" in out and "回答" in out
    assert "session" not in out
    assert out.strip().splitlines()[-1].startswith("── done")


def test_tui_driver_maps_the_one_shot_status(tmp_path, monkeypatch):
    from lithe_cli.present import TuiState
    from lithe_cli.ttui.app import LitheApp, _driver

    _hermetic(tmp_path, monkeypatch)

    async def scenario():
        app = LitheApp(make_config(tmp_path, []), "t", "run")
        app.state = TuiState("m", "/ws", 5)

        async def ran():
            return None

        app.run_async = ran  # the real screen is exercised in test_ttui
        for status, code in (("done", 0), ("cancelled", 2), ("max_steps", 3),
                             ("budget_exceeded", 4), ("failed", 1), (None, 1)):
            app.state.last_status = status
            assert await _driver(app) == code
        chat = LitheApp(make_config(tmp_path, []), None, "chat")
        chat.state = TuiState("m", "/ws", 5)
        chat.state.last_status = "failed"
        chat.run_async = ran
        assert await _driver(chat) == 0, "chat never maps a run status"

    asyncio.run(scenario())
