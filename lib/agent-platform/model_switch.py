"""Whether a model can be switched to, and the one record of each switch
(E27 slice 1, CQ·764).

E27 lets the operator move a running agent onto another model and have it
finish its task. Every later slice (the dispatched-run switch itself, the
cost records, the co-session switch) needs one place that answers the
feasibility question, so a dispatch's `--model` override and a running run's
`switch-model` refuse on the same condition instead of drifting apart.

`refusal()` does NOT own the low-level checks (is this model known at all,
is its gateway provider enabled, is there a credential for it, is the
gateway reachable): those already live in `bin/agentctl`, next to the
Keychain read and the model/provider tables they depend on, and a second
copy here would be a second place for the two to disagree. They are passed
in as callables instead — the same functions `bin/agentctl`'s own dispatch
path already calls, so a test that monkeypatches one of them for a dispatch
test keeps working, and `_spawn_override_preflight`'s refusal messages for
these four conditions are unchanged by moving the ORDER and the NAMING of
the conditions here.

The Codex branch is the one check this module owns outright: `codex login
status`'s exit code, nothing else. It never reads Codex's own auth file —
that file's contents are not this module's business, and reading it would
make every test that exercises this branch need a real Codex login instead
of a stubbed `codex` binary on PATH.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Callable

import ledger as LG
import signal_client as SC
import telemetry as T

# The refusal conditions `refusal()` can name. Fixed order below; this tuple
# is for a caller/test that wants to assert against the whole set rather than
# one literal at a time.
CONDITIONS = ("does-not-exist", "provider-disabled", "no-credential", "lane-unreachable")

MODEL_SWITCHES_LOG_NAME = "model-switches.jsonl"


def refusal(
    model: str,
    *,
    model_known: Callable[[str], bool],
    is_gateway_model: Callable[[str], bool],
    provider_refusal_for: "Callable[[str], str | None]",
    gateway_virtual_key: Callable[[], str],
    gateway_reachable: Callable[[], bool],
    gateway_url: Callable[[], str],
    credential_error: "type[BaseException]" = Exception,
    is_codex_model: "Callable[[str], bool] | None" = None,
    codex_dispatch_refusal: "Callable[[str], str | None] | None" = None,
) -> "tuple[str, str] | None":
    """Why `model` cannot be switched to (dispatched onto, or a running run
    switched onto), as `(condition, message)`, or None to permit.

    Checked in this fixed order, unchanged from `_spawn_override_preflight`'s
    own prior order for the first three (the fourth, `lane-unreachable`, was
    its fourth too — the rename is cosmetic):

    1. `does-not-exist` — `model_known(model)` is False. Universal: applies
       to every model family, not only a gateway one.
    2. `provider-disabled` — `provider_refusal_for(model)` names a disabled
       gateway provider. Gateway models only.
    3. `no-credential` — `gateway_virtual_key()` raises `credential_error`
       (gateway), or, in the Codex branch below, no active `codex login`
       session.
    4. `lane-unreachable` — `gateway_reachable()` is False. Gateway models
       only.

    `is_codex_model`/`codex_dispatch_refusal` are optional and, together,
    add a Codex branch reached only when the model is neither unknown nor
    gateway-served: a caller that means to validate a Codex target (the
    `switch-model` command) passes both; `_spawn_override_preflight` passes
    neither, because dispatch already gates a Codex model separately, later,
    against the recorded conformance-probe pass `codex_dispatch_refusal`
    itself checks — this function must not re-run that gate from an earlier
    call site and risk a different answer for the same model.
    """
    if not model_known(model):
        return ("does-not-exist",
                f"resolves to {SC.sanitise(model, max_len=80)!r}, which this platform does not serve")
    if is_gateway_model(model):
        block = provider_refusal_for(model)
        if block is not None:
            return ("provider-disabled", block)
        try:
            gateway_virtual_key()
        except credential_error:
            return ("no-credential", "no credential covers it")
        if not gateway_reachable():
            return ("lane-unreachable", f"its provider ({gateway_url()}) is unreachable")
        return None
    if (is_codex_model is not None and codex_dispatch_refusal is not None
            and is_codex_model(model)):
        msg = codex_dispatch_refusal(model)
        if msg is not None:
            return ("provider-disabled", msg)
        no_login_reason = _codex_logged_in()
        if no_login_reason is not None:
            return ("no-credential", no_login_reason)
        return None
    return None


# Same timeout value `codex_probe.codex_version`'s own `codex` subprocess call uses.
_CODEX_LOGIN_STATUS_TIMEOUT_S = 30


def _codex_logged_in() -> "str | None":
    """None when the Codex CLI reports an active login; otherwise the reason it
    does not, named so the `no-credential` refusal message says which: a timeout,
    a missing `codex` binary, or a non-zero exit.

    `codex login status`'s own exit code only — never `~/.codex/auth.json`
    itself, which this module must not read or parse. Same `timeout`/`stdin`
    convention as `codex_probe.codex_version`'s own `codex` subprocess call,
    so a stalled network check cannot hang `switch-model` indefinitely."""
    try:
        cp = subprocess.run(["codex", "login", "status"],
                            capture_output=True, text=True, check=False,
                            timeout=_CODEX_LOGIN_STATUS_TIMEOUT_S,
                            stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return "codex login status timed out; no Codex credential is active"
    except OSError:
        return "codex is not on PATH; no Codex credential is active"
    if cp.returncode != 0:
        return "codex login status exited non-zero; no Codex credential is active"
    return None


class SwitchRefused(Exception):
    """`record()` raises this, instead of writing anything, when the target
    run's meta.json already carries `ended_at` at the moment
    `update_meta_with`'s lock is held — found THERE rather than by an
    earlier unlocked read, so a run that ends in the gap between
    `cmd_switch_model`'s own refusal checks and this call is still refused
    rather than recorded (security-reviewer, PR #1295 round 4). Carries the
    `ended_at` value the caller's refusal message names."""

    def __init__(self, ended_at: str):
        self.ended_at = ended_at
        super().__init__(f"run already ended at {ended_at}")


def _build_entry(
    *,
    target: str,
    id: str,
    from_model: "str | None",
    to_model: str,
    reason: str,
    is_gateway_model: Callable[[str], bool],
    is_codex_model: Callable[[str], bool],
) -> dict[str, Any]:
    return {
        "target": target,
        "id": id,
        "from": from_model,
        "to": to_model,
        "from_lane": LG.ledger_lane(from_model, is_gateway_model=is_gateway_model,
                                     is_codex_model=is_codex_model),
        "to_lane": LG.ledger_lane(to_model, is_gateway_model=is_gateway_model,
                                   is_codex_model=is_codex_model),
        "at": T.now_iso(),
        "reason": SC.sanitise(reason, max_len=200),
    }


def record(
    *,
    target: str,
    id: str,
    to_model: str,
    reason: str,
    is_gateway_model: Callable[[str], bool],
    is_codex_model: Callable[[str], bool],
    runs_root: Path,
    from_model: "str | None" = None,
    run_meta_dir: "Path | None" = None,
) -> dict[str, Any]:
    """Append one model-switch record to `runs_root/model-switches.jsonl`
    and, for `target == "run"` with `run_meta_dir` given, the same entry
    onto that run's own `meta.json["model_history"]`.

    `target` is `"run"` or `"session"`; `id` is that run's or that co
    session's own id. `from_lane`/`to_lane` come from `ledger.ledger_lane`,
    the same function the Library's own billing attribution reads, so a
    switch record's lane always matches how the model it names is actually
    billed.

    When `run_meta_dir` is given, `from_model` is read from THAT run's own
    meta.json, and the entry built from it, INSIDE `update_meta_with`'s
    `fn` — under its lock — rather than from the `from_model` parameter
    (unused in that case): a value read earlier, outside the lock, can
    race the dispatcher's own ARCH-131 fail-over rewriting `model` through
    `update_meta` while the run is live, and this call would then record a
    `from`/`from_lane` that is already stale (security-reviewer, PR #1295
    round 4 — the same defect round 3 closed for `model_history` itself,
    at a value read one step earlier on the same path). The run's
    `ended_at` is read in that same locked pass and for the same reason:
    see `SwitchRefused`. The jsonl line is written from the entry the lock
    produced, after `update_meta_with` returns, so the two records always
    name the same model and an aborted switch (a `SwitchRefused` raised
    from inside the lock) writes neither.

    `from_model` is used as given only when `run_meta_dir` is None — the
    `target == "session"` case, and any direct call with no run to read:
    there is no meta.json to read it from there.
    """
    if run_meta_dir is not None:
        captured: list[dict[str, Any]] = []

        def _append_history(cur: dict) -> dict:
            if cur.get("ended_at"):
                raise SwitchRefused(cur["ended_at"])
            entry = _build_entry(
                target=target, id=id, from_model=cur.get("model"), to_model=to_model,
                reason=reason, is_gateway_model=is_gateway_model,
                is_codex_model=is_codex_model,
            )
            captured.append(entry)
            history = list(cur.get("model_history") or [])
            history.append(entry)
            return {"model_history": history}

        T.update_meta_with(run_meta_dir, _append_history)
        entry = captured[0]
    else:
        entry = _build_entry(
            target=target, id=id, from_model=from_model, to_model=to_model,
            reason=reason, is_gateway_model=is_gateway_model,
            is_codex_model=is_codex_model,
        )

    log_path = runs_root / MODEL_SWITCHES_LOG_NAME
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    return entry
