"""Live check: a declared per-consumer budget cap binds on the running gateway
(E17·4, parent epic DoD clause 7 — "A per-consumer budget cap is set on at least
one key and is demonstrated to bind: the capped consumer is refused while
another is not.").

Mints two scratch keys directly through POST /key/generate against the real
gateway, tagged with synthetic consumer names (`synthetic-budget-capped`,
`synthetic-budget-uncapped`): one with a near-zero `max_budget`, one with no
cap at all. Sends a tiny chat completion with the capped key to `gpt5`, the
only model `gateway/config.yaml`'s base `model_list` declares, then keeps
sending (bounded retries with a short sleep) until the capped key is refused —
LiteLLM records spend asynchronously, so the refusal does not necessarily show
up on the first call after the one that pushed spend over the cap. Asserts
that refusal is budget-shaped (its status and error text), then sends the same
request with the uncapped key and asserts it succeeds. Deletes both scratch
keys through POST /key/delete in a `finally` block, however the test ends.
Each key is recorded for cleanup as soon as it is minted, and the whole mint-and-check
sequence runs inside the same `try` so a key minted before a later failure is still
cleaned up. The `finally` block attempts to delete every recorded key independently,
so one failing delete does not stop the others.

The chat completion sent to the capped key asks for `CHAT_MAX_TOKENS` tokens at
`REASONING_EFFORT` reasoning effort, not `max_tokens=1`: gpt5 (`openai/gpt-5`) is a
reasoning model whose reasoning tokens count against `max_tokens` before any visible
output, so a 1-token limit fails every attempt with a 400 before the request ever
completes and the cap has no spend to bind on. 64 tokens is enough for a short reply
after reasoning, and `"minimal"` is the lowest reasoning effort LiteLLM 1.91.5's model
map lists gpt-5 as supporting (`supports_minimal_reasoning_effort: True`,
`supports_none_reasoning_effort: False`); LiteLLM's optional-params resolution for this
model turns `max_tokens` into `max_completion_tokens` and passes `reasoning_effort`
through unchanged (checked against the gateway's own pinned litellm==1.91.5).

The retry loop (`_wait_for_budget_refusal`) tells a budget refusal apart from an
ordinary success and from an unexpected failure: a 2xx continues the loop, since
LiteLLM's spend tracking is asynchronous and the cap may not have bound yet; a
4xx/5xx whose body does not mention "budget" is not a pending refusal and raises at
once with its status and body, instead of being retried into a misleading timeout.

Prints each outcome's status and a short error excerpt; never a key.

The master key is read from llm-gateway.env the same way bin/gateway-mint-keys
reads it (LLM_GATEWAY_CONFIG_DIR / LLM_GATEWAY_ENV_FILE, same defaults), by
loading that script as a module and calling its own `_read_master_key`, so the
two never drift. It is never printed.

Needs: the gateway up at http://127.0.0.1:4000 (or GATEWAY_BASE_URL) with its
database connected, and a working OPENAI_API_KEY so a `gpt5` completion can
actually bill. Skipped by default — it spends real (tiny) money and depends on
LiteLLM's asynchronous spend-tracking timing, neither of which belongs in the
CI gate. Run by hand:

    AGENTCTL_LIVE_GATEWAY_BUDGET=1 .venv/bin/python -m pytest \\
        tests/live/test_gateway_budget_cap_live.py -s
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("AGENTCTL_LIVE_GATEWAY_BUDGET") != "1",
    reason="live gateway budget-cap check: set AGENTCTL_LIVE_GATEWAY_BUDGET=1 to mint "
           "real scratch keys and spend real (tiny) money against the running gateway",
)

REPO = Path(__file__).resolve().parent.parent.parent
MINT_SCRIPT = REPO / "bin" / "gateway-mint-keys"
GATEWAY_URL = os.environ.get("GATEWAY_BASE_URL", "http://127.0.0.1:4000")
MODEL = "gpt5"  # the only model gateway/config.yaml's base model_list declares
TINY_BUDGET = 0.000001
MAX_ATTEMPTS = 20
RETRY_SLEEP_SECONDS = 2
CHAT_MAX_TOKENS = 64  # enough for a short reply after reasoning; see module docstring
REASONING_EFFORT = "minimal"  # the lowest effort LiteLLM's model map lists gpt-5 as supporting


def _load_mint_module():
    # bin/gateway-mint-keys has no .py suffix, so it is loaded by path, the
    # same way tests/test_gateway_mint_keys.py loads bin/agentctl.
    loader = importlib.machinery.SourceFileLoader("gateway_mint_keys_live", str(MINT_SCRIPT))
    spec = importlib.util.spec_from_loader("gateway_mint_keys_live", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture()
def master_key():
    """The real master key, read exactly as bin/gateway-mint-keys reads it. Never
    logged or returned in any assertion message."""
    mint_module = _load_mint_module()
    home = Path(os.path.expanduser("~"))
    config_dir = os.environ.get("LLM_GATEWAY_CONFIG_DIR") or str(home / ".config" / "convivy")
    env_file = os.environ.get("LLM_GATEWAY_ENV_FILE") or os.path.join(config_dir, "llm-gateway.env")
    return mint_module._read_master_key(env_file)


def _request(path, token, body):
    return urllib.request.Request(
        GATEWAY_URL.rstrip("/") + path,
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )


def _generate_key(master_key, consumer, max_budget=None, budget_duration=None):
    payload = {"metadata": {"consumer": consumer}}
    if max_budget is not None:
        payload["max_budget"] = max_budget
    if budget_duration is not None:
        payload["budget_duration"] = budget_duration
    with urllib.request.urlopen(_request("/key/generate", master_key, payload), timeout=30) as resp:
        return json.load(resp)["key"]


def _delete_key(master_key, key):
    with urllib.request.urlopen(_request("/key/delete", master_key, {"keys": [key]}), timeout=30) as resp:
        resp.read()


def _chat_completion(key):
    """POST one tiny chat completion with `key`. Returns (status, body text)."""
    payload = {
        "model": MODEL,
        "messages": [{"role": "user", "content": "say hi"}],
        "max_tokens": CHAT_MAX_TOKENS,
        "reasoning_effort": REASONING_EFFORT,
    }
    try:
        with urllib.request.urlopen(_request("/chat/completions", key, payload), timeout=60) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class UnexpectedGatewayResponse(AssertionError):
    """A capped-key attempt that is neither a 2xx nor a budget-shaped refusal —
    an unexpected failure the retry loop must not mistake for 'not refused yet'."""


def _wait_for_budget_refusal(attempt_fn, max_attempts=MAX_ATTEMPTS,
                              sleep_seconds=RETRY_SLEEP_SECONDS, sleep=time.sleep):
    """Call `attempt_fn()` (no args, returns `(status, text)`) until it reports a
    budget-shaped refusal, and return that `(status, text)`.

    A 2xx continues the loop: LiteLLM's spend tracking is asynchronous, so the cap
    may not have bound yet. A 4xx/5xx whose body does not mention "budget" is an
    unexpected failure, not a pending refusal, and raises `UnexpectedGatewayResponse`
    at once instead of being retried into a misleading timeout. Exhausting
    `max_attempts` on nothing but 2xx responses raises a plain `AssertionError`."""
    for attempt in range(max_attempts):
        status, text = attempt_fn()
        print(f"capped key attempt {attempt}: status={status} body={text[:200]!r}")
        if status >= 400:
            if "budget" in text.lower():
                return status, text
            raise UnexpectedGatewayResponse(
                f"capped key attempt {attempt} failed unexpectedly: "
                f"status={status} body={text[:200]!r}")
        sleep(sleep_seconds)
    raise AssertionError(
        f"the capped key was never refused after {max_attempts} attempts "
        f"({max_attempts * sleep_seconds}s); LiteLLM's asynchronous spend "
        "tracking may need more time, or the cap did not bind")


def test_a_capped_key_is_refused_once_its_budget_is_exceeded_while_an_uncapped_key_is_not(master_key):
    minted = []  # [(consumer, key)], appended as soon as each key is minted
    try:
        capped_key = _generate_key(
            master_key, "synthetic-budget-capped", max_budget=TINY_BUDGET, budget_duration="30d")
        minted.append(("synthetic-budget-capped", capped_key))
        uncapped_key = _generate_key(master_key, "synthetic-budget-uncapped")
        minted.append(("synthetic-budget-uncapped", uncapped_key))

        status, text = _wait_for_budget_refusal(lambda: _chat_completion(capped_key))
        assert status in (400, 401, 403, 429), f"unexpected refusal status {status}: {text[:200]!r}"
        assert "budget" in text.lower(), f"refusal was not budget-shaped: {text[:200]!r}"

        status, text = _chat_completion(uncapped_key)
        print(f"uncapped key: status={status} body={text[:200]!r}")
        assert status == 200, f"the uncapped key was refused: {status} {text[:200]!r}"
    finally:
        # Each delete is independently guarded so one failure does not skip the rest.
        for consumer, key in minted:
            try:
                _delete_key(master_key, key)
            except urllib.error.HTTPError as exc:
                print(f"cleanup: /key/delete for {consumer} answered HTTP {exc.code}; "
                      "a scratch key is left on the gateway")
            except (urllib.error.URLError, OSError) as exc:
                print(f"cleanup: /key/delete for {consumer} failed ({exc}); "
                      "a scratch key is left on the gateway")
