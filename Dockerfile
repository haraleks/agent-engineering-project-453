FROM ghcr.io/astral-sh/uv:0.13.16 AS uv
FROM node:26-trixie-slim AS node

FROM python:3.14-slim-trixie

# Node 26 и pnpm нужны приложению incident-lab, сам агент написан на Python.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git libatomic1 make \
    && rm -rf /var/lib/apt/lists/*
COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install --global pnpm@12.11.2 \
    && node --version \
    && pnpm --version

ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    HOST=0.0.0.0 \
    PORT=8080

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project
COPY . .
RUN make setup

EXPOSE 8080
HEALTHCHECK --interval=5s --timeout=3s --start-period=10s --retries=10 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/health\", timeout=2)"]
CMD ["make", "start"]
