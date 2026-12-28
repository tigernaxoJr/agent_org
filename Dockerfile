FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS application

# git is required for worktree isolation and branch merges.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

# codex and claude are npm packages. The page installs them into /home/org, so they need no
# root and stay when this image is built again.
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && npm --version

RUN useradd --uid 1000 --create-home --shell /bin/bash org \
    && mkdir -p /app /data /workspace \
    && chown -R org:org /app /data /workspace

WORKDIR /app

COPY --chown=org:org pyproject.toml uv.lock ./
COPY --chown=org:org src ./src
COPY --chown=org:org schemas ./schemas
COPY --chown=org:org org-skills ./org-skills
COPY --chown=org:org roles ./roles
COPY --chown=org:org runner ./runner

USER org

RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:/home/org/.local/bin:/home/org/.local/npm/bin:${PATH}" \
    npm_config_prefix="/home/org/.local/npm" \
    ORG_DATA_DIR="/data"

EXPOSE 8766

CMD ["org", "start", "--root", "/app", "--host", "0.0.0.0", "--port", "8766", "--no-browser"]

FROM application AS tenants
USER root
RUN chown -R root:root /app && chmod -R go-w /app && chmod 700 /data /workspace /home/org
ENV PATH="/app/.venv/bin:/usr/local/bin:/usr/bin:/bin"
CMD ["/app/.venv/bin/python", "-I", "-m", "agent_org.tenants"]

FROM application AS standalone
