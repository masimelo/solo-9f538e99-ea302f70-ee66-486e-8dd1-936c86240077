"""Pydantic schemas for the merge-base query service."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ResolveRequest(BaseModel):
    target_branch: str = Field(
        ..., description="目标分支（CI 基准分支，例如 main）", examples=["main"])
    source_branch: str = Field(
        ..., description="提交分支（被评估的改动分支，例如 feature/login）",
        examples=["feature/login"])
    budget: int = Field(
        8, ge=0, le=100,
        description="两端合计可加深的历史层数（每一层 = 一次按代补取；0 表示只保留深度 1 克隆）",
    )


class BranchInfo(BaseModel):
    name: str
    sha: str
    subject: str


class FetchLogEntry(BaseModel):
    seq: int
    side: Literal["target", "source"]
    layer: int
    generation_shas: list[str]
    missing_shas: list[str]
    fetch_invoked: bool
    added_commit_count: int
    ok: bool
    detail: str | None = None


class ChangedFile(BaseModel):
    path: str
    old_path: str | None = None
    status: Literal["added", "modified", "deleted", "renamed", "copied", "type_changed", "unknown"]
    raw_status: str


class DiffStat(BaseModel):
    files: int
    insertions: int
    deletions: int


class MergeBaseInfo(BaseModel):
    sha: str
    short_sha: str
    subject: str


class PinnedEnd(BaseModel):
    ref: str
    sha: str
    short_sha: str
    subject: str


class DeepeningInfo(BaseModel):
    budget: int
    total_layers: int
    target_layers: int
    source_layers: int
    budget_remaining: int
    supplemental_fetch_count: int
    fetch_log: list[FetchLogEntry]
    initial_clone: dict


class VerificationInfo(BaseModel):
    criterion: str
    merge_bases_all: list[str]
    candidate_is_shallow_boundary: bool | None
    python_crosscheck_match: bool | None
    blockers: list[str]


class ResolveResponse(BaseModel):
    status: Literal["verified", "unverified"]
    message: str
    pinned: dict[str, PinnedEnd]
    merge_base: MergeBaseInfo | None
    changed_files: list[ChangedFile]
    diff_stat: DiffStat | None
    deepening: DeepeningInfo
    verification: VerificationInfo
    reason: str | None
    recommendation: Literal["selective_test_selection", "run_full_test_suite"]
    recommendation_text: str
    elapsed_ms: int
    workdir: str | None


class HealthResponse(BaseModel):
    status: str
    sample_repo: str
    repo_exists: bool
    branches: list[str]
