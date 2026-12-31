"""The `test-gate` job never skips the suite for a PR that changed pipeline files.

Such a PR defined the checks that judged it, so their result proves nothing.
"""

from __future__ import annotations

from pathlib import Path

CI = (Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml").read_text()
GATE = CI[CI.index("  test-gate:") : CI.index("  test-shard:")]


def test_a_pr_touching_github_files_runs_the_suite_again():
    assert "pulls/${pr}/files" in GATE and "--paginate" in GATE
    assert 'startswith(".github/")' in GATE and "previous_filename" in GATE
    assert 'decide false "PR #${pr} changed files under .github/"' in GATE


def test_the_file_check_fails_closed_and_comes_before_the_skip():
    assert '|| decide false "PR files API error"' in GATE
    assert 'decide false "PR #${pr} changes too many files to list"' in GATE
    assert GATE.index("pulls/${pr}/files") < GATE.index("decide true")
    assert GATE.count("decide true") == 1


def test_an_early_deploy_failure_is_asked_for_again():
    """Since the gate may skip the suite, the deploy job can start seconds after
    the image was pushed: a failure within the first minutes is retried, a
    later one fails the job."""
    step = CI[CI.index("Trigger Coolify deploy and wait") : CI.index("Smoke test /health")]
    assert "ATTEMPTS=3; EARLY_FAIL_S=120; RETRY_WAIT_S=45" in step
    assert '[ "$took" -le "$EARLY_FAIL_S" ] && [ "$attempt" -lt "$ATTEMPTS" ]' in step
    assert step.index('[ "$head" != "$GITHUB_SHA" ]') < step.index("trying again")
