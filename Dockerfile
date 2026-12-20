FROM python:3.13-slim

# uv, pinned to the version the lock file was made with
COPY --from=ghcr.io/astral-sh/uv:0.11.21 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Dependencies first, so a code change does not reinstall them
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev

# Code and prompts. Secrets, .cache/, private/, tasks/ and output/ never enter the image
COPY main.py db_tool.py cache_tool.py smartlead_tool.py hubspot_tool.py match_tool.py gate_tool.py screen_tool.py ./
COPY enrichment/ ./enrichment/
COPY prompts/ ./prompts/

# Same arguments as `uv run python main.py`. --no-sync: the environment is already built above
ENTRYPOINT ["uv", "run", "--no-sync", "python", "main.py"]
