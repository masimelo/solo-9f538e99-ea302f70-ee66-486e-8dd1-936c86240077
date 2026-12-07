"""Shallow-history aware merge-base resolution.

The service answers one question per request:

    Given target branch A and commit branch B (pinned to full SHAs at
    acceptance time), start from a **real depth-1 shallow clone** of the
    bundled sample and spend a total budget of ``budget`` ancestor layers
    across the two ends, fetching one layer at a time per side.  After every
    layer we re-check whether the *unique* merge base can be established:

      * ``git merge-base --all A B`` reports exactly one commit M;
      * M is not a shallow cut boundary (its parent edges are present);
      * an independent DAG traversal over the same available graph agrees.

    If that holds we return M and ``git diff --name-status M B`` (changes from
    the verified base to the commit side).  Otherwise we return an explicit
    ``unverified`` result and the caller is told to run the full test suite.

Why layer fetches by parent SHA instead of ``git fetch --deepen=1``?

    ``git fetch --deepen=1`` advances the shallow cut of the *whole* clone
    (every branch tip), so a single fetch cannot be attributed to one end and
    the per-end layer accounting required by the API would be fiction.  Here
    each side keeps its own frontier; one layer expands that frontier to its
    raw parent-generation commits and fetches exactly the missing commits with
    ``git fetch --depth=1 <origin> <sha>...`` — one real supplemental fetch
    per layer (possibly fetching several merge-parent commits in one call).

    Targets are cloned/fetched through a ``file://`` URL on purpose: a plain
    local path makes git use the local transport which hard-links the whole
    object store and silently ignores ``--depth`` (no ``.git/shallow`` is
    written).  ``file://`` forces git-upload-pack and genuine shallow
    semantics.

The per-request clone lives in a private temporary directory and is removed
when the request finishes (unless ``keep_workdir`` is set, used by debugging).
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

Side = Literal["target", "source"]
Status = Literal["verified", "unverified"]

RECOMMEND_SELECTIVE = "selective_test_selection"
RECOMMEND_FULL = "run_full_test_suite"


class UnknownBranchError(KeyError):
    """Raised when a requested branch does not exist in the origin sample."""


class GitOperationError(RuntimeError):
    """Raised when a required git invocation fails."""


@dataclass
class FetchRecord:
    seq: int
    side: Side
    layer: int  # 1-based layer index on this side
    generation_shas: list[str]          # the parent generation of this layer
    missing_shas: list[str]            # SHAs that had to be fetched
    fetch_invoked: bool                # whether a git fetch was actually run
    added_commit_count: int            # new commits reachable via refs afterwards
    ok: bool
    detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResolveOutcome:
    status: Status
    target_ref: str
    source_ref: str
    target_sha: str
    source_sha: str
    target_subject: str
    source_subject: str
    budget: int
    target_layers: int
    source_layers: int
    fetch_log: list[FetchRecord] = field(default_factory=list)
    initial_clone: dict[str, Any] = field(default_factory=dict)
    merge_base_sha: str | None = None
    merge_base_subject: str | None = None
    all_merge_bases: list[str] = field(default_factory=list)
    candidate_is_shallow_boundary: bool | None = None
    python_crosscheck_match: bool | None = None
    changed_files: list[dict[str, Any]] = field(default_factory=list)
    diff_stat: dict[str, int] | None = None
    blockers: list[str] = field(default_factory=list)
    reason: str | None = None
    recommendation: str = RECOMMEND_FULL
    elapsed_ms: int = 0
    workdir: str | None = None

    @property
    def supplemental_fetch_count(self) -> int:
        return sum(1 for rec in self.fetch_log if rec.fetch_invoked)

    @property
    def total_layers(self) -> int:
        return self.target_layers + self.source_layers

    def to_response(self) -> dict[str, Any]:
        base = None
        if self.merge_base_sha is not None:
            base = {
                "sha": self.merge_base_sha,
                "short_sha": self.merge_base_sha[:10],
                "subject": self.merge_base_subject,
            }
        return {
            "status": self.status,
            "message": (
                "已查实唯一合并基点，可按基点到提交侧的改动文件选择测试。"
                if self.status == "verified"
                else "浅历史额度内无法查实唯一合并基点，建议运行全量测试。"
            ),
            "pinned": {
                "target": {"ref": self.target_ref, "sha": self.target_sha,
                           "short_sha": self.target_sha[:10], "subject": self.target_subject},
                "source": {"ref": self.source_ref, "sha": self.source_sha,
                           "short_sha": self.source_sha[:10], "subject": self.source_subject},
            },
            "merge_base": base,
            "changed_files": self.changed_files,
            "diff_stat": self.diff_stat,
            "deepening": {
                "budget": self.budget,
                "total_layers": self.total_layers,
                "target_layers": self.target_layers,
                "source_layers": self.source_layers,
                "budget_remaining": max(0, self.budget - self.total_layers),
                "supplemental_fetch_count": self.supplemental_fetch_count,
                "fetch_log": [rec.to_dict() for rec in self.fetch_log],
                "initial_clone": self.initial_clone,
            },
            "verification": {
                "criterion": (
                    "git merge-base --all 唯一候选 M；M 不在 .git/shallow 截断集合中"
                    "（其父提交对象均已存在）；内置 DAG 复核结果与 git 一致。"
                ),
                "merge_bases_all": self.all_merge_bases,
                "candidate_is_shallow_boundary": self.candidate_is_shallow_boundary,
                "python_crosscheck_match": self.python_crosscheck_match,
                "blockers": self.blockers,
            },
            "reason": self.reason,
            "recommendation": self.recommendation,
            "recommendation_text": (
                "可以只运行与 changed_files 相关的测试（已返回基点到提交侧的改动清单）。"
                if self.status == "verified"
                else "建议对本次改动运行全量测试；也可提高 deepen 层数后重试，或对样例仓库执行完整克隆。"
            ),
            "elapsed_ms": self.elapsed_ms,
            "workdir": self.workdir,
        }


class MergeBaseResolver:
    """Runs one shallow-clone merge-base resolution per request."""

    def __init__(self, origin_repo: str | Path, work_root: str | Path,
                 git_binary: str = "git") -> None:
        self.origin = Path(origin_repo).resolve()
        self.work_root = Path(work_root)
        self.git = git_binary
        self.work_root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ git 基建
    def _run(self, args: list[str], cwd: Path | str | None = None,
             check: bool = True, timeout: int = 180,
             env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        try:
            proc = subprocess.run(
                [self.git, *args], cwd=str(cwd) if cwd else None, env=env,
                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitOperationError(f"git {' '.join(args)} timed out after {timeout}s") from exc
        if check and proc.returncode != 0:
            raise GitOperationError(
                f"git {' '.join(args)} failed (rc={proc.returncode}, cwd={cwd})\n"
                f"stdout: {proc.stdout[-2000:]}\nstderr: {proc.stderr[-2000:]}"
            )
        return proc

    def origin_uri(self) -> str:
        # file:// URL forces the git-upload-pack transport -> real shallow clone.
        return self.origin.as_uri()

    # ------------------------------------------------------------- 端点固定/列举
    def list_branches(self) -> list[dict[str, str]]:
        proc = self._run([
            "for-each-ref", "--format=%(refname:short)%09%(objectname)%09%(subject)",
            "refs/heads",
        ], cwd=self.origin)
        branches: list[dict[str, str]] = []
        for line in proc.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) == 3:
                name, sha, subject = parts
            else:
                name, sha = line.split("\t", 1)
                subject = ""
            branches.append({"name": name, "sha": sha, "subject": subject})
        return branches

    def pin_branch(self, branch: str) -> tuple[str, str]:
        """Resolve a branch name in the FULL origin repo and pin its tip SHA."""
        if not branch or any(ch in branch for ch in (
            "..", " ", "\n", "\t", "~", "^", ":", "?", "*", "[", "\\"
        )):
            raise UnknownBranchError(f"非法分支名: {branch!r}")
        proc = self._run(["rev-parse", "--verify", f"refs/heads/{branch}"],
                         cwd=self.origin, check=False)
        if proc.returncode != 0:
            available = ", ".join(b["name"] for b in self.list_branches())
            raise UnknownBranchError(
                f"分支 {branch!r} 不存在于样例仓库 {self.origin}；可用分支：{available}"
            )
        sha = proc.stdout.strip()
        subject = self._run(["log", "-1", "--format=%s", sha], cwd=self.origin).stdout.strip()
        return sha, subject

    # ------------------------------------------------------------- 浅克隆与层推进
    def _create_shallow_clone(self, clone_dir: Path) -> dict[str, Any]:
        uri = self.origin_uri()
        proc = self._run([
            "clone", "--quiet", "--depth=1", "--no-single-branch", "--no-tags",
            uri, str(clone_dir),
        ], check=False)
        if proc.returncode != 0:
            raise GitOperationError(
                f"深度 1 浅克隆失败: {uri}\n{proc.stderr}"
            )
        shallow_file = clone_dir / ".git" / "shallow"
        if not shallow_file.exists() or not shallow_file.read_text().strip():
            # This is the local-path-hardlink trap: depth was ignored.
            raise GitOperationError(
                f"浅克隆未生成 .git/shallow（{shallow_file} 缺失或为空）；"
                f"请确认通过 file:// 传输克隆，而不是本地路径硬链接。"
            )
        boundaries = sorted({
            line.strip() for line in shallow_file.read_text().splitlines() if line.strip()
        })
        return {
            "command": "git clone --depth=1 --no-single-branch --no-tags file://<sample> <tmp>",
            "transport": "file:// (git-upload-pack, genuine shallow)",
            "shallow_boundary_count": len(boundaries),
            "shallow_boundaries": boundaries,
        }

    def _raw_parents(self, sha: str, repo: Path) -> list[str]:
        """Read parent SHAs straight from the commit object (shallow grafts do
        not rewrite the object buffer, unlike ``git rev-list``)."""
        proc = self._run(["cat-file", "commit", sha], cwd=repo)
        parents: list[str] = []
        for line in proc.stdout.splitlines():
            if line.startswith("parent "):
                parents.append(line[len("parent "):].strip())
            elif line == "":
                break
        return parents

    def _commit_present(self, sha: str, repo: Path) -> bool:
        proc = self._run(["cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo, check=False)
        return proc.returncode == 0

    def _commit_objects(self, repo: Path) -> set[str]:
        """All commit objects in the object store (independent of refs and
        shallow grafts, so a just-fetched layer commit is counted even before
        the shallow boundary is reconciled)."""
        proc = self._run([
            "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)",
        ], cwd=repo)
        commits: set[str] = set()
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == "commit":
                commits.add(parts[0])
        return commits

    def _read_shallow(self, repo: Path) -> set[str]:
        path = repo / ".git" / "shallow"
        if not path.exists():
            return set()
        return {line.strip() for line in path.read_text().splitlines() if line.strip()}

    def _write_shallow(self, repo: Path, shas: set[str]) -> None:
        path = repo / ".git" / "shallow"
        path.write_text("".join(f"{s}\n" for s in sorted(shas)), encoding="utf-8")

    def reconcile_shallow(self, repo: Path, extra: list[str] | set[str] = ()) -> set[str]:
        """Make ``.git/shallow`` describe the real cut.

        Targeted ``git fetch --depth=1 <sha>`` calls add their wanted commits
        to the shallow file but never remove previous boundary entries even
        after their parents arrive.  We prune every boundary whose parent
        commit objects are all present (the graft is no longer needed) and
        ensure the current frontier generations are recorded.  Any remaining
        boundary is a commit with at least one missing parent, which is
        exactly where history is still truncated.
        """
        shallow = self._read_shallow(repo)
        shallow.update(extra)
        kept: set[str] = set()
        for sha in shallow:
            if not self._commit_present(sha, repo):
                # Object vanished? Keep the marker out; nothing to graft.
                continue
            parents = self._raw_parents(sha, repo)
            if parents and all(self._commit_present(p, repo) for p in parents):
                continue  # full parent edges available -> not a cut anymore
            kept.add(sha)
        self._write_shallow(repo, kept)
        return kept

    def _advance_layer(self, repo: Path, side: Side, layer_no: int,
                       frontier: list[str], seq: int) -> tuple[list[str], FetchRecord]:
        """Expand one side's frontier by one ancestor generation.

        Returns the new frontier (the parent-generation commits) and the
        fetch record.  Exactly one ``git fetch`` is issued when at least one
        generation commit is missing; otherwise no fetch is needed.
        """
        generation: list[str] = []
        for commit in frontier:
            for parent in self._raw_parents(commit, repo):
                if parent not in generation:
                    generation.append(parent)

        missing = [sha for sha in generation if not self._commit_present(sha, repo)]
        before = self._commit_objects(repo)
        fetch_invoked = False
        ok = True
        detail: str | None = None

        if missing:
            fetch_invoked = True
            proc = self._run(
                ["fetch", "--quiet", "--no-tags", "--depth=1", self.origin_uri(), *missing],
                cwd=repo, check=False, timeout=300,
            )
            ok = proc.returncode == 0
            if not ok:
                raise GitOperationError(
                    f"按层补取失败（{side} 第 {layer_no} 层）: {missing}\n{proc.stderr}"
                )
            detail = proc.stderr.strip() or None

        after = self._commit_objects(repo)
        added = sorted(after - before)
        # The new cut is this generation; reconcile graft markers.
        self.reconcile_shallow(repo, extra=generation)

        record = FetchRecord(
            seq=seq,
            side=side,
            layer=layer_no,
            generation_shas=generation,
            missing_shas=missing,
            fetch_invoked=fetch_invoked,
            added_commit_count=len(added),
            ok=ok,
            detail=detail,
        )
        return generation, record

    # ------------------------------------------------------------- 基点核验
    def _git_merge_bases(self, repo: Path, a: str, b: str) -> list[str]:
        proc = self._run(["merge-base", "--all", a, b], cwd=repo, check=False)
        if proc.returncode != 0:
            return []
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def _python_merge_bases(self, repo: Path, a: str, b: str) -> list[str]:
        """Independent maximal-common-ancestor computation over the objects
        actually present, mirroring shallow grafts (shallow commits are roots)."""
        shallow = self._read_shallow(repo)
        cache: dict[str, list[str] | None] = {}

        def parents_of(sha: str) -> list[str]:
            if sha in cache:
                return cache[sha] or []
            if sha in shallow:
                cache[sha] = []
                return []
            raw = self._raw_parents(sha, repo)
            effective = [p for p in raw if self._commit_present(p, repo)]
            cache[sha] = effective
            return effective

        def ancestors(start: str) -> set[str]:
            seen: set[str] = set()
            stack = [start]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(parents_of(cur))
            return seen

        anc_a = ancestors(a)
        anc_b = ancestors(b)
        common = anc_a & anc_b
        if not common:
            return []

        def is_ancestor(candidate: str, descendant: str) -> bool:
            """True if candidate is reachable from descendant via parent edges."""
            seen: set[str] = set()
            stack = [descendant]
            while stack:
                cur = stack.pop()
                if cur == candidate:
                    return True
                if cur in seen:
                    continue
                seen.add(cur)
                stack.extend(parents_of(cur))
            return False

        maximal: list[str] = []
        for c in common:
            dominated = any(c != d and is_ancestor(c, d) for d in common)
            if not dominated:
                maximal.append(c)
        return sorted(maximal)

    def _verify(self, repo: Path, a: str, b: str,
                candidates: list[str]) -> dict[str, Any]:
        shallow = self._read_shallow(repo)
        blockers: list[str] = []
        cross_match: bool | None = None
        boundary_flag: bool | None = None

        py_mb = self._python_merge_bases(repo, a, b)
        cross_match = set(py_mb) == set(candidates)

        if len(candidates) == 0:
            blockers.append(
                "git merge-base --all 未返回共同祖先：当前浅历史仍在两端分叉点之前被截断，"
                "真正的合并基点尚未进入本地对象库。"
            )
        elif len(candidates) > 1:
            blockers.append(
                f"git merge-base --all 返回 {len(candidates)} 个合并基点 "
                f"({', '.join(s[:10] for s in candidates)})，存在交叉合并/多基点，无法确认唯一。"
            )
        else:
            m = candidates[0]
            boundary_flag = m in shallow
            if boundary_flag:
                blockers.append(
                    f"候选基点 {m[:10]} 仍位于 .git/shallow 截断边界上，"
                    "其更老历史未取全，不能排除截断图中存在另一个真正的合并基点。"
                )
            if not cross_match:
                blockers.append(
                    f"内置 DAG 复核得到 {[s[:10] for s in py_mb]}，"
                    f"与 git 结果 {[s[:10] for s in candidates]} 不一致，拒绝采信。"
                )
            if self._run(["merge-base", "--is-ancestor", m, a], cwd=repo,
                         check=False).returncode != 0:
                blockers.append("候选基点不是目标端祖先（内部一致性检查失败）。")
            if self._run(["merge-base", "--is-ancestor", m, b], cwd=repo,
                         check=False).returncode != 0:
                blockers.append("候选基点不是提交侧祖先（内部一致性检查失败）。")

        verified = len(candidates) == 1 and not blockers
        return {
            "verified": verified,
            "candidates": candidates,
            "python_merge_bases": py_mb,
            "candidate_is_shallow_boundary": boundary_flag,
            "python_crosscheck_match": cross_match,
            "blockers": blockers,
        }

    # ------------------------------------------------------------- 改动文件
    def _changed_files(self, repo: Path, base: str, source: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
        proc = self._run([
            "diff", "--name-status", "--find-renames=40%", base, source,
        ], cwd=repo)
        files: list[dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t")
            raw_status = parts[0]
            if raw_status.startswith(("R", "C")) and len(parts) >= 3:
                files.append({
                    "path": parts[2],
                    "old_path": parts[1],
                    "status": "renamed" if raw_status.startswith("R") else "copied",
                    "raw_status": raw_status,
                })
            else:
                status_map = {"A": "added", "M": "modified", "D": "deleted",
                              "T": "type_changed", "X": "unknown"}
                files.append({
                    "path": parts[1],
                    "old_path": None,
                    "status": status_map.get(raw_status[0], raw_status),
                    "raw_status": raw_status,
                })

        numstat = self._run(["diff", "--numstat", base, source], cwd=repo)
        insertions = deletions = 0
        for line in numstat.stdout.splitlines():
            cols = line.split("\t")
            if len(cols) >= 3 and cols[0].isdigit() and cols[1].isdigit():
                insertions += int(cols[0])
                deletions += int(cols[1])
        stat = {"files": len(files), "insertions": insertions, "deletions": deletions}
        return files, stat

    # ------------------------------------------------------------- 主流程
    def resolve(self, target_branch: str, source_branch: str, budget: int,
                keep_workdir: bool = False) -> ResolveOutcome:
        started = time.monotonic()
        target_sha, target_subject = self.pin_branch(target_branch)
        source_sha, source_subject = self.pin_branch(source_branch)

        outcome = ResolveOutcome(
            status="unverified",
            target_ref=target_branch, source_ref=source_branch,
            target_sha=target_sha, source_sha=source_sha,
            target_subject=target_subject, source_subject=source_subject,
            budget=max(0, int(budget)),
            target_layers=0, source_layers=0,
        )

        # Same endpoint on both sides: the tip itself is the trivial unique base.
        if target_sha == source_sha:
            outcome.status = "verified"
            outcome.merge_base_sha = target_sha
            outcome.merge_base_subject = target_subject
            outcome.all_merge_bases = [target_sha]
            outcome.candidate_is_shallow_boundary = False
            outcome.python_crosscheck_match = True
            outcome.changed_files = []
            outcome.diff_stat = {"files": 0, "insertions": 0, "deletions": 0}
            outcome.recommendation = RECOMMEND_SELECTIVE
            outcome.elapsed_ms = int((time.monotonic() - started) * 1000)
            return outcome

        query_id = uuid.uuid4().hex[:12]
        workdir = self.work_root / f"q-{query_id}"
        clone_dir = workdir / "repo"
        outcome.workdir = str(workdir)
        try:
            workdir.mkdir(parents=True, exist_ok=True)
            outcome.initial_clone = self._create_shallow_clone(clone_dir)

            frontiers: dict[Side, list[str]] = {
                "target": [target_sha],
                "source": [source_sha],
            }
            layers: dict[Side, int] = {"target": 0, "source": 0}
            seq = 0

            def side_at_root(side: Side) -> bool:
                frontier = frontiers[side]
                # A side is fully rooted when every commit in its current
                # generation has no parent commit (repository root reached).
                return bool(frontier) and all(
                    not self._raw_parents(commit, clone_dir) for commit in frontier
                )

            def evaluate() -> dict[str, Any]:
                candidates = self._git_merge_bases(clone_dir, target_sha, source_sha)
                return self._verify(clone_dir, target_sha, source_sha, candidates)

            verification = evaluate()
            if verification["verified"]:
                self._finalize_verified(outcome, clone_dir, verification, started)
                return outcome

            used = 0
            while used < outcome.budget:
                # Round-robin one layer per side, target first.  A side that
                # has already reached a root is skipped and its layer is spent
                # on the other side instead.
                preferred: Side = "target" if used % 2 == 0 else "source"
                if side_at_root(preferred):
                    other: Side = "source" if preferred == "target" else "target"
                    if side_at_root(other):
                        break
                    side = other
                else:
                    side = preferred

                seq += 1
                layer_no = layers[side] + 1
                new_frontier, record = self._advance_layer(
                    clone_dir, side, layer_no, frontiers[side], seq,
                )
                frontiers[side] = new_frontier
                layers[side] = layer_no
                outcome.fetch_log.append(record)
                used += 1

                verification = evaluate()
                if verification["verified"]:
                    outcome.target_layers = layers["target"]
                    outcome.source_layers = layers["source"]
                    self._finalize_verified(outcome, clone_dir, verification, started)
                    return outcome

            # Budget exhausted (or both sides fully rooted without a verifiable
            # result — with full graph this cannot happen, but stay conservative).
            outcome.target_layers = layers["target"]
            outcome.source_layers = layers["source"]
            outcome.all_merge_bases = verification["candidates"]
            outcome.candidate_is_shallow_boundary = verification["candidate_is_shallow_boundary"]
            outcome.python_crosscheck_match = verification["python_crosscheck_match"]
            outcome.blockers = verification["blockers"]
            outcome.status = "unverified"
            outcome.recommendation = RECOMMEND_FULL
            if outcome.budget == 0:
                outcome.reason = (
                    "加深额度为 0：服务仅创建了深度 1 的真实浅克隆，未进行任何补取；"
                    "深度 1 历史中两端没有可查实的唯一合并基点。"
                    + ("；".join(outcome.blockers) if outcome.blockers else "")
                )
            else:
                outcome.reason = (
                    f"两端合计 {outcome.budget} 层额度已用尽"
                    f"（目标端加深 {layers['target']} 层、提交侧加深 {layers['source']} 层，"
                    f"实际补取 {outcome.supplemental_fetch_count} 次），"
                    "仍不能查实唯一合并基点。"
                    + ("；".join(outcome.blockers) if outcome.blockers else "")
                    + " 浅历史下 git 可能漏报或给出截断边界上的候选，不能据此选测试。"
                )
            outcome.elapsed_ms = int((time.monotonic() - started) * 1000)
            return outcome
        finally:
            if not keep_workdir:
                shutil.rmtree(workdir, ignore_errors=True)

    def _finalize_verified(self, outcome: ResolveOutcome, repo: Path,
                           verification: dict[str, Any], started: float) -> None:
        base = verification["candidates"][0]
        outcome.status = "verified"
        outcome.merge_base_sha = base
        outcome.merge_base_subject = self._run(
            ["log", "-1", "--format=%s", base], cwd=repo).stdout.strip()
        outcome.all_merge_bases = verification["candidates"]
        outcome.candidate_is_shallow_boundary = verification["candidate_is_shallow_boundary"]
        outcome.python_crosscheck_match = verification["python_crosscheck_match"]
        outcome.blockers = verification["blockers"]
        outcome.changed_files, outcome.diff_stat = self._changed_files(
            repo, base, outcome.source_sha)
        outcome.recommendation = RECOMMEND_SELECTIVE
        outcome.reason = None
        outcome.elapsed_ms = int((time.monotonic() - started) * 1000)
