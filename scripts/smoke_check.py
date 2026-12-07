#!/usr/bin/env python3
"""End-to-end smoke check for a running ci-mergebase service.

Usage:
    python scripts/smoke_check.py [base_url]

Default base URL: http://127.0.0.1:8000
Exits non-zero if any assertion fails.  This is the script used to verify the
Docker Compose / local uvicorn deployment after ``docker compose up``.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
failures: list[str] = []


def get(path: str) -> tuple[int, dict | list | str]:
    req = urllib.request.Request(BASE + path, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, json.loads(raw) if "json" in ctype else raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def check(name: str, condition: bool, detail: str = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {name}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


def main() -> int:
    status, health = get("/healthz")
    check("healthz 200", status == 200, str(status))
    check("healthz repo ok", isinstance(health, dict) and health.get("repo_exists") is True,
          str(health))

    status, branches = get("/api/v1/branches")
    names = {b["name"] for b in branches} if isinstance(branches, list) else set()
    check("branches include main/feature/login",
          status == 200 and {"main", "feature/login"} <= names, str(names))

    status, schema = get("/openapi.json")
    params = {p["name"]: p for p in schema["paths"]["/api/v1/resolve"]["get"]["parameters"]}
    check("/openapi.json enum dropdowns",
          status == 200
          and "main" in params["target_branch"]["schema"].get("enum", [])
          and "feature/login" in params["source_branch"]["schema"].get("enum", []),
          str(params.get("target_branch", {}).get("schema")))

    status, docs = get("/docs")
    check("/docs serves Swagger UI", status == 200 and isinstance(docs, str) and "swagger" in docs.lower())

    # Budget 0 -> explicit unverified + full-suite advice, zero fetches.
    status, d0 = get("/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=0")
    check("budget=0 HTTP 200", status == 200, str(status))
    check("budget=0 unverified", d0.get("status") == "unverified", d0.get("reason", ""))
    check("budget=0 advises full suite",
          d0.get("recommendation") == "run_full_test_suite", d0.get("recommendation"))
    check("budget=0 zero fetches/layers",
          d0["deepening"]["supplemental_fetch_count"] == 0
          and d0["deepening"]["target_layers"] == 0
          and d0["deepening"]["source_layers"] == 0)

    # Budget 5 -> quota exhausted at 3/2 layers, still unverified.
    status, d5 = get("/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=5")
    check("budget=5 unverified", d5.get("status") == "unverified", d5.get("reason", ""))
    dp5 = d5.get("deepening", {})
    check("budget=5 accounting 3 target / 2 source / 5 fetches",
          dp5.get("target_layers") == 3 and dp5.get("source_layers") == 2
          and dp5.get("supplemental_fetch_count") == 5,
          json.dumps(dp5, ensure_ascii=False))
    check("budget=5 records blockers", bool(d5.get("verification", {}).get("blockers")))

    # Budget 6 -> verified unique M6 with the login change set.
    status, d6 = get("/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=6")
    check("budget=6 HTTP 200", status == 200, str(status))
    check("budget=6 verified", d6.get("status") == "verified", d6.get("reason", ""))
    mb = d6.get("merge_base") or {}
    check("budget=6 base is M6 tracing middleware",
          mb.get("subject") == "main: add tracing middleware", str(mb))
    dp6 = d6.get("deepening", {})
    check("budget=6 accounting 3/3 layers and 6 fetches",
          dp6.get("target_layers") == 3 and dp6.get("source_layers") == 3
          and dp6.get("total_layers") == 6
          and dp6.get("supplemental_fetch_count") == 6,
          json.dumps({k: dp6.get(k) for k in ("target_layers", "source_layers",
                                              "total_layers", "supplemental_fetch_count")}))
    check("budget=6 cross-check matched",
          d6.get("verification", {}).get("python_crosscheck_match") is True)
    check("budget=6 base not a shallow boundary",
          d6.get("verification", {}).get("candidate_is_shallow_boundary") is False)
    check("budget=6 carries same-moment pinning report",
          isinstance(d6.get("pinning"), dict)
          and d6["pinning"].get("same_instant") is True
          and d6["pinning"].get("pin_attempts", 0) >= 2,
          str(d6.get("pinning"))[:300])
    phases = {f.get("phase", "layer") for f in dp6.get("fetch_log", [])}
    check("fetch log carries phase; static repo is all layer records",
          phases <= {"anchor", "layer"} and phases == {"layer"}, str(phases))
    check("static canonical repo needs no endpoint anchors",
          d6.get("pinning", {}).get("anchor_fetch_count") == 0
          and all(f.get("phase") != "anchor" for f in dp6.get("fetch_log", [])),
          str(d6.get("pinning", {}).get("anchor_fetch_count")))
    files = {f["path"]: f["status"] for f in d6.get("changed_files", [])}
    expected = {
        "app/routers/__init__.py": "added",
        "app/routers/login.py": "added",
        "app/security.py": "added",
        "app/settings.py": "modified",
        "tests/test_login.py": "added",
    }
    check("budget=6 changed files exactly the login set", files == expected,
          json.dumps(files, ensure_ascii=False))
    check("budget=6 diff stat",
          d6.get("diff_stat", {}).get("files") == 5
          and d6["diff_stat"]["insertions"] > 0
          and d6["diff_stat"]["deletions"] >= 1,
          str(d6.get("diff_stat")))
    check("budget=6 selective recommendation",
          d6.get("recommendation") == "selective_test_selection")

    # POST parity and error mapping.
    req = urllib.request.Request(
        BASE + "/api/v1/resolve",
        data=json.dumps({"target_branch": "main", "source_branch": "feature/login",
                         "budget": 6}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            post_d = json.loads(resp.read().decode())
            post_status = resp.status
    except urllib.error.HTTPError as exc:
        post_status, post_d = exc.code, json.loads(exc.read().decode())
    check("POST /resolve verified", post_status == 200 and post_d.get("status") == "verified",
          str(post_d)[:300])

    # Optional explicit pinned SHA pair (same SHAs as the current tips here):
    # the service must honor the pair and keep the 6-layer accounting.
    sha_by_name = {b["name"]: b["sha"] for b in branches if isinstance(b, dict)}
    if "main" in sha_by_name and "feature/login" in sha_by_name:
        sha_path = (
            "/api/v1/resolve?target_branch=main&source_branch=feature/login&budget=6"
            f"&target_sha={sha_by_name['main']}&source_sha={sha_by_name['feature/login']}"
        )
        status, dsha = get(sha_path)
        check("GET explicit pinned SHA pair verified with 6 fetches",
              status == 200 and dsha.get("status") == "verified"
              and dsha.get("deepening", {}).get("supplemental_fetch_count") == 6
              and dsha.get("pinned", {}).get("target", {}).get("sha") == sha_by_name["main"],
              str(dsha)[:300])

    status, _ = get("/api/v1/resolve?target_sha=" + "a" * 40)
    check("single SHA override without the other -> 422", status == 422, str(status))

    status, err = get("/api/v1/resolve?target_branch=main&source_branch=ghost&budget=6")
    check("unknown branch -> 404", status == 404 and err.get("detail", {}).get("error") == "unknown_branch",
          str(status))

    status, _ = get("/api/v1/resolve?budget=-1")
    check("negative budget -> 422", status == 422, str(status))

    print("\n" + ("ALL SMOKE CHECKS PASSED" if not failures else f"{len(failures)} FAILURES: {failures}"))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
