"""HTTP/OpenAPI tests for the FastAPI service and its /docs integration."""

from __future__ import annotations

import json


def test_healthz_reports_sample(client) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["repo_exists"] is True
    assert {"main", "feature/login", "feature/payments"} <= set(body["branches"])


def test_list_branches(client) -> None:
    r = client.get("/api/v1/branches")
    assert r.status_code == 200
    names = {b["name"] for b in r.json()}
    assert {"main", "feature/login"} <= names
    for b in r.json():
        assert len(b["sha"]) == 40 and b["subject"]


def test_get_resolve_verified_at_budget_six(client) -> None:
    r = client.get("/api/v1/resolve", params={
        "target_branch": "main",
        "source_branch": "feature/login",
        "budget": 6,
    })
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "verified"
    assert d["merge_base"]["subject"] == "main: add tracing middleware"
    assert d["deepening"]["target_layers"] == 3
    assert d["deepening"]["source_layers"] == 3
    assert d["deepening"]["supplemental_fetch_count"] == 6
    paths = {f["path"] for f in d["changed_files"]}
    assert {"app/routers/login.py", "app/security.py", "app/settings.py",
            "tests/test_login.py"} <= paths
    assert d["recommendation"] == "selective_test_selection"
    assert d["verification"]["python_crosscheck_match"] is True


def test_get_resolve_budget_zero_is_unverified_with_full_suite_advice(client) -> None:
    r = client.get("/api/v1/resolve", params={
        "target_branch": "main",
        "source_branch": "feature/login",
        "budget": 0,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["status"] == "unverified"
    assert d["merge_base"] is None
    assert d["recommendation"] == "run_full_test_suite"
    assert "全量测试" in d["recommendation_text"]
    assert d["deepening"]["supplemental_fetch_count"] == 0


def test_post_resolve_matches_get(client) -> None:
    r = client.post("/api/v1/resolve", json={
        "target_branch": "main",
        "source_branch": "feature/login",
        "budget": 6,
    })
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "verified"
    assert d["deepening"]["supplemental_fetch_count"] == 6


def test_unknown_branch_returns_404(client) -> None:
    r = client.get("/api/v1/resolve", params={
        "target_branch": "main",
        "source_branch": "ghost-branch",
        "budget": 6,
    })
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "unknown_branch"


def test_invalid_budget_rejected(client) -> None:
    assert client.get("/api/v1/resolve", params={"budget": -1}).status_code == 422
    assert client.get("/api/v1/resolve", params={"budget": 101}).status_code == 422
    assert client.get("/api/v1/resolve", params={"budget": "lots"}).status_code == 422


def test_docs_and_openapi_enum_dropdowns(client) -> None:
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "swagger" in docs.text.lower()

    schema = client.get("/openapi.json").json()
    get_params = schema["paths"]["/api/v1/resolve"]["get"]["parameters"]
    by_name = {p["name"]: p for p in get_params}
    assert "enum" in by_name["target_branch"]["schema"]
    assert "main" in by_name["target_branch"]["schema"]["enum"]
    assert "feature/login" in by_name["source_branch"]["schema"]["enum"]
    # Defaults prefill the Swagger form.
    assert by_name["target_branch"]["schema"].get("default") == "main"
    assert by_name["source_branch"]["schema"].get("default") == "feature/login"
    budget_schema = by_name["budget"]["schema"]
    assert budget_schema["minimum"] == 0 and budget_schema["maximum"] == 100


def test_root_page_served(client) -> None:
    r = client.get("/")
    assert r.status_code == 200
    assert "合并基点" in r.text


def test_response_is_json_serializable_shape(client) -> None:
    r = client.get("/api/v1/resolve", params={"budget": 5})
    assert r.status_code == 200
    # httpx already parses JSON; re-dumping proves the contract is plain data.
    json.dumps(r.json(), ensure_ascii=False)
    d = r.json()
    assert d["status"] == "unverified"
    assert len(d["deepening"]["fetch_log"]) == 5
