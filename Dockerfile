# v2 serving image: FastAPI /v2/ask (+ MCP via `python -m analytics_agent.serving.mcp_server`).
# It ships the permission config, the document corpus, the embeddings and the replay caches, builds the
# copilot at start-up (AA_EAGER_BUILD=1: a broken config stops the container) and reports /readyz.
# The default model backend is replay (recorded answers only, no model calls) for smoke tests; a real
# deployment sets AA_LLM_BACKEND=anthropic with ANTHROPIC_API_KEY from the platform's secret store, and
# AA_PG_DSN / AA_PROXY_SECRET for its own Postgres and SSO proxy. The v1 endpoints are off (AA_ENV=prod).
FROM python:3.12.15-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md .python-version ./
COPY src ./src
RUN uv sync --locked --no-dev
COPY cache/v2_llm.tar.gz cache/embeddings.npz cache/v2_sql_cassette.jsonl.gz ./cache/
RUN mkdir -p cache/v2_llm && tar -xzf cache/v2_llm.tar.gz -C cache && rm cache/v2_llm.tar.gz

FROM python:3.12.15-slim
RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --from=build --chown=app /app /app
COPY --chown=app config ./config
COPY --chown=app corpus ./corpus
COPY --chown=app eval_sets ./eval_sets
USER app
ENV PATH=/app/.venv/bin:$PATH AA_ENV=prod AA_EAGER_BUILD=1 AA_LLM_BACKEND=replay AA_STRICT_REPLAY=1 \
    AA_MAX_CLAUDE_CALLS=0
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=120s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://localhost:8000/readyz', timeout=4).status != 200)"
CMD ["uvicorn", "analytics_agent.serving.api:app", "--host", "0.0.0.0", "--port", "8000"]
