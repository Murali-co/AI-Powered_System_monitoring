FROM ghcr.io/astral-sh/uv:0.13.9 AS uv

FROM python:3.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update && apt-get install -y --no-install-recommends \
    postgresql-client prometheus prometheus-alertmanager \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY Makefile alembic.ini ./
COPY healing/*.py ./healing/
COPY migrations/env.py migrations/script.py.mako ./migrations/
COPY migrations/versions/*.py ./migrations/versions/
COPY scripts/native.py ./scripts/
COPY ops/alerts.yml ops/alertmanager.yml ops/prometheus.yml ops/postgres-alerts.yml ./ops/
COPY .streamlit/config.toml ./.streamlit/
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
RUN useradd --create-home --uid 10001 healing \
    && chmod -R a+rX /app/ops /app/.streamlit \
    && mkdir -p /app/artifacts \
    && chown healing:healing /app/artifacts
USER 10001:10001
CMD ["python", "scripts/native.py", "--monitoring"]
