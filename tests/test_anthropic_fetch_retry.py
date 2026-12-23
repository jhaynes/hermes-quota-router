"""Anthropic no-data retry: ``fetch_account_usage`` swallows every exception, so the plugin
retries once through Hermes's own Anthropic fetcher, which raises, to recover a transient miss
and to record why the GET failed. Offline: the fake ``agent.account_usage`` module stands in for
Hermes; nothing touches the real state file or the network.
"""
import logging
import sys
import time
import types

import pytest
from test_init_queue import _load_plugin

_UNSET = object()

TOKEN_MARKER = "sk-ant-oat01-SYNTHETIC-DO-NOT-LEAK"


def _good(now):
    return types.SimpleNamespace(
        fetched_at=now, unavailable_reason=None, plan=None, details=[],
        windows=[types.SimpleNamespace(label="Current week", used_percent=10.0, resets_at=None)])


class _HTTPStatusError(Exception):
    """Shaped like httpx.HTTPStatusError: a response with status_code and headers; its text
    carries request details that must never reach state or logs."""

    def __init__(self, status, headers=None):
        super().__init__(f"Client error '{status}' for url 'https://api.anthropic.com/api/oauth/usage' "
                         f"Authorization: Bearer {TOKEN_MARKER}")
        self.response = types.SimpleNamespace(status_code=status, headers=headers or {})


class _ReadTimeout(Exception):
    pass


def _install(monkeypatch, native, direct, remembered=None, on_error=False):
    """Fake Hermes: ``native(p)`` backs fetch_account_usage; ``direct`` (callable or None for
    'absent on this Hermes') backs _fetch_anthropic_account_usage. ``on_error=True`` models a
    newer Hermes whose fetch_account_usage takes ``on_error``: ``native`` may then raise, and the
    fake hands the exception to ``on_error`` and returns None, as the real boundary does."""
    calls = {"native": [], "direct": 0}

    if on_error:
        def fetch_account_usage(p, *, on_error=None):
            calls["native"].append(p)
            try:
                return native(p)
            except Exception as exc:  # noqa: BLE001 -- mirrors Hermes's fail-open boundary
                if on_error is not None:
                    on_error(exc)
                return None
    else:
        def fetch_account_usage(p):
            calls["native"].append(p)
            return native(p)

    au = types.ModuleType("agent.account_usage")
    au.fetch_account_usage = fetch_account_usage
    if direct is not None:
        def _direct():
            calls["direct"] += 1
            calls["direct_at"] = time.monotonic()
            return direct()
        au._fetch_anthropic_account_usage = _direct
    cache = types.ModuleType("agent.account_usage_cache")

    def remember_account_usage(p, s, *, identity_id=_UNSET, base_url=_UNSET, started_monotonic=_UNSET):
        # Hermes's real keyword-only signature, so keyword detection sees what production sees.
        kw = {k: v for k, v in (("identity_id", identity_id), ("base_url", base_url),
                                ("started_monotonic", started_monotonic)) if v is not _UNSET}
        (remembered if remembered is not None else []).append((p, s, kw))
    cache.remember_account_usage = remember_account_usage
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.account_usage", au)
    monkeypatch.setitem(sys.modules, "agent.account_usage_cache", cache)
    return calls


def _core_slot(core_mod, tmp_home, p="anthropic"):
    st = core_mod.read_state(tmp_home / "cache" / "quota-router" / "state.json")
    return st["providers"][p]["fetch"]["core"], st


def test_native_miss_recovered_by_direct_retry(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()
    remembered = []
    calls = _install(monkeypatch, native=lambda p: None if p == "anthropic" else _good(now),
                     direct=lambda: _good(now), remembered=remembered)
    before = time.monotonic()
    plugin_mod.refresh(only={"anthropic"})
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"] is None and slot["last_ok_at"]
    assert st["fetch_log"][-1][1:] == ["anthropic", "ok"]
    assert calls["direct"] == 1
    assert remembered and remembered[0][0] == "anthropic"  # native success upkeep preserved
    # stamped with when the retry STARTED, so a later-started fetch that landed first is kept
    started = remembered[0][2].get("started_monotonic")
    assert isinstance(started, float) and before <= started <= calls["direct_at"]  # before the GET
    assert "identity_id" not in remembered[0][2]  # provider-wide slot, like the native path


def test_rate_limit_recorded_without_request_details(tmp_path, monkeypatch, caplog):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def limited():
        raise _HTTPStatusError(429, {"retry-after": "30"})
    calls = _install(monkeypatch, native=lambda p: None, direct=limited)
    with caplog.at_level(logging.DEBUG):
        plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 1  # exactly one retry on the failure path
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"]["kind"] == "fetch_error"
    assert "HTTP 429 (retry-after 30s)" in slot["error"]["message"]
    assert TOKEN_MARKER not in repr(st) and TOKEN_MARKER not in caplog.text
    assert "api.anthropic.com" not in slot["error"]["message"]


def test_non_http_failure_records_type_name_only(tmp_path, monkeypatch, caplog):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def timeout():
        raise _ReadTimeout(f"read timed out; Bearer {TOKEN_MARKER}")
    _install(monkeypatch, native=lambda p: None, direct=timeout)
    with caplog.at_level(logging.DEBUG):
        plugin_mod.refresh(only={"anthropic"})
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"]["message"].endswith("_ReadTimeout")
    assert TOKEN_MARKER not in repr(st) and TOKEN_MARKER not in caplog.text


def test_non_numeric_retry_after_is_dropped(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def limited():
        raise _HTTPStatusError(503, {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    _install(monkeypatch, native=lambda p: None, direct=limited)
    plugin_mod.refresh(only={"anthropic"})
    slot, _ = _core_slot(core_mod, tmp_home)
    assert slot["error"]["message"].endswith("HTTP 503")


def test_native_success_never_calls_the_direct_fetcher(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()

    def tripwire():
        raise AssertionError("direct fetcher must not run after a native success")
    calls = _install(monkeypatch, native=lambda p: _good(now), direct=tripwire)
    plugin_mod.refresh()
    assert calls["direct"] == 0
    assert _core_slot(core_mod, tmp_home)[0]["error"] is None


def test_no_credential_or_older_hermes_keeps_native_no_data(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    calls = _install(monkeypatch, native=lambda p: None, direct=lambda: None)  # no credential resolves
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 1
    assert _core_slot(core_mod, tmp_home)[0]["error"]["kind"] == "no_data"

    tmp_home2 = tmp_path / ".hermes2"
    plugin_mod, core_mod = _load_plugin(tmp_home2, monkeypatch)
    _install(monkeypatch, native=lambda p: None, direct=None)  # helper absent on this Hermes
    plugin_mod.refresh(only={"anthropic"})
    assert _core_slot(core_mod, tmp_home2)[0]["error"]["kind"] == "no_data"


def test_codex_no_data_does_not_use_the_anthropic_retry(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()
    calls = _install(monkeypatch, native=lambda p: _good(now) if p == "anthropic" else None,
                     direct=lambda: _good(now))
    monkeypatch.setattr(plugin_mod, "_codex_pool_credentials", lambda: iter(()))
    plugin_mod.refresh()
    assert calls["direct"] == 0
    assert _core_slot(core_mod, tmp_home, "openai-codex")[0]["error"]["kind"] == "no_data"


# Newer Hermes: fetch_account_usage(on_error=) names the native failure, so the plugin knows
# whether a retry can help before spending a second request.

def test_native_rate_limit_is_recorded_without_a_second_request(tmp_path, monkeypatch, caplog):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def limited(p):
        raise _HTTPStatusError(429, {"retry-after": "45"})

    def tripwire():
        raise AssertionError("a rate-limited endpoint must not get an immediate second request")
    calls = _install(monkeypatch, native=limited, direct=tripwire, on_error=True)
    with caplog.at_level(logging.DEBUG):
        plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 0
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"]["kind"] == "fetch_error"
    assert slot["error"]["message"].endswith("HTTP 429 (retry-after 45s)")
    assert TOKEN_MARKER not in repr(st) and TOKEN_MARKER not in caplog.text


def test_native_transient_failure_still_retries_once(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()

    def flaky(p):
        raise _ReadTimeout("read timed out")
    calls = _install(monkeypatch, native=flaky, direct=lambda: _good(now), on_error=True)
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 1
    assert _core_slot(core_mod, tmp_home)[0]["error"] is None


def test_native_no_credential_without_error_skips_the_retry(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def tripwire():
        raise AssertionError("no native error means no credential: a retry cannot help")
    calls = _install(monkeypatch, native=lambda p: None, direct=tripwire, on_error=True)
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 0
    assert _core_slot(core_mod, tmp_home)[0]["error"]["kind"] == "no_data"


def test_native_success_on_on_error_hermes_never_retries(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()

    def tripwire():
        raise AssertionError("direct fetcher must not run after a native success")
    calls = _install(monkeypatch, native=lambda p: _good(now), direct=tripwire, on_error=True)
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 0 and calls["native"] == ["anthropic"]
    assert _core_slot(core_mod, tmp_home)[0]["error"] is None


@pytest.mark.parametrize("status", [401, 403])
def test_native_rejected_credential_is_recorded_without_a_second_request(tmp_path, monkeypatch, status):
    # 401: Hermes already made its own refresh attempt inside the native call where one applies,
    # so a retry would only repeat it and the rejected GET. 403: denied; no retry can change it.
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def rejected(p):
        raise _HTTPStatusError(status)

    def tripwire():
        raise AssertionError("a rejected credential must not get an immediate second request")
    calls = _install(monkeypatch, native=rejected, direct=tripwire, on_error=True)
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 0
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"]["kind"] == "fetch_error" and slot["error"]["message"].endswith(f"HTTP {status}")
    assert TOKEN_MARKER not in repr(st)


def test_kwargs_wrapper_over_older_hermes_is_not_handed_on_error(tmp_path, monkeypatch):
    # A (*args, **kwargs) wrapper without functools.wraps says nothing about the wrapped
    # function: passing on_error through it to an older Hermes would raise TypeError.
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()
    calls = _install(monkeypatch, native=lambda p: None, direct=lambda: _good(now))
    au = sys.modules["agent.account_usage"]
    older = au.fetch_account_usage

    def wrapper(*args, **kwargs):
        return older(*args, **kwargs)
    au.fetch_account_usage = wrapper
    plugin_mod.refresh(only={"anthropic"})
    assert calls["direct"] == 1
    assert _core_slot(core_mod, tmp_home)[0]["error"] is None


# A multiplexed Hermes gateway reads credentials only inside a profile's secret scope; a plugin
# hook that fetches outside one gets UnscopedSecretError. That says nothing about the provider:
# the refresh is skipped, not recorded, so it cannot trip the fetch backoff that also gates the
# scheduled (scoped) refresh.

class UnscopedSecretError(RuntimeError):
    """Named like Hermes's ``agent.secret_scope.UnscopedSecretError``."""


def _anthropic_log(core_mod, tmp_home):
    st = core_mod.read_state(tmp_home / "cache" / "quota-router" / "state.json")
    rows = [r for r in st.get("fetch_log", []) if r[1] == "anthropic"]
    core = ((st["providers"].get("anthropic") or {}).get("fetch") or {}).get("core") or {}
    return rows, core.get("error"), st


def test_unscoped_secret_on_the_retry_skips_the_refresh(tmp_path, monkeypatch, caplog):
    # Older Hermes swallows the scope error into None; the raising retry then names it.
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)
    now = time.time()

    def unscoped():
        raise UnscopedSecretError("Hermes could not read this profile's API key")
    calls = _install(monkeypatch, native=lambda p: None if p == "anthropic" else _good(now),
                     direct=unscoped)
    with caplog.at_level(logging.WARNING):
        plugin_mod.refresh()
    rows, error, _ = _anthropic_log(core_mod, tmp_home)
    assert calls["direct"] == 1
    assert rows == [] and error is None  # nothing toward the backoff, no error shown
    assert "usage fetch for anthropic failed" not in caplog.text
    assert _core_slot(core_mod, tmp_home, "openai-codex")[0]["error"] is None  # others unaffected


def test_unscoped_secret_reported_natively_skips_without_a_retry(tmp_path, monkeypatch):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def unscoped(p):
        raise UnscopedSecretError("Hermes could not read this profile's API key")

    def unscoped_direct():
        raise UnscopedSecretError("Hermes could not read this profile's API key")
    calls = _install(monkeypatch, native=unscoped, direct=unscoped_direct, on_error=True)
    plugin_mod.refresh(only={"anthropic"})
    rows, error, _ = _anthropic_log(core_mod, tmp_home)
    assert calls["direct"] == 0  # the same process cannot read it on a second try either
    assert rows == [] and error is None
