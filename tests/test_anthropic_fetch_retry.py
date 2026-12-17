"""Anthropic no-data retry: ``fetch_account_usage`` swallows every exception, so the plugin
retries once through Hermes's own Anthropic fetcher, which raises, to recover a transient miss
and to record why the GET failed. Offline: the fake ``agent.account_usage`` module stands in for
Hermes; nothing touches the real state file or the network.
"""
import logging
import sys
import time
import types

from test_init_queue import _load_plugin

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


def _install(monkeypatch, native, direct, remembered=None):
    """Fake Hermes: ``native(p)`` backs fetch_account_usage; ``direct`` (callable or None for
    'absent on this Hermes') backs _fetch_anthropic_account_usage."""
    calls = {"native": [], "direct": 0}

    def fetch_account_usage(p):
        calls["native"].append(p)
        return native(p)

    au = types.ModuleType("agent.account_usage")
    au.fetch_account_usage = fetch_account_usage
    if direct is not None:
        def _direct():
            calls["direct"] += 1
            return direct()
        au._fetch_anthropic_account_usage = _direct
    cache = types.ModuleType("agent.account_usage_cache")
    cache.remember_account_usage = lambda p, s, **kw: (remembered if remembered is not None else []).append((p, s))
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
    plugin_mod.refresh(only={"anthropic"})
    slot, st = _core_slot(core_mod, tmp_home)
    assert slot["error"] is None and slot["last_ok_at"]
    assert st["fetch_log"][-1][1:] == ["anthropic", "ok"]
    assert calls["direct"] == 1
    assert remembered and remembered[0][0] == "anthropic"  # native success upkeep preserved


def test_rate_limit_recorded_without_request_details(tmp_path, monkeypatch, caplog):
    tmp_home = tmp_path / ".hermes"
    plugin_mod, core_mod = _load_plugin(tmp_home, monkeypatch)

    def limited():
        raise _HTTPStatusError(429, {"retry-after": "30"})
    _install(monkeypatch, native=lambda p: None, direct=limited)
    with caplog.at_level(logging.DEBUG):
        plugin_mod.refresh(only={"anthropic"})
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
    _install(monkeypatch, native=lambda p: None, direct=lambda: None)  # no credential resolves
    plugin_mod.refresh(only={"anthropic"})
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
