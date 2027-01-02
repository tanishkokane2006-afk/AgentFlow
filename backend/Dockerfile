FROM python:3.12-slim

ARG INSTALL_REDIS=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    API_ENABLE_CHECKPOINTER=false

WORKDIR /app/backend

COPY backend/requirements.lock ./requirements.lock
RUN pip install --no-cache-dir pip==26.3.1 \
    && pip install --require-hashes -r requirements.lock \
    && if [ "$INSTALL_REDIS" = "true" ]; then pip install "redis>=5.0.0"; fi

RUN groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

COPY --chown=appuser:appuser backend/app ./app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
