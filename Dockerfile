FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY app app
COPY studios studios
COPY schema.sql .
ENV PATH="/srv/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER nobody
CMD ["uvicorn", "app.web:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]
