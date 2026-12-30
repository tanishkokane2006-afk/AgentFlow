FROM python:3.12-slim

ARG INSTALL_REDIS=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CHECKPOINT_DB_PATH=/data/checkpoints.sqlite \
    WORKER_HEALTH_HOST=127.0.0.1 \
    WORKER_HEALTH_PORT=8001

WORKDIR /app/backend

COPY backend/requirements.txt ./requirements.txt
RUN pip install -r requirements.txt \
    && if [ "$INSTALL_REDIS" = "true" ]; then pip install "redis>=5.0.0"; fi

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data /app/backend/data \
    && chown -R appuser:appuser /data /app/backend/data

COPY --chown=appuser:appuser backend/app ./app
COPY --chown=appuser:appuser backend/scripts/maintain_outbox.py ./scripts/maintain_outbox.py
COPY --chown=appuser:appuser backend/data/vector_store.json ./data/vector_store.json

USER appuser

VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/healthz', timeout=3)" || exit 1

CMD ["python", "-m", "app.worker"]
