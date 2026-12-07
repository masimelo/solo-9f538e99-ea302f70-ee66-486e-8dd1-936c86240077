FROM python:3.11-slim-bookworm

# git is required for the shallow-clone / deepen logic and for building the
# bundled merge-commit sample at image build time.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    SAMPLE_REPO_PATH=/data/sample-repo \
    QUERY_WORKROOT=/tmp/ci-mergebase-queries \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app

# Install dependencies first for better layer caching.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application code and the deterministic sample builder.
COPY app ./app
COPY scripts ./scripts

# Bake the local Git sample (with merge commits) into the image.
RUN python scripts/build_sample_repo.py --target /data/sample-repo

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=6 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3); sys.exit(0 if r.status == 200 else 1)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
