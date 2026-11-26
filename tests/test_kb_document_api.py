"""`bin/kb-document-api` (CQ·657) — a read and a write route, over a Unix
socket, that let Orient's account read and save knowledge documents without
running `agentctl` itself: it shells out to the real CLI's `kb checkout`,
`kb apply` and `kb release`.

Only the pure route functions (`read_document`, `write_document`) are driven
here, matching this repo's bin/session-view-style socket-server convention:
the HTTP/socket plumbing is thin IO glue around a well-tested pure function,
not itself unit tested (see test_run_register_api.py's own docstring).

TESTED AGAINST A FAKE `agentctl`, NOT THE REAL ONE, for every test but one.
`AGENTCTL_PYTHON`/`AGENTCTL_PATH` are the two module constants the service
invokes by absolute path; `fake_agentctl` below repoints both at a small
script that plays back a canned exit code/stdout/stderr per subcommand and
logs every invocation's exact argv, stdin and environment-variable names —
real `subprocess` calls, a real child process, a real timeout, just not the
real git/Library machinery behind them. The one exception,
`test_content_sha_matches_the_real_kb_apply_with_and_without_a_trailing_
newline`, drives the real `agentctl.cmd_kb_apply` in-process (provenance
`in-session`, a local origin, so no App identity or person-save route is
needed) to pin this service's own `_content_sha_for` against what `kb
apply` actually commits.

`kb apply --provenance person` no longer verifies a signed save itself: it
forwards it unparsed to the Library's person-save route, which verifies it,
commits and pushes inside its own account (platform/decisions/0104). The
existing `test_kb_apply.py` fixture for that route (`_stub_person_save` and
friends) never makes a real commit — its own module comment says so
("never a real Library, never a real GitHub push") — so it does not cover
"a real save commits with `KB-Person:` and the expected `KB-Write:` line".
`test_a_real_save_commits_with_kb_person_and_the_kb_write_line` below covers
that instead by having the fake `agentctl`, on a successful apply, make an
actual commit (with those two trailer lines) against a real bare repo
standing in for the Library's own push target — proving this SERVICE's
plumbing round-trips a success into a real commit, not that `kb apply`
verifies a statement correctly (that is `test_kb_apply.py`'s job)."""
from __future__ import annotations

import json
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

import kb_writes as kw

SENTINEL = "SENTINEL-98234-PERSON-STATEMENT-MUST-NEVER-LEAK"

DOC_ID = "projects/platform/reference/thing"
HOLDER = "orient-save-1"

FAKE_AGENTCTL_SRC = '''#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _do_commit(commit):
    origin = commit["origin"]
    workdir = Path(commit["workdir"])
    workdir.mkdir(parents=True, exist_ok=True)

    def git(*a):
        subprocess.run(["git", "-C", str(workdir), *a], check=True,
                       capture_output=True, text=True)

    if not (workdir / ".git").is_dir():
        git("init", "--quiet", "--initial-branch=main")
        git("config", "user.email", "fake-agentctl@example.test")
        git("config", "user.name", "Fake agentctl")
        git("remote", "add", "origin", origin)
    git("fetch", "--quiet", "origin")
    r = subprocess.run(["git", "-C", str(workdir), "rev-parse", "--verify", "origin/main"],
                       capture_output=True, text=True)
    if r.returncode == 0:
        git("reset", "--quiet", "--hard", "origin/main")
    doc_id = commit["doc_id"]
    holder = commit["holder"]
    person = commit["person"]
    (workdir / "saved.txt").write_text(f"saved {doc_id}\\n")
    git("add", "-A")
    msg = (f"docs: update {doc_id}\\n\\n"
          f"KB-Write: update {doc_id} person {holder}\\n"
          f"KB-Person: {person}\\n")
    git("commit", "--quiet", "-m", msg)
    git("push", "--quiet", "origin", "HEAD:main")


def main():
    argv = sys.argv[1:]
    subcommand = argv[1] if len(argv) > 1 else None
    stdin_text = sys.stdin.read()
    home = Path(os.environ.get("HOME", ""))
    plan_path = home / "fake-agentctl-plan.json"
    log_path = home / "fake-agentctl-log.jsonl"
    plan = json.loads(plan_path.read_text()) if plan_path.is_file() else {}
    entry = plan.get(subcommand) or {}

    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"argv": argv, "stdin": stdin_text,
                            "env_keys": sorted(os.environ.keys())}) + "\\n")

    sleep_for = entry.get("sleep")
    if sleep_for:
        time.sleep(sleep_for)

    commit = entry.get("commit")
    if commit:
        _do_commit(commit)

    sys.stdout.write(entry.get("stdout", ""))
    sys.stderr.write(entry.get("stderr", ""))
    return entry.get("exit_code", 0)


if __name__ == "__main__":
    sys.exit(main())
'''


@pytest.fixture
def fake_agentctl(tmp_path, monkeypatch, kb_document_api):
    """Repoints `kb_document_api.AGENTCTL_PYTHON`/`AGENTCTL_PATH` at a real,
    separate script (`FAKE_AGENTCTL_SRC`) run as a real subprocess — never a
    monkeypatch of `subprocess.run` itself, so the argv, stdin and
    environment this test reads back are exactly what the service actually
    sent to a child process, not what a stub was handed before serialization.

    The fake's own plan/log files live under `$HOME`, never passed by a
    dedicated environment variable — the service restricts the agentctl
    child's environment to `HOME` and `PATH` (platform/specs/kb-document-api
    -plan, Decision 3), so `HOME` is the only channel this fixture has to
    reach its own double."""
    home = tmp_path / "fake-home"
    home.mkdir()
    script = tmp_path / "fake_agentctl.py"
    script.write_text(FAKE_AGENTCTL_SRC)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(kb_document_api, "AGENTCTL_PYTHON", Path(sys.executable))
    monkeypatch.setattr(kb_document_api, "AGENTCTL_PATH", script)
    monkeypatch.setattr(kb_document_api, "STATE_DIR", tmp_path / "state")

    log_path = home / "fake-agentctl-log.jsonl"
    plan_path = home / "fake-agentctl-plan.json"

    class Fake:
        def set_plan(self, plan: dict) -> None:
            plan_path.write_text(json.dumps(plan))

        def log(self) -> list:
            if not log_path.is_file():
                return []
            return [json.loads(line) for line in log_path.read_text().splitlines() if line]

        def raw_log_text(self) -> str:
            return log_path.read_text() if log_path.is_file() else ""

        def log_exists(self) -> bool:
            return log_path.is_file() and log_path.stat().st_size > 0

    return Fake()


def _write_payload(**overrides) -> dict:
    payload = {
        "id": DOC_ID,
        "content": "Some content.\n",
        "base_sha": kw.content_sha(""),
        "holder": HOLDER,
        "message": "A message.",
        "person_statement": "{}",
    }
    payload.update(overrides)
    return payload


def _entries_for(log: list, subcommand: str) -> list:
    return [e for e in log if e["argv"][1] == subcommand]


# CPython's own startup locale coercion (PEP 538) adds `LC_CTYPE` to a child
# interpreter's `os.environ` when none of `LANG`/`LC_ALL`/`LC_CTYPE` arrived in
# the `env=` dict passed to `subprocess.run`, and macOS adds `__CF_USER_TEXT_
# ENCODING` to every process it launches — neither comes from this service's
# own `env=` dict (confirmed directly below, by `test_agentctl_env_is_exactly_
# home_and_path`), so both are allowed here as platform noise. Anything else
# is a real leak.
_PLATFORM_INJECTED_ENV_KEYS = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}


def _assert_only_home_and_path(env_keys: list) -> None:
    assert set(env_keys) - _PLATFORM_INJECTED_ENV_KEYS == {"HOME", "PATH"}


def test_agentctl_env_is_exactly_home_and_path(kb_document_api, monkeypatch):
    """The `env=` dict this service builds for every agentctl call — the
    direct proof that `_agentctl_env` itself adds nothing beyond `HOME` and
    `PATH`, independent of what CPython's own locale coercion or macOS then
    add inside the child (see `_assert_only_home_and_path` above, which the
    subprocess-level tests use instead)."""
    monkeypatch.setenv("HOME", "/tmp/fake-home")
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("PROJECTS_JSON", "/should/never/appear")

    assert kb_document_api._agentctl_env() == {"HOME": "/tmp/fake-home", "PATH": "/usr/bin:/bin"}


# --- the read route -----------------------------------------------------------


def test_read_returns_its_exact_body(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"stdout": json.dumps({
        "source_ref": DOC_ID, "exists": True, "content": "Body.\n",
        "content_sha": kw.content_sha("Body.\n"), "lease": None})}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 200
    assert body == {"ok": True, "result": {
        "id": DOC_ID, "source_ref": DOC_ID, "content": "Body.\n",
        "content_sha": kw.content_sha("Body.\n")}}
    [entry] = fake_agentctl.log()
    assert entry["argv"] == ["kb", "checkout", "--sha-only",
                             "--holder=kb-document-api", "--", DOC_ID]


def test_read_a_document_absent_on_origin_answers_no_such_document(
        kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"stdout": json.dumps({
        "source_ref": DOC_ID, "exists": False, "content": "",
        "content_sha": kw.content_sha(""), "lease": None})}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 404
    assert body["ok"] is False
    assert body["error"]["kind"] == "no_such_document"


def test_read_a_checkout_fetch_failure_answers_failed(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"exit_code": 1, "stderr": "could not fetch"}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 500
    assert body["error"]["kind"] == "failed"
    assert body["error"]["detail"] == {"stage": "checkout", "exit_code": 1}


def test_read_unparsable_checkout_output_answers_failed(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"stdout": "not json"}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 500
    assert body["error"]["kind"] == "failed"


def test_read_a_checkout_timeout_answers_failed_with_no_exit_code(
        kb_document_api, fake_agentctl, monkeypatch):
    monkeypatch.setattr(kb_document_api, "AGENTCTL_TIMEOUT_SECONDS", 0.2)
    fake_agentctl.set_plan({"checkout": {"sleep": 2.0}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 500
    assert body["error"]["kind"] == "failed"
    assert body["error"]["detail"] == {"stage": "checkout", "exit_code": None}


def test_read_a_path_shaped_id_is_refused_before_any_command_runs(
        kb_document_api, fake_agentctl):
    status, body = kb_document_api.read_document("projects/platform/reference/thing.md")

    assert status == 400
    assert body["error"]["kind"] == "bad_request"
    assert not fake_agentctl.log_exists()


def test_read_non_ascii_content_round_trips_with_home_and_path_only(
        kb_document_api, fake_agentctl):
    content = "café ☕ — 日本語\n"
    fake_agentctl.set_plan({"checkout": {"stdout": json.dumps({
        "source_ref": DOC_ID, "exists": True, "content": content,
        "content_sha": kw.content_sha(content), "lease": None})}})

    status, body = kb_document_api.read_document(DOC_ID)

    assert status == 200
    assert body["result"]["content"] == content
    [entry] = fake_agentctl.log()
    _assert_only_home_and_path(entry["env_keys"])


# --- the write route: success, and its exact body -----------------------------


def test_write_returns_its_exact_body_on_success(kb_document_api, fake_agentctl):
    """Pins the exact argv of all three calls a successful write makes — in
    particular that `apply` still carries `--provenance=person` and
    `--allow-overwrite`, the two flags a regression could silently drop while
    every other test (which only checks subcommand names and exit codes)
    stays green."""
    fake_agentctl.set_plan({})
    payload = _write_payload(content="Saved.\n")

    status, body = kb_document_api.write_document(payload)

    assert status == 200
    assert body == {"ok": True, "result": {
        "id": DOC_ID, "content_sha": kw.content_sha("Saved.\n"),
        "changed": True, "lease_released": True}}
    log = fake_agentctl.log()
    assert [e["argv"][1] for e in log] == ["checkout", "apply", "release"]
    checkout_entry, apply_entry, release_entry = log

    assert checkout_entry["argv"] == ["kb", "checkout", f"--holder={HOLDER}", "--", DOC_ID]
    assert release_entry["argv"] == ["kb", "release", f"--holder={HOLDER}", "--", DOC_ID]

    apply_argv = apply_entry["argv"]
    assert apply_argv[:3] == ["kb", "apply", f"--base-sha={payload['base_sha']}"]
    assert apply_argv[3] == "--provenance=person"
    content_flag = apply_argv[4]
    assert content_flag.startswith("--content-file=")
    content_path = Path(content_flag.split("=", 1)[1])
    assert content_path.parent == kb_document_api.STATE_DIR
    assert content_path.name.startswith("content-")
    assert apply_argv[5:] == [
        f"--message={payload['message']}", f"--holder={HOLDER}", "--allow-overwrite",
        "--", DOC_ID]


def test_write_non_ascii_content_round_trips_with_home_and_path_only_on_every_call(
        kb_document_api, fake_agentctl):
    content = "café ☕ — 日本語\n"
    fake_agentctl.set_plan({})

    status, body = kb_document_api.write_document(_write_payload(content=content))

    assert status == 200
    assert body["result"]["content_sha"] == kw.content_sha(content)
    log = fake_agentctl.log()
    assert len(log) == 3
    for entry in log:
        _assert_only_home_and_path(entry["env_keys"])


# --- the write route: the exit table, apply stage -----------------------------


@pytest.mark.parametrize("exit_code,status,kind", [
    (1, 500, "failed"),
    (2, 503, "unavailable"),
    (3, 409, "leased"),
    (4, 403, "policy_refused"),
    (5, 409, "stale"),
    (6, 422, "invalid"),
    (7, 409, "push_race"),
    (8, 401, "unauthenticated"),
    (9, 403, "admission_refused"),
    (42, 500, "failed"),  # unexpected code — "Any other ... is Unexpected"
])
def test_every_apply_exit_code_maps_to_its_kind_and_status(
        kb_document_api, fake_agentctl, exit_code, status, kind):
    fake_agentctl.set_plan({"apply": {"exit_code": exit_code, "stderr": "a reason  \n"}})

    got_status, body = kb_document_api.write_document(_write_payload())

    assert got_status == status
    assert body["ok"] is False
    assert body["error"]["kind"] == kind
    assert body["error"]["message"] == "a reason"  # scrubbed: stripped
    assert body["error"]["detail"]["stage"] == "apply"
    assert body["error"]["detail"]["exit_code"] == exit_code
    assert body["error"]["detail"]["lease_released"] is True
    log = fake_agentctl.log()
    assert [e["argv"][1] for e in log] == ["checkout", "apply", "release"]


def test_an_apply_timeout_answers_failed_with_no_exit_code_and_still_releases(
        kb_document_api, fake_agentctl, monkeypatch):
    monkeypatch.setattr(kb_document_api, "AGENTCTL_TIMEOUT_SECONDS", 0.2)
    fake_agentctl.set_plan({"apply": {"sleep": 2.0}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 500
    assert body["error"]["kind"] == "failed"
    assert body["error"]["detail"] == {
        "stage": "apply", "exit_code": None, "lease_released": True}


# --- the write route: the exit table, checkout stage --------------------------


def test_a_leased_checkout_refuses_at_409_and_never_releases(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"exit_code": 3, "stderr": "leased by someone else"}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 409
    assert body["error"]["kind"] == "leased"
    assert body["error"]["detail"] == {
        "stage": "checkout", "exit_code": 3, "lease_released": False}
    log = fake_agentctl.log()
    assert [e["argv"][1] for e in log] == ["checkout"]  # neither apply nor release ran


def test_a_checkout_fetch_failure_still_releases_and_refuses_at_500(
        kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"checkout": {"exit_code": 1, "stderr": "could not fetch"}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 500
    assert body["error"]["kind"] == "failed"
    assert body["error"]["detail"] == {
        "stage": "checkout", "exit_code": 1, "lease_released": True}
    log = fake_agentctl.log()
    assert [e["argv"][1] for e in log] == ["checkout", "release"]  # apply never ran


def test_a_checkout_timeout_still_attempts_release(kb_document_api, fake_agentctl, monkeypatch):
    monkeypatch.setattr(kb_document_api, "AGENTCTL_TIMEOUT_SECONDS", 0.2)
    fake_agentctl.set_plan({"checkout": {"sleep": 2.0}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 500
    assert body["error"]["detail"] == {
        "stage": "checkout", "exit_code": None, "lease_released": True}
    log = fake_agentctl.log()
    assert [e["argv"][1] for e in log] == ["checkout", "release"]


def test_a_release_failure_still_reports_the_save(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"release": {"exit_code": 3, "stderr": "held by someone"}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 200
    assert body["ok"] is True
    assert body["result"]["lease_released"] is False


# --- the write route: validation before any command runs ---------------------


@pytest.mark.parametrize("missing_field", [
    "id", "content", "base_sha", "holder", "message", "person_statement"])
def test_a_missing_required_field_is_refused_before_any_command_runs(
        kb_document_api, fake_agentctl, missing_field):
    payload = _write_payload()
    del payload[missing_field]

    status, body = kb_document_api.write_document(payload)

    assert status == 400
    assert body["error"]["kind"] == "bad_request"
    assert not fake_agentctl.log_exists()


def test_a_non_string_required_field_is_refused_before_any_command_runs(
        kb_document_api, fake_agentctl):
    status, body = kb_document_api.write_document(_write_payload(base_sha=12345))

    assert status == 400
    assert body["error"]["kind"] == "bad_request"
    assert not fake_agentctl.log_exists()


def test_an_empty_person_statement_is_not_a_bad_request_and_reaches_apply(
        kb_document_api, fake_agentctl):
    """The plan (Decision 2): 'An empty `person_statement` reaches `kb apply`
    and returns the 401 below' — it is a type check, not an emptiness check."""
    fake_agentctl.set_plan({"apply": {"exit_code": 8, "stderr": "no-assertion"}})

    status, body = kb_document_api.write_document(_write_payload(person_statement=""))

    assert status == 401
    log = fake_agentctl.log()
    [apply_entry] = _entries_for(log, "apply")
    assert apply_entry["stdin"] == ""


def test_a_path_shaped_id_is_refused_before_any_command_runs(kb_document_api, fake_agentctl):
    status, body = kb_document_api.write_document(
        _write_payload(id="projects/platform/reference/thing.yaml"))

    assert status == 400
    assert body["error"]["kind"] == "bad_request"
    assert not fake_agentctl.log_exists()


# --- argv safety: a leading '-' stays a value, never a flag ------------------


def test_a_leading_dash_in_holder_message_or_id_stays_a_value(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({})
    payload = _write_payload(holder="-x", message="--dry-run", id="-weird-id")

    status, body = kb_document_api.write_document(payload)

    assert status == 200
    log = fake_agentctl.log()
    for entry in log:
        assert "--holder=-x" in entry["argv"]
        assert entry["argv"][-2:] == ["--", "-weird-id"]
    [apply_entry] = _entries_for(log, "apply")
    assert "--message=--dry-run" in apply_entry["argv"]


# --- the statement never leaks ------------------------------------------------


def test_person_statement_reaches_only_the_apply_calls_stdin(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"apply": {"exit_code": 8}})

    kb_document_api.write_document(_write_payload(person_statement=SENTINEL))

    log = fake_agentctl.log()
    [co] = _entries_for(log, "checkout")
    [ap] = _entries_for(log, "apply")
    [rel] = _entries_for(log, "release")
    assert co["stdin"] == ""
    assert rel["stdin"] == ""
    assert ap["stdin"] == SENTINEL
    assert SENTINEL not in json.dumps(co["argv"])
    assert SENTINEL not in json.dumps(ap["argv"])
    assert SENTINEL not in json.dumps(rel["argv"])
    for entry in log:
        _assert_only_home_and_path(entry["env_keys"])


def test_log_message_is_a_no_op(kb_document_api, capsys):
    kb_document_api.Handler.log_message(object(), "%s - %s", "GET /documents", "200")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_handle_error_writes_only_the_exception_type_name(kb_document_api, capsys):
    try:
        raise ValueError(f"this must never be printed: {SENTINEL}")
    except ValueError:
        kb_document_api.ThreadingUnixHTTPServer.handle_error(object(), None, None)

    captured = capsys.readouterr()
    assert "ValueError" in captured.err
    assert SENTINEL not in captured.err
    assert SENTINEL not in captured.out


# --- the content file ---------------------------------------------------------


def test_the_content_file_is_gone_after_a_successful_write(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({})

    status, _ = kb_document_api.write_document(_write_payload())

    assert status == 200
    assert list(kb_document_api.STATE_DIR.glob("*")) == []


def test_the_content_file_is_gone_after_a_failed_apply(kb_document_api, fake_agentctl):
    fake_agentctl.set_plan({"apply": {"exit_code": 6, "stderr": "invalid"}})

    status, _ = kb_document_api.write_document(_write_payload())

    assert status == 422
    assert list(kb_document_api.STATE_DIR.glob("*")) == []


# --- content_sha / changed, against kb_writes.content_sha --------------------


def test_content_sha_matches_kb_writes_content_sha_with_and_without_a_trailing_newline(
        kb_document_api):
    assert kb_document_api._content_sha_for("no newline") == kw.content_sha("no newline\n")
    assert kb_document_api._content_sha_for("has one\n") == kw.content_sha("has one\n")


def _git(repo: Path, *a):
    return subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=False)


DOC_TMPL = """---
id: platform/reference/{slug}
kind: reference
project: platform
title: {title}
status: current
audience: [architect]
last_reviewed: 2026-07-25
authors: [operator]
---

{body}
"""


def test_content_sha_matches_the_real_kb_apply_with_and_without_a_trailing_newline(
        tmp_path, agentctl, monkeypatch, kb_document_api):
    """Drives the REAL `agentctl.cmd_kb_apply` in-process, provenance
    `in-session` against a local origin (so no App identity or person-save
    route applies — `_kb_library`'s own docstring: "Where the origin is
    local, no App identity is sought at all"), to pin this service's
    `_content_sha_for` against what `kb apply` actually commits, not only
    against `kb_writes.content_sha` applied by hand."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=main")
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "--quiet", "--initial-branch=main")
    _git(seed, "config", "user.email", "t@example.com")
    _git(seed, "config", "user.name", "T")
    rel = "projects/platform/reference/doc.md"
    doc_path = seed / rel
    doc_path.parent.mkdir(parents=True)
    doc_path.write_text(DOC_TMPL.format(slug="doc", title="A doc", body="Original."))
    _git(seed, "add", "-A")
    _git(seed, "commit", "--quiet", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "--quiet", "-u", "origin", "main")

    checkout = tmp_path / "knowledge"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(checkout)],
                   capture_output=True, text=True, check=True)
    _git(checkout, "config", "user.email", "t@example.com")
    _git(checkout, "config", "user.name", "T")

    monkeypatch.setattr(agentctl, "KNOWLEDGE_ROOT", checkout)
    monkeypatch.setattr(agentctl, "SCRIBE_WORKTREE", tmp_path / "cage-wt")
    monkeypatch.setattr(agentctl, "KB_INDEX", tmp_path / "no-knowledge-index.db")
    monkeypatch.setattr(kw, "DB", tmp_path / "kb-writes.db")
    monkeypatch.setattr(agentctl, "_kb_writes", lambda: kw)
    monkeypatch.setattr(agentctl, "_library_post", lambda path, name, body: (200, {
        "may_land": True, "errors": [], "clauses_checked": [], "clauses_refused": [],
        "clauses_waived": []}))
    kw.ensure_db()

    def _apply(body_text, base_sha):
        return agentctl.cmd_kb_apply(Namespace(
            doc=rel, base_sha=base_sha, provenance="in-session", edits=None,
            content=body_text, content_file=None, edits_file=None, message=None,
            holder="t", allow_overwrite=True, dry_run=False, no_push=False, no_sync=True))

    def _origin_content():
        _git(checkout, "fetch", "--quiet", "origin", "main")
        return _git(checkout, "show", f"origin/main:{rel}").stdout

    # Without a trailing newline on the body handed to `kb apply`.
    base_sha = kw.content_sha(doc_path.read_text())
    no_newline_body = DOC_TMPL.format(
        slug="doc", title="A doc", body="No trailing newline on this one.").rstrip("\n")
    rc = _apply(no_newline_body, base_sha)
    assert rc == 0
    committed = _origin_content()
    assert committed == no_newline_body + "\n"
    assert kw.content_sha(committed) == kb_document_api._content_sha_for(no_newline_body)

    # With a trailing newline already on the body.
    base_sha = kw.content_sha(committed)
    with_newline_body = DOC_TMPL.format(slug="doc", title="A doc", body="Already has one.")
    assert with_newline_body.endswith("\n")
    rc = _apply(with_newline_body, base_sha)
    assert rc == 0
    committed = _origin_content()
    assert committed == with_newline_body
    assert kw.content_sha(committed) == kb_document_api._content_sha_for(with_newline_body)


# --- a real save's trailers, and a forged/old statement's lack of one --------


@pytest.fixture
def person_save_origin(tmp_path):
    """A bare repo standing in for the Library's own push target, seeded with
    one commit, so a test can tell "nothing happened" from "something did" by
    comparing `refs/heads/main` before and after."""
    origin = tmp_path / "library-origin.git"
    origin.mkdir()
    _git(origin, "init", "--quiet", "--bare", "--initial-branch=main")
    seed = tmp_path / "library-seed"
    subprocess.run(["git", "clone", "--quiet", str(origin), str(seed)],
                   capture_output=True, text=True, check=True)
    _git(seed, "config", "user.email", "lib@example.test")
    _git(seed, "config", "user.name", "Lib")
    (seed / "seed.txt").write_text("seed\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "--quiet", "-m", "seed")
    _git(seed, "push", "--quiet", "origin", "HEAD:main")
    head = _git(seed, "rev-parse", "origin/main").stdout.strip()
    return SimpleNamespace(path=origin, head=head)


def _remote_head(origin_path: Path) -> "str | None":
    r = subprocess.run(["git", "ls-remote", str(origin_path), "refs/heads/main"],
                       capture_output=True, text=True, check=True)
    return r.stdout.split()[0] if r.stdout.strip() else None


def _commit_message(origin_path: Path) -> str:
    r = subprocess.run(["git", f"--git-dir={origin_path}", "log", "-1", "--format=%B", "main"],
                       capture_output=True, text=True, check=True)
    return r.stdout


def test_a_real_save_commits_with_kb_person_and_the_kb_write_line(
        kb_document_api, fake_agentctl, tmp_path, person_save_origin):
    person = "person@example.test"
    fake_agentctl.set_plan({"apply": {"exit_code": 0, "commit": {
        "origin": str(person_save_origin.path), "workdir": str(tmp_path / "fake-workdir"),
        "person": person, "doc_id": DOC_ID, "holder": HOLDER}}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 200
    new_head = _remote_head(person_save_origin.path)
    assert new_head != person_save_origin.head
    message = _commit_message(person_save_origin.path)
    assert f"KB-Person: {person}" in message
    assert f"KB-Write: update {DOC_ID} person {HOLDER}" in message


@pytest.mark.parametrize("reason", ["forged", "expired"])
def test_a_forged_or_old_statement_leaves_origin_unchanged_and_answers_401(
        kb_document_api, fake_agentctl, person_save_origin, reason):
    fake_agentctl.set_plan({"apply": {"exit_code": 8, "stderr": reason}})

    status, body = kb_document_api.write_document(_write_payload())

    assert status == 401
    assert body["error"]["kind"] == "unauthenticated"
    assert _remote_head(person_save_origin.path) == person_save_origin.head
