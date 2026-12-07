"""FastAPI application: merge-base aware change-file query service.

Run locally:

    python -m uvicorn app.main:app --reload --port 8000

Then open http://127.0.0.1:8000/docs — the two branch parameters render as
dropdowns (enum is injected from the bundled sample repository) and the
budget field accepts the total number of ancestor layers available across
both ends.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.openapi.utils import get_openapi
from fastapi.responses import HTMLResponse

from .config import settings
from .gitops import (
    BranchStateConflictError,
    GitOperationError,
    MergeBaseResolver,
    UnknownBranchError,
)
from .schemas import BranchInfo, ResolveRequest, ResolveResponse

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"

app = FastAPI(
    title="CI 合并基点改动文件查询服务",
    description=(
        "面向按改动文件选跑测试的 CI 场景：针对目标分支与提交分支，"
        "在**真实深度 1 浅克隆**上按给定的两端合计加深层数补取历史，"
        "查实唯一合并基点后返回基点到提交侧的改动文件；"
        "额度内无法查实时返回原因并建议跑全量测试。\n\n"
        "**成批更新安全**：受理时用单次 ref 扫描固定两端的同一时刻 SHA 对，"
        "分支持续变动导致无法取得一致快照时返回 `503 branch_state_conflict`"
        "（`retryable=true`，带 `Retry-After`）；固定后分支再推进也会按原 SHA 对"
        "锚定补取，不会因浅仓缺少原提交而 502。\n\n"
        "在 `/docs` 中可直接选择 `target_branch`、`source_branch` 并填写 "
        "`budget`（两端合计可加深层数）后执行；`target_sha`/`source_sha` 为"
        "可选的显式固定 SHA，用于复现“固定后推进”。"
    ),
    version="1.1.0",
)


def get_resolver() -> MergeBaseResolver:
    """Default resolver backed by the configured sample repository."""
    return MergeBaseResolver(
        settings.sample_repo_path,
        settings.work_root,
        pin_max_attempts=settings.pin_max_attempts,
        pin_retry_base_ms=settings.pin_retry_base_ms,
    )


def _run_resolve(resolver: MergeBaseResolver, target: str, source: str, budget: int,
                 target_sha: str | None = None, source_sha: str | None = None) -> ResolveResponse:
    try:
        if target_sha is not None or source_sha is not None:
            if not (target_sha and source_sha):
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "invalid_request",
                        "message": "target_sha 与 source_sha 必须同时提供（均为 40 位完整 SHA）。",
                    },
                )
            outcome = resolver.resolve_shas(
                target, source, target_sha.lower(), source_sha.lower(), budget,
            )
        else:
            outcome = resolver.resolve(target, source, budget)
    except BranchStateConflictError as exc:
        # Persistent batch churn: no consistent same-moment pair could be
        # pinned.  This is transient and the client should retry (GET/POST
        # with the same branch names).
        raise HTTPException(
            status_code=503,
            detail={
                "error": "branch_state_conflict",
                "retryable": True,
                "message": str(exc),
                "attempts": exc.attempts,
                "observations": exc.observations,
            },
            headers={"Retry-After": "1"},
        ) from exc
    except UnknownBranchError as exc:
        raise HTTPException(status_code=404, detail={"error": "unknown_branch", "message": str(exc)}) from exc
    except GitOperationError as exc:
        raise HTTPException(status_code=502, detail={"error": "git_operation_failed", "message": str(exc)}) from exc
    return ResolveResponse(**outcome.to_response())


@app.get("/healthz", tags=["meta"], summary="健康检查与样例仓库状态")
def healthz(resolver: MergeBaseResolver = Depends(get_resolver)) -> dict:
    repo_exists = settings.sample_repo_path.exists() and (settings.sample_repo_path / ".git").exists()
    branches: list[str] = []
    if repo_exists:
        try:
            branches = [b["name"] for b in resolver.list_branches()]
        except GitOperationError:
            branches = []
    return {
        "status": "ok" if repo_exists else "degraded",
        "sample_repo": str(settings.sample_repo_path),
        "repo_exists": repo_exists,
        "branches": branches,
    }


@app.get("/api/v1/branches", response_model=list[BranchInfo], tags=["query"],
         summary="列出样例仓库中的分支（供 /docs 下拉与前端选择）")
def list_branches(resolver: MergeBaseResolver = Depends(get_resolver)) -> list[BranchInfo]:
    try:
        return [BranchInfo(**b) for b in resolver.list_branches()]
    except GitOperationError as exc:
        raise HTTPException(status_code=502, detail={"error": "git_operation_failed", "message": str(exc)}) from exc


@app.get("/api/v1/resolve", response_model=ResolveResponse, tags=["query"],
         summary="按分支与加深额度查询唯一合并基点及改动文件（/docs 可直接试用）")
def resolve_get(
    target_branch: str = Query(
        "main",
        description="目标分支（CI 基准分支）。受理时与 source_branch 在同一时刻固定为完整 SHA 对。",
        examples=["main"],
    ),
    source_branch: str = Query(
        "feature/login",
        description="提交分支（被评估的改动分支）。受理时与 target_branch 在同一时刻固定为完整 SHA 对。",
        examples=["feature/login"],
    ),
    budget: int = Query(
        8, ge=0, le=settings.max_budget,
        description="两端合计可加深的历史层数（轮询分配，目标端先开始；0 = 仅深度 1 浅克隆）。",
    ),
    target_sha: str | None = Query(
        None,
        pattern=r"^[0-9a-fA-F]{40}$",
        description="可选：显式固定目标端 40 位 SHA（须与 source_sha 同时给出），用于复现固定后推进。",
    ),
    source_sha: str | None = Query(
        None,
        pattern=r"^[0-9a-fA-F]{40}$",
        description="可选：显式固定提交侧 40 位 SHA（须与 target_sha 同时给出），用于复现固定后推进。",
    ),
    resolver: MergeBaseResolver = Depends(get_resolver),
) -> ResolveResponse:
    return _run_resolve(
        resolver, target_branch, source_branch, budget,
        target_sha=target_sha, source_sha=source_sha,
    )


@app.post("/api/v1/resolve", response_model=ResolveResponse, tags=["query"],
          summary="以 JSON 报文受理查询（与 GET 等价，便于 CI 集成）")
def resolve_post(
    body: ResolveRequest,
    resolver: MergeBaseResolver = Depends(get_resolver),
) -> ResolveResponse:
    return _run_resolve(
        resolver, body.target_branch, body.source_branch, body.budget,
        target_sha=body.target_sha, source_sha=body.source_sha,
    )


@app.get("/", response_class=HTMLResponse, include_in_schema=False,
         summary="简易查询页面")
def index() -> HTMLResponse:
    if WEB_INDEX.exists():
        return HTMLResponse(WEB_INDEX.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>CI merge-base service</h1><p>Open <a href='/docs'>/docs</a>.</p>")


def _build_openapi() -> dict:
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    # Inject the real branch names as enums so /docs renders dropdowns.
    branch_names: list[str] = []
    try:
        resolver = get_resolver()
        branch_names = [b["name"] for b in resolver.list_branches()]
    except Exception:  # noqa: BLE001 - schema customization must never break startup
        branch_names = []

    get_op = (
        schema.get("paths", {})
        .get("/api/v1/resolve", {})
        .get("get", {})
    )
    for param in get_op.get("parameters", []):
        if param.get("name") in ("target_branch", "source_branch") and branch_names:
            param.setdefault("schema", {})
            param["schema"]["enum"] = branch_names
            if param["name"] == "target_branch" and "main" in branch_names:
                param["schema"]["default"] = "main"
            if param["name"] == "source_branch" and "feature/login" in branch_names:
                param["schema"]["default"] = "feature/login"
    return schema


app.openapi = _build_openapi  # type: ignore[method-assign]
