# syntax=docker/dockerfile:1

# Python 3.13 slim, multi-arch index digest pinned on 2026-12-02.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    DEBIAN_FRONTEND=noninteractive \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

# Worker checkout needs git over HTTPS (ca-certificates for TLS). Versions are
# pinned to the Debian 13.8 (trixie) snapshot of the base image digest above;
# bump them together with the digest. Pinning only the image would let a later
# apt mirror change the worker runtime silently.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates=20250419+deb13u1 \
        git=1:2.47.3-0+deb13u1 \
    && rm -rf /var/lib/apt/lists/*

# uv is pinned to the version used to produce uv.lock. No secrets are baked
# into the image: runtime configuration comes from the environment.
RUN pip install --no-cache-dir "uv==0.12.5"

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

RUN groupadd --gid 10001 reviewer \
    && useradd --uid 10001 --gid reviewer --create-home reviewer \
    && mkdir -p /var/lib/reviewer/runs \
    && chown -R reviewer:reviewer /var/lib/reviewer

USER reviewer

EXPOSE 8000

# --factory keeps settings loading at process start, not module import.
CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
