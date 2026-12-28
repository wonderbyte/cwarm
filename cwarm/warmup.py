"""Warm a single account: (optionally switch) -> settle -> send message (FR4).

Two launch modes for switcher-backed agents: `run` (default) sends via `cswap run`,
which leaves the active login alone; `switch` swaps the active account first.

The send is just the agent's configured command with the message appended
(`claude -p "Hi"`). If the agent has a switcher, we switch to the target account
first; a fresh process then reads the swapped credentials at startup, so no
interactive restart is needed — the `settle_seconds` delay covers the write race.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from types import ModuleType

from . import cswap
from .agent import get_agent, get_switcher
from .config import Account
from .cswap import CswapError
from .log import log_attempt, log_event

# Outcomes (FR11)
OK = "ok"
FAILED = "failed"
SKIPPED = "skipped"

_SEND_TIMEOUT = 180  # seconds for a single warmup message
_SEND_ERRORS = (CswapError, OSError, subprocess.SubprocessError, RuntimeError)


@dataclass(frozen=True)
class WarmResult:
    account_id: str
    outcome: str
    reset: str | None = None
    error: str | None = None


def warm_account(account: Account, *, backup_current: bool = True) -> WarmResult:
    """Switch to `account` (if its agent switches), settle, and anchor its window.

    `backup_current=False` tells the switcher not to snapshot the credentials it
    is switching away from — set by the caller when the account currently live
    just failed to authenticate, so its live credentials are wreckage that must
    not overwrite a good stored snapshot.
    """
    agent = get_agent(account.agent)
    switcher = get_switcher(agent.switcher)

    if account.skip_if_warm and switcher:
        try:
            listed = _listed(switcher, account)
            if listed and listed.setup_token:
                # cswap's header probe is itself an inference request, so an open
                # window on a setup-token account proves nothing about our schedule.
                log_event("skip-if-warm-ignored", account=account.id, reason="setup-token")
            elif listed and listed.window_open:
                log_attempt(account.id, SKIPPED, error="already-warm")
                return WarmResult(account.id, SKIPPED, error="already-warm")
        except CswapError as exc:
            # Can't tell if warm — fall through and warm it rather than skip blindly.
            log_attempt(account.id, "warn", error=f"skip-check-failed: {exc}")

    run_mode = uses_run(account)
    args = agent.command[1:] if run_mode else agent.command
    if account.model:
        args = (*args, "--model", account.model)
    command = (*cswap.run_prefix(account.id), *args) if run_mode else args

    try:
        if switcher and not run_mode:
            switcher.switch_to(account.id, backup=backup_current)
            if account.settle_seconds > 0:
                time.sleep(account.settle_seconds)
        _send(command, account.message)
    except _SEND_ERRORS as exc:
        result = WarmResult(account.id, FAILED, error=_summary(exc))
        log_attempt(account.id, FAILED, error=result.error)
        return result

    reset = _reset(switcher, account if run_mode else None)
    log_attempt(account.id, OK, reset=reset)
    return WarmResult(account.id, OK, reset=reset)


def uses_run(account: Account) -> bool:
    """True when `account` is warmed via `cswap run` rather than by switching."""
    return account.launch == "run" and get_agent(account.agent).switcher == "cswap"


def uses_switch(account: Account) -> bool:
    """True when warming `account` swaps its switcher's active account."""
    return get_agent(account.agent).switcher is not None and not uses_run(account)


def _error_lines(text: str | None) -> list[str]:
    # cswap run announces itself on stderr ("Launching Account-N ..."); that is
    # not the error, so drop it when picking the summary line.
    lines = (text or "").strip().splitlines()
    return [ln for ln in lines if ln.strip() and not ln.startswith("Launching ")]


def _send(command: tuple[str, ...], message: str) -> None:
    """Send one non-interactive warmup message via the agent's CLI."""
    proc = subprocess.run([*command, message], capture_output=True, text=True, timeout=_SEND_TIMEOUT)
    if proc.returncode != 0:
        detail = _error_lines(proc.stderr) or _error_lines(proc.stdout)
        raise RuntimeError(detail[-1] if detail else f"{command[0]} exited {proc.returncode}")


def _listed(switcher: ModuleType, account: Account):
    """The switcher's live record for `account` (skip-if-warm, FR6), or None."""
    return next((a for a in switcher.list_accounts() if a.matches(account.id)), None)


def _reset(switcher: ModuleType | None, account: Account | None = None) -> str | None:
    """Window reset time for the log line.

    With `account` (run mode) read that account's own entry from the switcher's
    list; otherwise read the active account, which is the one just switched to.

    A freshly-anchored window takes a few seconds to show up in `cswap --status`,
    so poll briefly rather than reading once and missing it.
    """
    if switcher is None:
        return None
    for attempt in range(4):
        try:
            current = _listed(switcher, account) if account else switcher.status()
        except CswapError:
            return None
        if current and current.window_reset:
            return current.window_reset
        if attempt < 3:
            time.sleep(2)
    return None


def _summary(exc: Exception) -> str:
    text = str(exc).strip().replace("\n", " ")
    return text[:200] if text else exc.__class__.__name__
