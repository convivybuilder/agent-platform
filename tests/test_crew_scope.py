"""`agentctl crew-scope <crew> [--projects a,b,c | --all | --clear]` and
`agentctl crew-scope --seed-defaults` (CQ·714, epic E20) — lib/agent-platform/
crew_scope.py has the request shapes and the Library's contract this builds
against.

NO TEST REACHES THE REAL LIBRARY. Each one hands a fake opener to the
command under test — the same seam `tests/test_crew_roster.py` uses, and for
the same reason its own docstring gives: this sandbox's own port-bind
restriction (`socket.bind`: `PermissionError: [Errno 1] Operation not
permitted`) refuses even the pre-existing `_Listener`/`_StubLibrary` real-
server tests in `test_crew_doctor.py`/`test_crew_create.py`, so a real
loopback server is not an option here either.

ONLY SYNTHETIC CREW AND PROJECT NAMES APPEAR BELOW. `crew_scope.
WHOLE_CORPUS_CREWS` and `crew_scope.SHARED_SEED_PROJECTS` name real crews and
real knowledge-base projects in production; every `--seed-defaults` test
monkeypatches both to synthetic values for the duration of that test.
"""
from __future__ import annotations

import argparse
import io
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "agent-platform"))
import crew_scope as CS  # noqa: E402
import vault_plane as VP  # noqa: E402

TOKEN = "made-up-crew-scope-test-token"
CREW = "made-up-crew"


# --- the fake opener ----------------------------------------------------------

class _CIHeaders(dict):
    """A case-insensitive read of `urllib.request.Request.headers` — the real
    `Request.add_header` stores each key through `str.capitalize()`
    (`Library-Protocol` becomes `Library-protocol`), which is harmless on
    the wire (HTTP header names are case-insensitive) but would otherwise
    make an exact-case `.get()` in a test miss a header that was in fact
    sent."""

    def get(self, key, default=None):
        key_lower = key.lower()
        for k, v in self.items():
            if k.lower() == key_lower:
                return v
        return default


class _FakeResponse(io.BytesIO):
    """What `urllib.request.urlopen` returns on success: a context-managed,
    `.read()`-able body with a `.status`."""

    def __init__(self, data: bytes, status: int):
        super().__init__(data)
        self.status = status


class _FakeOpener:
    """Stands in for `urllib.request.urlopen` (`crew_scope._scope_request`'s
    `opener` parameter calls it directly, as `crew_registration._post_crew_
    row` already does). `responder(method, path, headers, body)` decides
    the answer; `requests` records each call in order."""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[tuple[str, str, _CIHeaders, object]] = []

    def __call__(self, req: urllib.request.Request, timeout=None):
        method = req.get_method()
        path = urllib.parse.urlparse(req.full_url).path
        raw_in = req.data
        body = json.loads(raw_in) if raw_in else None
        headers = _CIHeaders(req.headers)
        self.requests.append((method, path, headers, body))
        status, resp_body = self.responder(method, path, headers, body)
        raw_out = json.dumps(resp_body).encode("utf-8")
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "", {}, io.BytesIO(raw_out))
        return _FakeResponse(raw_out, status)


def _ns(crew=CREW, projects=None, all_=False, clear=False, seed_defaults=False):
    return argparse.Namespace(crew=crew, projects=projects, all=all_, clear=clear,
                              seed_defaults=seed_defaults)


def _write_token(tmp_path, monkeypatch, value=TOKEN):
    path = tmp_path / "scope-token"
    path.write_text(value + "\n")
    monkeypatch.setattr(CS, "SCOPE_TOKEN_PATH", path)
    return path


def _as_root(agentctl, monkeypatch):
    monkeypatch.setattr(agentctl.os, "geteuid", lambda: 0)


def _write_registry_reader_token_env(agentctl, monkeypatch, value="made-up-registry-reader-token"):
    """The registry-READER credential `_fetch_registry_from_library` itself
    resolves (never the scope credential `_write_token` supplies) — set via
    the env var so these tests need no `Path.home()` fixture, and `SUDO_USER`
    cleared so `cmd_crew_scope_seed_defaults` leaves `REGISTRY_TOKEN_PATH_
    OVERRIDE` alone and reads this same env var."""
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setenv(agentctl.projects.REGISTRY_TOKEN_ENV, value)


def _patch_opener(monkeypatch, opener):
    """`crew_scope`'s request functions all default `opener=urllib.request.
    urlopen` — the real module-level name `cmd_crew_scope` never overrides
    — so patching it on the (shared, already-imported) `crew_scope` module
    is what reaches every call `cmd_crew_scope` makes, with no real
    socket."""
    monkeypatch.setattr(CS.urllib.request, "urlopen", opener)


# --- root is checked first, before any file or any call ---------------------

def test_refuses_without_root_before_any_file_or_call(agentctl, monkeypatch):
    monkeypatch.setattr(agentctl.os, "geteuid", lambda: 501)

    def _boom_read(*a, **kw):
        raise AssertionError("must not read any file without root")

    def _boom_open(*a, **kw):
        raise AssertionError("must not make any request without root")

    monkeypatch.setattr(Path, "read_text", _boom_read)
    monkeypatch.setattr(urllib.request, "urlopen", _boom_open)

    rc = agentctl.cmd_crew_scope(_ns(clear=True))
    assert rc != 0


# --- the scope token file itself cannot be read ------------------------------

def test_scope_token_file_unreadable_refuses_before_any_request(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    # A directory in place of the file: `Path.read_text()` raises `IsADirectoryError`
    # (an `OSError`), the same shape a permission-denied file would raise.
    token_path = tmp_path / "scope-token"
    token_path.mkdir()
    monkeypatch.setattr(CS, "SCOPE_TOKEN_PATH", token_path)

    def _boom(*a, **kw):
        raise AssertionError("must not call the Library when the token cannot be read")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    rc = agentctl.cmd_crew_scope(_ns(clear=True))
    assert rc == 2
    assert "could not read the scope credential" in capsys.readouterr().err


def test_scope_token_file_empty_refuses_before_any_request(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch, value="   ")

    def _boom(*a, **kw):
        raise AssertionError("must not call the Library with an empty token")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    rc = agentctl.cmd_crew_scope(_ns(clear=True))
    assert rc == 2
    assert "is empty" in capsys.readouterr().err


# --- --all / --seed-defaults combined with the wrong crew argument ----------

def test_all_without_a_crew_refuses_before_any_request(agentctl, monkeypatch, capsys):
    _as_root(agentctl, monkeypatch)

    def _boom(*a, **kw):
        raise AssertionError("must not call the Library without a crew")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    rc = agentctl.cmd_crew_scope(_ns(crew=None, all_=True))
    assert rc != 0
    assert "name a crew, or pass --seed-defaults" in capsys.readouterr().err


def test_seed_defaults_with_a_crew_refuses_before_any_request(agentctl, monkeypatch, capsys):
    _as_root(agentctl, monkeypatch)

    def _boom(*a, **kw):
        raise AssertionError("must not call the Library when --seed-defaults names a crew")

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    rc = agentctl.cmd_crew_scope(_ns(crew=CREW, seed_defaults=True))
    assert rc != 0
    assert "--seed-defaults takes no crew" in capsys.readouterr().err


# --- --projects / --all / --clear send the right request --------------------

def test_all_mode_sends_put_all_true_with_protocol_and_bearer(agentctl, monkeypatch, tmp_path):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, body):
        assert method == "PUT"
        assert path == f"/registry/crews/{CREW}/reference_scope"
        assert headers.get("Authorization") == f"Bearer {TOKEN}"
        assert headers.get(VP.PROTOCOL_HEADER) == "1.2"
        assert body == {"all": True}
        return 200, {"slug": CREW, "reference_scope": {"all": True}, "previous": None,
                     "changed": True, "set_by": "made-up-operator",
                     "set_at": "2026-11-18T00:00:00Z"}

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(_ns(all_=True))
    assert rc == 0
    assert len(opener.requests) == 1


def test_clear_mode_sends_delete_with_no_body(agentctl, monkeypatch, tmp_path):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, body):
        assert method == "DELETE"
        assert path == f"/registry/crews/{CREW}/reference_scope"
        assert headers.get("Authorization") == f"Bearer {TOKEN}"
        assert headers.get(VP.PROTOCOL_HEADER) == "1.2"
        assert body is None
        return 200, {"slug": CREW, "reference_scope": None, "previous": {"all": True},
                     "changed": True, "set_by": "made-up-operator",
                     "set_at": "2026-11-18T00:00:00Z"}

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(_ns(clear=True))
    assert rc == 0
    assert len(opener.requests) == 1


def test_projects_mode_sends_put_with_a_deduplicated_stripped_list(agentctl, monkeypatch, tmp_path):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, body):
        assert method == "PUT"
        assert body == {"projects": ["made-up-alpha", "made-up-beta"]}
        return 200, {"slug": CREW, "reference_scope": body, "previous": None,
                     "changed": True, "set_by": "made-up-operator",
                     "set_at": "2026-11-18T00:00:00Z"}

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(
        _ns(projects=" made-up-alpha, made-up-beta , made-up-alpha"))
    assert rc == 0
    assert len(opener.requests) == 1


def test_projects_mode_refuses_an_empty_list_before_any_request(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def _boom(*a, **kw):
        raise AssertionError("must not call the Library with an empty --projects")

    _patch_opener(monkeypatch, _boom)
    rc = agentctl.cmd_crew_scope(_ns(projects=" , , "))
    assert rc == 2
    captured = capsys.readouterr()
    assert "--projects needs at least one project name" in captured.err
    assert TOKEN not in captured.out
    assert TOKEN not in captured.err


# --- pre-1.2 Library (400 version negotiation, or 404 unmatched route) ------

def test_pre_1_2_version_negotiation_400_reports_scopes_not_served(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, body):
        return 400, {"error": "unsupported Library-Protocol minor", "minor": {"1": 1}}

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(all_=True))
    assert rc != 0
    assert "this Library does not serve scopes yet" in capsys.readouterr().err


def test_404_not_found_body_reports_scopes_not_served(agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, body):
        return 404, {"detail": "Not Found"}

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(clear=True))
    assert rc != 0
    assert "this Library does not serve scopes yet" in capsys.readouterr().err


# --- each refusal status prints the Library's own wording -------------------

def _refusal_case(agentctl, monkeypatch, tmp_path, capsys, status, body):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def responder(method, path, headers, req_body):
        return status, body

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(all_=True))
    assert rc != 0
    return capsys.readouterr().err


def test_401_refusal_is_printed(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(agentctl, monkeypatch, tmp_path, capsys, 401,
                        {"error": "no resolvable identity"})
    assert "401" in err and "no resolvable identity" in err


def test_403_refusal_is_printed(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(agentctl, monkeypatch, tmp_path, capsys, 403,
                        {"error": "this identity lacks 'registry.scope'"})
    assert "403" in err and "registry.scope" in err


def test_404_crew_not_found_refusal_is_printed(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(agentctl, monkeypatch, tmp_path, capsys, 404,
                        {"error": f"no crew named '{CREW}' in the registry"})
    assert "404" in err and CREW in err


def test_400_malformed_body_refusal_is_printed(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(agentctl, monkeypatch, tmp_path, capsys, 400,
                        {"error": "malformed body"})
    assert "400" in err and "malformed body" in err


def test_503_empty_registry_refusal_is_printed(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(agentctl, monkeypatch, tmp_path, capsys, 503,
                        {"error": "the registry is empty"})
    assert "503" in err and "the registry is empty" in err


def test_422_refusal_prints_the_unknown_list_and_hint(agentctl, monkeypatch, tmp_path, capsys):
    err = _refusal_case(
        agentctl, monkeypatch, tmp_path, capsys, 422,
        {"error": "unknown knowledge-base project", "unknown": ["made-up-bogus-project"],
         "hint": "check the knowledge index"})
    assert "422" in err
    assert "made-up-bogus-project" in err
    assert "check the knowledge index" in err


# --- a non-JSON response body is handled, not crashed on --------------------

def test_non_json_refusal_body_is_handled_without_crashing(
        agentctl, monkeypatch, tmp_path, capsys):
    """A proxy in front of the Library can answer a refusal with an HTML
    error page rather than the Library's own JSON — `_scope_request`'s
    `except ValueError` (crew_scope.py) turns an unparseable body into `{}`
    rather than letting `json.loads` raise straight out of `cmd_crew_scope`."""
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def _opener(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 502, "Bad Gateway", {}, io.BytesIO(b"<html>Bad Gateway</html>"))

    _patch_opener(monkeypatch, _opener)
    rc = agentctl.cmd_crew_scope(_ns(all_=True))
    assert rc == 1
    captured = capsys.readouterr()
    assert "HTTP 502" in captured.err
    assert "no error given" in captured.err
    assert TOKEN not in captured.out
    assert TOKEN not in captured.err


# --- the Library could not be reached at all --------------------------------

def test_unreachable_library_prints_message_and_exits_1_without_the_token(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)

    def _boom(req, timeout=None):
        raise urllib.error.URLError("[Errno 61] Connection refused")

    _patch_opener(monkeypatch, _boom)
    rc = agentctl.cmd_crew_scope(_ns(all_=True))

    assert rc == 1
    captured = capsys.readouterr()
    assert "could not reach the Library" in captured.err
    assert TOKEN not in captured.out
    assert TOKEN not in captured.err


# --- --seed-defaults ----------------------------------------------------------

class _FakePwEntry(NamedTuple):
    pw_dir: str


def test_default_scope_body_skips_a_non_dict_kb_project_by_repo_entry(monkeypatch):
    """`_own_kb_projects`'s own `isinstance(entry, dict)` guard (crew_scope.py)
    had no case where a `kb_project_by_repo` value is something other than a
    dict — every other fixture's entries are well-formed, so a regression
    that dropped the guard (and crashed on `entry.get`, or picked up the
    string itself) would pass unnoticed."""
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())
    unit = {
        "kb_project_by_repo": {
            "made-up-malformed-repo": "not-a-dict",
            "made-up-well-formed-repo": {"kb_project": "made-up-project-b"},
        },
    }
    assert CS.default_scope_body("made-up-crew", unit) == {"projects": ["made-up-project-b"]}


def test_default_scope_body_includes_kb_scope_exceptions_targets(monkeypatch):
    """A `kb_scope_exceptions` entry's `kb_project` is one of `_own_kb_
    projects`'s four sources — CQ·714 round 7. The unit's own `kb_project`
    is still granted even though every one of its repos is mapped away by
    an exception, matching Shipwright's own registry shape."""
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())
    unit = {
        "kb_project": "made-up-project-a",
        "kb_scope_exceptions": {
            "made-up-repo-one": {"kb_project": "made-up-project-b", "reason": "test"},
            "made-up-repo-two": {"kb_project": "made-up-project-c", "reason": "test"},
        },
    }
    assert CS.default_scope_body("made-up-crew", unit) == {
        "projects": ["made-up-project-a", "made-up-project-b", "made-up-project-c"],
    }


def test_default_scope_body_skips_malformed_kb_scope_exceptions_entries(monkeypatch):
    """A `kb_scope_exceptions` entry that is not an object, or whose
    `kb_project` is empty or not a string, adds nothing — the same handling
    `_declared_kb_targets` gives the field in projects.py. Mixed in with a
    well-formed entry so a regression that dropped the three guards (and
    crashed, or picked up the malformed values) would be caught the same
    way a regression that dropped the well-formed entry's handling would."""
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())
    unit = {
        "kb_project": "made-up-project-a",
        "kb_scope_exceptions": {
            "made-up-repo-not-a-dict": "not-a-dict",
            "made-up-repo-empty-project": {"kb_project": "", "reason": "test"},
            "made-up-repo-non-string-project": {"kb_project": 7, "reason": "test"},
            "made-up-repo-well-formed": {"kb_project": "made-up-project-b", "reason": "test"},
        },
    }
    assert CS.default_scope_body("made-up-crew", unit) == {
        "projects": ["made-up-project-a", "made-up-project-b"],
    }


def test_render_scope_renders_all_true_as_all():
    assert CS.render_scope({"all": True}) == "all"


def test_render_scope_renders_projects_as_a_comma_joined_list():
    assert CS.render_scope(
        {"projects": ["made-up-project-a", "made-up-project-b"]},
    ) == "made-up-project-a, made-up-project-b"


def test_seed_defaults_computes_from_the_registry_and_continues_past_a_refusal(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ("made-up-whole-corpus-crew",))
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS",
                        ("made-up-shared-x", "made-up-shared-y"))

    registry = {
        "made-up-whole-corpus-crew": {"kb_project": "should-be-ignored"},
        "made-up-ordinary-crew": {
            "kb_project": "made-up-project-a",
            "kb_project_by_repo": {
                "made-up-repo": {"kb_project": "made-up-project-b", "reason": "test"},
            },
            "adr_kb_projects": ["made-up-project-c", "made-up-project-a", None, ""],
        },
        "made-up-already-scoped-crew": {
            "kb_project": "made-up-project-d",
            "reference_scope": {"projects": ["made-up-project-d"]},
        },
        "made-up-refused-crew": {"kb_project": "made-up-project-x"},
        "made-up-unchanged-crew": {"kb_project": "made-up-project-e"},
        "_products": {"should": "be-skipped-as-a-meta-key"},
    }
    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library",
                        lambda **kw: registry)

    # The Library's own recorded `reference_scope` is echoed back WIDER than
    # the `body` this command sent, for the two crews that are PUT and
    # granted (not refused) — a version of the command that printed the
    # SENT body instead of the Library's response would print the narrower
    # list below and this test's output assertions would fail.
    def responder(method, path, headers, body):
        assert method == "PUT"
        slug = path.split("/")[3]
        if slug == "made-up-whole-corpus-crew":
            assert body == {"all": True}
            return 200, {"slug": slug, "reference_scope": {"all": True}, "previous": None,
                         "changed": True, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}
        if slug == "made-up-ordinary-crew":
            assert body == {"projects": ["made-up-project-a", "made-up-project-b",
                                         "made-up-project-c", "made-up-shared-x",
                                         "made-up-shared-y"]}
            recorded = {"projects": body["projects"] + ["made-up-recorded-by-library"]}
            return 200, {"slug": slug, "reference_scope": recorded, "previous": None,
                         "changed": True, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}
        if slug == "made-up-refused-crew":
            return 422, {"error": "unknown knowledge-base project",
                        "unknown": ["made-up-project-x"]}
        if slug == "made-up-unchanged-crew":
            recorded = {"projects": ["made-up-recorded-unchanged-project"]}
            return 200, {"slug": slug, "reference_scope": recorded, "previous": recorded,
                         "changed": False, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}
        raise AssertionError(f"unexpected PUT for {slug!r} (already-scoped crew must be skipped)")

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))

    assert rc == 1
    captured = capsys.readouterr()
    out, err = captured.out, captured.err
    requested_slugs = {r[1].split("/")[3] for r in opener.requests}
    assert requested_slugs == {"made-up-whole-corpus-crew", "made-up-ordinary-crew",
                               "made-up-refused-crew", "made-up-unchanged-crew"}
    assert "made-up-whole-corpus-crew: set — all" in out
    assert "made-up-ordinary-crew: set — made-up-project-a, made-up-project-b, " \
           "made-up-project-c, made-up-shared-x, made-up-shared-y, " \
           "made-up-recorded-by-library" in out
    assert "made-up-already-scoped-crew: skipped — made-up-project-d" in out
    assert "made-up-unchanged-crew: unchanged — made-up-recorded-unchanged-project" in out
    assert "made-up-refused-crew: refused" in err
    assert "made-up-project-x" in err


def test_seed_defaults_records_refused_for_an_unreachable_crew_and_still_sends_the_next(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())

    # Names sorted so the unreachable crew is seeded first — the ordering
    # `test_seed_defaults_computes_from_the_registry_and_continues_past_a_
    # refusal` doesn't need, since every one of its crews gets a response,
    # but this test does: it is the NEXT crew after the unreachable one
    # that proves the loop kept going rather than stopping.
    registry = {
        "made-up-first-unreachable-crew": {"kb_project": "made-up-project-f"},
        "made-up-second-reached-crew": {"kb_project": "made-up-project-g"},
    }
    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library",
                        lambda **kw: registry)

    def responder(method, path, headers, body):
        slug = path.split("/")[3]
        if slug == "made-up-first-unreachable-crew":
            raise urllib.error.URLError("[Errno 61] Connection refused")
        assert slug == "made-up-second-reached-crew"
        return 200, {"slug": slug, "reference_scope": body, "previous": None,
                     "changed": True, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))

    assert rc == 1
    requested_slugs = {r[1].split("/")[3] for r in opener.requests}
    assert requested_slugs == {"made-up-first-unreachable-crew", "made-up-second-reached-crew"}
    captured = capsys.readouterr()
    assert "made-up-first-unreachable-crew: refused" in captured.err
    assert "could not reach the Library" in captured.err
    assert "made-up-second-reached-crew: set" in captured.out


def test_seed_defaults_records_refused_for_a_pre_1_2_library_crew_and_still_sends_the_next(
        agentctl, monkeypatch, tmp_path, capsys):
    """`seed_defaults`'s own `is_unversioned_library` check (crew_scope.py)
    had only single-crew coverage (`test_pre_1_2_version_negotiation_400_
    reports_scopes_not_served`, `test_404_not_found_body_reports_scopes_not_
    served`) — nothing drove one crew inside a `--seed-defaults` run to the
    pre-1.2 400/`minor` response, so a regression that fell through to the
    generic `describe_refusal` branch for that crew (or vice versa) would
    pass unnoticed. A pre-1.2 Library answers every `PUT` the same way, so
    this is the likely shape in production: every crew in the loop hits it,
    not just one."""
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())

    # Names sorted so the pre-1.2 crew is seeded first, the same reason
    # `test_seed_defaults_records_refused_for_an_unreachable_crew_and_still_
    # sends_the_next` sorts its own fixture: it is the NEXT crew that proves
    # the loop kept going rather than stopping.
    registry = {
        "made-up-first-pre-1-2-crew": {"kb_project": "made-up-project-h"},
        "made-up-second-reached-crew": {"kb_project": "made-up-project-i"},
    }
    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library",
                        lambda **kw: registry)

    def responder(method, path, headers, body):
        slug = path.split("/")[3]
        if slug == "made-up-first-pre-1-2-crew":
            return 400, {"error": "unsupported Library-Protocol minor", "minor": {"1": 1}}
        assert slug == "made-up-second-reached-crew"
        return 200, {"slug": slug, "reference_scope": body, "previous": None,
                     "changed": True, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}

    opener = _FakeOpener(responder)
    _patch_opener(monkeypatch, opener)
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))

    assert rc == 1
    requested_slugs = {r[1].split("/")[3] for r in opener.requests}
    assert requested_slugs == {"made-up-first-pre-1-2-crew", "made-up-second-reached-crew"}
    captured = capsys.readouterr()
    assert "made-up-first-pre-1-2-crew: refused" in captured.err
    assert "this Library does not serve scopes yet" in captured.err
    assert "made-up-second-reached-crew: set" in captured.out


# --- the seeder's own GET /registry read (CQ·714) ----------------------------
#
# These drive the real registry read through `cmd_crew_scope_seed_defaults`
# (never a hand-built document handed straight to `CS.seed_defaults`), with a
# `_FakeOpener` standing in for BOTH `_fetch_registry_from_library`'s `GET
# /registry` and `CS._scope_request`'s own `PUT`/`DELETE` — the same global
# `urllib.request.urlopen` both call through.

def test_seed_defaults_registry_read_declares_library_protocol_1_2(
        agentctl, monkeypatch, tmp_path):
    """An empty registry (no crew to seed) isolates this to the read
    itself, with no `PUT` ever in play."""
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    _write_registry_reader_token_env(agentctl, monkeypatch)

    seen_headers = []

    def responder(method, path, headers, body):
        assert method == "GET"
        assert path == "/registry"
        seen_headers.append(headers.get(VP.PROTOCOL_HEADER))
        return 200, {}

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 0
    assert seen_headers == ["1.2"]


def test_seed_defaults_registry_read_skips_a_crew_with_an_existing_scope_and_sends_no_put(
        agentctl, monkeypatch, tmp_path, capsys):
    """A crew whose `GET /registry` row already carries `reference_scope`
    is SKIPPED and never PUT — driven through `cmd_crew_scope_seed_defaults`
    with the real registry read, not through `CS.seed_defaults` given a
    hand-built document."""
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    _write_registry_reader_token_env(agentctl, monkeypatch)
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())

    def responder(method, path, headers, body):
        if path == "/registry":
            return 200, {
                "made-up-scoped-crew": {
                    "kb_project": "made-up-project-a",
                    "reference_scope": {"projects": ["made-up-project-a"]},
                },
            }
        raise AssertionError(f"must not PUT for an already-scoped crew: {method} {path}")

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 0
    assert "made-up-scoped-crew: skipped — made-up-project-a" in capsys.readouterr().out


def test_seed_defaults_registry_read_skips_scoped_crew_only_when_1_2_is_declared(
        agentctl, monkeypatch, tmp_path, capsys):
    """The Library's real behaviour (contract §6.8): `reference_scope` is
    served on `GET /registry` only when the request declares `Library-
    Protocol: 1.2` — at `1` the field is absent from every row, scoped or
    not. FAILS against the code before this change, which sent `1` on this
    read: this stub then answered with no `reference_scope` at all, and the
    already-scoped crew was PUT again instead of skipped — the live
    occurrence this item (CQ·714) records."""
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    _write_registry_reader_token_env(agentctl, monkeypatch)
    monkeypatch.setattr(CS, "WHOLE_CORPUS_CREWS", ())
    monkeypatch.setattr(CS, "SHARED_SEED_PROJECTS", ())

    def responder(method, path, headers, body):
        if path == "/registry":
            unit = {"kb_project": "made-up-project-a"}
            if headers.get(VP.PROTOCOL_HEADER) == "1.2":
                unit["reference_scope"] = {"projects": ["made-up-project-a"]}
            return 200, {"made-up-crew": unit}
        assert method == "PUT"
        return 200, {"slug": "made-up-crew", "reference_scope": body, "previous": None,
                     "changed": True, "set_by": "x", "set_at": "2026-11-18T00:00:00Z"}

    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 0
    assert "made-up-crew: skipped — made-up-project-a" in capsys.readouterr().out


def test_seed_defaults_registry_read_pre_1_2_refusal_reports_scopes_not_served(
        agentctl, monkeypatch, tmp_path, capsys):
    """A Library that does not know minor `1.2` refuses the seeder's own
    `GET /registry` the same version-negotiation way it refuses a `PUT`
    (`test_pre_1_2_version_negotiation_400_reports_scopes_not_served`) —
    this must read the same as the PUT path's refusal, not as an ordinary
    `RegistryUnavailable` with a bare HTTP-status message, and exits
    nonzero either way."""
    _as_root(agentctl, monkeypatch)
    _write_registry_reader_token_env(agentctl, monkeypatch)

    def responder(method, path, headers, body):
        assert path == "/registry"
        return 400, {"error": "unsupported Library-Protocol minor", "minor": {"1": 1}}

    def _boom_token():
        raise AssertionError("must not read the scope token when the registry refuses")

    monkeypatch.setattr(CS, "read_scope_token", _boom_token)
    _patch_opener(monkeypatch, _FakeOpener(responder))
    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc != 0
    assert "this Library does not serve scopes yet" in capsys.readouterr().err


def test_seed_defaults_resolves_the_registry_reader_token_from_the_sudo_users_home(
        agentctl, monkeypatch, tmp_path):
    _as_root(agentctl, monkeypatch)
    _write_token(tmp_path, monkeypatch)
    # restore whatever this was before the test touches it, regardless of what
    # the code under test sets it to during the test (pytest's monkeypatch
    # restores to the value captured HERE, not to the pre-patch default).
    monkeypatch.setattr(agentctl.projects, "REGISTRY_TOKEN_PATH_OVERRIDE",
                        agentctl.projects.REGISTRY_TOKEN_PATH_OVERRIDE)
    monkeypatch.setenv("SUDO_USER", "made-up-operator")
    fake_home = tmp_path / "made-up-operator-home"
    registry_token_path = fake_home / agentctl.projects._REGISTRY_TOKEN_RELATIVE
    registry_token_path.parent.mkdir(parents=True)
    registry_token_path.write_text("made-up-registry-reader-token\n")

    def _getpwnam(name):
        # A stub that answered any name would pass this test against a
        # lookup of the wrong account too — matching only the SUDO_USER
        # this test actually set is what makes that a failure.
        if name == "made-up-operator":
            return _FakePwEntry(pw_dir=str(fake_home))
        raise KeyError(f"getpwnam(): name not found: {name!r}")

    monkeypatch.setattr(agentctl.pwd, "getpwnam", _getpwnam)

    seen = {}

    def _fake_fetch(**kw):
        # The real read function, not a value recorded off the override —
        # this is what proves the token BYTES came from the sudo user's home.
        seen["token"] = agentctl.projects._registry_token()
        return {}

    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library", _fake_fetch)

    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 0
    assert seen["token"] == "made-up-registry-reader-token"


def test_seed_defaults_sudo_user_names_no_account_refuses_before_any_request(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    monkeypatch.setenv("SUDO_USER", "made-up-no-such-operator")

    def _getpwnam(name):
        raise KeyError(f"getpwnam(): name not found: {name!r}")

    monkeypatch.setattr(agentctl.pwd, "getpwnam", _getpwnam)

    def _boom_fetch(**kw):
        raise AssertionError("must not read the registry when SUDO_USER names no account")

    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library", _boom_fetch)

    def _boom_token():
        raise AssertionError("must not read the scope token when SUDO_USER names no account")

    monkeypatch.setattr(CS, "read_scope_token", _boom_token)

    def _boom_open(*a, **kw):
        raise AssertionError("must not call the Library when SUDO_USER names no account")

    monkeypatch.setattr(urllib.request, "urlopen", _boom_open)

    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 2
    assert "made-up-no-such-operator" in capsys.readouterr().err


def test_seed_defaults_registry_unavailable_refuses_before_reading_the_token(
        agentctl, monkeypatch, tmp_path, capsys):
    _as_root(agentctl, monkeypatch)
    monkeypatch.delenv("SUDO_USER", raising=False)

    def _refuse(**kw):
        raise agentctl.projects.RegistryUnavailable("stub: the Library is down")

    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library", _refuse)

    def _boom_token():
        raise AssertionError("must not read the scope token when the registry is unavailable")

    monkeypatch.setattr(CS, "read_scope_token", _boom_token)

    def _boom_open(*a, **kw):
        raise AssertionError("must not call the Library when the registry is unavailable")

    monkeypatch.setattr(urllib.request, "urlopen", _boom_open)

    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 1
    assert "could not read the registry" in capsys.readouterr().err


def test_seed_defaults_scope_token_error_is_caught_and_exits_2(
        agentctl, monkeypatch, tmp_path, capsys):
    """The stubbed registry is `{}` — with zero crews to seed, no `PUT` would
    be sent even if the token read happened after the loop, so this does not
    prove an ordering; it proves `ScopeTokenError` is caught with the right
    message and exit code."""
    _as_root(agentctl, monkeypatch)
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.setattr(agentctl.projects, "_fetch_registry_from_library", lambda **kw: {})
    # A directory in place of the file: `Path.read_text()` raises `IsADirectoryError`
    # (an `OSError`), the same shape a permission-denied file would raise.
    token_path = tmp_path / "scope-token"
    token_path.mkdir()
    monkeypatch.setattr(CS, "SCOPE_TOKEN_PATH", token_path)

    def _boom_open(*a, **kw):
        raise AssertionError("must not call the Library when the token cannot be read")

    monkeypatch.setattr(urllib.request, "urlopen", _boom_open)

    rc = agentctl.cmd_crew_scope(_ns(crew=None, seed_defaults=True))
    assert rc == 2
    assert "could not read the scope credential" in capsys.readouterr().err
