"""Runtime configuration (environment variables with sensible local defaults)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _default_sample_repo() -> Path:
    env = os.getenv("SAMPLE_REPO_PATH")
    if env:
        return Path(env)
    local_fixture = PROJECT_ROOT / "data" / "sample-repo"
    if local_fixture.exists():
        return local_fixture
    # Container image builds the fixture at /data/sample-repo.
    return Path("/data/sample-repo")


@dataclass(frozen=True)
class Settings:
    sample_repo_path: Path = _default_sample_repo()
    work_root: Path = Path(os.getenv("QUERY_WORKROOT", "/tmp/ci-mergebase-queries"))
    host: str = os.getenv("HOST", "0.0.0.0")
    port: int = int(os.getenv("PORT", "8000"))
    max_budget: int = int(os.getenv("MAX_DEEPEN_BUDGET", "100"))


settings = Settings()
