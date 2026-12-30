FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/rag-poc \
    RAG_CORPUS_DIR=/app/rag-poc/corpus \
    RAG_NLTK_DATA_DIR=/app/.cache/nltk_data \
    PORT=8080

WORKDIR /app

RUN useradd --system --create-home --home-dir /home/app --shell /usr/sbin/nologin app \
    && mkdir -p /app/.cache/nltk_data \
    && chmod 700 /app/.cache /app/.cache/nltk_data \
    && chown -R app:app /app/.cache

COPY rag-poc/pyproject.toml rag-poc/uv.lock /app/rag-poc/
RUN python -m pip install --no-cache-dir --disable-pip-version-check uv==0.10.12 \
    && uv sync --project /app/rag-poc --locked --no-dev \
    && rm -rf /root/.cache /tmp/*

COPY app.py cloud_support.py cloud_queue.py cloud_forward.py /app/
COPY frontend/local/index.html frontend/local/dashboard.css frontend/local/dashboard.js /app/frontend/local/
COPY rag-poc/rag_poc /app/rag-poc/rag_poc
COPY rag-poc/corpus /app/rag-poc/corpus

USER app

EXPOSE 8080

CMD ["/bin/sh", "-c", "exec /app/rag-poc/.venv/bin/python -m uvicorn app:app --app-dir /app --host 0.0.0.0 --port ${PORT:-8080} --no-access-log --no-server-header"]
