"""Pytest fixtures: build a fresh deterministic sample per test session and
wire the FastAPI app to a per-test resolver with an isolated work root."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Build the sample BEFORE importing app.config so the default settings (and
# the /docs OpenAPI enum customization) point at the test fixture.
FIXTURE_ROOT = Path(tempfile.mkdtemp(prefix="ci-mb-pytest-"))
FIXTURE_REPO = FIXTURE_ROOT / "sample-repo"

from app.fixture import build_sample_repo  # noqa: E402

SAMPLE_INFO = build_sample_repo(FIXTURE_REPO)
os.environ["SAMPLE_REPO_PATH"] = str(FIXTURE_REPO)
os.environ["QUERY_WORKROOT"] = str(FIXTURE_ROOT / "work-default")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.gitops import MergeBaseResolver  # noqa: E402
from app.main import app, get_resolver  # noqa: E402


@pytest.fixture(scope="session")
def sample_info() -> dict:
    return SAMPLE_INFO


@pytest.fixture()
def resolver(sample_info: dict, tmp_path: Path) -> MergeBaseResolver:
    return MergeBaseResolver(sample_info["path"], tmp_path / "query-work")


@pytest.fixture()
def client(resolver: MergeBaseResolver):
    app.dependency_overrides[get_resolver] = lambda: resolver
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
