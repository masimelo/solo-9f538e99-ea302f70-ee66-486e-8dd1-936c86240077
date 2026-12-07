"""Deterministic builder for the bundled local Git sample.

The sample is a small Python-ish project with two long-lived branches and
**two merge commits**, designed so that a depth-1 shallow clone cannot see
the true merge base of ``main`` and ``feature/login``.

Topology (dates are fixed so the generated SHAs are reproducible)::

    main (target)
      R init ─ A1 settings ─ A2 db ─ A3 models ─ A4 auth_core
                                                     │
      feature/payments branches at A2:               │
          A2 ─ P1 billing ─ P2 invoice               │
                 └──────── MP (--no-ff merge payments into main, parents A4,P2)
                            └ M5 wire payments ─ M6 tracing middleware
                                                          │
      feature/login branches at A4:                       │
          A4 ─ L1 login endpoint ─ L2 security           │
                 └──────── ML (--no-ff merge main@M6 into login, parents L2,M6)
                            └ L3 harden + settings ttl ─ L4 login tests  (source tip F)
      main after the login merge:                         │
          M6 ─ T tune settings (timeout 60)  (target tip A)

The unique true merge base of A=main@T and B=feature/login@L4 is **M6**
(``main: add tracing middleware``), because ML merged main exactly at M6,
while T was committed afterwards.  A depth-1 clone only knows T, F and the
payments tip and therefore fails to find any common ancestor.

The builder is stdlib-only so it can run inside the Docker image at build
time and inside the test suite.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

BUILDER_NAME = "Sample Builder"
BUILDER_EMAIL = "sample-builder@example.com"

# Fixed author/committer dates keep the fixture reproducible.
DATES = {
    "R": "2026-01-01T09:00:00+0000",
    "A1": "2026-01-02T09:00:00+0000",
    "A2": "2026-01-03T09:00:00+0000",
    "A3": "2026-01-04T09:00:00+0000",
    "A4": "2026-01-05T09:00:00+0000",
    "P1": "2026-01-06T09:00:00+0000",
    "P2": "2026-01-07T09:00:00+0000",
    "MP": "2026-01-08T09:00:00+0000",
    "M5": "2026-01-09T09:00:00+0000",
    "M6": "2026-01-10T09:00:00+0000",
    "L1": "2026-01-12T09:00:00+0000",
    "L2": "2026-01-13T09:00:00+0000",
    "ML": "2026-01-14T09:00:00+0000",
    "L3": "2026-01-15T09:00:00+0000",
    "L4": "2026-01-16T09:00:00+0000",
    "T": "2026-01-17T09:00:00+0000",
}

TARGET_BRANCH = "main"
SOURCE_BRANCH = "feature/login"
EXTRA_BRANCH = "feature/payments"
# Expected scenario anchors (subject substrings are used by tests).
MERGE_BASE_SUBJECT = "main: add tracing middleware"


class FixtureError(RuntimeError):
    pass


def _git(args: list[str], cwd: Path, env: dict[str, str] | None = None,
         check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args], cwd=str(cwd), env=env,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if check and proc.returncode != 0:
        raise FixtureError(
            f"git {' '.join(args)} failed (rc={proc.returncode}) in {cwd}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def _date_env(date: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_DATE": date,
        "GIT_COMMITTER_DATE": date,
        "GIT_AUTHOR_NAME": BUILDER_NAME,
        "GIT_AUTHOR_EMAIL": BUILDER_EMAIL,
        "GIT_COMMITTER_NAME": BUILDER_NAME,
        "GIT_COMMITTER_EMAIL": BUILDER_EMAIL,
    })
    return env


def _write(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _commit(repo: Path, message: str, date_key: str) -> str:
    env = _date_env(DATES[date_key])
    _git(["add", "-A"], cwd=repo, env=env)
    _git(["commit", "-m", message], cwd=repo, env=env)
    return _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()


def _merge(repo: Path, branch: str, message: str, date_key: str) -> str:
    env = _date_env(DATES[date_key])
    _git(["merge", "--no-ff", branch, "-m", message], cwd=repo, env=env)
    return _git(["rev-parse", "HEAD"], cwd=repo).stdout.strip()


def build_sample_repo(target: str | Path) -> dict[str, Any]:
    """Create (or rebuild) the sample Git repository at ``target``.

    Returns a dict with the pinned SHAs of the scenario anchors.
    """
    target = Path(target).resolve()
    if target.exists():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True)

    _git(["init", "-b", TARGET_BRANCH], cwd=target)
    _git(["config", "user.name", BUILDER_NAME], cwd=target)
    _git(["config", "user.email", BUILDER_EMAIL], cwd=target)
    _git(["config", "commit.gpgsign", "false"], cwd=target)
    # The service fetches ancestor commits by SHA one layer at a time.
    # Reachability is enough for every requested SHA, but allow both for
    # robustness in local/container transports.
    _git(["config", "uploadpack.allowReachableSHA1InWant", "true"], cwd=target)
    _git(["config", "uploadpack.allowAnySHA1InWant", "true"], cwd=target)

    # ---- main: base skeleton -------------------------------------------------
    _write(target, "README.md",
           "# CI merge-base sample\n\n"
           "Local Git fixture for the merge-base change-file query service.\n"
           "Branches: `main` (target) and `feature/login` (commit side).\n")
    _write(target, "app/__init__.py", "")
    _write(target, "app/main.py",
           "from app.settings import SETTINGS\n\n"
           "def home():\n"
           "    return {'service': 'ci-mergebase', 'env': SETTINGS['env']}\n")
    _write(target, "tests/__init__.py", "")
    _write(target, "tests/test_smoke.py",
           "def test_smoke():\n"
           "    assert 1 + 1 == 2\n")
    shas: dict[str, str] = {"R": _commit(target, "init: project skeleton", "R")}

    _write(target, "app/settings.py",
           "SETTINGS = {'env': 'prod', 'timeout': 30}\n")
    _write(target, "app/main.py",
           "from app.settings import SETTINGS\n\n"
           "def home():\n"
           "    return {\n"
           "        'service': 'ci-mergebase',\n"
           "        'env': SETTINGS['env'],\n"
           "        'timeout': SETTINGS['timeout'],\n"
           "    }\n")
    shas["A1"] = _commit(target, "main: add settings module", "A1")

    _write(target, "app/db.py",
           "def connect():\n"
           "    return 'db-connection'\n")
    shas["A2"] = _commit(target, "main: add database layer", "A2")

    _write(target, "app/models.py",
           "class User:\n"
           "    \"\"\"User model.\"\"\"\n"
           "    pass\n")
    shas["A3"] = _commit(target, "main: add user model", "A3")

    _write(target, "app/auth_core.py",
           "def authenticate(user, token):\n"
           "    return token == 'ok'\n")
    shas["A4"] = _commit(target, "main: add auth core", "A4")

    # ---- feature/payments (merged into main via a --no-ff merge) -------------
    _git(["branch", EXTRA_BRANCH, shas["A2"]], cwd=target)
    _git(["checkout", EXTRA_BRANCH], cwd=target)
    _write(target, "app/payments.py",
           "def charge(amount):\n"
           "    return {'charged': amount}\n")
    shas["P1"] = _commit(target, "payments: add billing module", "P1")
    _write(target, "app/invoice.py",
           "def invoice(order_id):\n"
           "    return f'invoice-{order_id}'\n")
    shas["P2"] = _commit(target, "payments: add invoice module", "P2")

    _git(["checkout", TARGET_BRANCH], cwd=target)
    shas["MP"] = _merge(target, EXTRA_BRANCH,
                        "Merge branch 'feature/payments' into main", "MP")

    _write(target, "app/main.py",
           "from app.settings import SETTINGS\n"
           "from app.payments import charge\n\n"
           "def home():\n"
           "    return {'service': 'ci-mergebase', 'env': SETTINGS['env']}\n\n"
           "def pay(amount):\n"
           "    return charge(amount)\n")
    shas["M5"] = _commit(target, "main: wire payments into application", "M5")

    _write(target, "app/middleware.py",
           "def add_tracing(app):\n"
           "    return app\n")
    shas["M6"] = _commit(target, MERGE_BASE_SUBJECT, "M6")

    # ---- feature/login branched at A4 ----------------------------------------
    _git(["branch", SOURCE_BRANCH, shas["A4"]], cwd=target)
    _git(["checkout", SOURCE_BRANCH], cwd=target)
    _write(target, "app/routers/__init__.py", "")
    _write(target, "app/routers/login.py",
           "def login(username, password):\n"
           "    return {'token': 'demo', 'user': username}\n")
    shas["L1"] = _commit(target, "login: add login endpoint", "L1")

    _write(target, "app/security.py",
           "def hash_password(password):\n"
           "    return 'hashed'\n\n"
           "def issue_token(user):\n"
           "    return 'tok'\n")
    shas["L2"] = _commit(target, "login: add password hashing and tokens", "L2")

    # Merge main **at M6** into the login branch.  This is what moves the
    # true merge base to M6; the target tip T is created only afterwards.
    shas["ML"] = _merge(target, TARGET_BRANCH,
                        "Merge branch 'main' into feature/login", "ML")

    # Post-merge login work: touches brand-new login files AND a shared file
    # (settings.py) so the M6..F diff contains both additions and a modify.
    _write(target, "app/routers/login.py",
           "from app.security import hash_password\n\n"
           "def login(username, password):\n"
           "    if not username or not password:\n"
           "        raise ValueError('credentials are required')\n"
           "    return {'token': 'demo', 'user': username}\n\n"
           "def reset_password(email):\n"
           "    return {'reset': True, 'email': email}\n")
    _write(target, "app/security.py",
           "def hash_password(password):\n"
           "    return 'sha256-' + password\n\n"
           "def issue_token(user):\n"
           "    return 'tok-' + user\n")
    _write(target, "app/settings.py",
           "SETTINGS = {'env': 'prod', 'timeout': 30,\n"
           "             'login_token_ttl': 3600}\n")
    shas["L3"] = _commit(target, "login: harden credentials and add reset flow", "L3")

    _write(target, "tests/test_login.py",
           "from app.routers.login import login\n\n"
           "def test_login_ok():\n"
           "    assert login('alice', 'secret')['token'] == 'demo'\n")
    shas["L4"] = _commit(target, "login: add login endpoint tests", "L4")
    shas["F"] = shas["L4"]

    # ---- Target tip advances AFTER the login branch merged main@M6 -----------
    _git(["checkout", TARGET_BRANCH], cwd=target)
    _write(target, "app/settings.py",
           "SETTINGS = {'env': 'prod', 'timeout': 60, 'retries': 3}\n")
    shas["T"] = _commit(target, "main: tune settings for production", "T")

    # Leave the repository on the target branch (as a normal clone would see
    # main as HEAD).
    _git(["checkout", TARGET_BRANCH], cwd=target)

    true_base = _git(["merge-base", shas["T"], shas["F"]], cwd=target).stdout.strip()

    return {
        "path": str(target),
        "target_branch": TARGET_BRANCH,
        "source_branch": SOURCE_BRANCH,
        "extra_branch": EXTRA_BRANCH,
        "target_sha": shas["T"],
        "source_sha": shas["F"],
        "expected_merge_base_sha": shas["M6"],
        "actual_merge_base_sha": true_base,
        "anchors": shas,
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Build the local CI merge-base sample Git repo")
    parser.add_argument("--target", default=None,
                        help="destination directory (default: data/sample-repo next to project root)")
    args = parser.parse_args(argv)

    if args.target:
        target = Path(args.target)
    else:
        root = Path(__file__).resolve().parent.parent
        target = root / "data" / "sample-repo"

    info = build_sample_repo(target)
    print(f"[fixture] sample repository ready at {info['path']}")
    print(f"[fixture] target {info['target_branch']} = {info['target_sha']}")
    print(f"[fixture] source {info['source_branch']} = {info['source_sha']}")
    print(f"[fixture] unique merge base = {info['actual_merge_base_sha']} "
          f"(expected M6 {info['expected_merge_base_sha']})")
    if info["actual_merge_base_sha"] != info["expected_merge_base_sha"]:
        print("[fixture] WARNING: topology expectation mismatch", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
