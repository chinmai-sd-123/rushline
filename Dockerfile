# One image for every role; ECS picks the command:
#   API          (default) uvicorn rushline.main:app
#   worker       python -m rushline.worker
#   agent        python -m rushline.agent.worker
#   mock payment uvicorn rushline.mockpay:app --port 8001
#   migrations   alembic upgrade head

FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
# Dependencies first, so code changes don't reinstall them (layer cache).
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 rushline
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY data ./data
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 RUSHLINE_POLICY_DIR=/app/data/policies
USER rushline
EXPOSE 8000
# Graceful: on SIGTERM, finish in-flight requests for up to 20s, then close the pools.
CMD ["uvicorn", "rushline.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--no-access-log", "--timeout-graceful-shutdown", "20"]
