"""Diagnostics logging: an opt-in rotating file log under ``$LITHE_HOME``.

Named ``diag`` so an import that needs both never confuses it with the
stdlib :mod:`logging` module. The CLI had no logging at all: a turn that
failed on someone else's machine left nothing to read afterwards, and the
only diagnostics were the on-screen error line. :func:`configure_logging`
is the one call ``main()`` makes; everything else logs through ``log``.

- Off by default. ``LITHE_LOG`` (``debug`` / ``info`` / ``warning`` /
  ``error``, case-insensitive) turns it on; unset, empty, ``off`` or an
  unrecognised value keeps it off — a diagnostics channel that has to be
  asked for never surprises anyone with a log they did not want.
- One :class:`~logging.handlers.RotatingFileHandler` per process
  (1 MiB × 3 backups, UTF-8) on ``$LITHE_HOME/logs/lithe.log``. A second
  call never stacks a second handler, it only replaces the level; the
  directory is created on demand, so nothing lands on disk until the
  first record.
- Never fatal: any ``OSError`` on the way leaves logging disabled and
  returns None — diagnostics must not be the reason a run fails to start.
- ``propagate`` is off, so the ``lithe_cli`` tree ends at this logger and
  no record reaches the root logger's stderr handler behind the
  full-screen TUI. The ``NullHandler`` keeps the tree quiet when the file
  handler was never attached.

**What may be logged** — the rule for every ``log.*`` call in this
package: never message contents, task text or API keys. Ids, statuses,
lengths and counts are fine — and a session *title* counts as task text,
because a fresh session is auto-titled from its first task line, so
titles are logged as lengths too. Anything derived from the endpoint
goes through :func:`safe_endpoint` or :func:`safe_host` (profile, model,
host; the key masked, URL userinfo dropped): the raw key must never
appear in a log line — the log is plain text under ``$LITHE_HOME`` and
does not get the care ``config.json`` does.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config, lithe_home
from .profiles import masked_key

ENV_LOG = "LITHE_LOG"

# Exactly what the environment variable may name; anything else means off.
_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

_LOG_DIR = "logs"
_LOG_FILE = "lithe.log"
_MAX_BYTES = 1024 * 1024  # 1 MiB per file — a diagnostics log is read, not mined
_BACKUP_COUNT = 3
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# masked_key keeps five leading and four trailing characters; for a key not
# much longer than that the "mask" would still show nearly the whole secret,
# so anything shorter is reported as present and nothing more.
_KEY_MASK_MIN = 16

log = logging.getLogger("lithe_cli")
log.addHandler(logging.NullHandler())
log.propagate = False


class _FileLogHandler(RotatingFileHandler):
    """Marker subclass: the one file handler :func:`configure_logging` owns.

    Recognised by type when the logger is inspected, so a rotating handler
    some embedding application put on ``lithe_cli`` is never mistaken for
    ours and swapped out.
    """


def _env_level() -> int | None:
    """The level ``LITHE_LOG`` names; None when file logging is off."""
    return _LEVELS.get(os.environ.get(ENV_LOG, "").strip().lower())


def _file_handler() -> _FileLogHandler | None:
    """The file handler this module attached, if it is still on the logger.

    Looked up instead of memoised in a module variable so the two can
    never disagree (a test that detaches the handler gets a fresh one).
    """
    for handler in log.handlers:
        if isinstance(handler, _FileLogHandler):
            return handler
    return None


def configure_logging() -> Path | None:
    """Turn on file logging when ``LITHE_LOG`` asks for it.

    Returns the log path, or None when logging stays disabled: no level
    was asked for, or ``$LITHE_HOME/logs`` could not be created / the file
    could not be opened. Idempotent — the handler is attached once per
    process; calling again with another level only replaces the level.
    """
    level = _env_level()
    if level is None:
        return None
    try:
        log_dir = lithe_home() / _LOG_DIR
        log_dir.mkdir(parents=True, exist_ok=True)
        # absolute, like RotatingFileHandler.baseFilename, so the two compare
        path = Path(os.path.abspath(log_dir / _LOG_FILE))
    except OSError:
        return None
    handler = _file_handler()
    if handler is not None and Path(handler.baseFilename) != path:
        # LITHE_HOME moved under a live handler (tests re-point it): follow
        # it rather than return a path nothing writes to any more.
        log.removeHandler(handler)
        try:
            handler.close()
        except OSError:
            pass
        handler = None
    if handler is None:
        try:
            handler = _FileLogHandler(
                path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT,
                encoding="utf-8",
            )
        except (OSError, ValueError):  # unopenable file / unprintable path
            return None
        handler.setFormatter(logging.Formatter(_FORMAT))
        log.addHandler(handler)
    # The level sits on the logger and the handler writes everything it is
    # given, so a re-call with a new LITHE_LOG replaces it — never stacks.
    log.setLevel(level)
    return path


def safe_host(url: str | None) -> str:
    """``host[:port]`` of *url* for log lines; ``-`` when there is none.

    Only the netloc survives, minus any ``user:pass@``: a base_url may
    carry the key as userinfo (``https://$KEY@host/v1`` is a common gateway
    idiom) and its path or query can hold tokens too.
    """
    try:
        netloc = urlsplit((url or "").strip()).netloc
    except ValueError:  # e.g. an unmatched "[" — a typo, not a reason to raise
        return "invalid"
    return netloc.rpartition("@")[2] or "-"


def safe_endpoint(cfg: Config) -> str:
    """The endpoint a turn would use, as one loggable line:
    ``profile=<profile or env> model=<model> host=<host> key=<masked>``.

    The raw key never appears: ``masked_key`` is used only when the key is
    long enough for its mask to hide most of it, otherwise presence only.
    Never raises — a diagnostics line must not be able to break a switch.
    """
    key = cfg.api_key or ""
    key_note = masked_key(key) if len(key) >= _KEY_MASK_MIN \
        else ("set" if key else "none")
    return (f"profile={cfg.profile or 'env'} model={cfg.model or 'unset'} "
            f"host={safe_host(cfg.base_url)} key={key_note}")
