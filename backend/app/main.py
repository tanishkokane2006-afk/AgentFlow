from __future__ import annotations

from contextlib import asynccontextmanager
import hmac
import logging
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from postgrest.exceptions import APIError
from supabase_auth.errors import AuthApiError, AuthError

from app.agent.llm import check_ollama_health
from app.agent.runner import TaskRunner
from app.auth import AuthUser, get_current_user
from app.config import settings
from app.db import DatabaseError, close_client, create_auth_client, ping_supabase
from app.infra.redis_client import TaskCache, create_redis_client, ping_redis
from app.observability.logging import configure_logging
from app.observability.metrics import MetricsRegistry
from app.observability.middleware import RequestObservabilityMiddleware, SecurityHeadersMiddleware
from app.schemas import (
    ApprovalRequest,
    AuthCredentialsRequest,
    AuthTokenResponse,
    AuthUserResponse,
    HealthResponse,
    TaskCreateRequest,
    TaskEventPageResponse,
    TaskEventResponse,
    TaskExecutionLogPageResponse,
    TaskExecutionLogResponse,
    TaskPageResponse,
    TaskResponse,
    TaskRetryHistoryPageResponse,
    TaskRetryHistoryResponse,
    TaskStatus,
    TaskSummary,
)
from app.tasks.pagination import InvalidCursorError

logger = logging.getLogger("agentflow.api")


def create_app(
    runner_override: TaskRunner | None = None,
    task_cache_override: TaskCache | None = None,
    redis_client_override: Any | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if runner_override is None:
            app.state.runner.close()
            close_client()
        if redis_client_override is None and getattr(app.state, "redis_client", None) is not None:
            try:
                app.state.redis_client.close()
            except Exception:
                pass

    configure_logging(log_level=settings.log_level, log_format=settings.log_format)

    app = FastAPI(
        title="AgentFlow API",
        description="Local-LLM agentic AI workflow assistant powered by LangGraph, Ollama, Supabase Postgres, and FastAPI.",
        version="1.2.0",
        lifespan=lifespan,
    )

    metrics = MetricsRegistry()
    app.state.metrics = metrics
    app.add_middleware(RequestObservabilityMiddleware, metrics=metrics)
    app.add_middleware(SecurityHeadersMiddleware)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=[
            "X-Idempotent-Replay",
            "X-Next-Cursor",
            "X-Has-More",
            "X-Request-ID",
        ],
    )

    redis_client = redis_client_override if redis_client_override is not None else create_redis_client()
    app.state.redis_client = redis_client
    app.state.task_cache = task_cache_override if task_cache_override is not None else TaskCache(client=redis_client)

    app.state.runner = runner_override or TaskRunner(
        enable_checkpointer=settings.api_enable_checkpointer,
        use_atomic_rpcs=settings.api_use_atomic_rpcs,
    )
    if not getattr(app.state.runner, "use_atomic_rpcs", settings.api_use_atomic_rpcs):
        logger.warning(
            "API_USE_ATOMIC_RPCS is false: API-originated task transitions "
            "(create/approve/reject/cancel/retry) will use legacy REST writes and will NOT "
            "emit task_events or outbox_events. Apply migrations 001..006 and set "
            "API_USE_ATOMIC_RPCS=true for full atomic audit parity with the worker."
        )

    def get_runner(request: Request) -> TaskRunner:
        return request.app.state.runner

    def get_task_cache(request: Request) -> TaskCache:
        return request.app.state.task_cache

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, exc: RequestValidationError):
        errors = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", []) if p != "body")
            errors.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
        return JSONResponse(
            status_code=422,
            content={"detail": "Invalid request input.", "errors": errors},
        )

    @app.exception_handler(DatabaseError)
    @app.exception_handler(APIError)
    @app.exception_handler(httpx.HTTPError)
    async def database_exception_handler(_request: Request, exc: Exception):
        detail = str(exc) if isinstance(exc, DatabaseError) else f"Database service unavailable ({type(exc).__name__})."
        return JSONResponse(
            status_code=503,
            content={"detail": detail},
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(_request: Request, _exc: Exception):
        # Never leak stack traces to clients.
        return JSONResponse(
            status_code=500,
            content={"detail": "An internal error occurred. Please check server logs and try again."},
        )

    # ---------- Public Health & Observability Endpoints (no user data) ----------

    def _check_metrics_auth(authorization: str | None) -> None:
        expected = settings.metrics_auth_token
        require_auth = bool(
            expected
            or settings.metrics_require_auth
            or settings.app_env == "production"
        )
        if not require_auth:
            return
        if not expected:
            raise HTTPException(
                status_code=503,
                detail="Metrics authentication is required in this environment, but METRICS_AUTH_TOKEN is not configured.",
            )
        if not authorization:
            raise HTTPException(status_code=401, detail="Metrics authentication required.")
        parts = authorization.strip().split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(status_code=401, detail="Metrics authentication required.")
        provided = parts[1].strip()
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=401, detail="Metrics authentication required.")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Fast liveness probe (no external DB/LLM/Redis calls)."""
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz(request: Request, response: Response) -> dict[str, Any]:
        """Readiness probe: 200 if DB + Ollama are healthy, 503 otherwise (Redis stays advisory)."""
        db_ok, _db_err = ping_supabase()
        ollama_ok, model_ok, embed_ok, _ollama_details = check_ollama_health()
        redis_status, _redis_details = ping_redis(getattr(request.app.state, "redis_client", None))
        ready = bool(db_ok and ollama_ok and model_ok and embed_ok)
        if not ready:
            response.status_code = 503
        return {
            "status": "ok" if ready else "degraded",
            "database": "ok" if db_ok else "error",
            "ollama": "ok" if ollama_ok else "error",
            "redis": redis_status,
        }

    @app.get("/metrics", response_class=PlainTextResponse)
    def prometheus_metrics(
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> PlainTextResponse:
        _check_metrics_auth(authorization)
        return PlainTextResponse(
            content=app.state.metrics.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/metrics/summary")
    def metrics_summary(
        request: Request,
        authorization: str | None = Header(default=None, alias="Authorization"),
    ) -> dict[str, Any]:
        _check_metrics_auth(authorization)
        redis_status, _ = ping_redis(getattr(request.app.state, "redis_client", None))
        db_metrics: dict[str, Any] | None = None
        db_metrics_error: str | None = None
        runner = request.app.state.runner
        repo = getattr(runner, "_repo", None)
        if repo is not None and hasattr(repo, "get_system_metrics"):
            try:
                db_metrics = repo.get_system_metrics()
            except Exception as exc:
                db_metrics_error = type(exc).__name__
        return {
            "redis": redis_status,
            "in_process": app.state.metrics.snapshot(),
            "database_aggregates": db_metrics,
            "database_aggregates_error": db_metrics_error,
        }

    @app.get("/health", response_model=HealthResponse)
    def health(request: Request) -> HealthResponse:
        db_ok, db_err = ping_supabase()
        ollama_ok, model_ok, embed_ok, ollama_details = check_ollama_health()
        redis_status, redis_details = ping_redis(getattr(request.app.state, "redis_client", None))
        # Redis is optional: Redis degradation must NOT mark the core application unhealthy.
        overall = "ok" if (db_ok and ollama_ok and model_ok and embed_ok) else "degraded"
        details: dict[str, Any] = {
            "database": "supabase",
            "ollama": ollama_details,
            "redis": redis_details,
        }
        if db_err:
            details["database_error"] = db_err
        return HealthResponse(
            status=overall,
            database="ok" if db_ok else "error",
            ollama="ok" if ollama_ok else "error",
            redis=redis_status,  # type: ignore[arg-type]
            ollama_model=settings.ollama_model,
            embed_model=settings.ollama_embed_model,
            model_available=model_ok,
            embed_model_available=embed_ok,
            details=details,
        )

    # ---------- Supabase Auth Endpoints ----------

    @app.post("/auth/signup", response_model=AuthTokenResponse, status_code=201)
    def signup(payload: AuthCredentialsRequest) -> AuthTokenResponse:
        try:
            client = create_auth_client()
            resp = client.auth.sign_up({"email": payload.email, "password": payload.password})
            user = getattr(resp, "user", None)
            session = getattr(resp, "session", None)
            user_out = (
                AuthUserResponse(id=str(user.id), email=str(getattr(user, "email", payload.email) or payload.email))
                if user and getattr(user, "id", None)
                else None
            )
            if session and getattr(session, "access_token", None):
                return AuthTokenResponse(
                    access_token=session.access_token,
                    refresh_token=getattr(session, "refresh_token", None),
                    user=user_out,
                    message="Account created and signed in.",
                )
            return AuthTokenResponse(
                user=user_out,
                message="Account created. Please check your email to confirm your account before signing in.",
            )
        except (AuthApiError, AuthError) as exc:
            logger.warning("Signup failed (%s)", type(exc).__name__)
            raise HTTPException(
                status_code=400,
                detail="Could not create account. Please check your details and try again.",
            )

    @app.post("/auth/login", response_model=AuthTokenResponse)
    def login(payload: AuthCredentialsRequest) -> AuthTokenResponse:
        try:
            client = create_auth_client()
            resp = client.auth.sign_in_with_password({"email": payload.email, "password": payload.password})
            user = getattr(resp, "user", None)
            session = getattr(resp, "session", None)
            if not user or not session or not getattr(session, "access_token", None):
                raise HTTPException(status_code=401, detail="Invalid email or password.")
            return AuthTokenResponse(
                access_token=session.access_token,
                refresh_token=getattr(session, "refresh_token", None),
                user=AuthUserResponse(id=str(user.id), email=str(getattr(user, "email", payload.email) or payload.email)),
            )
        except HTTPException:
            raise
        except (AuthApiError, AuthError):
            raise HTTPException(status_code=401, detail="Invalid email or password.")

    @app.get("/auth/me", response_model=AuthUserResponse)
    def get_me(current_user: AuthUser = Depends(get_current_user)) -> AuthUserResponse:
        return AuthUserResponse(id=current_user.id, email=current_user.email)

    # ---------- Protected Task & Approval Endpoints ----------

    @app.post("/tasks", response_model=TaskResponse, status_code=202)
    def create_task(
        payload: TaskCreateRequest,
        response: Response,
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        raw_key = idempotency_key_header if idempotency_key_header is not None else payload.idempotency_key
        idem_key = raw_key.strip() if raw_key and raw_key.strip() else None
        if idem_key and len(idem_key) > 128:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key must be 128 characters or fewer.",
            )
        doc, is_replay = runner.submit_task(
            prompt=payload.prompt,
            session_id=payload.session_id,
            user_id=current_user.id,
            idempotency_key=idem_key,
        )
        if not is_replay:
            request_cache = app.state.task_cache
            request_cache.invalidate(current_user.id, doc["task_id"])
        if is_replay:
            response.headers["X-Idempotent-Replay"] = "true"
        return TaskResponse(**doc)

    def _to_summary(d: dict[str, Any]) -> TaskSummary:
        return TaskSummary(
            task_id=d["task_id"],
            session_id=d["session_id"],
            prompt=d["prompt"],
            status=d["status"],
            step_count=int(d.get("step_count") or 0),
            attempt_count=int(d.get("attempt_count") or 0),
            has_pending_draft=bool(d.get("pending_draft") and d["status"] == "awaiting_approval"),
            created_at=d["created_at"],
            updated_at=d["updated_at"],
        )

    def _fetch_task_page(
        runner: TaskRunner,
        user_id: str,
        limit: int,
        status: TaskStatus | None,
        cursor: str | None,
    ) -> tuple[list[dict[str, Any]], str | None, bool]:
        repo = getattr(runner, "_repo", None)
        if cursor is not None or (repo is not None and hasattr(repo, "list_page")):
            try:
                return repo.list_page(limit=limit, user_id=user_id, status=status, cursor=cursor)
            except InvalidCursorError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
        docs = runner.list_tasks(limit=limit, user_id=user_id, status=status)
        return docs, None, False

    @app.get("/tasks/page", response_model=TaskPageResponse)
    def list_tasks_page(
        limit: int = Query(default=30, ge=1, le=100),
        status: TaskStatus | None = Query(default=None),
        cursor: str | None = Query(default=None),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskPageResponse:
        docs, next_cursor, has_more = _fetch_task_page(
            runner=runner,
            user_id=current_user.id,
            limit=limit,
            status=status,
            cursor=cursor,
        )
        return TaskPageResponse(
            items=[_to_summary(d) for d in docs],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    @app.get("/tasks", response_model=list[TaskSummary])
    def list_tasks(
        response: Response,
        limit: int = Query(default=30, ge=1, le=100),
        status: TaskStatus | None = Query(default=None),
        cursor: str | None = Query(default=None),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> list[TaskSummary]:
        docs, next_cursor, has_more = _fetch_task_page(
            runner=runner,
            user_id=current_user.id,
            limit=limit,
            status=status,
            cursor=cursor,
        )
        if next_cursor:
            response.headers["X-Next-Cursor"] = next_cursor
        response.headers["X-Has-More"] = "true" if has_more else "false"
        return [_to_summary(d) for d in docs]

    @app.get("/tasks/{task_id}/events", response_model=TaskEventPageResponse)
    def get_task_events(
        task_id: str,
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = Query(default=None),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskEventPageResponse:
        if not runner.get_task(task_id, user_id=current_user.id):
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        try:
            items, next_cursor, has_more = runner._repo.list_task_events(task_id=task_id, limit=limit, cursor=cursor)
        except InvalidCursorError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return TaskEventPageResponse(
            items=[TaskEventResponse(**item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    @app.get("/tasks/{task_id}/logs", response_model=TaskExecutionLogPageResponse)
    def get_task_logs(
        task_id: str,
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = Query(default=None),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskExecutionLogPageResponse:
        if not runner.get_task(task_id, user_id=current_user.id):
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        try:
            items, next_cursor, has_more = runner._repo.list_execution_logs(task_id=task_id, limit=limit, cursor=cursor)
        except InvalidCursorError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return TaskExecutionLogPageResponse(
            items=[TaskExecutionLogResponse(**item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    @app.get("/tasks/{task_id}/retries", response_model=TaskRetryHistoryPageResponse)
    def get_task_retries(
        task_id: str,
        limit: int = Query(default=50, ge=1, le=100),
        cursor: str | None = Query(default=None),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskRetryHistoryPageResponse:
        if not runner.get_task(task_id, user_id=current_user.id):
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        try:
            items, next_cursor, has_more = runner._repo.list_retry_history(task_id=task_id, limit=limit, cursor=cursor)
        except InvalidCursorError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return TaskRetryHistoryPageResponse(
            items=[TaskRetryHistoryResponse(**item) for item in items],
            next_cursor=next_cursor,
            has_more=has_more,
        )

    @app.get("/tasks/{task_id}", response_model=TaskResponse)
    def get_task(
        task_id: str,
        request: Request,
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
        task_cache: TaskCache = Depends(get_task_cache),
    ) -> TaskResponse:
        bypass_cache = "no-cache" in (request.headers.get("cache-control") or "").lower()
        cached, gen = (None, None)
        if not bypass_cache:
            cached, gen = task_cache.get_with_generation(current_user.id, task_id)
            if cached is not None:
                app.state.metrics.inc("agentflow_cache_hits_total")
                return TaskResponse(**cached)
            if task_cache.enabled:
                app.state.metrics.inc("agentflow_cache_misses_total")
        doc = runner.get_task(task_id, user_id=current_user.id)
        if not doc:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if not bypass_cache:
            task_cache.set_if_generation_matches(current_user.id, task_id, doc, gen)
        return TaskResponse(**doc)

    @app.post("/tasks/{task_id}/cancel", response_model=TaskResponse)
    def cancel_task(
        task_id: str,
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
        task_cache: TaskCache = Depends(get_task_cache),
    ) -> TaskResponse:
        outcome, doc = runner.cancel_task(task_id=task_id, user_id=current_user.id)
        if outcome == "not_found" or doc is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=f"Task '{task_id}' cannot be cancelled (current status: {doc.get('status')}).",
            )
        task_cache.invalidate(current_user.id, task_id)
        return TaskResponse(**doc)

    @app.post("/tasks/{task_id}/retry", response_model=TaskResponse, status_code=202)
    def retry_task(
        task_id: str,
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
        task_cache: TaskCache = Depends(get_task_cache),
    ) -> TaskResponse:
        outcome, doc = runner.retry_task(task_id=task_id, user_id=current_user.id)
        if outcome == "not_found" or doc is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if outcome == "approval_retry_blocked":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Task '{task_id}' was cancelled after an approval decision was recorded "
                    "and cannot be manually retried. Submit a new task instead so an old "
                    "approval decision is not silently resumed."
                ),
            )
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=f"Task '{task_id}' cannot be retried (current status: {doc.get('status')}).",
            )
        task_cache.invalidate(current_user.id, task_id)
        return TaskResponse(**doc)

    def _submit_decision(
        task_id: str,
        decision: str,
        payload: ApprovalRequest | None,
        response: Response,
        idempotency_key_header: str | None,
        current_user: AuthUser,
        runner: TaskRunner,
    ) -> TaskResponse:
        note = payload.note if payload else None
        raw_key = (
            idempotency_key_header
            if idempotency_key_header is not None
            else (payload.idempotency_key if payload else None)
        )
        idem_key = raw_key.strip() if raw_key and raw_key.strip() else None
        if idem_key and len(idem_key) > 128:
            raise HTTPException(
                status_code=422,
                detail="Idempotency-Key must be 128 characters or fewer.",
            )

        outcome, doc = runner.submit_approval_decision(
            task_id=task_id,
            decision=decision,
            note=note,
            user_id=current_user.id,
            idempotency_key=idem_key,
        )
        if outcome == "not_found" or doc is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if outcome == "conflict":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Task '{task_id}' already has a conflicting decision "
                    f"('{doc.get('pending_decision')}')."
                ),
            )
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Task '{task_id}' is not awaiting email draft approval "
                    f"(current status: {doc.get('status')})."
                ),
            )
        if outcome == "replay":
            response.headers["X-Idempotent-Replay"] = "true"
        else:
            app.state.task_cache.invalidate(current_user.id, task_id)
        return TaskResponse(**doc)

    @app.post("/tasks/{task_id}/approve", response_model=TaskResponse, status_code=202)
    def approve_task(
        task_id: str,
        response: Response,
        payload: ApprovalRequest | None = None,
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        return _submit_decision(
            task_id=task_id,
            decision="approved",
            payload=payload,
            response=response,
            idempotency_key_header=idempotency_key_header,
            current_user=current_user,
            runner=runner,
        )

    @app.post("/tasks/{task_id}/reject", response_model=TaskResponse, status_code=202)
    def reject_task(
        task_id: str,
        response: Response,
        payload: ApprovalRequest | None = None,
        idempotency_key_header: str | None = Header(default=None, alias="Idempotency-Key"),
        current_user: AuthUser = Depends(get_current_user),
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        return _submit_decision(
            task_id=task_id,
            decision="rejected",
            payload=payload,
            response=response,
            idempotency_key_header=idempotency_key_header,
            current_user=current_user,
            runner=runner,
        )

    return app


app = create_app()
