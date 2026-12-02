"""Clipboard retention: the last-resort copy files do not pile up forever.

Every copy made on a terminal without a clipboard channel lands as
``$LITHE_HOME/clipboard-<ts>.txt``; ``write_clipboard_file`` prunes the
ones older than ``CLIPBOARD_KEEP_DAYS`` after each write.
"""

from __future__ import annotations

import os
import time

from lithe_cli import clipboard

DAY = 86400


def _copy(base, name: str, days_old: float):
    """A clipboard file under *base* whose mtime sits *days_old* back."""
    path = base / name
    path.write_text(name + "\n", encoding="utf-8")
    stamp = time.time() - days_old * DAY
    os.utime(path, (stamp, stamp))
    return path


def test_old_copies_are_pruned_recent_and_fresh_ones_kept(tmp_path):
    keep = clipboard.CLIPBOARD_KEEP_DAYS
    assert keep == 7
    old = _copy(tmp_path, "clipboard-20200101-000000.txt", keep + 1)
    recent = _copy(tmp_path, "clipboard-20240101-000000.txt", keep - 1)

    fresh = clipboard.write_clipboard_file("fresh", tmp_path)

    assert fresh is not None and fresh.exists()
    assert fresh.read_text(encoding="utf-8") == "fresh\n"
    assert not old.exists(), "copies older than the window go"
    assert recent.exists(), "copies inside the window stay"
    assert sorted(p.name for p in tmp_path.glob("clipboard-*.txt")) == [
        "clipboard-20240101-000000.txt", fresh.name]


def test_the_just_written_copy_is_never_pruned(tmp_path, monkeypatch):
    # a wall clock weeks ahead of the file's mtime (clock reset): the fresh
    # copy is the newest thing that happened, whatever its stamp says
    real_now = time.time()
    monkeypatch.setattr(clipboard.time, "time", lambda: real_now + 30 * DAY)
    fresh = clipboard.write_clipboard_file("fresh", tmp_path)
    assert fresh is not None and fresh.exists()


def test_pruning_leaves_other_files_and_skips_undeletable_entries(tmp_path):
    keeper = _copy(tmp_path, "notes.txt", 30)
    # a directory wearing the copy name cannot be unlinked: skipped, and
    # the pruning of its siblings goes on
    stuck = tmp_path / "clipboard-20200101-000000.txt"
    stuck.mkdir()
    (stuck / "inside.txt").write_text("x", encoding="utf-8")
    os.utime(stuck, (time.time() - 30 * DAY,) * 2)
    old = _copy(tmp_path, "clipboard-20200102-000000.txt", 30)

    assert clipboard.write_clipboard_file("fresh", tmp_path) is not None

    assert keeper.exists()
    assert stuck.exists()
    assert not old.exists()


def test_pruning_runs_after_the_write_and_never_costs_the_copy(tmp_path):
    # the fresh copy is already on disk when pruning looks at the directory,
    # so a copy landing in an otherwise expired directory survives
    _copy(tmp_path, "clipboard-20200101-000000.txt", 30)
    fresh = clipboard.write_clipboard_file("fresh", tmp_path)
    assert fresh is not None
    assert [p.name for p in tmp_path.glob("clipboard-*.txt")] == [fresh.name]
