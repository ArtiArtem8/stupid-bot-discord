FROM python:3.12-slim-bookworm AS builder

COPY --from=ghcr.io/astral-sh/uv:0.12.22 /uv /uvx /bin/
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_DEV=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project --no-editable

FROM python:3.12-slim-bookworm AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        fontconfig \
        fonts-noto-cjk \
        fonts-noto-color-emoji \
        inkscape \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 stupidbot \
    && useradd --system --uid 10001 --gid 10001 \
        --home-dir /var/lib/stupidbot --no-create-home \
        --shell /usr/sbin/nologin stupidbot

COPY --from=builder /opt/venv /opt/venv
COPY --chown=10001:10001 main.py /app/main.py
COPY --chown=10001:10001 stupidbot /app/stupidbot
RUN install -d -o 10001 -g 10001 /app/data /var/lib/stupidbot

ENV INKSCAPE_BIN=/usr/bin/inkscape \
    HOME=/var/lib/stupidbot \
    XDG_CACHE_HOME=/var/lib/stupidbot/.cache \
    PYTHONPATH=/app

WORKDIR /var/lib/stupidbot
USER 10001:10001
ENTRYPOINT ["python"]
CMD ["/app/main.py", "--database", "/app/data/app.sqlite"]
