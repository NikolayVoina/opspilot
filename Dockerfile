# syntax=docker/dockerfile:1
# Two stages: the first installs the packages, the second is what runs. Whatever the install
# needed and left behind (uv, its download cache) stays in the first stage and is never shipped.

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS build
WORKDIR /srv
# Compile to bytecode now: the running container has a read-only disk and cannot do it later.
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
# uv is only borrowed for this step, so it is not in the image and its own holes are not either.
RUN --mount=from=ghcr.io/astral-sh/uv:0.10@sha256:72ab0aeb448090480ccabb99fb5f52b0dc3c71923bffb5e2e26517a1c27b7fec,source=/uv,target=/bin/uv \
    --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
# Security fixes that Debian released after the base image was built
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/* \
    # The packages are already installed (stage 1, by uv), so pip has nothing to do here. Out it
    # goes, with the libraries it carries inside itself, which the scanner reports holes in.
    && python -m pip uninstall --yes pip && rm -rf /usr/local/lib/python3*/ensurepip/_bundled \
    # An ordinary user with no shell and no password. The number matters more than the name:
    # Kubernetes checks `runAsNonRoot` against the number.
    && groupadd --gid 10001 app \
    && useradd --uid 10001 --gid app --no-create-home --home-dir /tmp --shell /usr/sbin/nologin app \
    # The only folder the program writes to (SQLite files on a laptop).
    && install -d -o app -g app /srv/data
WORKDIR /srv
COPY --from=build /srv/.venv ./.venv
COPY app ./app
COPY runbooks ./runbooks
COPY mcp_server ./mcp_server
COPY prompts ./prompts
COPY fixtures ./fixtures
COPY migrations ./migrations
COPY alembic.ini ./
# The code belongs to root and the program runs as `app`, so it cannot rewrite itself.
USER 10001:10001
ENV PATH="/srv/.venv/bin:$PATH" HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
EXPOSE 8000
# On SIGTERM, open requests get 20 seconds, then the last archive copy runs (app/archive.py).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]
