"""Diagnostics logging: opt-in file log, secret-free lines, never fatal.

Everything here is offline: the log lands in a temp ``LITHE_HOME`` and the
one turn that runs is driven by the scripted transport.
"""

from __future__ import annotations

import asyncio
import logging
import re
from logging.handlers import RotatingFileHandler

import pytest
from conftest import _tc, scripted_transport

import lithe_cli.workbench as workbench_mod
from lithe_cli import diag
from lithe_cli.config import Config
from lithe_cli.workbench import Workbench
from lithe_cli.workbench.core import WorkbenchCore

# Long enough that masked_key shows only its ends — a short key is reported
# as present and nothing more (see diag._KEY_MASK_MIN).
FAKE_KEY = "sk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _file_handlers() -> list[RotatingFileHandler]:
    return [h for h in diag.log.handlers if isinstance(h, RotatingFileHandler)]


@pytest.fixture
def log_path(tmp_path, monkeypatch):
    """``LITHE_LOG=debug`` into a temp home; the handler is detached after."""
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("LITHE_LOG", "debug")
    yield tmp_path / "home" / "logs" / "lithe.log"
    for handler in _file_handlers():
        diag.log.removeHandler(handler)
        handler.close()
    diag.log.setLevel(logging.NOTSET)


def _log_text(path) -> str:
    return path.read_text(encoding="utf-8")


# --- configure_logging ---------------------------------------------------------

def test_configure_logging_writes_records_under_the_home(log_path):
    assert diag.configure_logging() == log_path
    assert len(_file_handlers()) == 1
    # the package tree ends at its own logger: nothing reaches the root
    # logger's stderr handler behind the full-screen TUI
    assert diag.log.propagate is False
    handler = _file_handlers()[0]
    assert handler.maxBytes == 1024 * 1024 and handler.backupCount == 3
    assert handler.encoding == "utf-8"

    diag.log.info("诊断 %s", "记录")
    # <asctime> <levelname> <name>: <message>
    assert re.search(r"^\S+ \S+ INFO lithe_cli: 诊断 记录$", _log_text(log_path),
                     re.MULTILINE)


def test_configure_logging_twice_never_stacks_a_handler(log_path, monkeypatch):
    assert diag.configure_logging() == log_path
    first = _file_handlers()[0]
    assert diag.configure_logging() == log_path
    # the very same handler, not a replacement: nothing is reopened
    assert _file_handlers()[0] is first and len(_file_handlers()) == 1
    diag.log.warning("只写一次")
    assert _log_text(log_path).count("只写一次") == 1

    # a second call with another level replaces it, handler untouched
    monkeypatch.setenv("LITHE_LOG", "error")
    assert diag.configure_logging() == log_path
    assert diag.log.level == logging.ERROR
    assert len(_file_handlers()) == 1
    diag.log.warning("过滤掉")
    assert "过滤掉" not in _log_text(log_path)


def test_configure_logging_takes_the_level_case_insensitively(
        log_path, monkeypatch):
    monkeypatch.setenv("LITHE_LOG", " WARNING ")
    assert diag.configure_logging() == log_path
    assert diag.log.level == logging.WARNING


def test_configure_logging_is_off_without_a_level(tmp_path, monkeypatch):
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    for value in (None, "", "off", "OFF", "verbose"):
        if value is None:
            monkeypatch.delenv("LITHE_LOG", raising=False)
        else:
            monkeypatch.setenv("LITHE_LOG", value)
        assert diag.configure_logging() is None
    # nothing is created on disk when logging is off
    assert not (tmp_path / "home").exists()
    assert _file_handlers() == []


def test_configure_logging_survives_an_unwritable_target(tmp_path, monkeypatch):
    monkeypatch.setenv("LITHE_LOG", "debug")
    # a path under a regular file cannot become a directory
    blocker = tmp_path / "file.txt"
    blocker.write_text("not a dir", encoding="utf-8")
    monkeypatch.setattr(diag, "lithe_home", lambda: blocker / "home")
    assert diag.configure_logging() is None
    # the directory exists but the log "file" cannot be opened for writing
    home = tmp_path / "home"
    (home / "logs" / "lithe.log").mkdir(parents=True)
    monkeypatch.setattr(diag, "lithe_home", lambda: home)
    assert diag.configure_logging() is None
    assert _file_handlers() == []


def test_configure_logging_follows_a_moved_home(tmp_path, monkeypatch, log_path):
    # log_path only turns LITHE_LOG on and detaches the handler afterwards
    # the returned path is always the one being written to
    first = tmp_path / "a"
    monkeypatch.setenv("LITHE_HOME", str(first))
    assert diag.configure_logging() == first / "logs" / "lithe.log"
    second = tmp_path / "b"
    monkeypatch.setenv("LITHE_HOME", str(second))
    assert diag.configure_logging() == second / "logs" / "lithe.log"
    assert len(_file_handlers()) == 1
    diag.log.info("跟着走")
    assert "跟着走" in (second / "logs" / "lithe.log").read_text(encoding="utf-8")
    assert not (first / "logs" / "lithe.log").read_text(encoding="utf-8")


def test_configure_logging_leaves_a_foreign_handler_alone(tmp_path, log_path):
    # a rotating handler some embedding application put on lithe_cli is not
    # ours: it stays, and a second one of ours is attached beside it
    foreign = RotatingFileHandler(tmp_path / "foreign.log", encoding="utf-8")
    diag.log.addHandler(foreign)
    try:
        assert diag.configure_logging() == log_path
        assert foreign in diag.log.handlers
        assert len(_file_handlers()) == 2
    finally:
        diag.log.removeHandler(foreign)
        foreign.close()


def test_logging_stays_off_silently_when_never_configured(
        tmp_path, monkeypatch, capsys):
    # a Workbench built without configure_logging(): no file, no stderr
    monkeypatch.setenv("LITHE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LITHE_LOG", raising=False)
    core = WorkbenchCore(Config(store_dir=tmp_path / "store",
                                workspace_dir=tmp_path / "ws"))

    def broken(conv_id, ev):
        raise RuntimeError("x")

    core.subscribe(broken)
    core._emit(1, {"type": "y"})  # log.exception on a NullHandler: a no-op
    core.new_session()
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not (tmp_path / "home").exists()


# --- safe_endpoint / safe_host ---------------------------------------------------

def test_safe_endpoint_keeps_the_key_out_and_the_host_in():
    cfg = Config(api_key=FAKE_KEY, base_url="https://api.example.com:8443/v1",
                 model="glm-4.6", profile="zhipu")
    line = diag.safe_endpoint(cfg)
    assert "profile=zhipu" in line and "model=glm-4.6" in line
    assert "host=api.example.com:8443" in line
    assert FAKE_KEY not in line
    assert FAKE_KEY[5:-4] not in line  # the masked middle is really gone


def test_safe_endpoint_env_endpoint_and_presence_only_keys():
    line = diag.safe_endpoint(Config(api_key="short-key", base_url=None,
                                     model=None, profile=None))
    assert "profile=env" in line and "model=unset" in line and "host=-" in line
    assert "key=set" in line and "short-key" not in line
    assert "key=none" in diag.safe_endpoint(Config())
    # a key long enough to mask still shows only its ends
    assert diag.safe_endpoint(Config(api_key=FAKE_KEY)).endswith(
        f"key={FAKE_KEY[:5]}…{FAKE_KEY[-4:]}")


def test_safe_host_drops_userinfo_and_never_raises():
    # the common gateway idiom https://$KEY@host/v1 must not land in a log
    assert diag.safe_host("https://sk-user:sk-pass@api.example.com/v1") \
        == "api.example.com"
    assert diag.safe_host("https://api.example.com:8443/v1?token=x") \
        == "api.example.com:8443"
    assert diag.safe_host(None) == "-"
    assert diag.safe_host("") == "-"
    assert diag.safe_host("https://[::1") == "invalid"  # unmatched bracket
    line = diag.safe_endpoint(Config(base_url="https://[::1", api_key="k" * 20))
    assert "host=invalid" in line


# --- log points ----------------------------------------------------------------

def test_emit_logs_a_broken_subscriber_and_keeps_fanning_out(tmp_path, log_path):
    assert diag.configure_logging() == log_path
    core = WorkbenchCore(Config(store_dir=tmp_path / "store",
                                workspace_dir=tmp_path / "ws"))
    seen: list[tuple] = []

    def broken(conv_id, ev):
        raise RuntimeError("界面炸了")

    core.subscribe(broken)
    core.subscribe(lambda cid, ev: seen.append((cid, ev)))
    core._emit(7, {"type": "x"})  # must not raise

    assert seen == [(7, {"type": "x"})]  # the next subscriber still ran
    text = _log_text(log_path)
    assert "ERROR lithe_cli: 事件订阅者抛出异常（已忽略，轮次继续）" in text
    assert "RuntimeError" in text and "界面炸了" in text


def test_workbench_log_points_carry_ids_and_counts_never_text(
        tmp_path, monkeypatch, log_path):
    assert diag.configure_logging() == log_path
    # offline: the /models fetch reports failure instead of hitting a network
    monkeypatch.setattr(workbench_mod, "fetch_models_for",
                        lambda endpoint, timeout=10.0: None)
    cfg = Config(
        store_dir=tmp_path / "store", workspace_dir=tmp_path / "ws",
        transport=scripted_transport([
            {"tool_calls": [_tc("write_file", {"path": "a.txt", "content": "x"},
                                  "c1")]},
            {"content": "模型回复内容ZXCV"},
        ]),
        api_key=FAKE_KEY, base_url="https://api.example.com/v1",
        model="glm-4.6", profile="zhipu",
    )
    wb = Workbench(cfg)
    wb.profiles.upsert("other", "https://other.example/v1", "sk-other-key", "m2")
    secret_task = "绝密任务文本-0123456789"  # also becomes the auto-title

    wb.open()                                   # → 新建会话 (first, 新会话)
    first = wb.current["id"]
    wb.new_session("第二个会话")                  # → 新建会话 (second)
    second = wb.current["id"]
    wb.switch_session(str(first))              # → 切换会话
    wb.delete_session(str(second))             # → 删除会话
    wb.open(resume=str(first))                 # → 打开会话 来源=resume
    asyncio.run(wb.run_turn(secret_task))     # → 轮次开始 / 轮次结束
    asyncio.run(wb._undo(None))                # → 撤销
    wb.dispatch("/model glm-4.5-air")          # → 切换模型
    asyncio.run(wb.fetch_model_list("current"))
    wb.dispatch("/profile other")              # → 切换档案
    asyncio.run(wb.fetch_model_list("all"))
    # the auto-title now equals the task text: a switch must log its
    # length, never the title itself
    wb.new_session()
    wb.switch_session(str(first))              # → 切换会话 (titled)

    text = _log_text(log_path)
    for needle in (
        f"新建会话 id={first} title_chars=3",
        f"新建会话 id={second} title_chars=5",
        f"切换会话 id={first} title_chars=3",
        f"删除会话 id={second} title_chars=5",
        f"打开会话 id={first} title_chars=3 来源=resume",
        f"轮次开始 session={first} task_chars={len(secret_task)}",
        f"轮次结束 session={first}", "status=done",
        "撤销 run=", "reverted=1 held=0 errors=0",
        "切换模型 profile=zhipu model=glm-4.5-air host=api.example.com",
        "拉取模型列表失败 profile=zhipu host=api.example.com",
        "切换档案 profile=other model=m2 host=other.example",
        "拉取模型列表失败 profile=other host=other.example",
        f"切换会话 id={first} title_chars={len(secret_task)}",
    ):
        assert needle in text, needle
    # never message contents, task text (nor a title made of it) or keys
    assert secret_task not in text
    assert "模型回复内容" not in text
    assert FAKE_KEY not in text and FAKE_KEY[5:-4] not in text
    assert "sk-other-key" not in text
    assert not (tmp_path / "ws" / "a.txt").exists()  # the undo really ran
