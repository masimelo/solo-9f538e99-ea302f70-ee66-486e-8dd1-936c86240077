"""Tests for the batch-update hardening round:

* both branch ends are pinned from one same-instant ref-state observation
  (no mixing old/new SHAs);
* a persistent branch churn yields a retryable conflict (unit protocol and
  the HTTP GET/POST mapping -> 503 + ``retryable`` + ``Retry-After``);
* after the pin, branch advancement is handled by exact-SHA endpoint
  anchoring: the query still answers for the pinned SHA pair instead of
  failing with a 502 from a shallow clone that lacks the original commit;
* all fetch activity (including anchor fetches) is logged honestly and the
  layer budget is not consumed by anchoring.
"""

from __future__ import annotations

import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.fixture import build_sample_repo
from app.gitops import (
    BranchStateConflictError,
    MergeBaseResolver,
    PinnedPair,
    PinnedEnd,
)
from app.main import app, get_resolver

M6 = "e2393ff97bc2249cfc1d2d4fe037a4fb5ff956ee"
LOGIN_FILES = {
    "app/routers/__init__.py",
    "app/routers/login.py",
    "app/security.py",
    "app/settings.py",
    "tests/test_login.py",
}


def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None,
         check: bool = True) -> subprocess.CompletedProcess[str]:
    import os

    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        ["git", *args], cwd=str(cwd), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=full_env, check=check,
    )


def _batch_env(round_no: int) -> dict[str, str]:
    date = (
        datetime(2026, 2, 1, 9, 0, 0, tzinfo=timezone.utc)
        + timedelta(seconds=round_no * 17)
    ).strftime("%Y-%m-%dT%H:%M:%S%z")
    return {
        "GIT_AUTHOR_NAME": "Batch Updater",
        "GIT_AUTHOR_EMAIL": "batch-updater@example.com",
        "GIT_COMMITTER_NAME": "Batch Updater",
        "GIT_COMMITTER_EMAIL": "batch-updater@example.com",
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
    }


def advance_round(repo: Path, branch: str, round_no: int) -> str:
    """Add one deterministic batch commit on ``branch`` (a batch step)."""
    _git(["checkout", branch], repo)
    marker = repo / "batch-update.log"
    with marker.open("a", encoding="utf-8") as fh:
        fh.write(f"round={round_no} branch={branch} marker\n")
    env = _batch_env(round_no + (0 if branch == "main" else 1))
    _git(["add", "-A"], repo, env=env)
    _git(["commit", "-m", f"batch: advance {branch} round {round_no}"], repo, env=env)
    return _git(["rev-parse", "HEAD"], repo).stdout.strip()


class BatchUpdater(threading.Thread):
    """Finite (or unbounded) background batch updater.

    Each round advances main then feature/login, mirroring a batch job that
    updates both branches around the same time.
    """

    def __init__(self, repo: Path, rounds: int | None = None,
                 interval: float = 0.0) -> None:
        super().__init__(daemon=True, name="batch-updater")
        self.repo = repo
        self.rounds = rounds
        self.interval = interval
        self.stop_event = threading.Event()
        self.final_shas: dict[str, str] = {}
        self._round = 0

    def run(self) -> None:  # noqa: D401
        while not self.stop_event.is_set():
            self._round += 1
            self.final_shas["main"] = advance_round(self.repo, "main", self._round)
            self.final_shas["feature/login"] = advance_round(
                self.repo, "feature/login", self._round)
            if self.rounds is not None and self._round >= self.rounds:
                break
            if self.interval:
                self.stop_event.wait(self.interval)

    def stop(self, timeout: float = 15.0) -> None:
        self.stop_event.set()
        self.join(timeout)


@pytest.fixture()
def batch_repo(tmp_path: Path) -> dict:
    info = build_sample_repo(tmp_path / "batch-sample-repo")
    return info


def _client_with(resolver: MergeBaseResolver) -> TestClient:
    app.dependency_overrides[get_resolver] = lambda: resolver
    return TestClient(app)


# ----------------------------------------------------------------- pin protocol

def test_pin_pair_pins_both_branches_together_on_static_repo(batch_repo: dict,
                                                             tmp_path: Path) -> None:
    resolver = MergeBaseResolver(batch_repo["path"], tmp_path / "work")
    pair, report = resolver.pin_pair("main", "feature/login")
    assert pair.target.sha == batch_repo["target_sha"]
    assert pair.source.sha == batch_repo["source_sha"]
    assert pair.target.subject == "main: tune settings for production"
    assert report["same_instant"] is True
    assert report["conflict"] is False
    # Static repo: the second consecutive snapshot confirms the pair.
    assert report["pin_attempts"] == 2


def test_pin_pair_retries_then_raises_retryable_conflict(
        batch_repo: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = MergeBaseResolver(batch_repo["path"], tmp_path / "work",
                                pin_max_attempts=4, pin_retry_base_ms=0)
    calls = {"n": 0}
    real_snapshot = resolver._ref_snapshot

    def moving_snapshot(branches: list[str]) -> dict[str, dict[str, str]]:
        calls["n"] += 1
        # Every scan observes a brand-new state, so consecutive pairs differ.
        k = calls["n"]
        return {
            "main": {"sha": f"{k:040x}", "subject": "moving-main"},
            "feature/login": {"sha": f"{k + 100:040x}", "subject": "moving-login"},
        }

    monkeypatch.setattr(resolver, "_ref_snapshot", moving_snapshot)
    with pytest.raises(BranchStateConflictError) as excinfo:
        resolver.pin_pair("main", "feature/login")
    exc = excinfo.value
    assert exc.retryable is True
    assert exc.attempts == 4
    # Attempt 1 seeds the previous pair; attempts 2..4 record changes.
    assert len(exc.observations) == 3
    assert calls["n"] == 4
    monkeypatch.undo()

    # With the real static repo the same resolver pins fine again.
    pair, _ = resolver.pin_pair("main", "feature/login")
    assert pair.target.sha == batch_repo["target_sha"]


def test_real_background_batch_updates_do_not_corrupt_pin(
        batch_repo: dict, tmp_path: Path) -> None:
    """A real thread committing both branches concurrently with pinning must
    either return a consistent pair or raise the retryable conflict — never
    a mixed/garbage pair or a git error."""
    repo = Path(batch_repo["path"])
    resolver = MergeBaseResolver(repo, tmp_path / "work",
                                  pin_max_attempts=6, pin_retry_base_ms=10)
    updater = BatchUpdater(repo, rounds=5, interval=0.01)
    updater.start()
    try:
        try:
            pair, report = resolver.pin_pair("main", "feature/login")
        except BranchStateConflictError:
            return  # persistent churn within the bounded window is acceptable
        # Accepted pair must be two real commits in this repository.
        assert resolver._commit_present(pair.target.sha, repo)
        assert resolver._commit_present(pair.source.sha, repo)
        assert report["same_instant"] is True
    finally:
        updater.stop()


# ------------------------------------------------- pin then advance (resolver)

def test_pinned_pair_still_resolves_after_branches_advance(
        batch_repo: dict, tmp_path: Path) -> None:
    repo = Path(batch_repo["path"])
    resolver = MergeBaseResolver(repo, tmp_path / "work")

    # 1) Accept and fix the original same-moment pair.
    pair, report = resolver.pin_pair("main", "feature/login")
    old_t, old_f = pair.target.sha, pair.source.sha
    assert old_t == batch_repo["target_sha"] and old_f == batch_repo["source_sha"]

    # 2) The batch then advances BOTH branches (post-pin movement).
    t_new = advance_round(repo, "main", 1)
    f_new = advance_round(repo, "feature/login", 1)
    _git(["checkout", "main"], repo)
    assert t_new != old_t and f_new != old_f

    # 3) Query strictly for the pinned pair with the original budget.
    out = resolver.resolve_pair(pair, 6, pin_report=report)
    assert out.status == "verified", out.reason or out.blockers
    assert out.target_sha == old_t and out.source_sha == old_f
    assert out.merge_base_sha == batch_repo["expected_merge_base_sha"]
    assert out.merge_base_subject == "main: add tracing middleware"

    paths = {f["path"]: f["status"] for f in out.changed_files}
    assert set(paths) >= LOGIN_FILES
    assert paths["app/settings.py"] == "modified"

    # Honest accounting: two phase=anchor records (layer 0) plus the unchanged
    # 3+3 layer records; anchor fetches do not consume the 6-layer budget.
    anchors = [r for r in out.fetch_log if r.phase == "anchor"]
    layers = [r for r in out.fetch_log if r.phase == "layer"]
    assert {r.side for r in anchors} == {"target", "source"}
    assert all(r.layer == 0 and r.fetch_invoked for r in anchors)
    assert all(r.layer >= 1 for r in layers)
    assert len(layers) == 6
    assert out.target_layers == 3 and out.source_layers == 3
    assert out.total_layers == 6
    assert out.supplemental_fetch_count == 8  # 2 anchors + 6 layers
    assert [r.seq for r in out.fetch_log] == list(range(1, 9))
    assert out.pinning["anchor_fetch_count"] == 2
    presence = out.pinning["endpoint_presence"]
    assert presence["target"]["present_at_clone"] is False
    assert presence["source"]["present_at_clone"] is False


def test_missing_pinned_commit_is_unverified_with_full_suite_advice(
        batch_repo: dict, tmp_path: Path) -> None:
    """If the pinned SHA is not fetchable from the origin anymore, the result
    is an explicit unverified business response (200 at HTTP layer), not 502."""
    resolver = MergeBaseResolver(batch_repo["path"], tmp_path / "work")
    gone = PinnedPair(
        target=PinnedEnd("main", "0" * 40, "gone"),
        source=PinnedEnd("feature/login", batch_repo["source_sha"], "tip"),
    )
    out = resolver.resolve_pair(gone, 6)
    assert out.status == "unverified"
    assert out.merge_base_sha is None
    assert out.recommendation == "run_full_test_suite"
    assert "已不在源仓库" in (out.reason or "")
    assert out.blockers and "已不在源仓库" in out.blockers[0]


# ------------------------------------------------------------- HTTP contract

def test_http_explicit_sha_pair_after_advance_get_and_post(
        batch_repo: dict, tmp_path: Path) -> None:
    repo = Path(batch_repo["path"])
    advance_round(repo, "main", 1)
    advance_round(repo, "feature/login", 1)
    _git(["checkout", "main"], repo)
    resolver = MergeBaseResolver(repo, tmp_path / "work")
    client = _client_with(resolver)
    params = {
        "target_branch": "main",
        "source_branch": "feature/login",
        "budget": 6,
        "target_sha": batch_repo["target_sha"],
        "source_sha": batch_repo["source_sha"],
    }
    try:
        with client:
            rget = client.get("/api/v1/resolve", params=params)
            assert rget.status_code == 200, rget.text
            d = rget.json()
            assert d["status"] == "verified", d.get("reason")
            assert d["pinned"]["target"]["sha"] == batch_repo["target_sha"]
            assert d["pinned"]["source"]["sha"] == batch_repo["source_sha"]
            assert d["merge_base"]["sha"] == M6
            assert LOGIN_FILES <= {f["path"] for f in d["changed_files"]}
            assert d["pinning"]["anchor_fetch_count"] == 2
            assert d["deepening"]["supplemental_fetch_count"] == 8
            assert {e["phase"] for e in d["deepening"]["fetch_log"]} >= {"anchor", "layer"}

            rpost = client.post("/api/v1/resolve", json={
                "target_branch": "main",
                "source_branch": "feature/login",
                "budget": 6,
                "target_sha": batch_repo["target_sha"],
                "source_sha": batch_repo["source_sha"],
            })
            assert rpost.status_code == 200, rpost.text
            dp = rpost.json()
            assert dp["status"] == "verified"
            assert dp["merge_base"]["sha"] == M6
            assert dp["deepening"]["supplemental_fetch_count"] == 8
    finally:
        app.dependency_overrides.clear()


def test_http_sha_override_validation(client) -> None:
    # Well-formed but only one SHA -> our both-required 422.
    r = client.get("/api/v1/resolve", params={"target_sha": "a" * 40})
    assert r.status_code == 422
    r = client.post("/api/v1/resolve", json={
        "target_branch": "main", "source_branch": "feature/login",
        "target_sha": "0" * 40,
    })
    assert r.status_code == 422
    # Malformed SHA -> FastAPI/Pydantic pattern 422.
    r = client.get("/api/v1/resolve", params={"target_sha": "nope"})
    assert r.status_code == 422
    # Well-formed unknown SHA on the branch path -> 404 via origin check.
    r = client.get("/api/v1/resolve", params={
        "target_sha": "0" * 40, "source_sha": "0" * 40, "budget": 0,
    })
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "unknown_branch"


def test_http_persistent_conflict_maps_get_and_post_to_retryable_503(
        batch_repo: dict, tmp_path: Path) -> None:
    resolver = MergeBaseResolver(batch_repo["path"], tmp_path / "work")

    def raise_conflict(*_args, **_kwargs):
        raise BranchStateConflictError(
            "持续冲突", attempts=8,
            observations=[{"attempt": 2, "current": {"target_sha": "a"}}],
        )

    resolver.pin_pair = raise_conflict  # type: ignore[method-assign]
    client = _client_with(resolver)
    try:
        with client:
            rg = client.get("/api/v1/resolve", params={"budget": 0})
            assert rg.status_code == 503, rg.text
            body = rg.json()["detail"]
            assert body["error"] == "branch_state_conflict"
            assert body["retryable"] is True
            assert body["attempts"] == 8
            assert rg.headers.get("retry-after") == "1"

            rp = client.post("/api/v1/resolve", json={
                "target_branch": "main",
                "source_branch": "feature/login",
                "budget": 0,
            })
            assert rp.status_code == 503, rp.text
            body_p = rp.json()["detail"]
            assert body_p["error"] == "branch_state_conflict"
            assert body_p["retryable"] is True
            assert rp.headers.get("retry-after") == "1"
    finally:
        app.dependency_overrides.clear()


def test_http_real_ref_storm_never_returns_5xx(
        batch_repo: dict, tmp_path: Path) -> None:
    """A real, fast ref storm (refs walked through a pool of distinct commit
    objects) hits the live HTTP stack.  The service must either pin a
    consistent pair and answer normally (200) or exhaust the same-moment pin
    retries and answer retryable 503 — it must never surface a 502/500."""
    repo = Path(batch_repo["path"])
    tree = _git(["rev-parse", "HEAD^{tree}"], repo).stdout.strip()
    pool = [
        _git(["commit-tree", tree, "-m", f"storm pool commit {i}"], repo).stdout.strip()
        for i in range(60)
    ]
    stop_event = threading.Event()

    def storm() -> None:
        i = 0
        while not stop_event.is_set():
            i += 1
            _git(["update-ref", "refs/heads/main", pool[i % len(pool)]], repo)
            _git(["update-ref", "refs/heads/feature/login",
                  pool[(i + 30) % len(pool)]], repo)

    thread = threading.Thread(target=storm, daemon=True, name="ref-storm")
    resolver = MergeBaseResolver(repo, tmp_path / "work",
                                 pin_max_attempts=4, pin_retry_base_ms=5)
    client = _client_with(resolver)
    try:
        with client:
            thread.start()
            time.sleep(0.2)
            try:
                rg = client.get("/api/v1/resolve", params={
                    "target_branch": "main",
                    "source_branch": "feature/login",
                    "budget": 0,
                })
                rp = client.post("/api/v1/resolve", json={
                    "target_branch": "main",
                    "source_branch": "feature/login",
                    "budget": 0,
                })
            finally:
                stop_event.set()
                thread.join(10)
    finally:
        app.dependency_overrides.clear()

    for label, resp in (("GET", rg), ("POST", rp)):
        assert resp.status_code in (200, 503), f"{label}: {resp.status_code} {resp.text[:300]}"
        if resp.status_code == 503:
            detail = resp.json()["detail"]
            assert detail["error"] == "branch_state_conflict"
            assert detail["retryable"] is True
            assert resp.headers.get("retry-after") == "1"
        else:
            body = resp.json()
            assert body["status"] in ("verified", "unverified")
            assert body["pinning"]["strategy"]



def test_http_concurrent_batch_stress_no_5xx_and_correct_base(
        batch_repo: dict, tmp_path: Path) -> None:
    """A finite batch updates both branches while GET/POST queries run.

    Every answer must be a proper 200 result (with the true M6 base for the
    linear forward history, generous budget) or an explicit retryable 503 —
    never a 502/500 or a wrong base.
    """
    repo = Path(batch_repo["path"])
    resolver = MergeBaseResolver(repo, tmp_path / "work",
                                 pin_max_attempts=8, pin_retry_base_ms=15)
    client = _client_with(resolver)
    updater = BatchUpdater(repo, rounds=3, interval=0.03)
    responses: list[tuple[str, int, dict]] = []
    try:
        with client:
            updater.start()
            try:
                for i in range(3):
                    rg = client.get("/api/v1/resolve", params={
                        "target_branch": "main",
                        "source_branch": "feature/login",
                        "budget": 30,
                    })
                    responses.append(("GET", rg.status_code,
                                      rg.json() if rg.content else {}))
                    rp = client.post("/api/v1/resolve", json={
                        "target_branch": "main",
                        "source_branch": "feature/login",
                        "budget": 30,
                    })
                    responses.append(("POST", rp.status_code,
                                      rp.json() if rp.content else {}))
            finally:
                updater.stop()
    finally:
        app.dependency_overrides.clear()

    assert len(responses) == 6
    for method, status, body in responses:
        assert status in (200, 503), f"{method} unexpected status {status}: {body}"
        if status == 503:
            assert body["detail"]["error"] == "branch_state_conflict"
            assert body["detail"]["retryable"] is True
            continue
        d = body
        assert d["status"] == "verified", f"{method} {d.get('reason')}"
        assert d["merge_base"]["sha"] == batch_repo["expected_merge_base_sha"]
        paths = {f["path"] for f in d["changed_files"]}
        assert LOGIN_FILES <= paths
        # The pinned pair must always be real full SHAs from this repo.
        assert len(d["pinned"]["target"]["sha"]) == 40
        assert len(d["pinned"]["source"]["sha"]) == 40
