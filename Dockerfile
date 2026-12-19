FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 UV_SYSTEM_PYTHON=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# EXTRAS="rerank" adds the cross-encoder reranker (pulls torch; use a CUDA base image for GPU).
ARG EXTRAS=""
RUN if [ -n "$EXTRAS" ]; then uv pip install ".[${EXTRAS}]"; else uv pip install .; fi && uv pip install pypdf
RUN useradd -m -u 10001 asof && mkdir -p /data && chown asof /data
USER asof
ENV ASOF_DATA_DIR=/data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS localhost:${PORT:-8080}/healthz || exit 1
CMD ["sh", "-c", "exec asof serve --port ${PORT:-8080} --no-indexer"]
