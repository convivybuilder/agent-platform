"""A fake `GA.mint_token` that revokes on the real schedule (E10 S10a revise
round 3, issue_01M5553Z509YEJ30464TXNWRPX).

`_fetch_shipwright_main`'s PR #1254 defect built the `GIT_CONFIG_*` env
inside `with GA.mint_token(...)`, then ran the actual `git fetch` AFTER that
block had already closed — against a token the real `GA.mint_token` had
already revoked. Every existing test passed, because the stub each one used
only ever yielded a string; it never revoked it, so a fetch running after the
block looked identical to one running inside it.

`RevocationLedger.mint_token_stub()` is that same shape PLUS the one fact a
test needs to tell the two apart: the token lands in `_revoked` the instant
the `with` block exits (`finally`, so an exception inside the block still
revokes it) — exactly when the real `GA.mint_token` calls
`revoke_installation_token`. `assert_live` is what a fake `subprocess.run`
calls, with the token it was actually handed, to confirm that didn't already
happen.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable


class RevocationLedger:
    """One per test. Shared between whatever mints the token (a full fake
    `GA.mint_token`, or the real one driven through a stubbed
    `GA.revoke_installation_token`) and whatever asserts on it (a fake
    `subprocess.run`)."""

    def __init__(self) -> None:
        self._revoked: set[str] = set()

    def revoke(self, token: str) -> None:
        self._revoked.add(token)

    def assert_live(self, token: str) -> None:
        assert token not in self._revoked, (
            f"{token!r} was already revoked — the git/gh call ran AFTER its "
            f"mint_token block had closed, not inside it"
        )

    def mint_token_stub(self, *, token: str = "ghs_minted_token",
                        check: "Callable[[str, str], None] | None" = None):
        """A drop-in for `GA.mint_token`: yields `token`, and revokes it in
        this ledger the instant the `with` block exits. `check`, when given,
        runs on `(repo_slug, verb)` before the token is yielded — for a
        test's existing slug/verb assertions."""
        ledger = self

        @contextmanager
        def _fake_mint_token(repo_slug, verb, *, key_path, app_id,
                             label="the install's GitHub App", opener=None):
            if check is not None:
                check(repo_slug, verb)
            try:
                yield token
            finally:
                ledger.revoke(token)

        return _fake_mint_token

    def revoke_installation_token_stub(self, *, result: bool = True):
        """A drop-in for `GA.revoke_installation_token`, for a test that
        drives the REAL `GA.mint_token` (`bin/agentctl`'s own
        `_s3_stub_gh_app_mint`): records the revoke in this ledger and
        returns `result`, the same as the stub it replaces."""
        def _fake_revoke(token, opener=None):
            self.revoke(token)
            return result

        return _fake_revoke
