"""Offline check for `test_gateway_budget_cap_live.py`'s own retry loop,
`_wait_for_budget_refusal`: a stubbed `attempt_fn` drives it through each of the
three outcomes it must tell apart (budget refusal, ordinary success, unexpected
failure) with no gateway, no sleep and no network.

Always runs (no AGENTCTL_LIVE_GATEWAY_BUDGET gate): this module imports the loop
itself from the live test module, never the network calls it wraps.
"""

import pytest

from test_gateway_budget_cap_live import UnexpectedGatewayResponse, _wait_for_budget_refusal


def _responses(*outcomes):
    """A stub `attempt_fn`: returns each `(status, text)` in `outcomes` in order,
    raising if called more times than there are outcomes to give it."""
    remaining = list(outcomes)

    def attempt_fn():
        assert remaining, "the loop called attempt_fn more times than this stub scripted"
        return remaining.pop(0)

    return attempt_fn


def test_a_budget_shaped_refusal_ends_the_loop_and_is_returned():
    attempt_fn = _responses(
        (200, "ok"),
        (200, "ok"),
        (400, "litellm.BudgetExceededError: budget has been exceeded"),
    )
    status, text = _wait_for_budget_refusal(attempt_fn, sleep=lambda _: None)
    assert status == 400
    assert "budget" in text.lower()


def test_a_2xx_continues_the_loop_rather_than_ending_it():
    calls = []

    def attempt_fn():
        calls.append(len(calls))
        if len(calls) < 3:
            return 200, "ok"
        return 429, "you have exceeded your budget"

    status, text = _wait_for_budget_refusal(attempt_fn, sleep=lambda _: None)
    assert status == 429
    assert len(calls) == 3


def test_a_non_budget_4xx_fails_at_once_rather_than_being_retried():
    attempt_fn = _responses(
        (400, "litellm.BadRequestError: OpenAIException - Could not finish the "
              "message because max_tokens or model output limit was reached. "
              "Please try again with higher max_tokens."),
        (400, "litellm.BudgetExceededError: budget has been exceeded"),
    )
    with pytest.raises(UnexpectedGatewayResponse) as excinfo:
        _wait_for_budget_refusal(attempt_fn, sleep=lambda _: None)
    assert "status=400" in str(excinfo.value)
    assert "max_tokens" in str(excinfo.value)


def test_a_non_budget_5xx_also_fails_at_once():
    attempt_fn = _responses((503, "upstream unavailable"))
    with pytest.raises(UnexpectedGatewayResponse) as excinfo:
        _wait_for_budget_refusal(attempt_fn, sleep=lambda _: None)
    assert "status=503" in str(excinfo.value)


def test_exhausting_every_attempt_on_2xx_responses_raises_plain_assertion_error():
    attempt_fn = _responses((200, "ok"), (200, "ok"), (200, "ok"))
    with pytest.raises(AssertionError) as excinfo:
        _wait_for_budget_refusal(attempt_fn, max_attempts=3, sleep=lambda _: None)
    assert not isinstance(excinfo.value, UnexpectedGatewayResponse)
    assert "never refused after 3 attempts" in str(excinfo.value)
