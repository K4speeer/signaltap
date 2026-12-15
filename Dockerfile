# syntax=docker/dockerfile:1

# ---- build: resolve the locked dependencies into a virtual environment
FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra mcp --no-install-project
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --extra mcp --no-editable

# ---- runtime: no uv, no compilers, an unprivileged user
FROM python:3.13-slim
RUN groupadd --system --gid 10001 signaltap \
    && useradd --system --uid 10001 --gid 10001 --home-dir /data --shell /usr/sbin/nologin signaltap \
    && install -d -m 700 -o signaltap -g signaltap /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    SIGNALTAP_HOME=/data \
    SIGNALTAP_PASSPHRASE_FILE=/run/secrets/signaltap_passphrase
USER signaltap
WORKDIR /data
VOLUME ["/data"]
ENTRYPOINT ["signaltap"]
CMD ["run"]
