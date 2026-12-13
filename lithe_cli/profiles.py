"""Multi-provider endpoint profiles: several saved endpoints, one active.

The config file (``$LITHE_HOME/config.json``, owner-only permissions — it
holds keys) grows from the original flat triple to a profile map::

    {
      "version": 2,
      "active": "zhipu",
      "favorites": ["zhipu:glm-4.6", "anthropic:claude-sonnet-4"],
      "profiles": {
        "zhipu": {"base_url": "...", "api_key": "...", "model": "glm-4.6",
                  "context_window": 128000, "cached_models": ["glm-4.6"]},
        "openrouter": {"base_url": "...", "api_key": "...", "model": "...",
                        "provider": "openrouter"},
        "selfhost": {"base_url": "https://my-router/api/v1", "api_key": "...",
                      "model": "...", "provider": "openrouter",
                      "document_format": "inline-file"}
      }
    }

``provider`` names a vendor preset (format family) and only fills values
left unset — an explicit ``base_url`` always wins, so a self-built router
speaking the OpenRouter format keeps its own URL. ``document_format``
overrides the preset's document-block dialect for ``analyze_document``
(see lithe.bundles.documents).
``transport`` names the wire frontend over the preset's — ``chat`` for a
relay that speaks only chat-completions in front of a platform whose
preset serves several — and is left out for the preset's own choice.

``favorites`` are qualified model refs (``profile:model``) shown as the
"常用" section by the model pickers — the quick-switch lane across
providers. Entries whose profile has been deleted are pruned on load.

A legacy flat ``{api_key, base_url, model}`` file is translated in memory to
the single profile ``default`` and is never rewritten until an explicit save
(a mutation through this module) — old installs keep working untouched.

Profile selection order matches the endpoint keys: the ``--profile`` flag >
``LITHE_PROFILE`` > the saved ``active`` marker. Within the chosen profile,
per-key resolution stays flag > env > profile field (see config.load_config),
so CI can still pin ``LITHE_MODEL`` over whatever profile is active.

No default endpoints exist here, ever — profiles contain exactly what the
user typed into the wizard or wrote by hand.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import _restrict_to_owner, config_file

PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ENDPOINT_KEYS = ("api_key", "base_url", "model")
DEFAULT_PROFILE = "default"
# ``reason`` of the HTTPError raised when a models/probe request is redirected
# away from its origin (see _CredentialGuard).
REDIRECT_REFUSED = "refusing to forward credentials to another origin"
# Failure reasons of list_models (see its docstring); the redirect warning
# keeps its "✗ url …" prefix so the legacy wrappers can print it verbatim.
REDIRECT_MARK = "已拒绝跟随"
NOT_A_MODEL_LIST = "响应不是模型列表"
EMPTY_MODEL_LIST = "端点返回的模型列表为空"
MISSING_CREDENTIALS = "缺少 base_url/api_key"


class _CredentialGuard(HTTPRedirectHandler):
    """Never follow a redirect out of the request's own origin.

    urllib rebuilds a redirected request with every original header except
    ``content-*`` — so a 301/302 from a typo'd ``base_url``, an ``http://``
    gateway or a redirecting proxy re-sent ``Authorization: Bearer`` /
    ``x-api-key`` to whatever host answered. The kernel's own downloads
    re-validate every hop; these listing/probe requests must not do less."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise HTTPError(req.full_url, code,
                            f"{REDIRECT_REFUSED} ({new.netloc})", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# The only opener this module uses for credential-bearing requests. Tests
# monkeypatch this name the way they patched urllib.request.urlopen.
urlopen = build_opener(_CredentialGuard).open


def redirect_refused(exc: BaseException) -> bool:
    """True for the HTTPError ``_CredentialGuard`` raises."""
    return isinstance(exc, HTTPError) and REDIRECT_REFUSED in str(exc.reason)


def valid_name(name: str) -> bool:
    return bool(PROFILE_NAME_RE.match(name or ""))


def masked_key(key: str | None) -> str:
    if not key:
        return ""
    return key if len(key) <= 8 else f"{key[:5]}…{key[-4:]}"


def _clean_endpoint(data: dict) -> dict:
    """Keep the known string/int fields; strip blanks and foreign keys."""
    out: dict[str, Any] = {}
    for k in ENDPOINT_KEYS:
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    provider = data.get("provider")
    if isinstance(provider, str) and provider.strip():
        out["provider"] = provider.strip()
    transport = data.get("transport")
    if isinstance(transport, str) and transport.strip():
        out["transport"] = transport.strip()
    effort = data.get("reasoning_effort")
    if isinstance(effort, str) and effort.strip():
        out["reasoning_effort"] = effort.strip()
    dfmt = data.get("document_format")
    if isinstance(dfmt, str) and dfmt.strip():
        out["document_format"] = dfmt.strip()
    for k in ("context_window",):
        v = data.get(k)
        if isinstance(v, int) and v > 0:
            out[k] = v
    temperature = data.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        out["temperature"] = float(temperature)
    max_tokens = data.get("max_tokens")
    if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) \
            and max_tokens > 0:
        out["max_tokens"] = max_tokens
    extra_body = data.get("extra_body")
    if isinstance(extra_body, dict) and extra_body:
        out["extra_body"] = extra_body
    headers = data.get("default_headers")
    if isinstance(headers, dict) and headers:
        out["default_headers"] = headers
    pricing = data.get("pricing")
    if isinstance(pricing, dict) and pricing:
        # keep numeric entries only; LLMConfig validates the exact contract
        out["pricing"] = {k: v for k, v in pricing.items()
                          if isinstance(v, (int, float))
                          and not isinstance(v, bool)}
    cm = data.get("cached_models")
    if isinstance(cm, list) and cm:
        out["cached_models"] = [str(m) for m in cm if str(m).strip()]
    return out


def _clean_favorites(raw: Any, profiles: dict) -> list[str]:
    """Validated ``profile:model`` refs pointing at live profiles only."""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or ":" not in item:
            continue
        profile, _, model = item.partition(":")
        if profile in profiles and model.strip() and item not in out:
            out.append(item)
    return out


class ProfileStore:
    """Read/modify the profile file; every mutation rewrites it via an
    atomic temp-file replace (the previous version survives as ``.bak``)
    with owner-only perms — the file holds every saved API key."""

    def __init__(self, path: Path | None = None):
        self.path = path or config_file()

    # -- load / save ----------------------------------------------------------

    def _read_json(self, path: Path):
        """Parsed JSON at *path*, or None when unreadable/corrupt."""
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None

    def load(self) -> dict:
        """Normalized ``{"active", "profiles", "favorites"}``.

        A corrupt main file falls back to the ``.bak`` left by the last
        atomic save before degrading to empty — a bad edit or a torn write
        costs the edit, not every saved profile. Favorites whose profile no
        longer exists are pruned here, so every read (and the save round
        trips built on it) never sees ghost entries.
        """
        data = self._read_json(self.path)
        if data is None:
            data = self._read_json(
                self.path.parent / (self.path.name + ".bak"))
        if data is None or not isinstance(data, dict):
            return {"active": None, "profiles": {}, "favorites": []}
        if "profiles" not in data:  # legacy flat triple → profile "default"
            endpoint = _clean_endpoint(data)
            if not endpoint:
                return {"active": None, "profiles": {}, "favorites": []}
            return {"active": DEFAULT_PROFILE,
                    "profiles": {DEFAULT_PROFILE: endpoint},
                    "favorites": []}
        profiles_raw = data.get("profiles")
        profiles = {}
        if isinstance(profiles_raw, dict):
            for name, ep in profiles_raw.items():
                if isinstance(name, str) and valid_name(name) \
                        and isinstance(ep, dict):
                    endpoint = _clean_endpoint(ep)
                    if endpoint:
                        profiles[name] = endpoint
        active = data.get("active")
        if active not in profiles:
            active = next(iter(profiles), None)
        favorites = _clean_favorites(data.get("favorites"), profiles)
        return {"active": active, "profiles": profiles,
                "favorites": favorites}

    def _save(self, data: dict) -> Path:
        fresh_dir = not self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if fresh_dir:
            _restrict_to_owner(self.path.parent, directory=True)
        payload = {"version": 2, "active": data.get("active"),
                   "favorites": data.get("favorites") or [],
                   "profiles": data["profiles"]}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        # Atomic replace: a crash mid-write must never destroy every saved
        # profile (API keys included). The old file survives as .bak for the
        # load-time fallback; a failed rename chain leaves one of the two
        # intact on disk. The temp file is created with mkstemp — unique name
        # (no symlink at a predictable path) and mode 0600 from its first
        # byte; the previous write_text-then-chmod order left every saved
        # key world-readable for a moment, and behind it whenever the
        # permission call failed.
        bak = self.path.parent / (self.path.name + ".bak")
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".",
                                        suffix=".tmp", dir=self.path.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            _restrict_to_owner(tmp)  # Windows: the new file inherited the dir ACL
            if self.path.exists():
                try:
                    os.replace(self.path, bak)
                    _restrict_to_owner(bak)  # the backup holds keys too
                except OSError:
                    pass  # best effort; the main replace below is what matters
            os.replace(tmp, self.path)
        except BaseException:
            tmp.unlink(missing_ok=True)  # never leave a key-bearing temp behind
            raise
        return self.path

    # -- queries --------------------------------------------------------------

    def names(self) -> list[str]:
        return list(self.load()["profiles"])

    def active_name(self, selected: str | None = None) -> str | None:
        data = self.load()
        if selected is not None:
            return selected if selected in data["profiles"] else None
        active: str | None = data["active"]
        return active

    def endpoint(self, name: str | None = None) -> dict:
        """Endpoint dict for *name* (default: the active profile); {} if none.

        Raises SystemExit for an explicitly requested unknown profile — a
        typo'd ``--profile`` must fail loudly, not silently fall back.
        """
        data = self.load()
        if name is None:
            name = data["active"]
        if name is None:
            return {}
        if name not in data["profiles"]:
            known = "、".join(sorted(data["profiles"])) or "（无）"
            raise SystemExit(
                f"未知档案 {name}。可用档案：{known}。"
                "用 lithe config 交互配置，或 lithe config --list 查看。"
            )
        return dict(data["profiles"][name])

    def masked(self, name: str | None = None) -> dict:
        ep = self.endpoint(name)
        ep["api_key"] = masked_key(ep.get("api_key"))
        return ep

    # -- mutations ------------------------------------------------------------

    def upsert(
        self,
        name: str,
        base_url: str,
        api_key: str,
        model: str,
        context_window: int | None = None,
        provider: str | None = None,
        document_format: str | None = None,
        transport: str | None = None,
    ) -> Path:
        if not valid_name(name):
            raise SystemExit(
                f"档案名 {name!r} 不合法（仅限字母、数字、点、下划线、连字符）"
            )
        data = self.load()
        # Start from the existing endpoint so fields the caller doesn't
        # know about — provider, reasoning_effort, document_format, a
        # hand-tuned context_window — survive a re-config instead of being
        # silently erased. The caller's triple always overwrites; a blank
        # model explicitly clears the stored default (the F7 form makes
        # the model optional — /models listings fill the choice later).
        endpoint = dict(data["profiles"].get(name) or {})
        endpoint.update({"api_key": api_key.strip(),
                         "base_url": base_url.strip()})
        if model.strip():
            endpoint["model"] = model.strip()
        else:
            endpoint.pop("model", None)
        if context_window:
            endpoint["context_window"] = int(context_window)
        if provider and provider.strip():
            endpoint["provider"] = provider.strip()
        if document_format and document_format.strip():
            endpoint["document_format"] = document_format.strip()
        if transport and transport.strip():
            endpoint["transport"] = transport.strip()
        # a cached model list is only meaningful for the same endpoint
        if endpoint.get("cached_models") \
                and data["profiles"].get(name, {}).get("base_url") \
                != endpoint["base_url"]:
            endpoint.pop("cached_models", None)
        data["profiles"][name] = {k: v for k, v in endpoint.items() if v is not None}
        if data["active"] is None:
            data["active"] = name
        return self._save(data)

    def set_active(self, name: str) -> bool:
        data = self.load()
        if name not in data["profiles"]:
            return False
        data["active"] = name
        self._save(data)
        return True

    def set_model(self, name: str, model: str) -> bool:
        data = self.load()
        if name not in data["profiles"]:
            return False
        data["profiles"][name]["model"] = model
        self._save(data)
        return True

    def set_provider(self, name: str, provider: str | None) -> bool:
        """Set (or clear, with None/""/``none``/``off``) a profile's provider.

        An unknown name raises the preset module's :class:`ValueError`
        (its message lists the available presets) — a typo'd provider
        must not silently strip the profile's protocol. Returns False
        only for an unknown *profile* name.
        """
        data = self.load()
        if name not in data["profiles"]:
            return False
        endpoint = data["profiles"][name]
        raw = (provider or "").strip()
        if not raw or raw.lower() in ("none", "off"):
            endpoint.pop("provider", None)
        else:
            get_preset: Callable[[str], dict] | None
            try:
                from lithe.bundles.providers import get_preset
            except ImportError:  # kernel not importable in this environment
                get_preset = None
            if get_preset is not None:
                get_preset(raw)  # ValueError on unknown, listing options
            endpoint["provider"] = raw.lower()
        self._save(data)
        return True

    def set_reasoning_effort(self, name: str, effort: str | None) -> bool:
        """Set a profile's reasoning effort; ``None`` clears it.

        ``off`` is stored as the level it is — not asking the model to
        think — rather than cleared, so a profile saved with it keeps
        meaning that after a reload, on a model whose platform knows how
        to say it.
        """
        data = self.load()
        if name not in data["profiles"]:
            return False
        endpoint = data["profiles"][name]
        if effort is None:
            endpoint.pop("reasoning_effort", None)
        else:
            endpoint["reasoning_effort"] = effort.strip()
        self._save(data)
        return True

    def cache_models(self, name: str, models: list[str]) -> bool:
        data = self.load()
        if name not in data["profiles"]:
            return False
        data["profiles"][name]["cached_models"] = list(models)
        self._save(data)
        return True

    def delete(self, name: str) -> bool:
        data = self.load()
        if name not in data["profiles"]:
            return False
        del data["profiles"][name]
        if data["active"] == name:
            data["active"] = next(iter(data["profiles"]), None)
        # favorites pointing at the deleted profile die with it
        data["favorites"] = _clean_favorites(
            data.get("favorites"), data["profiles"])
        self._save(data)
        return True

    # -- favorites -------------------------------------------------------------

    def favorites(self) -> list[str]:
        """Qualified ``profile:model`` refs (pruned to live profiles)."""
        favs: list[str] = self.load()["favorites"]
        return favs

    def set_favorites(self, items: list[str]) -> bool:
        data = self.load()
        data["favorites"] = _clean_favorites(items, data["profiles"])
        self._save(data)
        return True

    def toggle_favorite(self, qualified: str) -> bool | None:
        """Add/remove a qualified ref. Returns the new state (True = now a
        favorite), or None when the ref is malformed / its profile is
        unknown — a typo'd favorite must fail loudly, not save garbage."""
        profile, _, model = (qualified or "").partition(":")
        data = self.load()
        if not model.strip() or profile not in data["profiles"]:
            return None
        ref = f"{profile}:{model.strip()}"
        favs = data["favorites"]
        if ref in favs:
            favs.remove(ref)
            added = False
        else:
            favs.append(ref)
            added = True
        self._save(data)
        return added


def _redirect_warning(url: str) -> str:
    """The loud line for a refused cross-origin redirect (key never left)."""
    return (f"✗ {url} 重定向到其他域名，为保护 API key {REDIRECT_MARK}"
            f"（请把最终地址填为 base_url）")


def _host(url: str) -> str:
    """``host[:port]`` of *url* for diagnostics; the URL itself when it has
    no parsable netloc (then the whole string *is* what the user typed)."""
    try:
        netloc = urlsplit(url).netloc
    except ValueError:  # malformed IPv6 literal and friends
        netloc = ""
    return netloc or url


def _fetch_models_url(url: str, headers: dict,
                      timeout: float) -> tuple[list[str] | None, str | None]:
    """GET *url* and parse ``data[].id`` items: ``(ids, None)`` on success,
    ``(None, reason)`` on any failure — never raises.

    The request and the parse fail differently on purpose: a socket error
    means the endpoint was never reached, a 200 without a ``data`` list
    means it answered something else. Collapsing both into None (the old
    behavior) is what made `lithe models` report 「连不上」 for a 401.
    """
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except HTTPError as exc:
        if redirect_refused(exc):
            return None, _redirect_warning(url)
        if exc.code in (401, 403):
            return None, f"端点拒绝了该 key（HTTP {exc.code}）"
        return None, f"HTTP {exc.code}"
    except (URLError, OSError, TimeoutError, ValueError, HTTPException):
        # URLError and TimeoutError are OSErrors; HTTPException (bad status
        # line, truncated body) is the one network failure urllib does not
        # wrap, and a ValueError here is a URL urllib cannot even open.
        return None, f"连不上 {_host(url)}"
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except ValueError:  # not JSON at all (JSONDecodeError is a ValueError)
        return None, NOT_A_MODEL_LIST
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None, NOT_A_MODEL_LIST
    ids = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.append(item["id"])
        elif isinstance(item, str):
            ids.append(item)
    return (ids, None) if ids else (None, EMPTY_MODEL_LIST)


def _merge_default_headers(defaults: Any, auth: dict[str, str]) -> dict[str, str]:
    """Profile ``default_headers`` *under* the computed *auth* headers.

    A gateway that needs extra headers on every request (a tenant id, a
    router tag) refuses a listing that lacks them just like it refuses a
    chat call, so the models request carries the same ones. HTTP names
    are case-insensitive, so the merge compares lowercased keys: a profile
    header colliding with ``Authorization`` / ``x-api-key`` /
    ``anthropic-version`` (a stale key, a typo) loses to the credential
    this module computed.
    """
    if not isinstance(defaults, dict) or not defaults:
        return auth
    reserved = {name.lower() for name in auth}
    merged = {
        key: value for key, value in defaults.items()
        if isinstance(key, str) and isinstance(value, str)
        and key.lower() not in reserved
    }
    merged.update(auth)
    return merged


def user_agent() -> str:
    """This CLI's name on the wire: ``lithe-cli/<version>``."""
    from . import __version__

    return f"lithe-cli/{__version__}"


def _known_frontend(name: str) -> bool:
    """Whether the kernel has a wire frontend called *name*."""
    try:
        from lithe.transports import make_transport
    except ImportError:  # kernel not importable in this environment
        return False
    try:
        make_transport(name)
    except ValueError:
        return False
    return True


def provider_preset(provider: Any) -> dict:
    """The kernel's preset for *provider* (config keys only): {} for none,
    an unknown name, or no importable kernel."""
    if not provider:
        return {}
    try:
        from lithe.bundles.providers import get_preset
    except ImportError:  # kernel not importable in this environment
        return {}
    try:
        return get_preset(provider)
    except ValueError:
        return {}


def effective_transport(endpoint: dict, preset: dict | None = None) -> str | None:
    """The wire frontend *endpoint*'s model calls go through, or None.

    The profile's own ``transport`` where the kernel knows that name —
    the host's explicit choice over the preset's — else the transport of
    its provider preset (*preset*, or looked up from ``provider``); a
    missing or unknown provider, and a name the kernel does not know (a
    hand-edited file), say nothing.
    """
    transport = endpoint.get("transport")
    if isinstance(transport, str) and transport.strip() \
            and _known_frontend(transport.strip()):
        return transport.strip()
    if preset is None:
        preset = provider_preset(endpoint.get("provider"))
    chosen = preset.get("transport")
    return chosen if isinstance(chosen, str) else None


def _named(headers: dict[str, str]) -> dict[str, str]:
    """*headers* with this CLI's ``User-Agent`` where nothing else names
    the request — the rule the kernel holds its own model requests to
    (``lithe.wire.name_request``). A ``User-Agent`` already there, a
    profile's ``default_headers`` in any spelling of the name, is left as
    it is."""
    if not any(str(name).lower() == "user-agent" for name in headers):
        headers["User-Agent"] = user_agent()
    return headers


def models_request(endpoint: dict) -> tuple[str, dict[str, str]] | None:
    """Protocol-aware ``(url, headers)`` for a GET ``{base_url}/models``.

    The address is the profile's, else its provider preset's official one
    (a preset-only profile stores none, the way ``load_config`` fills it
    for the model calls). The listing is authenticated the way those model
    calls will be, which is the frontend's own (:func:`effective_transport`):
    the ``messages`` protocol authenticates with ``x-api-key`` +
    ``anthropic-version`` (and takes a ``limit`` so the default 20-model
    page doesn't silently truncate the list); everything else keeps the
    OpenAI-style Bearer header — every vendor frontend the kernel
    registers documents Bearer on its model paths, whichever protocol it
    routes a model through. ``default_headers`` (a profile's extra request
    headers) ride along under the auth headers (see
    :func:`_merge_default_headers`), and the request carries this CLI's
    ``User-Agent`` unless one of them names it (:func:`_named`). None when
    neither the profile nor a preset gives an address, or the key is
    missing.
    """
    preset = provider_preset(endpoint.get("provider"))
    base_url = (endpoint.get("base_url") or preset.get("base_url") or "")
    base_url = str(base_url).rstrip("/")
    api_key = endpoint.get("api_key") or ""
    if not (base_url and api_key):
        return None
    url = f"{base_url}/models"
    headers = {"Authorization": f"Bearer {api_key}"}
    if effective_transport(endpoint, preset) == "messages":
        url = f"{base_url}/models?limit=1000"
        headers = {"x-api-key": api_key,
                   "anthropic-version": "2023-06-01"}
    return url, _named(_merge_default_headers(
        endpoint.get("default_headers"), headers))


def list_models(endpoint: dict,
                timeout: float = 10.0) -> tuple[list[str] | None, str | None]:
    """GET ``{base_url}/models`` for *endpoint* with its protocol's own
    auth (:func:`models_request`): ``(ids, None)``, or ``(None, reason)``.

    *reason* names what actually went wrong, so a caller can show the
    real diagnosis instead of a generic 「连不上」:

    - ``连不上 {host}`` — network / timeout / OS error, or an URL urllib
      cannot open: the endpoint was never reached;
    - ``端点拒绝了该 key（HTTP 401|403）`` — it was reached, and refused
      the credential;
    - ``HTTP {code}`` — any other HTTP error;
    - the redirect warning — a cross-origin redirect was refused
      (:class:`_CredentialGuard`), so the key never left the origin;
    - ``响应不是模型列表`` — HTTP 200 whose body has no ``data`` list;
    - ``端点返回的模型列表为空`` — a well-formed but empty list.

    Never raises: a listing is a convenience, and endpoints legitimately
    lack ``/models`` or gate it behind different auth.
    """
    request = models_request(endpoint)
    if request is None:
        return None, MISSING_CREDENTIALS
    url, headers = request
    return _fetch_models_url(url, headers, timeout)


def _ids_only(outcome: tuple[list[str] | None, str | None]) -> list[str] | None:
    """``(ids, reason)`` → ``ids`` for the legacy wrappers, keeping their
    one loud side effect: a refused redirect is printed to stderr, since
    callers that only look at the ids would otherwise never learn why."""
    ids, reason = outcome
    if reason and REDIRECT_MARK in reason:
        print(reason, file=sys.stderr)
    return ids


def fetch_models(base_url: str, api_key: str, timeout: float = 10.0) -> list[str] | None:
    """GET ``{base_url}/models`` (Bearer auth) and return the model ids, or
    None on failure.

    Never raises: a listing is a convenience, and endpoints legitimately lack
    ``/models`` or gate it behind different auth.
    """
    return _ids_only(list_models({"base_url": base_url, "api_key": api_key},
                                 timeout))


def fetch_models_for(endpoint: dict, timeout: float = 10.0) -> list[str] | None:
    """List models for a stored profile with its protocol's own auth
    (:func:`models_request`). Both flavors answer with the same
    ``{"data": [{"id": ...}]}`` shape. Never raises: a listing is a
    convenience, and endpoints legitimately lack ``/models`` or gate it
    behind different auth — None on failure.
    """
    return _ids_only(list_models(endpoint, timeout))
