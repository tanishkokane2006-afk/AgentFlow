FROM python:3.12-slim

ARG INSTALL_REDIS=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    CHECKPOINT_DB_PATH=/data/checkpoints.sqlite \
    VECTOR_STORE_PATH=/vectors/vector_store.json \
    WORKER_HEALTH_HOST=127.0.0.1 \
    WORKER_HEALTH_PORT=8001

WORKDIR /app/backend

COPY backend/requirements.lock ./requirements.lock
RUN pip install --no-cache-dir pip==26.3.1 \
    && pip install --require-hashes -r requirements.lock \
    && if [ "$INSTALL_REDIS" = "true" ]; then pip install "redis>=5.0.0"; fi

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser \
    && mkdir -p /data /vectors /app/backend/data \
    && chown -R appuser:appuser /data /vectors /app/backend/data

COPY --chown=appuser:appuser backend/app ./app
COPY --chown=appuser:appuser backend/scripts/maintain_outbox.py ./scripts/maintain_outbox.py
COPY --chown=appuser:appuser backend/scripts/seed_data.py ./scripts/seed_data.py

USER appuser

VOLUME ["/data", "/vectors"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/healthz', timeout=3)" || exit 1

CMD ["python", "-m", "app.worker"]
