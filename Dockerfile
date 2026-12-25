FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

# git is required for worktree isolation and branch merges;
# nodejs/npm can be added here if you install codex or claude CLI via npm inside the container.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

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

ENV PATH="/app/.venv/bin:/home/org/.local/bin:${PATH}" \
    ORG_DATA_DIR="/data"

EXPOSE 8766

CMD ["org", "start", "--root", "/app", "--host", "0.0.0.0", "--port", "8766", "--no-browser"]
