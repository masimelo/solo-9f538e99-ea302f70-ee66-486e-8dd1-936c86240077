"""Tests for the bundled merge-commit sample topology."""

from __future__ import annotations

import subprocess
from pathlib import Path

from app.fixture import MERGE_BASE_SUBJECT


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)


def test_sample_contains_two_merge_commits(sample_info: dict) -> None:
    repo = Path(sample_info["path"])
    merges = _git(["rev-list", "--merges", "--oneline", "--all"], repo).stdout.strip().splitlines()
    subjects = " | ".join(merges)
    assert len(merges) == 2, f"expected exactly 2 merge commits, got: {subjects}"
    assert any("Merge branch 'feature/payments' into main" in line for line in merges)
    assert any("Merge branch 'main' into feature/login" in line for line in merges)


def test_true_unique_merge_base_is_m6(sample_info: dict) -> None:
    repo = Path(sample_info["path"])
    mb = _git(["merge-base", sample_info["target_sha"], sample_info["source_sha"]], repo).stdout.strip()
    assert mb == sample_info["expected_merge_base_sha"]
    assert mb == sample_info["actual_merge_base_sha"]
    subject = _git(["log", "-1", "--format=%s", mb], repo).stdout.strip()
    assert subject == MERGE_BASE_SUBJECT


def test_full_repo_diff_base_to_source_is_login_files(sample_info: dict) -> None:
    repo = Path(sample_info["path"])
    mb = sample_info["expected_merge_base_sha"]
    out = _git(["diff", "--name-status", mb, sample_info["source_sha"]], repo).stdout
    entries = [line.split("\t") for line in out.strip().splitlines()]
    paths = {parts[-1] for parts in entries}
    assert paths == {
        "app/routers/__init__.py",
        "app/routers/login.py",
        "app/security.py",
        "app/settings.py",
        "tests/test_login.py",
    }
    statuses = {parts[-1]: parts[0] for parts in entries}
    assert statuses["app/settings.py"] == "M"
    assert statuses["app/routers/login.py"] == "A"
    assert statuses["tests/test_login.py"] == "A"


def test_branches_present(sample_info: dict) -> None:
    repo = Path(sample_info["path"])
    names = _git(["for-each-ref", "--format=%(refname:short)", "refs/heads"], repo).stdout.split()
    assert set(names) == {"main", "feature/login", "feature/payments"}
