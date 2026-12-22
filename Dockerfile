FROM node:24-bookworm-slim AS runner
WORKDIR /runner
COPY agent-runner/package.json agent-runner/package-lock.json ./
RUN npm ci --omit=dev --ignore-scripts --no-audit --no-fund

FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /bin/
COPY --from=node:24-bookworm-slim /usr/local/bin/node /usr/local/bin/node
RUN apt-get update && apt-get install -y --no-install-recommends poppler-utils poppler-data ripgrep && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:$PATH" DATA_DIR=/data
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
# Node resolves agent-runner's imports from the parent directory; a layer of its own is reused until the lockfile changes.
COPY --from=runner /runner/node_modules ./node_modules
COPY a_share_research ./a_share_research
COPY skill ./skill
COPY method-cards /method-cards
COPY agent-runner ./agent-runner
RUN chmod -R a+rX a_share_research agent-runner /method-cards && chmod -R a=rX skill
ARG GIT_COMMIT
ENV GIT_COMMIT=$GIT_COMMIT
USER 1000:1000
EXPOSE 8620
# OAuth callback URLs carry authorization codes.
CMD ["uvicorn", "a_share_research.web:app", "--host", "0.0.0.0", "--port", "8620", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log", "--timeout-graceful-shutdown", "60"]
