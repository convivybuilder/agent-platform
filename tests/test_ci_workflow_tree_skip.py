"""Structural checks on the tree-equality push skip in `.github/workflows/ci.yml`
(issue_01M36FKG4QJQ2SPQSW0VDY0A66).

WHY THIS EXISTS AS A YAML-STRUCTURE TEST RATHER THAN A LIVE-CI TEST. Nothing in
this repo can execute a GitHub Actions run, so these assertions pin the parts of
the skip that a live run cannot exercise locally: that the skip is wired at
step level (never job level — the workflow's own comment records that a
job-level `if:` reports the job SKIPPED and fails `agentctl review-status`'s
skipped-check rule, `_skipped_checks` in bin/agentctl), that the `bash` job also
swaps its runner (skipping only the steps still boots a macOS runner and bills
its ~10x-weighted one-minute minimum), and that the decision step is built to
fail open — default to NOT skipping, flip to skipping only after a positive
match. A parse-level check cannot prove the API calls resolve correctly at
runtime; it proves the shape that determines whether a real API failure fails
open or closed, and whether `review-status` reads a false SKIPPED.
"""

from __future__ import annotations

import json
import pathlib
import re

import yaml

REPO = pathlib.Path(__file__).resolve().parent.parent
CI_YML = REPO / ".github" / "workflows" / "ci.yml"

# The bash job's steps share this condition: it is what makes `runs-on`
# pick the CI VM (or the host, on rollback) rather than the Linux fallback.
VM_BRANCH_CONDITION = (
    "(github.event_name != 'pull_request' || needs.changes.outputs.code == 'true') "
    "&& needs.changes.outputs.tree_skip != 'true'"
)


def _load() -> dict:
    return yaml.safe_load(CI_YML.read_text())


def _norm_if(value) -> str:
    return " ".join(str(value).split())


def test_changes_job_exposes_a_tree_skip_output():
    doc = _load()
    outputs = doc["jobs"]["changes"]["outputs"]
    assert "tree_skip" in outputs


def test_decision_step_only_runs_on_push():
    doc = _load()
    steps = doc["jobs"]["changes"]["steps"]
    decision = next((s for s in steps if s.get("id") == "tree_skip"), None)
    assert decision is not None, "no step with id: tree_skip in the changes job"
    assert decision.get("if") == "github.event_name == 'push'", (
        "the tree-equality decision must be scoped to push events; deciding it "
        "on a pull_request run would apply a merge-commit optimization to a "
        "PR's own head check, which is never a merge commit"
    )


def test_decision_step_invokes_the_unit_tested_script():
    """The decision (including the fail-open default and the exclusion of a
    PR head's `skipped` draft-stage check-run) lives in
    scripts/ci/ci-tree-skip-decide, unit-tested in
    tests/test_ci_tree_skip_decide.py — not as inline shell here. This step
    should be thin I/O glue: it invokes that script and nothing more."""
    doc = _load()
    steps = doc["jobs"]["changes"]["steps"]
    decision = next((s for s in steps if s.get("id") == "tree_skip"), None)
    assert decision is not None, "no step with id: tree_skip in the changes job"
    assert "ci-tree-skip-decide" in decision.get("run", "")


def test_bash_python_and_swift_test_steps_gate_on_tree_skip_not_the_job():
    """The skip must live on the steps, never the job.

    A job-level `if:` that evaluates false reports the job SKIPPED, and
    `agentctl review-status`'s `_skipped_checks` fails any READY PR carrying a
    skipped required check — it cannot distinguish "skipped because the tree
    already passed" from "skipped because the suite never ran". `bash`,
    `python` and `swift` already carry an unrelated, pre-existing job-level
    `if:` for the ARCH-364 draft gate; the job-level half of this assertion
    is narrower than "no job-level if:" — it only forbids one that mentions
    tree_skip.

    Both halves are asserted together (rather than as two separate tests) so
    an implementation that wired the skip at job level instead of step level
    — wrong, but a way this could have been built — fails this one test on
    both counts, and so that this test, unlike a job-level-absence check
    alone, actually fails against origin/main: before this change there is no
    tree_skip anywhere, so the step-gating half below is what fails there.
    """
    doc = _load()
    expected_step_name_fragments = {
        "bash": ["bash lint", "bash tests"],
        "python": ["pytest"],
        "swift": ["swift test"],
    }
    for job_name, fragments in expected_step_name_fragments.items():
        job_if = str(doc["jobs"][job_name].get("if", ""))
        assert "tree_skip" not in job_if, (
            f"{job_name} job's job-level `if:` references tree_skip; the "
            "skip must be wired on the steps, not the job"
        )
        steps = doc["jobs"][job_name]["steps"]
        for fragment in fragments:
            matches = [s for s in steps
                       if fragment in str(s.get("name", "")).lower()]
            assert matches, f"no step named like {fragment!r} in the {job_name} job"
            for step in matches:
                assert "tree_skip" in str(step.get("if", "")), (
                    f"{job_name} job's {step.get('name')!r} step does not gate "
                    "on needs.changes.outputs.tree_skip"
                )


def test_bash_job_runner_swaps_to_linux_on_tree_skip():
    """Step-level gating alone is not enough for the bash job: a docs-only PR
    whose steps all skip still bills a macOS runner's ~10x-weighted one-minute
    minimum just to check out and stop (the job's own comment on this file
    explains the pre-existing docs-only case). Confirm the tree-equality skip
    reuses that same runner-swap mechanism rather than only gating the steps.
    """
    doc = _load()
    runs_on = str(doc["jobs"]["bash"]["runs-on"])
    assert "tree_skip" in runs_on


def test_bash_job_empties_its_workspace_before_checkout():
    """The host runner this job used to run on persisted its work directory
    between jobs (the checkout step's own `persist-credentials: false`
    comment explains why that mattered there). A run cancelled on
    2026-11-10 left entries there whose names are test failure output, with
    paths longer than actions/checkout's own delete or `git clean -ffdx`
    can remove, so checkout failed with ENAMETOOLONG on every later run.
    The workspace-clearing step must come before the checkout step, with no
    `uses:` (so it needs nothing from a repository that is not checked out
    yet); the host check ("CI VM must not reach its host") precedes it as
    the job's actual first step.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    checkout = next((i for i, s in enumerate(steps)
                      if str(s.get("uses", "")).startswith("actions/checkout@")), None)
    assert checkout is not None, "bash job has no actions/checkout step"
    clear = [i for i, s in enumerate(steps)
             if "GITHUB_WORKSPACE" in str(s.get("run", "")) and "-delete" in str(s.get("run", ""))]
    assert clear, "bash job has no step clearing GITHUB_WORKSPACE with find -delete"
    assert clear[0] < checkout, (
        "the workspace-clearing step must precede the checkout step"
    )
    assert "uses" not in steps[clear[0]], (
        "the workspace-clearing step must need nothing from the repository"
    )


def test_linux_jobs_run_on_the_ci1_scale_set():
    """`changes`, `lint` and `python` run on the self-hosted `convivy-linux`
    scale set (platform/runbooks/standing-up-the-linux-ci-box, step 10). GARM
    gives that scale set no label list, so the value must be exactly the scale
    set's name. The bash job's Linux fallback uses the same name, and its
    macOS branch runs in the self-hosted CI VM slots on the Mac Studio
    (the knowledge runbook on running macOS CI in VMs, step 8), requested by that
    runner group's exact three labels — `self-hosted`, `macOS`,
    `convivy-macos` — rather than GitHub's hosted `macos-latest`.

    Parses the macOS branch's own JSON-text literal (rather than
    substring-matching the whole `runs-on` expression) so that the retired
    single-label runner `convivy-macos-bash` — whose name contains
    `convivy-macos` as a substring — cannot satisfy the "exactly these three
    labels" assertion.
    """
    doc = _load()
    for job_name in ("changes", "lint", "python"):
        assert doc["jobs"][job_name]["runs-on"] == "convivy-linux", job_name
    bash_runs_on = str(doc["jobs"]["bash"]["runs-on"])
    assert "convivy-linux" in bash_runs_on

    match = re.search(r"\|\|\s*'(\[[^']*\])'\s*\)", bash_runs_on)
    assert match, f"could not find the macOS branch's JSON-text literal in {bash_runs_on!r}"
    macos_labels = json.loads(match.group(1))
    assert set(macos_labels) == {"self-hosted", "macOS", "convivy-macos"}

    assert "convivy-macos-bash" not in bash_runs_on
    assert "macos-latest" not in bash_runs_on
    assert "ubuntu-latest" not in bash_runs_on


def test_bash_job_first_step_checks_the_vm_cannot_reach_its_host():
    """The CI VM's clone is deleted when the job ends, so pull-request code
    here must not be able to reach the host it ran on. This step must be
    first in the job — nothing but the PR merge decision otherwise stops a
    later edit to this workflow from moving or deleting it ahead of itself
    (the knowledge runbook on running macOS CI in VMs, "Make it self-verifying").

    Its `if:` is pinned exactly: the shared VM-branch condition plus a
    clause requiring the runner's name to start with `ci-` (the VM job
    loop's own naming, ci/macos-vm/convivy-ci-job-loop `_clone_name`), so
    that the rollback named in the runbook — setting `runs-on`'s macOS
    branch back to the host runner `convivy-macos-bash` as its one edit —
    does not also run this check on the host, where it would always fail.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    assert steps, "bash job has no steps"
    assert steps[0].get("name") == "CI VM must not reach its host", (
        f"the bash job's first step must be the host-isolation check, got {steps[0].get('name')!r}"
    )
    expected = f"{VM_BRANCH_CONDITION} && startsWith(runner.name, 'ci-')"
    assert _norm_if(steps[0].get("if", "")) == _norm_if(expected), (
        f"the host-isolation check's `if:` must be exactly {expected!r}, "
        f"got {steps[0].get('if')!r}"
    )


def test_bash_job_last_step_records_vm_memory():
    """The runbook's first VM run measures memory from inside the job, and
    every run after it does too, from the job's last step so a failed step
    upstream still leaves a reading (`always()`). Its `if:` is pinned
    exactly: `always()` plus the same VM-branch-and-runner-name condition
    as the host check, since that is exactly when `runs-on` picks the VM.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    assert steps, "bash job has no steps"
    assert steps[-1].get("name") == "VM memory at job end", (
        f"the bash job's last step must be the memory step, got {steps[-1].get('name')!r}"
    )
    expected = f"always() && {VM_BRANCH_CONDITION} && startsWith(runner.name, 'ci-')"
    assert _norm_if(steps[-1].get("if", "")) == _norm_if(expected), (
        f"the memory step's `if:` must be exactly {expected!r}, "
        f"got {steps[-1].get('if')!r}"
    )


def test_bash_job_restores_the_runner_isolation_probe_gated_on_runner_name():
    """scripts/ci/runner-isolation-probe.sh (CQ-417) checks that the host
    runner account ap-runner cannot reach the operator's data. It cannot
    pass in the VM, which has no operator home, so it is gated on the
    runner's name NOT starting with `ci-` — the inverse of the host
    check's and memory step's clause — rather than removed: that gate is
    what makes the rollback (`runs-on`'s macOS branch back to
    "convivy-macos-bash") restore the probe with no other edit.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    probe = next(
        (s for s in steps if s.get("run") == "/bin/bash scripts/ci/runner-isolation-probe.sh"),
        None,
    )
    assert probe is not None, (
        "bash job has no step running scripts/ci/runner-isolation-probe.sh"
    )
    assert probe.get("env", {}).get("OPERATOR_HOME") == "${{ vars.OPERATOR_HOME }}", (
        "the runner isolation probe step must set OPERATOR_HOME from vars.OPERATOR_HOME"
    )
    expected = f"{VM_BRANCH_CONDITION} && !startsWith(runner.name, 'ci-')"
    assert _norm_if(probe.get("if", "")) == _norm_if(expected), (
        f"the runner isolation probe step's `if:` must be exactly {expected!r}, "
        f"got {probe.get('if')!r}"
    )


def test_python_job_sets_up_node_before_pytest():
    """The `convivy-linux` image has no `node`, and tests/test_session_view.py's
    `@needs_node` tests skip silently without one. The `python` job must install
    Node through `actions/setup-node` before pytest runs, so those tests execute
    on ci1 as they do on GitHub's hosted image.
    """
    doc = _load()
    steps = doc["jobs"]["python"]["steps"]
    setup_node = [i for i, s in enumerate(steps)
                  if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert setup_node, "python job has no actions/setup-node step"
    pytest_steps = [i for i, s in enumerate(steps)
                    if "pytest" in str(s.get("name", "")).lower()]
    assert pytest_steps, "python job has no pytest step"
    assert setup_node[0] < pytest_steps[0], (
        "actions/setup-node must run before the pytest step"
    )
    assert str(steps[setup_node[0]]["with"]["node-version"]) == "22"


def test_python_job_links_setup_node_npx_onto_the_fixed_list():
    """setup-node's npx sits in the runner tool cache, which safe_path's fixed
    system list does not reach. Without a link at /usr/local/bin/npx, the two
    npx resolution tests skip on the `convivy-linux` runner. The link step must
    run after setup-node and before pytest.
    """
    doc = _load()
    steps = doc["jobs"]["python"]["steps"]
    setup_node = [i for i, s in enumerate(steps)
                  if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert setup_node, "python job has no actions/setup-node step"
    link = [i for i, s in enumerate(steps)
            if "/usr/local/bin/npx" in str(s.get("run", ""))]
    assert link, "python job has no step linking npx into /usr/local/bin"
    pytest_steps = [i for i, s in enumerate(steps)
                    if "pytest" in str(s.get("name", "")).lower()]
    assert pytest_steps, "python job has no pytest step"
    assert setup_node[0] < link[0] < pytest_steps[0], (
        "the npx link must run after actions/setup-node and before pytest"
    )


def test_concurrency_cancels_pull_request_but_not_push():
    """A push run's check-runs are read after the run ends — a release pin
    names one merge commit's sha — so cancelling an in-progress push run
    leaves nothing a later commit's run can stand in for (2026-11-07, merge
    commit 873b2a237). A pull-request run's result is never read once a
    newer commit supersedes it, so cancelling it in favor of the newer
    commit's run is still correct. Must fail against origin/main, where
    `cancel-in-progress: true` applies to both event types unconditionally.
    """
    doc = _load()
    cancel = str(doc["concurrency"]["cancel-in-progress"])
    assert cancel == "${{ github.event_name == 'pull_request' }}", (
        "cancel-in-progress must be exactly this expression — not inverted "
        f"(!=) and not unconditional — got {cancel!r}"
    )


def test_concurrency_group_keys_a_push_by_its_own_commit():
    """GitHub holds only one pending run per concurrency group: a third run
    queued into a ref-keyed push group would cancel the second run's still-
    pending slot even with cancel-in-progress: false, losing a middle
    commit's run to a burst of merges. Keying push by `github.sha` gives
    every push its own group, so no push run ever shares a group with
    another push run. Must fail against origin/main, where the group key is
    `github.head_ref || github.ref` with no `github.sha` branch at all.
    """
    doc = _load()
    group = str(doc["concurrency"]["group"])
    assert group == (
        "ci-${{ github.event_name }}-${{ (github.event_name == 'push' && "
        "github.sha) || github.head_ref || github.ref }}"
    ), (
        "the concurrency group key must key a push by its own github.sha — "
        f"not a pull_request — got {group!r}"
    )


def test_bash_job_installs_python_3_11_in_the_vm_before_bash_tests():
    """The CI VM's base image has no python3.11; test_reviewer_lock.sh and
    test_requirements_lock.sh build real venvs with it, so six bash test
    files failed on the VM's first run (runner ci-1-1794507381, job
    131798473032) while passing on the host runner, which has Homebrew's
    python3.11. The fix installs it in a step, gated to VM runners only —
    pinned to a commit SHA, never a tag — rather than baking it into the image,
    so a rollback to the host runner (`runs-on`'s macOS branch set back to the
    host) leaves the host's own python3.11 untouched.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    checkout = next((i for i, s in enumerate(steps)
                      if str(s.get("uses", "")).startswith("actions/checkout@")), None)
    assert checkout is not None, "bash job has no actions/checkout step"
    bash_tests = next((i for i, s in enumerate(steps)
                        if "bash tests" in str(s.get("name", "")).lower()), None)
    assert bash_tests is not None, "no step named like 'bash tests' in the bash job"

    setup_python = [i for i, s in enumerate(steps)
                     if str(s.get("uses", "")).startswith("actions/setup-python@")]
    assert setup_python, "bash job has no actions/setup-python step"
    idx = setup_python[0]
    uses = str(steps[idx]["uses"])
    match = re.search(r"^actions/setup-python@([0-9a-f]{40})$", uses)
    assert match, (
        "the bash job's actions/setup-python step must pin a 40-hex-character "
        f"commit SHA, not a tag — got {uses!r}"
    )
    assert str(steps[idx]["with"]["python-version"]) == "3.11"
    expected_if = f"{VM_BRANCH_CONDITION} && startsWith(runner.name, 'ci-')"
    assert _norm_if(steps[idx].get("if", "")) == _norm_if(expected_if), (
        f"the install-python step's `if:` must be exactly {expected_if!r}, "
        f"got {steps[idx].get('if')!r}"
    )
    assert checkout < idx < bash_tests, (
        "the install-python step must run after checkout and before the "
        "bash tests step"
    )


def test_bash_job_confirms_python_3_11_resolves_after_installing_it():
    """A step installing python3.11 that failed to put it on PATH would still
    leave the later bash test files failing, with the cause hidden behind the
    installer's own apparent success — so a step right after it must prove the
    interpreter resolves the way test_reviewer_lock.sh and
    test_requirements_lock.sh look it up, and fail the job if it does not.
    """
    doc = _load()
    steps = doc["jobs"]["bash"]["steps"]
    setup_python = [i for i, s in enumerate(steps)
                     if str(s.get("uses", "")).startswith("actions/setup-python@")]
    assert setup_python, "bash job has no actions/setup-python step"
    idx = setup_python[0]
    assert idx + 1 < len(steps), "no step follows the install-python step"
    resolves = steps[idx + 1]
    expected_if = f"{VM_BRANCH_CONDITION} && startsWith(runner.name, 'ci-')"
    assert _norm_if(resolves.get("if", "")) == _norm_if(expected_if), (
        f"the python3.11-resolves step's `if:` must be exactly {expected_if!r}, "
        f"got {resolves.get('if')!r}"
    )
    assert "command -v python3.11" in str(resolves.get("run", "")), (
        "the step after installing python3.11 must confirm it resolves with "
        "command -v python3.11"
    )


def test_python_pytest_step_reports_skip_reasons():
    """`-rs` makes pytest print one `SKIPPED [file:line] reason` line per skip.
    CI's skip set is compared with a local run's, and without this flag a skip
    shows only as a count, so a skip cannot be named from the log.
    """
    doc = _load()
    steps = doc["jobs"]["python"]["steps"]
    pytest_runs = [str(s.get("run", "")) for s in steps
                   if "pytest" in str(s.get("name", "")).lower()]
    assert pytest_runs, "python job has no pytest step"
    assert "-rs" in pytest_runs[0].split(), (
        "the pytest step must pass -rs so every skip prints its reason"
    )
