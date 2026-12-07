"""Core resolver tests: genuine shallow start, the shallow-history
misjudgment hazard, budget exhaustion, and the no-false-positive sweep."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.gitops import MergeBaseResolver, UnknownBranchError

VERIFIED_BUDGET = 6  # round-robin T,S x3 reaches M6 in the bundled sample


def _git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)


def test_fresh_clone_is_a_real_depth1_shallow_clone(resolver: MergeBaseResolver,
                                                    sample_info: dict, tmp_path: Path) -> None:
    clone_dir = tmp_path / "shallow-clone"
    info = resolver._create_shallow_clone(clone_dir)

    shallow_file = clone_dir / ".git" / "shallow"
    assert shallow_file.exists()
    boundaries = set(shallow_file.read_text().split())
    # Both pinned tips are depth-1 boundaries.
    assert sample_info["target_sha"] in boundaries
    assert sample_info["source_sha"] in boundaries
    assert info["shallow_boundary_count"] >= 2
    # The true merge base M6 is NOT present after a depth-1 clone.
    assert not resolver._commit_present(sample_info["expected_merge_base_sha"], clone_dir)


def test_naive_depth1_merge_base_misses_true_base(resolver: MergeBaseResolver,
                                                  sample_info: dict, tmp_path: Path) -> None:
    """The headline hazard: plain `git merge-base` on the depth-1 clone either
    fails or cannot return the true unique base.  The service must not trust
    that state."""
    clone_dir = tmp_path / "naive-clone"
    resolver._create_shallow_clone(clone_dir)

    proc = _git(["merge-base", "--all",
                 sample_info["target_sha"], sample_info["source_sha"]],
                clone_dir, check=False)
    naive = [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    true_base = sample_info["expected_merge_base_sha"]
    # Depth 1 has no common ancestor at all in this topology.
    assert naive == [] or all(sha != true_base for sha in naive)


def test_verifier_rejects_a_candidate_sitting_on_shallow_boundary(
        resolver: MergeBaseResolver, sample_info: dict, tmp_path: Path) -> None:
    """White-box guard: even if git prints a candidate M, when M is still a
    shallow cut boundary the resolver must refuse to certify uniqueness."""
    clone_dir = tmp_path / "boundary-clone"
    resolver._create_shallow_clone(clone_dir)
    m6 = sample_info["expected_merge_base_sha"]

    # Pretend the candidate merge base is a shallow boundary (as happens with
    # an under-deepened clone).
    shallow = clone_dir / ".git" / "shallow"
    shallow.write_text(shallow.read_text() + m6 + "\n")

    verdict = resolver._verify(clone_dir, sample_info["target_sha"],
                               sample_info["source_sha"], [m6])
    assert verdict["verified"] is False
    assert verdict["candidate_is_shallow_boundary"] is True
    assert any("截断边界" in b for b in verdict["blockers"])


def test_budget_zero_only_uses_depth1_and_recommends_full_tests(
        resolver: MergeBaseResolver, sample_info: dict) -> None:
    out = resolver.resolve("main", "feature/login", 0)
    assert out.status == "unverified"
    assert out.merge_base_sha is None
    assert out.fetch_log == []
    assert out.supplemental_fetch_count == 0
    assert out.target_layers == 0 and out.source_layers == 0
    assert out.recommendation == "run_full_test_suite"
    assert "额度为 0" in (out.reason or "")
    assert out.to_response()["deepening"]["supplemental_fetch_count"] == 0


def test_budget_five_exhausts_quota_without_verifying(
        resolver: MergeBaseResolver, sample_info: dict) -> None:
    out = resolver.resolve("main", "feature/login", 5)
    assert out.status == "unverified"
    assert out.merge_base_sha is None
    # Round-robin target-first over 5 layers => 3 target, 2 source.
    assert out.target_layers == 3
    assert out.source_layers == 2
    assert out.total_layers == 5
    assert out.supplemental_fetch_count == 5  # every layer needed a fetch
    assert all(rec.ok and rec.fetch_invoked for rec in out.fetch_log)
    assert out.recommendation == "run_full_test_suite"
    assert "5 层额度已用尽" in (out.reason or "")
    assert out.blockers  # concrete reason recorded


def test_budget_six_verifies_unique_base_and_returns_login_diff(
        resolver: MergeBaseResolver, sample_info: dict) -> None:
    out = resolver.resolve("main", "feature/login", VERIFIED_BUDGET)
    assert out.status == "verified", out.reason
    assert out.merge_base_sha == sample_info["expected_merge_base_sha"]
    assert out.merge_base_subject == "main: add tracing middleware"
    assert out.all_merge_bases == [sample_info["expected_merge_base_sha"]]
    assert out.candidate_is_shallow_boundary is False
    assert out.python_crosscheck_match is True

    # Accounting: three layers on each end, six real supplemental fetches.
    assert out.target_layers == 3
    assert out.source_layers == 3
    assert out.total_layers == 6
    assert out.supplemental_fetch_count == 6
    assert [rec.side for rec in out.fetch_log] == ["target", "source"] * 3
    assert [rec.layer for rec in out.fetch_log if rec.side == "target"] == [1, 2, 3]
    assert [rec.layer for rec in out.fetch_log if rec.side == "source"] == [1, 2, 3]
    # The final source layer expands merge ML to [L2, M6]; M6 was already
    # fetched from the target side, so only L2 is missing in that fetch.
    last = out.fetch_log[-1]
    assert last.side == "source" and last.layer == 3
    assert last.generation_shas == [
        sample_info["anchors"]["L2"], sample_info["expected_merge_base_sha"],
    ]
    assert last.missing_shas == [sample_info["anchors"]["L2"]]

    paths = {f["path"]: f["status"] for f in out.changed_files}
    assert paths == {
        "app/routers/__init__.py": "added",
        "app/routers/login.py": "added",
        "app/security.py": "added",
        "app/settings.py": "modified",
        "tests/test_login.py": "added",
    }
    assert out.diff_stat is not None
    assert out.diff_stat["files"] == 5
    assert out.diff_stat["insertions"] > 0 and out.diff_stat["deletions"] >= 1
    assert out.recommendation == "selective_test_selection"

    # The serialized response must be fully JSON-ready.
    import json
    json.dumps(out.to_response(), ensure_ascii=False)


def test_budget_is_a_cap_not_a_target(resolver: MergeBaseResolver) -> None:
    """Larger budgets stop as soon as the base is verifiable."""
    out = resolver.resolve("main", "feature/login", 20)
    assert out.status == "verified"
    assert out.total_layers == 6
    assert out.supplemental_fetch_count == 6


@pytest.mark.parametrize("budget", list(range(0, 10)))
def test_budget_sweep_never_returns_a_wrong_base(
        resolver: MergeBaseResolver, sample_info: dict, budget: int) -> None:
    """Property test against the known full-history truth: every budget below
    the threshold must yield an explicit unverified result (never a guessed
    base); every budget at/above it must return exactly the true M6."""
    out = resolver.resolve("main", "feature/login", budget)
    true_base = sample_info["expected_merge_base_sha"]
    if budget < VERIFIED_BUDGET:
        assert out.status == "unverified"
        assert out.merge_base_sha is None
        assert out.recommendation == "run_full_test_suite"
    else:
        assert out.status == "verified"
        assert out.merge_base_sha == true_base


def test_unknown_branch_raises(resolver: MergeBaseResolver) -> None:
    with pytest.raises(UnknownBranchError):
        resolver.resolve("main", "does-not-exist", 5)


def test_same_endpoint_is_trivially_verified(resolver: MergeBaseResolver,
                                              sample_info: dict) -> None:
    out = resolver.resolve("main", "main", 0)
    assert out.status == "verified"
    assert out.merge_base_sha == sample_info["target_sha"]
    assert out.changed_files == []
    assert out.diff_stat == {"files": 0, "insertions": 0, "deletions": 0}
