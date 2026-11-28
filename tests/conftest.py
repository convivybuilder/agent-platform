"""Phase A test harness for agent-platform (substrate ARCH-098).

Two jobs:

1. Make the platform's lib modules importable from THIS checkout. The lib
   modules import each other bare (`worktrees.py` does `import registry`), and
   `bin/agentctl` inserts `~/.local/lib/agent-platform` at import time — a
   deployed path that does not exist in CI. Putting the repo's own lib dirs on
   `sys.path` (ahead of collection) makes both the direct `import budget` in a
   test and agentctl's internal imports resolve to the SOURCE in this checkout,
   not a deployed symlink. On a dev machine where `~/.local/...` symlinks back
   to the repo it's the same file either way; in CI only this path exists.

2. Load the hyphenated `bin/` CLIs (not importable as normal modules) via
   importlib, exposing them as fixtures.

Filesystem-touching modules (budget, registry) read their RUNS_ROOT-family
paths from module constants; the `runs_root` fixture repoints them at a tmp dir
so tests never touch the real ~/Convivy/agent-runs.
"""
from __future__ import annotations

import importlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import urllib.parse
import tempfile
import urllib.request
import warnings
from contextlib import contextmanager
from pathlib import Path

import pytest

# NO TEST WRITES THE LIVE RUN RECORDS. Run-record paths resolve through
# builder_root.data_root(), which honours BUILDER_ROOT and deliberately ignores
# HOME, so repointing HOME no longer isolates them. Setting BUILDER_ROOT here,
# before any module computes a path, keeps every test and every subprocess that
# inherits this environment out of the machine's real agent-runs. A test that
# needs its own data root sets BUILDER_ROOT itself.
os.environ["BUILDER_ROOT"] = tempfile.mkdtemp(prefix="agent-platform-tests-data-root-")

# NO TEST READS THE OPERATOR'S REAL REFERENCE-SYNC CREDENTIAL (CQ·653).
# `reference_sync.read_credential()` checks this exact path by default, and
# `~/.orient-control` is denied to this sandbox outright — every `kb sync` /
# `kb merge` test would otherwise either see a sandbox denial or (on a real
# install that holds the file) start making live Library calls. Pointed at a
# file that does not exist, so every test reads "no credential" unless it
# sets this env var itself.
os.environ["LIBRARY_REFERENCE_SYNC_TOKEN_FILE"] = str(
    Path(tempfile.mkdtemp(prefix="agent-platform-tests-reference-sync-")) / "token")

REPO = Path(__file__).resolve().parent.parent

# Every reader of `operator_config.get()` is pointed at a synthetic file for
# the whole test session, never at this machine's real
# $HOME/.config/convivy/operator.json. Set this early, before any lib import,
# for the same reason as BUILDER_ROOT above: `knowledge.py` reads it at MODULE
# IMPORT TIME to build ALLOWED_AUDIENCE/ALLOWED_CREWS, and a test file can
# import it before any fixture runs.
#
# `roster_crew` alone is read out of `tests/fixtures/rich_registry.json`
# (never a literal here, and never this repo's own config/projects.json,
# gone since CQ·565 — the crew registry lives in the Library now) because
# `test_allowed_crews_is_the_registrys_crew_set` requires knowledge.
# ALLOWED_CREWS to contain the SAME slug `_default_projects_registry` points
# `rich_registry`-marked tests at — a synthetic placeholder independent of
# that fixture would make that parity check fail. The one structural trait
# that names the operator's own crew among the registry's private ones is a
# `display` ending in ".com" (the same convention `bin/co`'s window-naming
# comments describe); falling back to a synthetic slug keeps this working
# where the fixture has no such entry.
_RICH_REGISTRY_PATH = REPO / "tests" / "fixtures" / "rich_registry.json"


def _default_roster_crew() -> str:
    try:
        registry = json.loads(_RICH_REGISTRY_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return "operator-crew"
    for slug, entry in registry.items():
        if isinstance(entry, dict) and entry.get("private") and \
           str(entry.get("display", "")).endswith(".com"):
            return slug
    return "operator-crew"


# Same reasoning as `_default_roster_crew`, for the OTHER crew slug that
# carries the operator's name. The structural trait that names it among the
# registry's private ones, with no copy of either slug kept here, is a
# private row whose own `note` names the roster crew's slug — the mark of
# the row this one was split from.
def _default_apps_crew(roster_crew: str) -> str:
    try:
        registry = json.loads(_RICH_REGISTRY_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return "operator-crew-apps"
    for slug, entry in registry.items():
        if isinstance(entry, dict) and entry.get("private") and roster_crew and \
           roster_crew in str(entry.get("note", "")):
            return slug
    return "operator-crew-apps"


_operator_config_dir = tempfile.mkdtemp(prefix="agent-platform-tests-operator-config-")
_operator_config_path = Path(_operator_config_dir) / "operator.json"
_operator_config_path.write_text(json.dumps({
    "excluded_crews": ["private-a", "private-b", "private-c", "private-d",
                       "private-e", "private-f", "private-g"],
    "operator_marker": "operator",
    "roster_crew": (_roster_crew := _default_roster_crew()),
    "apps_crew": _default_apps_crew(_roster_crew),
    "github_login": "operator-login",
    "tailnet_host": "tailnet.example",
}))
os.environ["CONVIVY_OPERATOR_CONFIG"] = str(_operator_config_path)

for _libdir in ("lib/agent-platform", "lib/knowledge"):
    _p = str(REPO / _libdir)
    if _p not in sys.path:
        sys.path.insert(0, _p)

# `projects.py` reads `PROJECTS_JSON` at MODULE IMPORT TIME (CQ·563: unset
# means "ask the Library", and there is no Library in a test run), and
# `knowledge.py`'s own `ALLOWED_PROJECTS` reads THROUGH that, at ITS OWN
# import time, before `_default_projects_registry`'s autouse fixture ever
# runs — the same problem `_default_roster_crew` above reads the fixture
# directly to avoid, one module down. `PROJECTS_JSON` is pointed at the rich
# fixture (never this repo's own config/projects.json, gone since CQ·565) for
# ONLY these two imports, then restored to whatever it was: that fixes
# `ALLOWED_PROJECTS`'s own import-time baseline (every later reader sees the
# live `_current_allowed_projects()` instead, so this is purely about the
# baseline itself) without leaving `PROJECTS_JSON` set for the rest of the
# session, where a dispatched run's own environment (`dispatch_env()` copies
# `os.environ`) would otherwise carry a value nothing in the test actually
# asked for.
_prior_projects_json = os.environ.get("PROJECTS_JSON")
os.environ["PROJECTS_JSON"] = str(_RICH_REGISTRY_PATH)
# Side-effect-only imports (the module-level `ALLOWED_PROJECTS` computation),
# via `importlib` rather than a bound `import projects`/`import knowledge`
# statement — neither name is used again here, and both are imported again,
# bound, further down in this file and in test modules; a bound name at
# module scope would make every one of those a lint-flagged redefinition.
importlib.import_module("projects")
importlib.import_module("knowledge")
if _prior_projects_json is None:
    os.environ.pop("PROJECTS_JSON", None)
else:
    os.environ["PROJECTS_JSON"] = _prior_projects_json

# A dispatched run's own environment carries `dispatch_env`'s GIT_OBJECT_DIRECTORY /
# GIT_ALTERNATE_OBJECT_DIRECTORIES, redirecting git at the run's private object store
# (substrate ARCH-098+ — agent-platform#793). A git fixture's subprocess inherits this
# conftest's environment, so `git init --bare` under a dispatched run's test suite wrote
# into that private store and left the new repo with no objects/ directory — reproduced
# 2026-10-07 (issue_01M4CWH0XFCV5CYMZVNDYSMP9C). Stripped here, mirroring the filter
# `run_sandbox.import_private_objects` already applies, and BEFORE the pin loop below
# imports every lib module: `primary_guard._SAFE_GIT_ENV` is one of several module-level
# `{**os.environ, ...}` snapshots taken at import time, so stripping after that loop had
# already run left every one of them holding the redirect anyway — this is the first lib
# import in the whole file, before anything has had a chance to shadow it with the farm.
import run_sandbox  # noqa: E402
import ledger        # noqa: E402

for _var in run_sandbox.GIT_OBJECT_REDIRECT_VARS:
    os.environ.pop(_var, None)

# The same leak, one step further up `dispatch_env`'s own chain: a platform-coder
# dispatched to work ON agent-platform itself (this repo's own normal case) carries
# `AGENTCTL_REAL_GIT`/`AGENTCTL_OWN_GIT_COMMON_DIR` (the git wrapper) and
# `AGENTCTL_REAL_SWIFT` (the swift wrapper) in ITS OWN ambient environment, set by
# the dispatcher that spawned this very test run. `dispatch_env()` with no `base`
# copies `os.environ`, so `test_object_store_redirect_wrapper_vars_absent_without_a_
# private_dir`'s "absent without a private dir" assertion failed under a nested
# dispatch before this strip — confirmed on origin/main, unrelated to any dispatch_
# env.py change: the three vars were already in this process's own os.environ before
# the test ever ran.
for _var in ("AGENTCTL_REAL_GIT", "AGENTCTL_OWN_GIT_COMMON_DIR", "AGENTCTL_REAL_SWIFT"):
    os.environ.pop(_var, None)

# Pin the lib modules to THIS repo's copies before anything else can import them.
#
# `bin/agentctl` does `sys.path.insert(0, ~/.local/lib/agent-platform)` at import —
# the DEPLOYED path, which symlinks to whatever the primary checkout is on. So the
# moment a test imported agentctl first, every lib module resolved from MAIN, and a
# branch's tests silently exercised main's code: `test_review_protocol.py` was
# testing the deployed review_protocol, not the one in the diff under review. Import
# them eagerly here so sys.modules caches the repo's copies and agentctl's later
# import returns those. Found 2026-07-12, when two new review_protocol tests passed
# alone and failed in the full suite — the ordering was the only difference.
# STRIP the deployed path outright, and keep it stripped. Inserting the repo's
# lib dirs ahead of it is NOT enough: `cost_join.py` does its own
# `sys.path.insert(0, ~/.local/lib/agent-platform)` at import time, so the moment
# it loads, the deployed tree is back at position 0 and every module imported
# AFTER it resolves from whatever the primary checkout is on — i.e. main.
#
# That is how issue_client's tests passed alone and failed in the full suite on
# 2026-07-19: the pin below imported issue_client, but cost_join (earlier in the
# alphabet) had already re-shadowed the path, so the "pinned" module WAS the
# deployed one. The 2026-07-12 fix this replaces pinned by name and could not
# see that, because the shadowing happens between the insert and the import.
_DEPLOYED = str(Path.home() / ".local" / "lib" / "agent-platform")

# THE FARM MUST NEVER REACH sys.path AT ALL, not even for one nested import.
# Unshadowing it between the pin loop's own top-level iterations (below) is not
# enough: `co_rollover` imports `tmux_transcript`, which re-inserts the farm and
# imports `private_crew`, which imports `projects` — three modules the loop has
# not reached yet, all inside `co_rollover`'s OWN import, with no unshadow call
# in between. `private_crew` and `projects` resolve from the farm and get
# cached in sys.modules under those names before the loop's own turn for either
# one ever runs, leaving its "already imported" check a no-op; `_repin_from_
# the_farm` below then fixes `sys.modules["projects"]` itself, but a module that
# had ALREADY done `import projects` against the stale sys.modules entry — like
# `session_crews`, whose own `import projects` line runs later in this same
# loop and returns the cached farm copy — keeps that stale reference as its own
# attribute, unaffected by the later swap (issue_01M3P6AQS6EFX2MCP8WMKEH82P:
# `test_an_unreadable_registry_serves_nothing` failed because `session_crews.
# projects` was that farm copy, so monkeypatching THIS checkout's `projects.
# PROJECTS_JSON` never touched the module `session_crews.crews()` actually
# calls). Patching `sys.path.insert` itself, rather than repairing the path
# after each top-level file, closes this for every import order — nested or
# not — for the rest of the process, so no module downstream can bind an
# attribute to a farm copy in the first place.
#
# `sys.path` is a plain `list`, which has no `__dict__` — `sys.path.insert =
# ...` raises `AttributeError: 'list' object attribute 'insert' is read-only`
# rather than shadowing the method on this one instance. Replacing the object
# itself with a subclass that overrides `insert` is what actually intercepts
# every `sys.path.insert(0, ...)` call from here on, wherever it's made.
class _NoFarmPath(list):
    def insert(self, index, path):
        if path == _DEPLOYED:
            return
        super().insert(index, path)


sys.path = _NoFarmPath(sys.path)


def _unshadow() -> None:
    """Remove the deployed lib dir from sys.path, wherever it has reappeared."""
    while _DEPLOYED in sys.path:
        sys.path.remove(_DEPLOYED)


_unshadow()

import vault_plane  # noqa: E402
import publish_scan  # noqa: E402


# DERIVED, not hand-listed: a module absent from a hand-written list is silently
# exempt from the pin, and a guard that must be edited to cover something new
# will keep missing the new thing. Unshadow before EACH import, since any one of
# them may re-insert the deployed path on its way in.
#
# A module that cannot be imported is SKIPPED rather than fatal: this is a pin,
# not a smoke test, and one unimportable module must not fail collection.
_unshadow()

# telemetry is claimed BY NAME before the loop, and the reason is specific:
# cost_join inserts the deployed path and imports telemetry DURING its own
# import, so an unshadow between top-level iterations never runs in time — by
# the loop's turn, sys.modules["telemetry"] is already main's copy. Claiming the
# name first is what closes that. (Round-2 reviewer catch on PR #167: the strip
# alone was true for every module except this one.)
#
# A two-pass "register all, then execute" scheme was tried instead and is worse:
# registering a module before executing it breaks every module-level
# `from X import Y`, because X is present but empty. It broke decision_client.
importlib.import_module("telemetry")

_unshadow()
for _src in sorted((REPO / "lib" / "agent-platform").glob("*.py")):
    if _src.stem.startswith("_"):
        continue
    _unshadow()
    try:
        importlib.import_module(_src.stem)
    except Exception:                                            # noqa: BLE001
        pass
_unshadow()


# VERIFY THE PIN, because unshadowing before each import is not sufficient and the
# `telemetry` note above is the proof: a module that inserts the deployed path
# DURING its own import and then imports a sibling caches the farm's copy under
# that name, and the loop's later turn for that sibling is a no-op on an already
# populated sys.modules.
#
# `telemetry` was closed by claiming its name first. That is a hand-list of one,
# and a hand-list is what this file's own comment warns will keep missing the new
# thing — which it then did: `session_input` inserted the farm and imported
# `session_state`, so every test ran against MAIN's session_state while
# signal_client came from the tree. The suite tested two trees at once, and the
# symptom was a credential-redaction assertion failing on a branch whose
# sanitiser was correct (PR #331).
#
# Checking WHERE each module actually came from is derived rather than listed, so
# it catches the next one without being edited. Re-import rather than only
# reporting: at collection time nothing else holds a reference yet, so swapping
# the module object is safe here and is not once tests are running.
def _repin_from_the_farm() -> list[str]:
    """Re-import any lib module that resolved from the deployed farm. Returns the
    names that could not be recovered."""
    lib = str((REPO / "lib" / "agent-platform").resolve())
    unrecovered = []
    for name, mod in list(sys.modules.items()):
        f = getattr(mod, "__file__", None) or ""
        if not f.startswith(_DEPLOYED):
            continue
        if not (REPO / "lib" / "agent-platform" / f"{name}.py").is_file():
            continue  # a farm module this repo does not own; leave it
        del sys.modules[name]
        _unshadow()
        try:
            importlib.import_module(name)
        except Exception:                                        # noqa: BLE001
            unrecovered.append(name)
            continue
        got = getattr(sys.modules.get(name), "__file__", "") or ""
        if not got.startswith(lib):
            unrecovered.append(name)
    return unrecovered


_stuck = _repin_from_the_farm()
_unshadow()
if _stuck:
    # LOUD. A module that still resolves from the farm means the suite is testing
    # a tree other than the one under review, which is worse than a failing test:
    # it is a PASS that means nothing. Failing collection is the proportionate
    # response.
    raise RuntimeError(
        f"these lib modules still resolve from {_DEPLOYED} after re-pinning: "
        f"{_stuck}. The suite would be testing that tree, not this one.")


def _load_cli(filename: str):
    """Import a hyphenated `bin/` CLI as a module (not importable normally).

    Executes the file's top-level code (defs + imports). The `if __name__ ==
    "__main__"` guard means `main()` does NOT run on import.
    """
    # bin/ CLIs are extension-less, so spec_from_file_location can't infer a
    # loader (returns None). Hand it an explicit SourceFileLoader.
    modname = filename.replace("-", "_")
    path = REPO / "bin" / filename
    loader = importlib.machinery.SourceFileLoader(modname, str(path))
    spec = importlib.util.spec_from_loader(modname, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def _library_app_key_config_path(tmp_path_factory):
    """The inert config `_no_test_holds_the_library_app_key` points every test
    at, built once: no test writes into this directory (one that means to
    exercise the credential repoints `CONFIG_PATH` at its own `tmp_path`, per
    that fixture's own docstring), so the one file is safe to share for the
    whole session rather than rebuilt per test."""
    import json

    d = tmp_path_factory.mktemp("no-app-key")
    config_path = d / "library-app.json"
    config_path.write_text(json.dumps({
        "repo": "convivy/knowledge",
        "app_id": "4923626",
        "bot_login": "convivy-library[bot]",
        "bot_user_id": 328494887,
        "key_path": str(d / "library-app.pem"),
    }))
    return config_path


@pytest.fixture(autouse=True)
def _no_test_holds_the_library_app_key(monkeypatch, _library_app_key_config_path):
    """FAIL CLOSED: no in-process test can mint a real `convivy-library` token,
    and every test reads today's Convivy identity from a config fixture rather
    than a Convivy value held in `kb_merge.py` itself
    (issue_01M3SGPX7AMVR2SKREVPWEPKN0 — the module holds none any more).

    `kb apply`, `kb propose` and `kb merge` act as the App, and this machine holds
    the App's key. A test that drives any of them without stubbing the identity
    would mint a real token, and `kb apply` or `kb propose` would then push to the
    real `https://github.com/convivy/knowledge.git`. That happened once, in the
    first run of the change that introduced the push identity; GitHub rejected the
    push as a non-fast-forward, and only that. Pointing the configured key at
    nothing makes an un-stubbed caller take the real refusal path instead. Every
    reader of the identity (`key_problem`, `app_jwt`, `push_credential`, `refusals`)
    resolves `kb_merge.load_config()` at call time, so repointing `CONFIG_PATH`
    reaches them all. A test that means to exercise the credential passes its own
    `key_path` and an injected opener; a test of the config itself repoints
    `CONFIG_PATH` again.

    THIS HOLDS IN-PROCESS ONLY. A test that ran `bin/agentctl kb apply|propose|merge`
    as a subprocess would import a fresh `kb_merge`, which computes `CONFIG_PATH`
    from `builder_root.real_account_home()`. That reads the passwd database, so
    neither `$HOME` nor `BUILDER_ROOT` redirects it, and the subprocess would find
    the real file (or none). No such test exists today; the first one must stub
    the identity itself and not lean on this fixture.
    """
    import kb_merge
    monkeypatch.setattr(kb_merge, "CONFIG_PATH", _library_app_key_config_path)


@pytest.fixture(scope="session")
def _docs_merge_app_key_config_path(tmp_path_factory):
    """The inert config `_no_test_holds_the_docs_merge_app_key` points every
    test at, built once — the same sharing argument as
    `_library_app_key_config_path` just above, for the identical reason."""
    import json

    d = tmp_path_factory.mktemp("no-docs-merge-app-key")
    config_path = d / "docs-merge-app.json"
    config_path.write_text(json.dumps({
        "repos": ["example/repo"],
        "app_id": "0",
        "key_path": str(d / "docs-merge-app.pem"),
    }))
    return config_path


@pytest.fixture(autouse=True)
def _no_test_holds_the_docs_merge_app_key(monkeypatch, _docs_merge_app_key_config_path):
    """FAIL CLOSED, the same contract `_no_test_holds_the_library_app_key`
    holds just above: no in-process test can mint a real documents-merge
    token by accident. Every `docs_merge` test either reads this fixture's
    inert identity (`key_problem` refuses — no key file at the configured
    path) or repoints `docs_merge.CONFIG_PATH`/passes its own `key_path`
    itself, exactly as the Library fixture's docstring describes for
    `kb_merge`.
    """
    import docs_merge
    monkeypatch.setattr(docs_merge, "CONFIG_PATH", _docs_merge_app_key_config_path)


@pytest.fixture(autouse=True)
def _default_run_github_token(agentctl, monkeypatch):
    """Every real `agentctl spawn` now mints a per-run convivy-bosun installation token
    before the worktree is allocated (CQ·418, `_mint_run_github_token`) — a genuine App
    JWT signature and a POST to GitHub. Almost none of this suite's many spawn tests are
    testing THAT; they are testing spawn's other behaviour, which must keep passing the
    way it did before this gate existed, so the mint is stubbed here to succeed with a
    fixed fake token by default.

    `_run_session`'s post-hold mint (CQ·518, second half) is a SEPARATE seam,
    `_mint_run_github_token_out_of_process` — it shells out to a fresh `agentctl`
    subprocess rather than calling `_mint_run_github_token` in-process (the fix for
    the fork/exec segfault this moved it off of), so it needs its own default stub
    here, or every test that drives `_run_session` without stubbing it itself would
    actually exec a child process that tries to mint for real.

    This fails OPEN (succeed), the opposite of `_no_test_holds_the_library_app_key`'s
    fail-closed default just above — correct for each: `kb_merge`'s App actions are a
    small, deliberate set of tests that each know the gate is there, so refusing by
    default is harmless and catches an unstubbed one reaching the network. Spawn is
    exercised by most of this file; refusing by default here would turn every one of
    those tests into a failure of this gate instead of whatever they actually drive.

    A test of either mint ITSELF (success, failure, scope) restores the real function
    — `agentctl._real_mint_run_github_token` / `agentctl._real_mint_run_github_token_out_of_process`,
    each stashed below the first time this fixture runs — with
    `monkeypatch.setattr(agentctl, "_mint_run_github_token", agentctl._real_mint_run_github_token)`
    (or the out-of-process pair), then stubs `agentctl.GA`'s primitives itself;
    test_agentctl.py's CQ·418 section does exactly this."""
    if not hasattr(agentctl, "_real_mint_run_github_token"):
        agentctl._real_mint_run_github_token = agentctl._mint_run_github_token
    monkeypatch.setattr(agentctl, "_mint_run_github_token",
                        lambda repo: ("ghs_test_stub_token", None))
    if not hasattr(agentctl, "_real_mint_run_github_token_out_of_process"):
        agentctl._real_mint_run_github_token_out_of_process = (
            agentctl._mint_run_github_token_out_of_process)
    monkeypatch.setattr(agentctl, "_mint_run_github_token_out_of_process",
                        lambda repo: ("ghs_test_stub_token", None))


@pytest.fixture(autouse=True)
def _default_individuator_registration_succeeds(agentctl, monkeypatch):
    """`_run_session` now registers an agent session with the local
    Individuator daemon before `_spawn_claude` ever runs (E12·2 slice S4a),
    refusing the whole run (`registration_refused`) when that fails. Almost
    none of this suite's many spawn tests are testing THAT; they are testing
    spawn's other behaviour, same reasoning as `_default_run_github_token`
    just above. Left unstubbed, every one of them would call the real
    `individuator_client.register`, which tries to connect to the real
    daemon socket and refuses (there is no daemon in this test environment,
    and this sandbox denies the connection outright) — breaking every test
    that drives `_run_session` through to `_spawn_claude`, not only the ones
    this slice added.

    `individuator_installed()` is also stubbed `True` here, so this default
    exercises the SAME path as before that check existed (every unstubbed
    test calls the stubbed `register` above) regardless of whether the
    machine actually running this suite has the Individuator installed —
    this machine does (confirmed: `/Library/LaunchDaemons/com.convivy.
    individuator.plist` exists here), but the suite must not depend on
    that being true everywhere it runs.

    A test of registration itself (`tests/test_individuator_registration.py`)
    repatches `agentctl.IC.register` itself, later in its own body — restoring
    the real function from `agentctl._real_individuator_register` (stashed
    below the first time this fixture runs, outside monkeypatch, the same
    pattern `_default_run_github_token` above uses) when it wants the real
    connect-and-refuse behaviour rather than another canned result — which
    wins. A test of the install-skip behaviour itself repatches
    `agentctl.IC.individuator_installed` the same way."""
    if not hasattr(agentctl, "_real_individuator_register"):
        agentctl._real_individuator_register = agentctl.IC.register
    monkeypatch.setattr(agentctl.IC, "register",
                        lambda **_kw: agentctl.IC.RegisterResult(
                            ok=True, handle="test-stub-handle", session_id="sess-test-stub"))
    if not hasattr(agentctl, "_real_individuator_installed"):
        agentctl._real_individuator_installed = agentctl.IC.individuator_installed
    monkeypatch.setattr(agentctl.IC, "individuator_installed", lambda *_a, **_kw: True)


@pytest.fixture(autouse=True)
def _default_card_step_succeeds_with_no_network_call(agentctl, tmp_path_factory, monkeypatch):
    """S7 (platform/specs/library-card-client-plan PR 5) makes `_run_session`'s
    card step run for every `--issue` dispatch on a machine with the
    Individuator installed — which this suite already looks like, by the
    `individuator_installed()` stub just above. Left unstubbed, every existing
    `--issue` test would newly make a real `card_status` call to the local
    daemon and a real Library checkout through `_checkout_and_redeem_card`,
    neither reachable in this sandbox.

    `card_status` answers `served=True, entity=None` — there is no entity to
    compare, so no test becomes entity-pending by default — and
    `_checkout_and_redeem_card` itself is replaced outright, returning a
    fresh throwaway handle file with no Library call at all: the same level
    `_default_individuator_registration_succeeds` stubs at, one call up.

    A test of the card step itself (`tests/test_library_card_client.py`)
    restores the real functions from `agentctl._real_card_status`/
    `agentctl._real_checkout_and_redeem_card` (stashed below, outside
    monkeypatch, the first time this fixture runs), the same pattern every
    other default-success fixture in this file uses."""
    if not hasattr(agentctl, "_real_card_status"):
        agentctl._real_card_status = agentctl.IC.card_status
    monkeypatch.setattr(
        agentctl.IC, "card_status",
        lambda **_kw: agentctl.IC.CardStatusResult(ok=True, served=True, entity=None))
    if not hasattr(agentctl, "_real_checkout_and_redeem_card"):
        agentctl._real_checkout_and_redeem_card = agentctl._checkout_and_redeem_card

    def _stub_checkout_and_redeem_card(issue_id, run_id, *, repo, agent_name, profile,
                                       agent=None):
        # `agent` (E1, issue_01M7VJGHDMSGZ3CR21VGB1PJXB round 1): accepted and
        # ignored here, the same no-op posture as every other parameter this
        # stub already takes without using — this stub serves no checkout
        # response at all, so there is no `budget.cap_usd` to apply to it.
        handle_file = tmp_path_factory.mktemp("card-handle") / run_id
        handle_file.write_text("test-stub-handle")
        return handle_file, "card_test_stub", "slip_test_stub"
    monkeypatch.setattr(agentctl, "_checkout_and_redeem_card", _stub_checkout_and_redeem_card)


@pytest.fixture(autouse=True)
def _default_pr_gh_token(agentctl, monkeypatch):
    """Every caller in `bin/agentctl` that reads or writes GitHub through `gh`
    mints a convivy-bosun token first, ALL of them through this one choke
    point (`_gh_run_env`: E10 S3/S4, platform/specs/github-credential-seam;
    platform/decisions/0051), rather than running `gh` under the operator's
    ambient login. That now covers `pr-open`, `pr-ready`, `review-post`,
    `review-status`, `review-ci`, `spawn`'s `--pr` lookup and its open-PR
    collision check, `publish`'s PR-branch check, a dying review run's
    posted-stamp check, and the `gh` passthrough command — not only the
    pr-open/pr-ready pair this fixture was first written for. Almost none of
    this suite's many tests of those commands are testing the mint ITSELF;
    they are testing each command's other behaviour, which must keep passing
    exactly as it did before any of these gates existed, so the mint is
    stubbed here, for every test, to yield a plain copy of the current
    environment — no network, no App key, no `GH_CONFIG_DIR`.

    A test of `_gh_run_env` ITSELF, or of one of the call sites above that
    specifically exercises the real mint, restores the real function
    (`agentctl._real_gh_run_env`, stashed below the first time this fixture
    runs) with `monkeypatch.setattr(agentctl, "_gh_run_env", agentctl._real_gh_run_env)`,
    the same pattern `_default_run_github_token` above uses for
    `_mint_run_github_token`, then stubs `agentctl.GA`'s primitives itself."""
    if not hasattr(agentctl, "_real_gh_run_env"):
        agentctl._real_gh_run_env = agentctl._gh_run_env

    @contextmanager
    def _fake_gh_run_env(repo_slug, verb):
        yield dict(os.environ)

    monkeypatch.setattr(agentctl, "_gh_run_env", _fake_gh_run_env)


@pytest.fixture(autouse=True)
def _default_pr_base_ref_changes(agentctl, monkeypatch):
    """`_review_status_decision`'s base-retarget staleness check (PR #1245
    round 1, security-reviewer finding) reads the PR's GitHub timeline through
    `_pr_base_ref_changed_events` on every call — including every existing
    test of `review-status`/`pr-ready`/`docs merge` that predates this check
    and never stubs it. None of those tests are testing the timeline read
    itself, and a real `gh api` subprocess call in this sandbox (no network,
    no auth) would fail and read every one of them as FAIL. Stub it, for
    every test, to the answer a PR that was never retargeted gets: no events.
    `raising=False` so this is a no-op against code that predates
    `_pr_base_ref_changed_events` entirely. A test of the check itself
    overrides this with its own
    `monkeypatch.setattr(agentctl, "_pr_base_ref_changed_events", ...)`.

    `agentctl._real_pr_base_ref_changed_events`, stashed below the first time
    this fixture runs, is the same pattern `_default_pr_gh_token` above uses
    for `_gh_run_env` (PR #1245 round 2, reviewer finding: a direct test of
    `_pr_base_ref_changed_events` itself needs the genuine implementation
    back, not this stub) — such a test restores it with
    `monkeypatch.setattr(agentctl, "_pr_base_ref_changed_events",
    agentctl._real_pr_base_ref_changed_events)`."""
    if not hasattr(agentctl, "_real_pr_base_ref_changed_events"):
        agentctl._real_pr_base_ref_changed_events = agentctl._pr_base_ref_changed_events
    monkeypatch.setattr(agentctl, "_pr_base_ref_changed_events", lambda *a, **k: [],
                        raising=False)


@pytest.fixture
def library_identity(agentctl, monkeypatch):
    """The App identity, stubbed for the cage tests. Every git call made as the App
    is recorded (as its argument tuple) in `.calls`, and a call naming `kb_merge.
    push_url()` goes to the cage's `origin` instead. A call naming `origin` itself
    fails the test: that is the ssh remote, which authenticates as the operator.
    `.mints` records, per identity obtained, the scope it asked for: "read"
    (`contents: read`), "push" or "push+pr".
    `.real` is the unstubbed `_kb_library`, for a test of the refusal.

    The stub keeps the real `_KbLibrary.gh`, so a `gh` call still goes through
    `subprocess.run` with its real environment, for a test to intercept.

    ALSO PINS `_kb_origin_is_local` to False and `_kb_origin_is_github` to True.
    The cage's own `origin` remote is a local bare repo — the Stub above needs
    it real and reachable, so the git calls it translates from
    `kb_merge.push_url()` land somewhere — so read literally, `git remote
    get-url origin` would resolve to a local path and every App-identity path
    this fixture exists to exercise (including a test that restores `.real`
    to check the identity's own refusal) would instead take the local-origin
    branch, or — once past that — read its refusal in the unrecognised-remote
    wording rather than the App-identity one a real GitHub install would show
    (issue_01M3M67C7VB7ZVYQ0MBKHZVYBS). Pinning both keeps this fixture's
    contract — "this cage speaks to the App" — true of the origin-branch
    decision and its refusal wording too, independent of what transport the
    Stub actually reaches."""
    import kb_merge
    from types import SimpleNamespace
    calls, mints = [], []
    real = agentctl._kb_library
    monkeypatch.setattr(agentctl, "_kb_origin_is_local", lambda root: False)
    monkeypatch.setattr(agentctl, "_kb_origin_is_github", lambda root: True)

    class Stub(agentctl._KbLibrary):
        def __call__(self, root, *a):
            assert "origin" not in a, f"git was pointed at the ssh remote: {a}"
            calls.append(a)
            return agentctl._kb_git_at(
                root, *["origin" if x == kb_merge.push_url() else x for x in a])

    def library(pull_requests=False, read_only=False):
        mints.append("read" if read_only else "push+pr" if pull_requests else "push")
        if read_only:
            return Stub("ghs_read_test")
        return Stub("ghs_push_test", "ghs_pr_test" if pull_requests else None)

    monkeypatch.setattr(agentctl, "_kb_library", library)
    return SimpleNamespace(calls=calls, mints=mints, real=real)


@pytest.fixture(scope="session")
def agentctl():
    """The `bin/agentctl` module. Used for its pure helpers (model_id,
    derive_purpose, _slug, _parse_frontmatter, …) — most touch neither disk
    nor network, so no isolation fixture is needed for them. `default_profile`
    is the exception (CQ·371: its `GET /profiles` read is a real Library call)
    — see `stub_profile_listing` below."""
    return _load_cli("agentctl")


def stub_profile_listing(agentctl, monkeypatch, variants=()):
    """Stubs `agentctl._library_profile_variants` — `default_profile`'s one
    Library read (`GET /profiles`, CQ·371) — to `variants` ((project, variant)
    pairs), with no network call and no read of the real credential file.

    Defaults to an empty listing, which matches Convivy's own Library:
    `default_profile`'s own docstring notes it serves no `platform/default`
    row, so an empty listing produces the same `has_default=False` branch
    production takes, and every pinned `default_profile` assertion this stubs
    is unaffected by `variants` being empty rather than exhaustive.

    A test exercising the real fetch path instead patches `agentctl.
    _library_get` directly, underneath this (see `tests/test_project_
    resolver.py`'s `_agentctl_serves`)."""
    monkeypatch.setattr(agentctl, "_library_profile_variants", lambda: list(variants))


@pytest.fixture(scope="session")
def review_launch_bin():
    """The `bin/review-launch` module (the root-owned launcher's thin
    wrapper, not the testable core in `lib/agent-platform/review_launch.py`,
    imported there as `RL`). Importing it only runs its top-level `def`s and
    `import`s — `pwd.getpwnam("reviewers")` is called inside
    `ClaudeSession.__init__`, not at module scope, so this never needs a
    real `reviewers` account on the machine running the test."""
    return _load_cli("review-launch")


@pytest.fixture(scope="session")
def session_view_cli():
    """The `bin/session-view` CLI module, for its argv and stdin handling.

    Its `SV` is THIS checkout's library, and only because the eager pinning at
    the top of this file already put the repo's `session_view` in `sys.modules`.
    The script's own `sys.path.insert(0, ~/.local/lib/agent-platform)` points at
    the deployed primary, so without that pinning it would bind whatever is
    installed. Under pytest the cache wins; run the same script as a subprocess
    and the deployed library wins instead, which is a real way to "verify" a
    branch against code it does not contain.

    Monkeypatch `mod.SV` with the `SV` fixture anyway when the behaviour under
    test reaches the library — a test needs its own patchable module object for
    the stubs it installs, rather than mutating the one every other test shares.
    """
    return _load_cli("session-view")


@pytest.fixture(scope="session")
def session_agent_cli():
    """The `bin/session-agent` CLI module, for its `--follow` printing loop
    (`_follow`/`_emit`) — the orphan-exit and stopped-state logic itself lives
    in `session_state.follow_states`, tested directly against the `SS` fixture
    in `test_session_verbs.py`."""
    return _load_cli("session-agent")


@pytest.fixture(scope="session")
def co_rollover_cli():
    """The `bin/co-rollover` CLI module, for `_cmd_spawn`/`_cmd_picked_up`'s
    own ordering and argv-building logic — `mod.CR`/`mod.RP` are the real
    `co_rollover`/`rollover_policy` library modules (this file's own
    `import ... as CR`/`as RP`, executed on load), monkeypatched per test so
    nothing here touches a real tmux server or the real cache directory."""
    return _load_cli("co-rollover")


@pytest.fixture(scope="session")
def co_rollover_pickup_watch_cli():
    """The `bin/co-rollover-pickup-watch` CLI module — its own `main`'s argv
    parsing and wiring into `co_rollover.run_pickup_watch` (`mod.CR` is the
    real `co_rollover` library module, monkeypatched per test). The
    `os.setsid()` call is inside this file's own `if __name__ == "__main__"`
    guard, so loading it this way never runs it."""
    return _load_cli("co-rollover-pickup-watch")


@pytest.fixture(scope="session")
def knowledge_ctx():
    """The `bin/knowledge-ctx` module — for detect_project (the cwd/worktree →
    KB-project mapping that Phase B extends to add agent-platform)."""
    return _load_cli("knowledge-ctx")


@pytest.fixture(scope="session")
def agent_summary():
    """The `bin/agent-summary` module — for the ARCH-091 cost-window math."""
    return _load_cli("agent-summary")


@pytest.fixture(scope="session")
def work_item_cost():
    """The `bin/work-item-cost` module — the E16·4 run-cost-by-work-item report."""
    return _load_cli("work-item-cost")


@pytest.fixture(scope="session")
def keel_goals_cli():
    """The `bin/keel-goals` module — the E3 one-script-per-goal CLI; the arithmetic
    it calls into lives in `lib/agent-platform/keel_goals.py`, imported directly."""
    return _load_cli("keel-goals")


@pytest.fixture(scope="session")
def post_changelog():
    """The `bin/post-changelog` module — the co-authored changelog entry path."""
    return _load_cli("post-changelog")


@pytest.fixture(scope="session")
def pin_claude():
    """The `bin/pin-claude` module — the reviewers' Claude binary pin
    (platform/decisions/0090): fetch, hash, verify against Anthropic's
    manifest, write atomically only on a full match."""
    return _load_cli("pin-claude")


@pytest.fixture(scope="session")
def issues_waiting():
    """The `bin/issues-waiting` module — the co-startup "needs a human" line."""
    return _load_cli("issues-waiting")


@pytest.fixture(scope="session")
def changelog_drain():
    """The `bin/changelog-drain` module — the merge → explainer → entry pass."""
    return _load_cli("changelog-drain")


@pytest.fixture(scope="session")
def run_observer():
    """The `bin/run-observer` module — reports runs that never finalized."""
    return _load_cli("run-observer")


@pytest.fixture(scope="session")
def issue_pr_reconcile():
    """The `bin/issue-pr-reconcile` module — closes pr-open issues whose PR merged."""
    return _load_cli("issue-pr-reconcile")


@pytest.fixture(scope="session")
def post_release_note():
    """The `bin/post-release-note` module — the release-note path to the site."""
    return _load_cli("post-release-note")


@pytest.fixture(scope="session")
def pr_state_capture():
    """The `bin/pr-state-capture` module (issue_01M2KV16ZRG3N49GRER8Q7545H) — the
    Bosun's read-only, convivy-bosun-App-authenticated PR-state signal capture."""
    return _load_cli("pr-state-capture")


@pytest.fixture(scope="session")
def ci_result_capture():
    """The `bin/ci-result-capture` module (CQ-455,
    issue_01M4J1ASMSFFPC6S0RQ6VVVT57) — the Bosun's read-only,
    convivy-bosun-App-authenticated CI-result signal capture."""
    return _load_cli("ci-result-capture")


@pytest.fixture(scope="session")
def check_ci_workflow_drift():
    """The `bin/check-ci-workflow-drift` module (CQ·570,
    issue_01M5VPQ9Z92C58R3MPGDNCA7JM) — the Bosun's read-only,
    convivy-bosun-App-authenticated check for a registered repo whose
    declared `ci_workflows` disagree with GitHub's own pull-request workflow
    list."""
    return _load_cli("check-ci-workflow-drift")


@pytest.fixture(scope="session")
def github_activity_capture():
    """The `bin/github-activity-capture` module (E25,
    issue_01M4ZB5C5ZX0MV206064MTRAE0) — the Bosun's read-only,
    convivy-bosun-App-authenticated GitHub review/comment/changelog signal
    capture, calling `lib/agent-platform/github_activity.py`'s
    `capture_repository` per installation's repository."""
    return _load_cli("github-activity-capture")


@pytest.fixture(scope="session")
def kb_telemetry_post():
    """The `bin/kb-telemetry-post` module (CQ·644, issue_01M6F1Q3YSS0420760FVJ6EA24)
    — the hourly batch step that posts each kb-query / kb-materialization
    record `lib/knowledge/kb_telemetry.py`'s callers append, as its own
    Archives memory."""
    return _load_cli("kb-telemetry-post")


@pytest.fixture(scope="session")
def co_working_on():
    """The `bin/co-working-on` module — the writer for Deck's cockpit "working
    on" line, whose reader is `session_state.working_on`."""
    return _load_cli("co-working-on")


@pytest.fixture(scope="session")
def co_ask_cli():
    """The `bin/co-ask` module — the co's half of the Slate (`slate.py`),
    whose operator-facing half is `session-agent slate*` (CQ-358)."""
    return _load_cli("co-ask")


@pytest.fixture(scope="session")
def limit_resume_cli():
    """The `bin/limit-resume` module — the entry point that wires
    `limit_resume.run_once` to the real tmux calls and guards against two
    firings overlapping. The decision logic itself is `limit_resume`, importable
    directly since lib/agent-platform is already on `sys.path`."""
    return _load_cli("limit-resume")


@pytest.fixture(scope="session")
def memory_archive_cli():
    """The `bin/memory-archive` module — the entry point that wires
    `memory_archive.run` to the real Archives calls and guards against two
    firings overlapping. The decision logic itself is `memory_archive`,
    importable directly since lib/agent-platform is already on `sys.path`."""
    return _load_cli("memory-archive")


@pytest.fixture(scope="session")
def model_scorecard():
    """The `bin/model-scorecard` module — the ARCH-107 success-vs-cost harvester."""
    return _load_cli("model-scorecard")


@pytest.fixture(scope="session")
def trial_escaped_defects():
    """The `bin/trial-escaped-defects` module — the CQ·527 per-pull-request
    escaped-defect counter for a model trial."""
    return _load_cli("trial-escaped-defects")


@pytest.fixture(scope="session")
def security_scorecard():
    """The `bin/security-scorecard` module — the ARCH-306 security-catch harvester."""
    return _load_cli("security-scorecard")


@pytest.fixture(scope="session")
def warrant_scorecard():
    """The `bin/warrant-scorecard` module — the ARCH-309 warrant/spurious-work harvester."""
    return _load_cli("warrant-scorecard")


@pytest.fixture(scope="session")
def velocity_report():
    """The `bin/velocity-report` module — the engineering-velocity rollup."""
    return _load_cli("velocity-report")


@pytest.fixture(scope="session")
def agent_activity_report():
    """The `bin/agent-activity-report` module (ARCH-241) — the /activity + cost-per-
    outcome snapshot producer. Tests exercise its surfacing policy (demo-assistant
    task-text redaction, ARCH-243) without touching the live corpus."""
    return _load_cli("agent-activity-report")


@pytest.fixture(scope="session")
def orchestrator_tokens():
    """The `bin/orchestrator-tokens` module — the ARCH-129 token/turn report."""
    return _load_cli("orchestrator-tokens")


@pytest.fixture(scope="session")
def link_project_inboxes():
    """The `bin/link-project-inboxes` CLI (ARCH-426) — for `link_one`, whose
    refusal to replace a directory holding real notes is the contract worth
    pinning."""
    return _load_cli("link-project-inboxes")


@pytest.fixture(scope="session")
def transcript_capture():
    """The `bin/transcript-capture` module (issue_01M0BRGVMXGQKM4GXBEFG2Z7PS) —
    interactive session transcripts into the Library's Archives, excluding
    black-box crews at the directory level."""
    return _load_cli("transcript-capture")


@pytest.fixture(scope="session")
def review_eval_cli():
    """The `bin/review-eval` module (agent-platform#807) — its CLI wiring
    (argparse, STANDARD_ARMS, subset selection), exercised against synthetic/
    empty corpora and results dirs. Importing it runs no model/gh/gateway
    call; only actually invoking a subcommand that needs one would, and no
    test here does."""
    return _load_cli("review-eval")


@pytest.fixture(scope="session")
def kb_eval():
    """The `bin/kb-eval` module — for its pure scoring helpers (score_case,
    aggregate, kind_of), exercised with a stub search callable so no index or
    FastMCP import is needed (load_kb_search() is the only FastMCP-dependent path
    and is never called here)."""
    return _load_cli("kb-eval")


@pytest.fixture(scope="session")
def kb_eval_report():
    """The `bin/kb-eval-report` module (platform/decisions/0084, CQ·645) — runs
    the sibling `bin/kb-eval` and records its evaluation in the Archives."""
    return _load_cli("kb-eval-report")


def _stub_fastmcp():
    """Install a stubbed FastMCP so the test venv needn't install the `mcp`
    package; @mcp.tool() becomes a passthrough, leaving tool fns directly
    callable. Shared by the mcp_kb_server and mcp_ops_server fixtures."""
    import types

    fastmcp = types.ModuleType("mcp.server.fastmcp")

    class _FastMCP:
        def __init__(self, *a, **k):
            pass

        def tool(self, *a, **k):
            return lambda fn: fn  # passthrough — leaves the tool fns directly callable

        def run(self):
            pass

    fastmcp.FastMCP = _FastMCP
    sys.modules.setdefault("mcp", types.ModuleType("mcp"))
    sys.modules.setdefault("mcp.server", types.ModuleType("mcp.server"))
    sys.modules["mcp.server.fastmcp"] = fastmcp


@pytest.fixture(scope="session")
def mcp_kb_server():
    """The `bin/mcp-kb-server` module, FastMCP-stubbed. Used for its pure query
    helper (_build_match)."""
    _stub_fastmcp()
    return _load_cli("mcp-kb-server")


@pytest.fixture(scope="session")
def mcp_ops_server():
    """The `bin/mcp-ops-server` module (ARCH-349 signal memory), FastMCP-stubbed —
    pure helpers (_shape_item, _token, _call) + directly-callable tool fns."""
    _stub_fastmcp()
    return _load_cli("mcp-ops-server")


@pytest.fixture(scope="session")
def mcp_verdict_server():
    """The `bin/mcp-verdict-server` module, FastMCP-stubbed: its `review_post` tool body is
    directly callable (run_verdict holds the refusals and the posting)."""
    _stub_fastmcp()
    return _load_cli("mcp-verdict-server")


@pytest.fixture(scope="session")
def metric_alerts():
    """The `bin/metric-alerts` module — the ARCH-112 threshold-alert evaluator."""
    return _load_cli("metric-alerts")


@pytest.fixture(scope="session")
def run_register_api():
    """The `bin/run-register-api` module — serves the live active-runs register
    for the Library to pull from (2026-08-20 live-status chain direction)."""
    return _load_cli("run-register-api")


@pytest.fixture(scope="session")
def kb_document_api():
    """The `bin/kb-document-api` module (CQ·657) — reads and writes knowledge
    documents for Orient's account over a Unix socket, as the account that
    runs `agentctl`."""
    return _load_cli("kb-document-api")


@pytest.fixture(scope="session")
def agent_cost_report():
    """The `bin/agent-cost-report` module — the ARCH-136 per-model spend report
    that writes the snapshot /spending and /cost-performance read."""
    return _load_cli("agent-cost-report")


@pytest.fixture(scope="session")
def budget_watchdog():
    """The `bin/budget-watchdog` module — for its cap-crossing alert path."""
    return _load_cli("budget-watchdog")


@pytest.fixture(scope="session")
def session_follow_watchdog():
    """The `bin/session-follow-watchdog` module — detects a leaked
    `session-agent state --follow` process by duplicate-per-session, the
    third layer behind PR #392's orphan-loop fix."""
    return _load_cli("session-follow-watchdog")


@pytest.fixture
def runs_root(tmp_path, monkeypatch):
    """Repoint budget + registry at an isolated tmp agent-runs root so tests
    never read or write the real ~/Convivy/agent-runs. Returns the root Path."""
    import budget
    import registry

    root = tmp_path / "agent-runs"
    root.mkdir()
    monkeypatch.setattr(budget, "RUNS_ROOT", root)
    monkeypatch.setattr(registry, "RUNS_ROOT", root)
    monkeypatch.setattr(registry, "ACTIVE_PATH", root / "active.json")
    monkeypatch.setattr(registry, "LOCK_PATH", root / ".active.lock")
    monkeypatch.setattr(registry, "STALE_LOG", root / "stale-runs.jsonl")
    # The limits come from the knowledge repo's policy file, read once per process.
    # Point them at a directory that is not a repository (the fallback 16/4/4) and
    # drop any limits an earlier test cached, so no test reads the machine's policy.
    monkeypatch.setattr(registry, "KNOWLEDGE_REPO", tmp_path / "no-knowledge-repo")
    monkeypatch.setattr(registry, "_LIMITS", None)
    return root


@pytest.fixture(autouse=True)
def pr_crew_state_dir(tmp_path_factory, monkeypatch):
    """Repoint `pr_crew_record.STATE_DIR`/`RUN_CREW_STATE_DIR` at isolated tmp
    directories so no test writes a pr-crew or run-crew attribution record
    under the real `~/.local/state/convivy` (merge-notice plan's S1). Autouse
    because `pr-open`, `kb propose` and every dispatch through `_run_session`
    write one of these records in ordinary test paths, not just a test of
    this module directly, and this harness's own sandbox refuses to write
    under the real account's `~/.local/state` at all.

    `tmp_path_factory.mktemp`, NEVER this test's own `tmp_path`: some
    existing tests assert the EXACT listing of their own `tmp_path`
    (`test_co_rollover_handoff_dir.py`'s own `assert [p.name for p in
    tmp_path.iterdir()] == [...]`), so this isolation directory must live
    OUTSIDE the tree any test inspects as its own."""
    import pr_crew_record
    monkeypatch.setattr(pr_crew_record, "STATE_DIR", tmp_path_factory.mktemp("pr-crews"))
    monkeypatch.setattr(pr_crew_record, "RUN_CREW_STATE_DIR", tmp_path_factory.mktemp("run-crews"))


# --- no test may reach the LIVE ops plane (2026-07-23) -----------------------
#
# THE LEAK THIS CLOSES. `post_bug` gained a SECOND write in ARCH-373 — an issue on
# the ops queue, alongside its Slack post. One pre-ARCH-373 test still mocked only
# Slack, so from that day every agent run executing the suite filed a real issue:
# 148 `[possible bug] something looks off` rows against widget between 2026-07-19 and
# 07-23, one per run (the once_key carries AGENTCTL_RUN_ID, so each run minted a
# fresh one). They outnumbered the real queue 148-to-27, and each looked like a
# plausible report, so the pile never read as a defect.
#
# The point fix was one missing stub. This generalises it: a suite must not reach
# the live plane BY ACCIDENT.
#
# GUARDED BY DESTINATION, NOT BY MODULE. The first version patched `urlopen` on
# `issue_client` and `decision_client` individually, and review found that
# understated by half: `signal_client` writes signals the same way, and
# `bin/mcp-ops-server` is a fourth client that `_load_cli` never registers in
# sys.modules, so no per-module loop can reach it. A banner promising "no test may
# reach the live plane" while covering half the clients is worse than no banner —
# it stops the next person looking.
#
# Every client resolves `urllib.request.urlopen` through the SAME module object at
# call time, so patching it once covers all four, plus any client added later.
# Refusal is keyed on the ops-plane HOST, so a test doing unrelated HTTP is
# unaffected and reaches the real urlopen.
#
# Tests that legitimately exercise a client patch `urlopen` themselves, inside the
# test body and therefore after this fixture, so their patch wins. Tests that
# install a fake client in sys.modules never get here either.
# **THE LIBRARY IS THE ONLY PLANE.** Orient's address is gone from `vault_plane`
# (there is no second plane left to write to), so a test reaching
# 127.0.0.1:8100 would be writing to the real Chart House and the real Archives
# with nothing in the way. Found by `test_vault_plane.py`'s sweep, which is
# what that sweep is for.
#
# The Library's loopback address is written out here as well as read from
# `vault_plane`, and the literal is the point rather than a duplicate: this guard
# has to refuse a test that reaches a live plane WHATEVER the configuration says,
# including through a bug that bypasses `vault_plane` entirely — which is exactly
# the bug class this module's sweep exists to catch. The dynamic entry follows
# configuration; the literal does not.
_OPS_HOSTS = {"127.0.0.1:8100"}
if vault_plane.LIBRARY_BASE_URL:
    _OPS_HOSTS.add(urllib.parse.urlsplit(vault_plane.LIBRARY_BASE_URL).netloc)
_OPS_HOSTS.discard("")


@pytest.fixture(autouse=True)
def _no_live_claude_account(monkeypatch, _no_claude_account_dir):
    """`usage_window.live_account` asks the real `claude-sub` (which reads the
    Keychain) and reads the real ~/.claude.json, and spawn calls it, so every
    spawn test would make an extra `subprocess.run` call. Stub it to an unknown
    account, the pre-CQ·517 behaviour, on any machine, and point both seams at
    nothing behind it. A test of the resolution calls
    `usage_window._resolve_live_account` and sets the seams itself."""
    import usage_window
    missing = _no_claude_account_dir
    monkeypatch.setattr(usage_window, "live_account", lambda: None)
    monkeypatch.setattr(usage_window, "CLAUDE_SUB_CMD", str(missing / "claude-sub"))
    monkeypatch.setattr(usage_window, "CLAUDE_JSON_PATH", missing / ".claude.json")


@pytest.fixture(scope="session")
def _no_claude_account_dir(tmp_path_factory):
    """The directory `_no_live_claude_account` points `CLAUDE_SUB_CMD`/
    `CLAUDE_JSON_PATH` at, built once: neither name inside it is ever created
    by any test (the point of both is that they are missing), so one
    directory is safe to share for the whole session."""
    return tmp_path_factory.mktemp("no-claude-account")


@pytest.fixture(autouse=True)
def _tests_are_not_dispatched_runs(monkeypatch):
    """`agentctl spawn` refuses inside a dispatched run (run_sandbox.inside_dispatched_run).
    A coder runs this suite inside its own run, so the suite's in-process spawn tests would
    all be refused there. The refusal has its own tests, which set the answer themselves.
    run_sandbox's ancestry tests call the original function, captured at import below."""
    import run_sandbox
    monkeypatch.setattr(run_sandbox, "inside_dispatched_run", lambda: False)


@pytest.fixture(autouse=True)
def _no_unpriced_model_alerts(monkeypatch):
    """`cost_from_usage` raises an operating-plane alert for an unpriced model.
    Every test that prices a made-up model would otherwise start a thread and
    write claim files; a test of the alert sets `T._ALERT_RUNNER` itself."""
    import telemetry
    monkeypatch.setattr(telemetry, "_ALERT_RUNNER", lambda fn: None)


@pytest.fixture(autouse=True)
def _no_live_ops_writes(monkeypatch):
    real_urlopen = urllib.request.urlopen
    attempted = []

    def _guarded(req, *a, **k):
        url = getattr(req, "full_url", None) or (req if isinstance(req, str) else "")
        if any(host in str(url) for host in _OPS_HOSTS):
            attempted.append(str(url))
            raise RuntimeError(
                f"a test tried to reach a LIVE vault plane ({url}). Patch urlopen "
                "on the client under test, as tests/test_issue_client.py does, or "
                "install a fake module in sys.modules.")
        return real_urlopen(req, *a, **k)

    monkeypatch.setattr(urllib.request, "urlopen", _guarded)
    yield
    if attempted:
        # Loud even when the caller swallows the error, which the clients do by
        # design — a queue failure must not cost the Slack post. (`post_bug`
        # was the other such caller; deleted 2026-09-11, ADR-0073.)
        pytest.fail(f"live ops-plane call attempted {len(attempted)}x: {attempted}")


# --- no test reaches the Library through pinned_opener() (PR #801) ----------
#
# THE GAP THE GUARD ABOVE HAS. `issue_client.pinned_opener()` builds its OWN
# `OpenerDirector` (a fresh `build_opener(...)`, not the module-level default),
# so a call through it — `.open(req)` — never passes through `urllib.request.
# urlopen`, and `_no_live_ops_writes` above, which patches only `urlopen`,
# cannot see it. `agentctl._library_get` (`default_profile`'s `GET /profiles`
# and `resolve_agent`'s `GET /reference/documents`) and `issue_client.
# get_item_from_default_library`/`post_review_record` all go through this
# opener. On PR #801's CI run (37586286188), ~20 `default_profile` tests
# reached it unfaked: a hosted runner with no real credential turned that into
# a loud `FileNotFoundError`-driven refusal, and a machine WITH the real
# `~/.orient-control/agent-platform-token` would have turned it into a silent
# pass against the real Library instead.
#
# `_guard_pinned_opener` is a plain function (not hidden in the fixture
# closure) so `tests/test_conftest_library_opener_guard.py` can exercise it
# directly, the way `test_conftest_farm_guard.py` exercises `_NoFarmPath`.
#
# SOME CALLERS SWALLOW THE ERROR. `get_item_from_default_library`'s own
# docstring says "Never raises" — it catches bare `Exception` — so a guard
# that only raises inside the patched opener would be absorbed into an
# `"error:RuntimeError"` result and never fail the test. Collecting attempted
# calls and failing at teardown, as `_no_live_ops_writes` does above, catches
# that case too.
#
# Tests that legitimately exercise this opener patch `issue_client.
# pinned_opener` themselves (`tests/test_agentctl.py`'s `library` fixture) or
# point it at a real LOCAL listener on an ephemeral port, never `_OPS_HOSTS`
# (`tests/test_crew_doctor.py`'s `listeners`, `tests/test_issue_client.py`'s).
def _guard_pinned_opener(real_pinned_opener, attempted):
    def guarded_pinned_opener():
        opener = real_pinned_opener()
        real_open = opener.open

        def _guarded_open(req, *a, **k):
            url = getattr(req, "full_url", None) or (req if isinstance(req, str) else "")
            if any(host in str(url) for host in _OPS_HOSTS):
                attempted.append(str(url))
                raise RuntimeError(
                    f"a test tried to reach a LIVE Library through pinned_opener() "
                    f"({url}). Patch issue_client.pinned_opener, as "
                    "tests/test_agentctl.py's `library` fixture does.")
            return real_open(req, *a, **k)

        opener.open = _guarded_open
        return opener
    return guarded_pinned_opener


@pytest.fixture(autouse=True)
def _no_live_pinned_opener_calls(monkeypatch):
    import issue_client
    attempted: list[str] = []
    monkeypatch.setattr(issue_client, "pinned_opener",
                        _guard_pinned_opener(issue_client.pinned_opener, attempted))
    yield
    if attempted:
        pytest.fail(f"live Library call via pinned_opener() attempted "
                    f"{len(attempted)}x: {attempted}")


# --- no test reads the Library's roster (E9·3) -------------------------------
#
# knowledge.py admits a document's `audience` against the Library's roster, read
# from GET /roster on every decision. A validation in any test would therefore reach
# the live Library, and `_no_live_ops_writes` above would fail it. This stubs the
# read with a roster this suite controls, so validation sees the names its fixtures
# use. test_knowledge_roster.py restores the real read to test it.
#
# NOT `knowledge.ALLOWED_AUDIENCE`: that literal is the Builder fresh-install seed
# (the four starter agents plus the people/group markers), the input
# `library/load_crew_registry.py roster` reads once to populate an empty roster
# table. A live installation's roster carries everything registered since through
# `PUT /roster/{name}`, which is what this suite's fixtures were written against —
# decision docs naming `architect`, `overnight-triage`, `deck-reviewer`, and the
# rest. This constant is that stand-in, kept here rather than derived from the seed
# literal, which no longer has them.
_TEST_LIBRARY_ROSTER = frozenset({
    "overnight-orchestrator", "galley-overnight-orchestrator", "knowledge-scribe",
    "kb-sync-verifier", "overnight-triage", "overnight-fix-drain", "overnight-verify",
    "planning-orchestrator", "planner", "architect", "coder", "refactorer", "reviewer",
    "test-writer", "bug-investigator", "bug-fixer", "design-critic", "product-analyst",
    "explainer", "curator", "observability-scribe", "security-reviewer",
    "shadow-reviewer", "security-auditor", "product-manager", "positioning-strategist",
    "commercial-writer", "platform-architect", "platform-planner", "platform-coder",
    "deck-coder", "deck-reviewer", "deck-security-reviewer", "galley-architect",
    "galley-coder", "galley-planner", "galley-reviewer", "galley-security-reviewer",
    "sel-architect", "sel-coder", "sel-design-critic", "sel-planner", "sel-reviewer",
    "sel-security-reviewer", "cart-architect", "cart-coder", "cart-planner",
    "relay-architect", "relay-coder", "relay-planner", "relay-reviewer",
    "relay-security-reviewer", "scout", "editor", "instructional-designer",
    "rhetorician", "wb-reviewer", "orient-coder", "consultant", "team", "contractor",
})


@pytest.fixture(autouse=True)
def _library_roster_is_the_seed(monkeypatch):
    import knowledge
    seed = _TEST_LIBRARY_ROSTER | {knowledge.OPERATOR_MARKER}
    monkeypatch.setattr(knowledge, "_fetch_roster", lambda: seed, raising=False)
    monkeypatch.setattr(knowledge, "_roster_cache", None, raising=False)


# --- the `needs_kb` marker (substrate ARCH-436, PR G) ------------------------
#
# THE PROBLEM IT NAMES. Several guards in this suite assert that a constant here
# agrees with the knowledge repo — ALLOWED_PROJECTS against the KB validator,
# AGENTS_DIR against the real roster. CI checks out agent-platform alone, so
# every one of them called `pytest.skip` there. Both readings then agree and
# both are worthless: main is green because the check did not run, and a
# machine WITH the KB fails the same assertions the moment anyone looks. That
# is how PR E2's drift survived until PR F found three more stale copies by
# hand.
#
# THE FIX IS NOT TO MAKE CI CHECK OUT THE KB. That needs a standing credential
# with read access to the whole private knowledge repo, available to every
# workflow run, for a handful of tests. The same structural constraint produced
# `bin/check-cli-contracts` (a cross-repo check that cannot run in CI because CI
# has no sibling checkouts) and it takes the same answer: run it where the
# checkouts are. `bin/check-kb-guards` runs `pytest -m needs_kb` daily on the
# mini and files an issue on breach.
#
# So the marker does two jobs. It centralises the skip, replacing hand-rolled
# `pytest.skip` bodies that each had to re-derive the checkout path. And it makes
# the set ENUMERABLE — `-m needs_kb` is what the scheduled runner selects, so a
# guard added later joins the daily check by carrying the marker, with no second
# place to register it. A registry you must remember to update is the drift shape
# this whole pass is undoing.
#
# KNOWLEDGE_REPO overrides the location, which is how a paired cross-repo change
# is verified from either side before both halves have merged (PR C's reviewer
# used it for exactly that).
def knowledge_repo() -> Path:
    """The knowledge checkout these guards read, honouring KNOWLEDGE_REPO.

    Defaults to `<root>/knowledge`, the checkout the code under test reads, and not
    a literal ~/Convivy/knowledge: on a machine whose root is elsewhere the two
    disagree, and a `needs_kb` guard then neither skips nor finds its files
    (#553 round 3). Imported here so it follows whatever root the run resolves."""
    override = os.environ.get("KNOWLEDGE_REPO")
    if override:
        return Path(override)
    import builder_root  # noqa: PLC0415 - resolved at call time, see above
    return builder_root.root() / "knowledge"


def _dir_listable(path: Path) -> bool:
    """True iff `path` is a directory whose entries can actually be read.

    `Path.is_dir()` alone is not enough (epic E33 slice 2): a dispatched run's
    sandbox denies DATA reads under the real account home — opening a file,
    listing a directory's entries — while leaving METADATA reads (`stat`, and
    so `is_dir()`) open on a path outside the read allowlist. A guard that
    checked only `is_dir()` therefore read a real-but-denied directory as
    PRESENT on a dispatched run's own pytest, then either hit a loud
    `PermissionError` opening a file under it, or, worse, a silently EMPTY
    listing (`Path.glob` swallows a `PermissionError` from the `os.scandir` it
    calls internally) that read as "nothing here" rather than "this could not
    be read" — the wrong-answer-shaped-like-an-empty-one a guard must not hand
    its assertion.

    `os.listdir`, not `Path.glob`, is what this checks with: it is a direct
    data read with no internal swallow, so the one `OSError` it can raise
    (missing, not a directory, or denied) answers False here exactly the way
    an absent directory always has. Shared by `_kb_checkout_listable` (the
    real knowledge checkout) and by any other guard that reads a real,
    un-allowlisted path on purpose (`test_primary_guard.py`'s own agent-
    platform checkout check)."""
    try:
        os.listdir(path)
    except OSError:
        return False
    return True


def _kb_checkout_listable(path: Path) -> bool:
    """`_dir_listable`, named for its one caller: the `needs_kb` skip
    condition's own knowledge-checkout check."""
    return _dir_listable(path)


# --- no test depends on Convivy's own crew entries (CQ-546/CQ-565, platform/decisions/0098) --
#
# THE MOVE THIS COMPLETES. Decision 0098 moved the crew registry out of this
# repo's own config/projects.json; CQ·563 made `projects.py` itself read the
# Library's `GET /registry` by default, and CQ·565 deleted config/projects.json
# outright (the one copy left in this repo, which only ever drifted from the
# other two). This repo carries NO Convivy crew data of its own any more, so a
# test that wants a rich, production-shaped registry reads the FIXTURE below
# — made-up project, product, repo and person names throughout — never a real
# file.
#
# THE OPT-IN IS THE `rich_registry` MARKER (renamed from `real_registry`,
# which stopped being accurate the day config/projects.json stopped existing),
# applied to a test (or a whole module, via `pytestmark`) that needs a bigger,
# more varied registry than the tiny default below — several private crews, a
# `repo_owners` override, every KB posture, aliases, products. A test that
# reads the registry only because it was convenient — most of the suite,
# which already builds its own tiny registry under `tmp_path` and
# monkeypatches `projects.PROJECTS_JSON` itself — needs no marker at all: its
# own later `monkeypatch.setattr(projects, "PROJECTS_JSON", ...)` simply
# overrides the default this fixture sets, the same way `crafted_registry` and
# its many siblings across the suite already override one another.
@pytest.fixture(scope="session")
def _synthetic_projects_registry_path(tmp_path_factory) -> Path:
    """The made-up registry `_default_projects_registry` points every
    non-opted-in test's `projects.PROJECTS_JSON` at: one project, one product,
    one scope, naming nothing a real Convivy crew answers to — except this
    repo's own `bosun`/`agent-platform` row below, minimal and matching
    `tests/fixtures/rich_registry.json`'s real one, because `agent-platform`
    is this suite's own name for itself and countless tests across the suite
    dispatch against it by that literal name. Built once and never written to
    by a test — a test that must edit a registry file builds its own under
    its own `tmp_path`, as the suite already does throughout."""
    d = tmp_path_factory.mktemp("synthetic-projects-registry")
    path = d / "projects.json"
    path.write_text(json.dumps({
        "_meta": {"doc": "synthetic default test registry (CQ-546)"},
        "_products": {"widgets": {"display": "Widgets", "owner": "test-owner"}},
        "_scopes": {"platform": {"display": "Platform"}},
        # Declared through `_kb_legacy` (below) rather than `kb: central`, so a
        # test asserting on this unit's other fields (`kb: local`, no
        # `kb_project`) is unaffected by this row existing — the same shape
        # `projects._validate_kb_project_targets`'s own docstring describes for
        # a `kb: local` unit naming its own repo's slice.
        "widget-crew": {
            "class": "project", "display": "Widget Crew", "owner": "test-owner",
            "home_dir": "<root>/widget-crew", "dirs": [], "crew": "widget-crew",
            "lifecycle": "active", "products": ["widgets"],
            "repos": ["widget-crew"], "aliases": [], "kb": "local",
            "task_text_public": False, "overnight": False,
            "kb_project_by_repo": {
                "widget-crew": {
                    "kb_project": "widget-crew",
                    "reason": "the synthetic default test registry's own project, "
                              "self-mapped so a test naming it as a dispatch target "
                              "resolves a profile with no real registry row (CQ-546).",
                },
            },
        },
        # A synthetic BLACK BOX crew (platform/decisions/0043), naming nothing a
        # real Convivy crew answers to, for any test exercising a private-repo
        # dispatch against the shared default registry rather than a hand-built
        # one of its own.
        "example-private-crew": {
            "class": "project", "display": "Example Private Crew", "owner": "test-owner",
            "home_dir": "<root>/example-private-repo", "dirs": [],
            "crew": "example-private-crew", "lifecycle": "active", "products": [],
            "repos": ["example-private-repo"], "aliases": [], "kb": "local",
            "task_text_public": False, "overnight": False, "private": True,
        },
        # A synthetic crew with a registered `agent_prefix`, naming nothing a real
        # Convivy crew answers to, for a test exercising crew-prefixed dispatch
        # (ARCH-397 Phase 2) against the shared default registry. Two prefixes,
        # the same list shape a crew with a live prefix and a retired one it still
        # has to authenticate old review stamps under uses in config/projects.json.
        "synth-crew": {
            "class": "project", "display": "Synth Crew", "owner": "test-owner",
            "home_dir": "<root>/synth-crew", "dirs": [], "crew": "synth-crew",
            "agent_prefix": ["synthcrew-", "synthpa-"],
            "lifecycle": "active", "products": [],
            "repos": ["synth-crew"], "aliases": [], "kb": "local",
            "task_text_public": False, "overnight": False,
        },
        # NOT synthetic: this repo's own real crew (`tests/fixtures/rich_registry.json`'s
        # `bosun` row), kept minimal. `agent-platform` is a name this suite dispatches
        # against throughout, including outside `test_agentctl.py` (e.g.
        # `test_codex_review_dispatch.py`), not an invented placeholder, so it is
        # registered like any other real repo rather than treated as unregistered
        # (issue_01M69GD4HG7FNCF8C6Q3DS02SP).
        "bosun": {
            "class": "project", "display": "Bosun", "owner": "test-owner",
            "home_dir": "<root>/agent-platform", "dirs": [], "crew": "bosun",
            "lifecycle": "active", "products": [],
            "repos": ["agent-platform"], "aliases": [], "kb": "local",
            "task_text_public": False, "overnight": False,
            # CQ·665: `review_launch.resolve_accounts` reads this to find the
            # entity whose account pair a review of `agent-platform` runs
            # under. One-entity installs carry no `accounts` key at all
            # (platform/decisions/0099 item 7), so `"default"` here pairs
            # with `tests/test_review_launch.py`'s own one-entity
            # `install.json` fixture, which lists only `"default"`.
            "entity": "default",
            # Matches `tests/fixtures/rich_registry.json`'s real `bosun` row
            # (ARCH-099: agent-platform maps to its own KB project), so a
            # test naming `--profile agent-platform/<variant>` against this
            # synthetic default registry resolves the same project the real
            # registry does rather than none (issue_01M74F0SHQTDV6ZWA2XTM8DHDS's
            # project-mismatch refusal, checked via `projects.resolve_project`,
            # would otherwise refuse it here even though it is correct).
            "kb_project_by_repo": {
                "agent-platform": {
                    "kb_project": "agent-platform",
                    "reason": "agent-platform is the substrate platform repo itself.",
                },
            },
        },
        "_kb_legacy": ["widget-crew", "agent-platform"],
    }, indent=2) + "\n")
    return path


def _clear_load_raw_cache(projects) -> None:
    """`projects._load_raw.cache_clear()`, tolerating a test that has replaced
    `_load_raw` itself with a plain stub function (several registry tests do
    this to simulate an unreadable file) — that stub carries no
    `cache_clear`, and at THIS fixture's own teardown the stub is still in
    place: `monkeypatch`'s own revert runs after this fixture's, since this
    fixture depends on it and teardown unwinds in the reverse of setup
    order."""
    clear = getattr(projects._load_raw, "cache_clear", None)
    if clear is not None:
        clear()


@pytest.fixture(autouse=True)
def _default_projects_registry(request, monkeypatch, _synthetic_projects_registry_path):
    """Repoint `projects.PROJECTS_JSON` at the small synthetic registry above
    for every test, except one marked `rich_registry` — see the block comment
    just above. `_load_raw` is a bare `functools.lru_cache` with no argument
    to key on, so it is cleared on both ends: on entry, so this test does not
    inherit whatever the previous test's registry parsed to, and on exit, so
    the next test — whether it opts in or not — starts without this test's
    answer cached either. `_load_raw_live`'s own Library-mode cache
    (`_live_library_cache`, CQ·563) is keyed on a clock rather than a file
    path, so it is reset the same way: a test that sets `PROJECTS_JSON` to
    `None` to exercise that branch must not inherit a prior such test's
    cached document, within the 60s window, across the suite.
    `REGISTRY_TOKEN_PATH_OVERRIDE` (CQ·665 follow-up) is reset the same way
    for a different reason: `review_launch.main` sets it with a plain
    assignment, not through `monkeypatch`, every time a test calls it — left
    alone, that assignment would outlive the test that made it and leak into
    whichever test runs next."""
    import projects

    if request.node.get_closest_marker("rich_registry") is None:
        monkeypatch.setattr(projects, "PROJECTS_JSON", _synthetic_projects_registry_path)
    else:
        monkeypatch.setattr(projects, "PROJECTS_JSON", _RICH_REGISTRY_PATH)
    _clear_load_raw_cache(projects)
    projects._live_library_cache = None
    projects.REGISTRY_TOKEN_PATH_OVERRIDE = None
    yield
    _clear_load_raw_cache(projects)
    projects._live_library_cache = None
    projects.REGISTRY_TOKEN_PATH_OVERRIDE = None


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "needs_kb: asserts agreement with the knowledge repo; skipped where no "
        "checkout exists (CI). Run daily by bin/check-kb-guards.")
    config.addinivalue_line(
        "markers",
        "rich_registry: this test needs a bigger, production-shaped registry "
        "than _synthetic_projects_registry_path's one project — "
        "_default_projects_registry points it at tests/fixtures/rich_registry.json "
        "instead (renamed from real_registry, CQ-546/CQ-565, platform/decisions/0098: "
        "this repo's own config/projects.json, the thing that marker used to name, "
        "is gone).")


def pytest_runtest_setup(item):
    if item.get_closest_marker("needs_kb") and not _kb_checkout_listable(knowledge_repo() / "projects"):
        pytest.skip(
            f"no knowledge checkout at {knowledge_repo()}; this guard runs where "
            f"the KB is (bin/check-kb-guards), not in CI")


# --- the plane every client test runs against -----------------------------------
#
# PIN IT, so no test depends on the DEPLOYED default. `vault_plane.VAULTS_ON_LIBRARY`
# is read from the environment at import; the Library is the only plane there is now
# (Orient's opt-out raises rather than selecting a second one), and
# `vault_plane.translate` always rewrites a path to the Library's shape, regardless
# of this attribute. Roughly three dozen assertions across `test_ops_mcp.py`,
# `test_issue_client.py`, `test_signal_client.py` and `test_decision_client.py` spell
# out a literal URL in that translated shape — they are testing what each client
# SENDS, and the plane is incidental to that.
#
# Pinning here, rather than leaving every test to the process's own import-time
# value, means a future test run under a stray `VAULTS_ON_LIBRARY` in the
# environment still sees the one real value. `test_vault_plane.py`'s own
# `on_library` fixture sets the same attribute per test and runs after this one, so
# that file keeps deciding its own plane.
# --- no test may reach the LIVE knowledge index (issue_01M2C0K5C228VGJRV04THX67Q4) ---
#
# THE INCIDENT. `lib/knowledge/indexer.py` binds `DB` (from `KB_INDEX_DB`, default
# `~/.knowledge-index/index.db`) and `PROJECTS` once at import. `full_scan_and_
# reconcile()` treats any file missing from `PROJECTS` as deleted and drops its row
# from whatever `DB` still is. On 2026-09-12 a suite run had `builder_root.CONFIG`
# pointed at a missing file, which resolved `PROJECTS` to a directory that does not
# exist; `test_indexer_root_marker.py`'s `machine` fixture patched `KNOWLEDGE` but
# not `DB`, so the reconcile deleted every row from the real, live index and broke
# every roster dispatch on the machine for six minutes.
#
# GUARDED BY DEFAULT, autouse, so a test that forgets to repoint `indexer.DB` still
# gets an empty, schema-initialized, per-test file rather than the real index. A
# test that wants its own database (`test_kb_sync.py`'s `corpus`/`kb_repos`
# fixtures) repoints `indexer.DB` again after this runs, in its own fixture body —
# that later `monkeypatch.setattr` simply wins, teardown restores this one's value
# first regardless.
#
# Uses `tmp_path_factory`, not the test's own `tmp_path`: several tests (the
# `cache` fixture in `test_co_working_on.py`) repurpose `tmp_path` as a directory
# they assert is exactly empty, and a file dropped into it by this fixture broke
# four of them the first time this landed.
@pytest.fixture(autouse=True)
def _isolate_knowledge_index_db(monkeypatch, tmp_path_factory, _knowledge_index_db_template):
    import shutil

    import indexer

    db = tmp_path_factory.mktemp("isolated-index") / "index.db"
    shutil.copy2(_knowledge_index_db_template, db)
    monkeypatch.setattr(indexer, "DB", db)
    return db


@pytest.fixture(scope="session")
def _knowledge_index_db_template(tmp_path_factory):
    """`indexer.ensure_db()`'s own output — schema file read, WAL pragma, migrate,
    `executescript`, the FTS-leak check's two COUNT queries — applied ONCE for the
    whole session, rather than by every one of this suite's 11000+ tests. The
    result is the same deterministic bytes every time (no row, no timestamp, no
    random ID): `_migrate` only adds a column when `docs` already exists, which a
    freshly created database never does, and the schema file itself is
    `CREATE ... IF NOT EXISTS` throughout. `_isolate_knowledge_index_db` copies
    this file rather than re-deriving it per test."""
    import indexer

    template = tmp_path_factory.mktemp("index-template") / "index.db"
    real_db = indexer.DB
    indexer.DB = template
    try:
        indexer.ensure_db()
    finally:
        indexer.DB = real_db
    return template


@pytest.fixture(autouse=True)
def _pin_the_plane(monkeypatch):
    monkeypatch.setattr(vault_plane, "VAULTS_ON_LIBRARY", True)


@pytest.fixture(autouse=True)
def _policy_client_live_empty(monkeypatch):
    """Every dispatch asks the Library for its tool policy, and a dispatch the Library does not
    answer is refused. So the suite's default answer is a live record with no classes and no
    operator denials: tests about other things run as they did, and a test about policy stubs
    `policy_client.resolve` itself, with a live answer or an unanswered one.
    """
    try:
        import policy_client
    except Exception:                       # module not importable in some envs
        return
    def _no_policy(*a, **k):
        return {"agent": None, "crew": None, "model": None, "explicit": {},
                "exfiltration_builtins": [], "connector_servers": [],
                "default": "allow", "version": 0, "extra_read_dirs": []}
    monkeypatch.setattr(policy_client, "resolve", _no_policy)

    # The per-dispatch memo is PROCESS-scoped, so without clearing it one test's
    # answer leaks into the next and a later test reads a cached verdict instead
    # of exercising its own stub — a test passing for the previous test's reason.
    # Found by ATTRIBUTE rather than by path: `_load_cli` registers the module
    # under a name derived from the filename and its `__file__` need not match a
    # path this fixture reconstructs. Matching on the attribute cannot miss the
    # module the tests actually hold, which a path comparison did — the two
    # tests that then failed passed in isolation and failed in a full run, which
    # is the signature of exactly this.
    import sys as _sys
    for mod in list(_sys.modules.values()):
        memo = getattr(mod, "_LIBRARY_DENIALS_MEMO", None)
        if isinstance(memo, dict):
            memo.clear()
        extra_dirs_memo = getattr(mod, "_LIBRARY_EXTRA_READ_DIRS_MEMO", None)
        if isinstance(extra_dirs_memo, dict):
            extra_dirs_memo.clear()


# --- no test writes under the REAL tool-session scratch root (CQ·138 round 6) ---
#
# `run_sandbox.create_tool_session_scratch_dir` creates one dispatch's scratch
# directory under `tool_session_scratch_root(home)`, read through `RS.passwd_home()`
# — the real account home, by design (that function cannot be redirected by $HOME
# the way `Path.home()` can; see its own docstring). A test that drives
# `_run_session`/`_spawn_claude` for real without stubbing `create_tool_session_
# scratch_dir` therefore creates, and never removes, a real directory under THIS
# machine's own `~/.local/state/agent-platform/tool-sessions` (reviewer, PR #879,
# comment 6166526636: found live in `tests/test_spawn_sandbox.py`'s 11 call sites
# and one test in `tests/test_codex_review_dispatch.py`).
#
# `_tool_session_scratch_dir_off_the_real_account_home`, below, is the fix a test
# file applies: `tests/test_agentctl.py` and `tests/test_spawn_sandbox.py` apply it
# to every test in the file via a module-wide `pytestmark`; the one real-dispatch
# test each in `tests/test_codex_review_dispatch.py` and `tests/
# test_strict_mcp_config_live.py` apply it directly with `pytest.mark.usefixtures(
# ...)`.
#
# `_no_directory_appears_under_the_real_tool_session_scratch_root`, below that, is
# the backstop for the WHOLE suite, not only the files named above: it records what
# the real root already holds before this session runs, and fails if anything new
# appears after it, whichever test created it — including one added later that
# forgets to apply the fixture above. It only ever lists the root (`Path.iterdir`);
# it never opens, renames or removes anything under it, this machine's own account
# included.
@pytest.fixture
def _tool_session_scratch_dir_off_the_real_account_home(agentctl, tmp_path_factory, monkeypatch):
    """CQ·138: a real (non-dry-run) dispatch creates its own tool-session scratch
    directory under the account's REAL home (`run_sandbox.tool_session_scratch_root`)
    rather than the shared system temp root — `passwd_home()`, unlike `Path.home()`,
    cannot be redirected by an environment variable, by design (see that function's
    own docstring for why a real dispatch needs it to stay that way). Left unstubbed,
    a test driving `_run_session`/`_spawn_claude` for real would create (and never
    remove) a real directory under THIS machine's own `~/.local/state/agent-platform/
    tool-sessions` — which this test harness's own sandbox refuses to write to at
    all, and which `_no_directory_appears_under_the_real_tool_session_scratch_root`,
    below, fails the whole session over. Defaults to a fresh tmp directory for every
    test that applies it; a test that stubs `create_tool_session_scratch_dir` itself,
    later in its own body, wins over this default.

    ALSO REDIRECTS `create_review_draft_dir` (platform/specs/reviewers-run-under-
    their-allow-list), the identical hazard one layer over: a real dispatch of
    `reviewer`/`security-reviewer` — the default agent every `tests/test_spawn_
    sandbox.py` call drives — now also creates a directory under THIS machine's
    own `~/.local/state/agent-platform/review-drafts`, keyed on the worktree's
    name, before this run's claude ever starts. Same fix, same shape: one fake
    home for the whole test, and `_no_directory_appears_under_the_real_review_
    draft_root` below is this one's own backstop."""
    real_create = agentctl.RS.create_tool_session_scratch_dir
    real_create_draft = agentctl.RS.create_review_draft_dir
    fake_home = tmp_path_factory.mktemp("tool-session-home")
    monkeypatch.setattr(agentctl.RS, "create_tool_session_scratch_dir",
                        lambda home=None: real_create(fake_home))
    monkeypatch.setattr(agentctl.RS, "create_review_draft_dir",
                        lambda home=None, worktree=None: real_create_draft(fake_home, worktree))


def _listing_or_unobservable(root: Path, which: str) -> "set[Path] | None":
    """The entries directly under `root`, or None when `root` EXISTS but this
    process cannot LIST it — a PermissionError, not a missing directory. A
    dispatched run's own sandbox denies the real account home wholesale (epic
    E33 slice 2), and both backstops below sit under it, so a test session
    running inside such a sandbox cannot list either root at all. In that
    case this process could not have written under `root` either, so the
    backstop has nothing to catch: one warning names `which` and the caller
    skips its before/after comparison entirely rather than failing on a
    PermissionError the backstop was never meant to catch."""
    if not root.is_dir():
        return set()
    try:
        return set(root.iterdir())
    except PermissionError as exc:
        warnings.warn(
            f"{which} ({root}) cannot be listed from this process ({exc}); "
            "skipping its before/after comparison for this test session.")
        return None


def _assert_no_new_entries(root: Path, which: str, before: "set[Path] | None") -> None:
    """The backstop's own assertion, shared by both fixtures below: fails if an
    entry under `root` was not in `before`. A no-op when `before` is None —
    `_listing_or_unobservable` already warned that `root` cannot be listed, and
    a process that cannot list a root cannot have written under it either."""
    if before is None:
        return
    after = _listing_or_unobservable(root, which)
    if after is None:
        return
    new = after - before
    assert not new, (
        f"{len(new)} new entry(ies) appeared under {which} ({root}) during "
        f"this test session: {sorted(p.name for p in new)}. A test drove real "
        "dispatch code without stubbing it onto a temporary home — apply "
        "_tool_session_scratch_dir_off_the_real_account_home.")


@pytest.fixture(scope="session", autouse=True)
def _no_directory_appears_under_the_real_tool_session_scratch_root():
    """The backstop described above the fixture this depends on: records what
    `run_sandbox.tool_session_scratch_root(run_sandbox.passwd_home())` already holds
    before this session runs, and fails if a NEW entry appears there after it,
    whichever test created it — not only the files `_tool_session_scratch_dir_off_
    the_real_account_home` is applied to today. Only ever lists the root
    (`Path.iterdir`); never opens, renames or removes anything under it."""
    root = run_sandbox.tool_session_scratch_root(run_sandbox.passwd_home())
    before = _listing_or_unobservable(root, "the real tool-session scratch root")
    yield
    _assert_no_new_entries(root, "the real tool-session scratch root", before)


@pytest.fixture(scope="session", autouse=True)
def _no_directory_appears_under_the_real_review_draft_root():
    """platform/specs/reviewers-run-under-their-allow-list: the same backstop as
    `_no_directory_appears_under_the_real_tool_session_scratch_root`, for
    `run_sandbox.REVIEW_DRAFT_RELDIR` under the real account home. Only ever
    lists the root; never opens, renames or removes anything under it."""
    root = run_sandbox.passwd_home() / run_sandbox.REVIEW_DRAFT_RELDIR
    before = _listing_or_unobservable(root, "the real review-draft root")
    yield
    _assert_no_new_entries(root, "the real review-draft root", before)


# --- no test writes under the REAL ledger-refusal-marker root (round 2, PR
# #1021 round 1 finding) ------------------------------------------------------
#
# `ledger.write_refusal_marker`/`_read_refused_marker_usd` resolve `home`
# through `run_sandbox.passwd_home()` when not given explicitly — the real
# account home, by design, same as `tool_session_scratch_root` above. A test
# that drives `agentctl._post_live_ledger_delta`, `ledger.post_run_ledger_
# entry` or `model-scorecard`'s `report_to_ledger` for real, without
# redirecting this, creates (or reads) a real file under THIS machine's own
# `~/.local/state/agent-platform/ledger-refusals`.
@pytest.fixture
def _ledger_refusal_marker_off_the_real_account_home(tmp_path_factory, monkeypatch):
    """Redirects `run_sandbox.passwd_home()` — the one function `ledger.py`'s
    refusal-marker read/write resolves `home` through by default — to a
    fresh tmp directory for the life of one test. `run_sandbox` is a single
    cached module (`ledger.RS` and `agentctl.RS` are the same object), so
    this redirects every consumer regardless of which alias imported it;
    `_no_directory_appears_under_the_real_ledger_refusal_root`, below, is
    the session-wide backstop for a test that forgets to apply this."""
    fake_home = tmp_path_factory.mktemp("ledger-refusal-home")
    monkeypatch.setattr(run_sandbox, "passwd_home", lambda: fake_home)


@pytest.fixture(scope="session", autouse=True)
def _no_directory_appears_under_the_real_ledger_refusal_root():
    """The backstop described above the fixture this depends on: records
    what `run_sandbox.passwd_home() / ledger.REFUSAL_MARKER_RELDIR` already
    holds before this session runs, and fails if a NEW entry appears there
    after it. Only ever lists the root; never opens, renames or removes
    anything under it. Uses `_listing_or_unobservable`/`_assert_no_new_entries`
    for the same reason as the review-draft backstop above: a dispatched
    run's own sandbox denies the real account home wholesale (epic E33
    slice 2), and this root sits under it too."""
    root = run_sandbox.passwd_home() / ledger.REFUSAL_MARKER_RELDIR
    before = _listing_or_unobservable(root, "the real ledger-refusal root")
    yield
    _assert_no_new_entries(root, "the real ledger-refusal root", before)


# --- no test writes under the REAL Shipwright-mirror root -------------------
#
# `publish_scan.shipwright_mirror_dir` resolves through `Path.home()` (the same seam
# `private_names_file`/`machine_names_file` already use), so a test that drives
# `_fetch_shipwright_main`/`_export_shipwright_tree` for real, without redirecting
# it, creates (and never removes) a real bare repository under THIS machine's own
# `~/.local/state/agent-platform/shipwright-mirror`. Same fix, same shape as the
# tool-session/review-draft/ledger-refusal trio above.
@pytest.fixture
def _shipwright_mirror_off_the_real_account_home(tmp_path_factory, monkeypatch):
    """Redirects `Path.home()` to a fresh tmp directory for the life of one test, so
    `publish_scan.shipwright_mirror_dir()` never resolves under the real account
    home. `_no_directory_appears_under_the_real_shipwright_mirror_root`, below, is
    the session-wide backstop for a test that forgets to apply this."""
    fake_home = tmp_path_factory.mktemp("shipwright-mirror-home")
    monkeypatch.setattr(Path, "home", lambda: fake_home)


@pytest.fixture(scope="session", autouse=True)
def _no_directory_appears_under_the_real_shipwright_mirror_root():
    """The backstop described above the fixture this depends on: records what
    `publish_scan.shipwright_mirror_dir()` already holds before this session runs,
    and fails if a NEW entry appears there after it. Only ever lists the root;
    never opens, renames or removes anything under it."""
    root = publish_scan.shipwright_mirror_dir()
    before = _listing_or_unobservable(root, "the real Shipwright-mirror root")
    yield
    _assert_no_new_entries(root, "the real Shipwright-mirror root", before)
