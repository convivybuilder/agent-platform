"""`agentctl crew-scope` — set, clear or seed a crew's `reference_scope` on
the Library's registry (CQ·714, epic E20: "crews read the knowledge base
through the Library, scoped per crew").

Builds against the Library's contract answer of 2026-11-18: `PUT`/`DELETE
/registry/crews/{slug}/reference_scope`, versioned at `Library-Protocol: 1.2`
rather than the `1` every other route here sends (`vault_plane.
PROTOCOL_VERSION`) — a Library that predates the scope route answers 400 from
plain version negotiation, naming the highest minor it knows under its major
(`{"minor": {"1": 1}}`), and a Library new enough to route `/registry/crews/*`
but not `reference_scope` specifically answers 404 with `{"detail": "Not
Found"}`. Both read as "this Library does not serve scopes yet" rather than
as an ordinary refusal.

THE CREDENTIAL IS THE FENCE, NOT THIS MODULE. The scope token lives only in
`SCOPE_TOKEN_PATH`, a root-owned 0600 file no agent process can read and no
agent session can `sudo` to reach — so a crew widening its own scope needs an
operator at a terminal, not a request this command happens to refuse. `bin/
agentctl`'s `cmd_crew_scope` is what actually enforces root (`os.geteuid()`);
this module assumes it already has and never checks again.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

import vault_plane

# Named once; tests point this at a fixture file instead of monkeypatching
# `Path.read_text` globally.
SCOPE_TOKEN_PATH = Path("/var/db/convivy/registry-scope-token")

# The Library's own contract answer of 2026-11-18 — newer than the `1` every
# other route here sends (`vault_plane.PROTOCOL_VERSION`), since this route
# did not exist at `1`.
PROTOCOL_VERSION = "1.2"

_SCOPE_ROUTE = "/registry/crews/{slug}/reference_scope"
_TIMEOUT_S = 10

# The three registry slugs the Library's contract names as reading the whole
# knowledge-base corpus rather than a per-crew slice.
WHOLE_CORPUS_CREWS = ("library", "steward", "bosun")

# Added to every other crew's own projects when seeding its default scope.
SHARED_SEED_PROJECTS = ("platform", "engineering-practice", "knowledge")

SET = "set"
UNCHANGED = "unchanged"
SKIPPED = "skipped"
REFUSED = "refused"


class ScopeTokenError(RuntimeError):
    """`SCOPE_TOKEN_PATH` could not be read, or was empty."""


class ScopeUnreachable(RuntimeError):
    """The Library could not be reached at all (no HTTP status to read)."""


class SeedResult(NamedTuple):
    slug: str
    status: str  # SET, UNCHANGED, SKIPPED or REFUSED
    # For SET/UNCHANGED/SKIPPED, the crew's scope rendered by `render_scope`
    # (SET/UNCHANGED: the Library's `reference_scope` response field for this
    # PUT; SKIPPED: the row's existing `reference_scope`). For REFUSED, the
    # refusal description instead — the two never coexist for one result.
    detail: str = ""


def read_scope_token() -> str:
    """The scope credential, read fresh from `SCOPE_TOKEN_PATH` on every call
    — never cached, and never returned to a caller that would print it."""
    try:
        raw = SCOPE_TOKEN_PATH.read_text()
    except OSError as exc:
        raise ScopeTokenError(
            f"could not read the scope credential at {SCOPE_TOKEN_PATH}: {exc}") from exc
    token = raw.strip()
    if not token:
        raise ScopeTokenError(f"the scope credential at {SCOPE_TOKEN_PATH} is empty")
    return token


def _headers(token: str, *, json_body: bool) -> dict[str, str]:
    out = vault_plane.headers(token=token, json_body=json_body)
    out[vault_plane.PROTOCOL_HEADER] = PROTOCOL_VERSION
    return out


def _scope_request(method: str, slug: str, body: dict[str, Any] | None, *, token: str,
                    opener=None, timeout: float = _TIMEOUT_S) -> tuple[int, Any]:
    """One `PUT` or `DELETE` on `slug`'s `reference_scope`. Returns `(status,
    parsed_body)` for every answer the Library gives, 200 or otherwise; only
    a request that could not be MADE at all (unreachable host, a timeout)
    raises `ScopeUnreachable`.

    `opener` defaults to `None` rather than to `urllib.request.urlopen`
    directly: a default argument is bound once, at function-definition
    time, so binding it to the real `urlopen` there would freeze OUT a
    test's `monkeypatch.setattr(urllib.request, "urlopen", fake)` — the
    lookup below happens at CALL time instead, the same reason `crew_
    roster.push_roster_name` resolves it inside its own body rather than as
    a default."""
    path = _SCOPE_ROUTE.format(slug=urllib.parse.quote(slug, safe=""))
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        vault_plane.library_url(path), method=method, data=data,
        headers=_headers(token, json_body=body is not None))
    try:
        with (opener or urllib.request.urlopen)(req, timeout=timeout) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    except (urllib.error.URLError, OSError) as exc:
        raise ScopeUnreachable(
            f"could not reach the Library for {slug!r}: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw or "{}") \
            if raw else {}
    except ValueError:
        parsed = {}
    return status, parsed


def is_unversioned_library(status: int, body: Any) -> bool:
    """Whether `(status, body)` is a Library that does not serve
    `reference_scope` at all, rather than an ordinary refusal of this
    particular request: the pre-1.2 version-negotiation 400 (names the minor
    it knows, `{"minor": {"1": 1}, ...}`), or a 404 whose body is the bare
    `{"detail": "Not Found"}` a framework emits for an unmatched route."""
    if status == 400 and isinstance(body, dict) and isinstance(body.get("minor"), dict):
        return True
    return status == 404 and body == {"detail": "Not Found"}


def describe_refusal(status: int, body: Any) -> str:
    """The status, the Library's own `error`, its `hint` when given, and its
    `unknown` list when given, as one line for a refusal this is not already
    telling apart as `is_unversioned_library`."""
    message = (body.get("error") if isinstance(body, dict) else None) or "no error given"
    out = f"HTTP {status}: {message}"
    hint = body.get("hint") if isinstance(body, dict) else None
    if hint:
        out += f" ({hint})"
    unknown = body.get("unknown") if isinstance(body, dict) else None
    if unknown:
        out += f" — unknown: {', '.join(unknown)}"
    return out


def render_scope(scope: dict[str, Any]) -> str:
    """A `reference_scope` dict (the Library's 1.2 contract shape, either
    `{"all": True}` or `{"projects": [...]}`), rendered for a human: `all`,
    or the comma-joined project list."""
    if scope.get("all"):
        return "all"
    return ", ".join(scope.get("projects") or [])


def parse_projects_arg(raw: str) -> list[str]:
    """`--projects a,b,c` as a non-empty list of distinct, stripped names.
    Refuses an empty list itself — the Library refuses one too, but this
    command refuses it before making any request."""
    names: list[str] = []
    for piece in raw.split(","):
        name = piece.strip()
        if name and name not in names:
            names.append(name)
    if not names:
        raise ValueError("--projects needs at least one project name")
    return names


def set_projects_scope(slug: str, names: list[str], *, token: str,
                       opener=None) -> tuple[int, Any]:
    return _scope_request("PUT", slug, {"projects": list(names)}, token=token, opener=opener)


def set_all_scope(slug: str, *, token: str, opener=None) -> tuple[int, Any]:
    return _scope_request("PUT", slug, {"all": True}, token=token, opener=opener)


def clear_scope(slug: str, *, token: str, opener=None) -> tuple[int, Any]:
    return _scope_request("DELETE", slug, None, token=token, opener=opener)


def _own_kb_projects(unit: dict[str, Any]) -> list[str]:
    """A crew's own KB projects: its `kb_project`, every `kb_project` inside
    `kb_project_by_repo`'s values, every `kb_project` inside
    `kb_scope_exceptions`'s values, and every entry of `adr_kb_projects` —
    de-duplicated in first-seen order, with null or empty values dropped."""
    found: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value and value not in found:
            found.append(value)

    add(unit.get("kb_project"))
    for entry in (unit.get("kb_project_by_repo") or {}).values():
        if isinstance(entry, dict):
            add(entry.get("kb_project"))
    for entry in (unit.get("kb_scope_exceptions") or {}).values():
        if isinstance(entry, dict):
            add(entry.get("kb_project"))
    for entry in unit.get("adr_kb_projects") or []:
        add(entry)
    return found


def default_scope_body(slug: str, unit: dict[str, Any]) -> dict[str, Any]:
    """The `PUT` body `--seed-defaults` sends for `slug`: `{"all": True}` for
    a whole-corpus crew, else its own KB projects plus `SHARED_SEED_
    PROJECTS`, sorted for a deterministic body."""
    if slug in WHOLE_CORPUS_CREWS:
        return {"all": True}
    names = sorted(set(_own_kb_projects(unit)) | set(SHARED_SEED_PROJECTS))
    return {"projects": names}


def seed_defaults(raw_registry: dict[str, Any], *, token: str,
                  opener=None) -> list[SeedResult]:
    """Seed every crew in `raw_registry` (a `GET /registry` document, meta
    keys (`_products`, `_scopes`, …) included and skipped here) whose row has
    no `reference_scope` yet. A refusal for one crew is recorded and seeding
    continues with the next.

    Every SET/UNCHANGED/SKIPPED result carries the crew's scope, rendered by
    `render_scope`, so the caller can print what each crew was granted —
    SET/UNCHANGED read it from the Library's own response body (the `PUT`'s
    `reference_scope` field), not from the body this function sent, since
    the two could in principle differ; SKIPPED reads it from the row's
    existing `reference_scope`."""
    results = []
    for slug in sorted(k for k in raw_registry if not k.startswith("_")):
        unit = raw_registry[slug]
        existing_scope = unit.get("reference_scope")
        if existing_scope is not None:
            results.append(SeedResult(slug, SKIPPED, render_scope(existing_scope)))
            continue
        body = default_scope_body(slug, unit)
        try:
            status, resp_body = _scope_request("PUT", slug, body, token=token, opener=opener)
        except ScopeUnreachable as exc:
            results.append(SeedResult(slug, REFUSED, str(exc)))
            continue
        if is_unversioned_library(status, resp_body):
            results.append(SeedResult(slug, REFUSED, "this Library does not serve scopes yet"))
            continue
        if status == 200:
            resp_dict = resp_body if isinstance(resp_body, dict) else {}
            changed = resp_dict.get("changed", True)
            granted = render_scope(resp_dict.get("reference_scope") or {})
            results.append(SeedResult(slug, SET if changed else UNCHANGED, granted))
        else:
            results.append(SeedResult(slug, REFUSED, describe_refusal(status, resp_body)))
    return results
