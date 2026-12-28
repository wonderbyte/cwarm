"""`launch` modes: `cswap run` (default) vs `cswap switch`."""

import json
import subprocess

import pytest

from cwarm import cswap, warmup as warmup_mod
from cwarm.config import load_config
from cwarm.schedule import run_batch

SAVED = cswap.ActiveAccount(slot="9", email="saved@x.com", window_reset="10:00")


def _cfg(tmp_path, accounts, defaults=None):
    p = tmp_path / "config.json"
    p.write_text(json.dumps({"defaults": {"settle_seconds": 0, **(defaults or {})}, "accounts": accounts}))
    return load_config(p)


@pytest.fixture
def calls(monkeypatch):
    rec = {"switch": [], "sent": []}
    monkeypatch.setattr(cswap, "switch_to", lambda i, *, backup=True: rec["switch"].append(i))
    monkeypatch.setattr(cswap, "status", lambda: SAVED)
    monkeypatch.setattr(cswap, "list_accounts", lambda: [
        cswap.ListedAccount(slot="3", email="c@x.com", active=False, window_open=True,
                            cred_status="ok", window_reset="15:30"),
    ])
    monkeypatch.setattr(warmup_mod, "_send", lambda command, message: rec["sent"].append((command, message)))
    return rec


def test_run_mode_argv_and_no_switch(tmp_path, calls):
    cfg = _cfg(tmp_path, [{"id": "3", "schedule": "0 5 * * *"}])
    results = run_batch(cfg, ["3"])
    assert results[0].outcome == "ok"
    assert calls["sent"] == [(("cswap", "run", "3", "--", "-p", "--model", "haiku"), "Hi")]
    assert calls["switch"] == []  # no switch, no restore


def test_run_mode_without_model(tmp_path, calls):
    cfg = _cfg(tmp_path, [{"id": "3", "schedule": "0 5 * * *"}], {"model": None})
    run_batch(cfg, ["3"])
    assert calls["sent"][0][0] == ("cswap", "run", "3", "--", "-p")


def test_run_mode_reset_from_warmed_account_not_active(tmp_path, calls):
    cfg = _cfg(tmp_path, [{"id": "3", "schedule": "0 5 * * *"}])
    assert run_batch(cfg, ["3"])[0].reset == "15:30"  # not SAVED's 10:00


def test_switch_mode_unchanged(tmp_path, calls):
    cfg = _cfg(tmp_path, [{"id": "3", "schedule": "0 5 * * *", "launch": "switch"}])
    results = run_batch(cfg, ["3"])
    assert calls["sent"] == [(("claude", "-p", "--model", "haiku"), "Hi")]
    assert calls["switch"] == ["3", "9"]
    assert results[0].reset == "10:00"


def test_mixed_batch_restores(tmp_path, calls):
    cfg = _cfg(tmp_path, [
        {"id": "3", "schedule": "0 5 * * *"},
        {"id": "4", "schedule": "0 6 * * *", "launch": "switch"},
    ])
    run_batch(cfg)
    assert calls["switch"] == ["4", "9"]


def test_run_mode_failure_does_not_affect_switch_trust(tmp_path, calls, monkeypatch):
    backups = []
    monkeypatch.setattr(cswap, "switch_to", lambda i, *, backup=True: backups.append(backup))

    def send(command, message):
        if command[0] == "cswap":
            raise RuntimeError("boom")
    monkeypatch.setattr(warmup_mod, "_send", send)
    cfg = _cfg(tmp_path, [
        {"id": "3", "schedule": "0 5 * * *"},
        {"id": "4", "schedule": "0 6 * * *", "launch": "switch"},
    ])
    results = run_batch(cfg)
    assert [r.outcome for r in results] == ["failed", "ok"]
    assert backups == [True, True]


def test_skip_if_warm_runs_first_in_run_mode(tmp_path, calls):
    cfg = _cfg(tmp_path, [{"id": "3", "schedule": "0 5 * * *", "skip_if_warm": True}])
    assert run_batch(cfg, ["3"])[0].outcome == "skipped"
    assert calls["sent"] == []


def test_send_error_summary_ignores_launching_notice(monkeypatch):
    proc = subprocess.CompletedProcess(
        [], 1, stdout="", stderr="Launching Account-3 (x) [session mode]\nError: bad token\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: proc)
    with pytest.raises(RuntimeError, match="bad token"):
        warmup_mod._send(("cswap", "run", "3", "--", "-p"), "Hi")


def test_send_error_falls_back_to_stdout(monkeypatch):
    proc = subprocess.CompletedProcess(
        [], 1, stdout="Invalid API key", stderr="Launching Account-3 (x) [session mode]\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: proc)
    with pytest.raises(RuntimeError, match="Invalid API key"):
        warmup_mod._send(("cswap", "run", "3", "--", "-p"), "Hi")
