#!/usr/bin/env python3
"""End-to-end verification for the batch-update / pin-advance hardening.

This script spins up the REAL FastAPI service with uvicorn against an
isolated deterministic fixture repository (the same builder the Docker image
uses), then exercises the exact scenarios from the task:

  A. 固定后推进（确定性）：先固定原始 SHA 对，再把两个分支各推进一次；
     通过显式 target_sha/source_sha 走 GET 与 POST，服务必须按原 SHA 对
     查实 M6 并返回原来的 5 个登录改动文件，账目含 2 次端点锚定 + 6 层。
  B. 推进后直接按分支名查询 budget=6：固定到的是新尖，6 层额度不再够
     （每层从新尖起算），必须是 200 unverified 而不是 502；budget=30 可查实。
  C. 成批更新并发压力：后台线程按轮次同时推进两端，并发发 GET/POST
     (budget=30)；只允许 200（verified 且基点恒为 M6、含登录文件）或
     503 retryable；绝不能出现 502/500。
  D. 持续冲突：ref 风暴线程把两端在大量不同提交间高速切换，调小服务端
     固定重试参数；GET/POST 必须返回 503 且 detail.retryable=true、
     带 Retry-After；风暴停止并恢复分支后查询恢复正常。
  E. /docs 与 /openapi.json 可访问，且包含新增的 target_sha/source_sha
     参数与分支枚举下拉。

Usage:
    python3 scripts/verify_batch_updates.py [port]

Exits non-zero if any check fails.  The script creates its own temporary
repository and work root and starts/stops its own uvicorn on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.fixture import build_sample_repo  # noqa: E402

M6 = "e2393ff97bc2249cfc1d2d4fe037a4fb5ff956ee"
LOGIN_FILES = {
    "app/routers/__init__.py",
    "app/routers/login.py",
    "app/security.py",
    "app/settings.py",
    "tests/test_login.py",
}

failures: list[str] = []
checks = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global checks
    checks += 1
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not condition else ""),
          flush=True)
    if not condition:
        failures.append(name)


def git(args: list[str], cwd: Path, env: dict[str, str] | None = None,
        check: bool = True) -> subprocess.CompletedProcess[str]:
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        ["git", *args], cwd=str(cwd), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=full_env, check=check,
    )


def batch_env(round_no: int) -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": "Batch Updater",
        "GIT_AUTHOR_EMAIL": "batch-updater@example.com",
        "GIT_COMMITTER_NAME": "Batch Updater",
        "GIT_COMMITTER_EMAIL": "batch-updater@example.com",
        "GIT_AUTHOR_DATE": f"2026-02-{1 + round_no % 28:02d}T{round_no % 24:02d}:00:00+0000",
        "GIT_COMMITTER_DATE": f"2026-02-{1 + round_no % 28:02d}T{round_no % 24:02d}:00:00+0000",
    }


def advance_round(repo: Path, branch: str, round_no: int) -> str:
    git(["checkout", branch], repo)
    marker = repo / "batch-update.log"
    with marker.open("a", encoding="utf-8") as fh:
        fh.write(f"round={round_no} branch={branch}\n")
    env = batch_env(round_no + (0 if branch == "main" else 1))
    git(["add", "-A"], repo, env=env)
    git(["commit", "-m", f"batch: advance {branch} round {round_no}"], repo, env=env)
    return git(["rev-parse", "HEAD"], repo).stdout.strip()


def http_request(base: str, method: str, path: str,
                 body: dict | None = None, timeout: int = 180):
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            payload = json.loads(raw) if "json" in ctype else raw
            return resp.status, dict(resp.headers), payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = raw
        return exc.code, dict(exc.headers), payload


def header_value(headers: dict, name: str) -> str | None:
    """Case-insensitive header lookup (urllib/HTTPMessage casing varies)."""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return value
    return None


def wait_health(base: str, timeout_s: float = 40.0) -> None:
    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        try:
            status, _h, body = http_request(base, "GET", "/healthz", timeout=5)
            if status == 200 and isinstance(body, dict) and body.get("repo_exists"):
                print(f"[info] service healthy: {body.get('branches')}", flush=True)
                return
            last = f"status={status} body={str(body)[:200]}"
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(0.5)
    raise RuntimeError(f"service did not become healthy: {last}")


class FiniteBatchUpdater(threading.Thread):
    def __init__(self, repo: Path, rounds: int, interval: float = 0.02) -> None:
        super().__init__(daemon=True, name="finite-batch-updater")
        self.repo = repo
        self.rounds = rounds
        self.interval = interval
        self.stop_event = threading.Event()
        self.final_shas: dict[str, str] = {}

    def run(self) -> None:
        for i in range(1, self.rounds + 1):
            if self.stop_event.is_set():
                break
            self.final_shas["main"] = advance_round(self.repo, "main", 100 + i)
            self.final_shas["feature/login"] = advance_round(
                self.repo, "feature/login", 100 + i)
            if self.interval:
                self.stop_event.wait(self.interval)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(20)


class RefStorm(threading.Thread):
    """Walks both refs through a pool of distinct commit objects forever."""

    def __init__(self, repo: Path, pool: list[str]) -> None:
        super().__init__(daemon=True, name="ref-storm")
        self.repo = repo
        self.pool = pool
        self.stop_event = threading.Event()
        self.ticks = 0

    def run(self) -> None:
        i = 0
        while not self.stop_event.is_set():
            i += 1
            self.ticks += 1
            git(["update-ref", "refs/heads/main", self.pool[i % len(self.pool)]],
                self.repo)
            git(["update-ref", "refs/heads/feature/login",
                 self.pool[(i + len(self.pool) // 2) % len(self.pool)]], self.repo)

    def stop(self) -> None:
        self.stop_event.set()
        self.join(20)


def main() -> int:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8011
    base = f"http://127.0.0.1:{port}"
    scratch = Path(tempfile.mkdtemp(prefix="batch-verify-"))
    repo = scratch / "sample-repo"
    workroot = scratch / "query-work"
    workroot.mkdir(parents=True, exist_ok=True)
    print(f"[info] scratch={scratch}", flush=True)

    info = build_sample_repo(repo)
    t0, f0 = info["target_sha"], info["source_sha"]
    assert info["expected_merge_base_sha"] == M6

    server_log = open(scratch / "uvicorn.log", "w", encoding="utf-8")
    env = dict(os.environ)
    env.update({
        "SAMPLE_REPO_PATH": str(repo),
        "QUERY_WORKROOT": str(workroot),
        "MAX_DEEPEN_BUDGET": "100",
        "PIN_MAX_ATTEMPTS": "8",
        "PIN_RETRY_BASE_MS": "40",
        "PYTHONPATH": str(PROJECT_ROOT),
        "PYTHONUNBUFFERED": "1",
    })
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT), env=env,
        stdout=server_log, stderr=subprocess.STDOUT,
    )
    try:
        wait_health(base)

        # ---------------------------------------------------------- E. docs/openapi
        status, _h, docs = http_request(base, "GET", "/docs")
        check("E1 /docs serves Swagger UI",
              status == 200 and isinstance(docs, str) and "swagger" in docs.lower(),
              f"status={status}")
        status, _h, schema = http_request(base, "GET", "/openapi.json")
        params = {p["name"]: p for p in schema["paths"]["/api/v1/resolve"]["get"]["parameters"]}
        check("E2 openapi exposes target_sha/source_sha",
              status == 200 and "target_sha" in params and "source_sha" in params,
              f"params={sorted(params)}")
        check("E3 branch enums still injected",
              "main" in params["target_branch"]["schema"].get("enum", [])
              and "feature/login" in params["source_branch"]["schema"].get("enum", []))

        # --------------------------------------------- A. pin then advance, explicit SHA
        t_new = advance_round(repo, "main", 1)
        f_new = advance_round(repo, "feature/login", 1)
        git(["checkout", "main"], repo)
        print(f"[info] post-pin advance tips: {t_new[:10]} / {f_new[:10]} "
              f"(pinned pair {t0[:10]} / {f0[:10]})", flush=True)

        sha_params = (
            f"?target_branch=main&source_branch=feature/login&budget=6"
            f"&target_sha={t0}&source_sha={f0}"
        )
        status, _h, dget = http_request(base, "GET", "/api/v1/resolve" + sha_params)
        check("A1 GET explicit old pair after advance -> 200", status == 200,
              f"status={status} body={str(dget)[:300]}")
        if status == 200:
            check("A2 GET answers for the PINNED shas",
                  dget["pinned"]["target"]["sha"] == t0
                  and dget["pinned"]["source"]["sha"] == f0,
                  json.dumps(dget.get("pinned"), ensure_ascii=False))
            check("A3 GET verified at M6",
                  dget["status"] == "verified" and dget["merge_base"]["sha"] == M6,
                  dget.get("reason") or str(dget.get("merge_base")))
            paths = {f["path"] for f in dget["changed_files"]}
            check("A4 GET returns exactly the original login change set",
                  LOGIN_FILES <= paths and "batch-update.log" not in paths,
                  str(sorted(paths)))
            log = dget["deepening"]["fetch_log"]
            anchors = [r for r in log if r["phase"] == "anchor"]
            check("A5 GET accounting 2 anchors + 6 layers = 8 fetches",
                  len(anchors) == 2
                  and dget["deepening"]["target_layers"] == 3
                  and dget["deepening"]["source_layers"] == 3
                  and dget["deepening"]["supplemental_fetch_count"] == 8
                  and [r["seq"] for r in log] == list(range(1, 9)),
                  json.dumps([(r["seq"], r["side"], r["phase"], r["layer"]) for r in log]))
            check("A6 pinning block reports caller pair and anchor count",
                  dget["pinning"].get("anchor_fetch_count") == 2
                  and "caller-supplied" in dget["pinning"].get("strategy", ""),
                  json.dumps(dget.get("pinning"), ensure_ascii=False)[:300])

        status, _h, dpost = http_request(base, "POST", "/api/v1/resolve", body={
            "target_branch": "main", "source_branch": "feature/login",
            "budget": 6, "target_sha": t0, "source_sha": f0,
        })
        check("A7 POST explicit old pair after advance -> 200 verified M6",
              status == 200 and dpost.get("status") == "verified"
              and dpost.get("merge_base", {}).get("sha") == M6
              and dpost["deepening"]["supplemental_fetch_count"] == 8,
              f"status={status} {str(dpost)[:300]}")

        # ------------------------------- B. branch-name query after advance: budget
        # 6 is no longer enough from the advanced tips (each added commit is a
        # new layer) -> explicit unverified, never 502.
        status, _h, d6 = http_request(
            base, "GET",
            "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=6")
        check("B1 branch-name budget=6 after advance -> 200 (not 502)",
              status == 200 and d6.get("status") == "unverified",
              f"status={status} {str(d6)[:200]}")
        status, _h, d30 = http_request(
            base, "GET",
            "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=30")
        check("B2 branch-name budget=30 after advance -> verified M6",
              status == 200 and d30.get("status") == "verified"
              and d30.get("merge_base", {}).get("sha") == M6,
              f"status={status} {d30.get('reason') if isinstance(d30, dict) else d30}")

        # --------------------------------------------- C. concurrent finite batch
        updater = FiniteBatchUpdater(repo, rounds=4, interval=0.03)
        outcomes: list[tuple[str, int, dict]] = []

        def one_request(kind: str) -> tuple[str, int, dict]:
            if kind == "GET":
                status, _headers, body = http_request(
                    base, "GET",
                    "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=30")
            else:
                status, _headers, body = http_request(
                    base, "POST", "/api/v1/resolve", body={
                        "target_branch": "main", "source_branch": "feature/login",
                        "budget": 30})
            return kind, status, body

        updater.start()
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                futs = [pool.submit(one_request, k)
                        for k in ("GET", "POST", "GET", "POST", "GET", "POST")]
                for fut in futs:
                    outcomes.append(fut.result(timeout=240))
        finally:
            updater.stop()
        print(f"[info] batch stress outcomes: "
              f"{[(m, s, (b.get('status') if isinstance(b, dict) else '?')) for m, s, b in outcomes]}",
              flush=True)
        bad_5xx = [(m, s) for m, s, _ in outcomes if s >= 500 and s != 503]
        check("C1 concurrent batch: no 502/500", not bad_5xx, str(bad_5xx))
        check("C2 all responses are 200 or retryable 503",
              all(s == 200 or (s == 503 and isinstance(b, dict)
                               and b.get("detail", {}).get("retryable") is True)
                  for _m, s, b in outcomes))
        verified = [b for _m, s, b in outcomes if s == 200 and isinstance(b, dict)]
        check("C3 every 200 answer is verified at M6 with login files",
              all(b.get("status") == "verified" and b.get("merge_base", {}).get("sha") == M6
                  and LOGIN_FILES <= {f["path"] for f in b.get("changed_files", [])}
                  for b in verified) and bool(verified),
              json.dumps([(b.get("status"), b.get("merge_base", {}).get("sha")) for b in verified]))

        # --------------------------------------------- D. persistent ref storm -> 503
        tree = git(["rev-parse", "HEAD^{tree}"], repo).stdout.strip()
        pool = [
            git(["commit-tree", tree, "-m", f"storm pool {i}"], repo).stdout.strip()
            for i in range(120)
        ]
        storm = RefStorm(repo, pool)
        storm.start()
        time.sleep(0.6)
        try:
            sg, hg, bg = http_request(
                base, "GET",
                "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=0",
                timeout=60)
            sp, hp, bp = http_request(
                base, "POST", "/api/v1/resolve",
                body={"target_branch": "main", "source_branch": "feature/login", "budget": 0},
                timeout=60)
        finally:
            storm.stop()
        print(f"[info] storm ticks={storm.ticks}; GET={sg} POST={sp}", flush=True)
        check("D1 persistent conflict GET -> 503", sg == 503, f"status={sg} body={str(bg)[:300]}")
        check("D2 persistent conflict POST -> 503", sp == 503, f"status={sp} body={str(bp)[:300]}")
        if sg == 503:
            check("D3 GET 503 is retryable with Retry-After",
                  bg.get("detail", {}).get("retryable") is True
                  and bg.get("detail", {}).get("error") == "branch_state_conflict"
                  and header_value(hg, "Retry-After") == "1",
                  json.dumps(bg)[:300])
        if sp == 503:
            check("D4 POST 503 is retryable with Retry-After",
                  bp.get("detail", {}).get("retryable") is True
                  and header_value(hp, "Retry-After") == "1",
                  json.dumps(bp)[:300])

        # Restore the real batch-updated branch tips and confirm recovery.
        good_main = updater.final_shas.get("main") or t_new
        good_source = updater.final_shas.get("feature/login") or f_new
        git(["update-ref", "refs/heads/main", good_main], repo)
        git(["update-ref", "refs/heads/feature/login", good_source], repo)
        git(["checkout", "main"], repo)
        time.sleep(0.3)
        status, _h, rec = http_request(
            base, "GET",
            "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=30")
        check("D5 service recovers after conflict storm stops",
              status == 200 and rec.get("status") == "verified"
              and rec.get("merge_base", {}).get("sha") == M6,
              f"status={status} {str(rec)[:300]}")

    finally:
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
        server_log.close()
        shutil.rmtree(scratch, ignore_errors=True)

    print(f"\n{'=' * 72}\n{checks - len(failures)}/{checks} checks passed")
    if failures:
        print(f"FAILURES: {failures}")
        return 1
    print("BATCH-UPDATE VERIFICATION PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
