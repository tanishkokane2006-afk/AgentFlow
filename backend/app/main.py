from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from postgrest.exceptions import APIError

from app.agent.llm import check_ollama_health
from app.agent.runner import TaskRunner
from app.config import settings
from app.db import DatabaseError, close_client, ping_supabase
from app.schemas import (
    ApprovalRequest,
    HealthResponse,
    TaskCreateRequest,
    TaskResponse,
    TaskSummary,
)


def create_app(runner_override: TaskRunner | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if runner_override is None:
            close_client()

    app = FastAPI(
        title="AgentFlow API",
        description="Local agentic AI workflow assistant powered by LangGraph, Ollama, Supabase Postgres, and FastAPI.",
        version="1.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.runner = runner_override or TaskRunner()

    def get_runner(request: Request) -> TaskRunner:
        return request.app.state.runner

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

    @app.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        db_ok, db_err = ping_supabase()
        ollama_ok, model_ok, embed_ok, ollama_details = check_ollama_health()
        overall = "ok" if (db_ok and ollama_ok and model_ok and embed_ok) else "degraded"
        details: dict[str, Any] = {"database": "supabase", "ollama": ollama_details}
        if db_err:
            details["database_error"] = db_err
        return HealthResponse(
            status=overall,
            database="ok" if db_ok else "error",
            ollama="ok" if ollama_ok else "error",
            ollama_model=settings.ollama_model,
            embed_model=settings.ollama_embed_model,
            model_available=model_ok,
            embed_model_available=embed_ok,
            details=details,
        )

    @app.post("/tasks", response_model=TaskResponse, status_code=201)
    def create_task(
        payload: TaskCreateRequest,
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        doc = runner.start_task(prompt=payload.prompt, session_id=payload.session_id)
        return TaskResponse(**doc)

    @app.get("/tasks", response_model=list[TaskSummary])
    def list_tasks(
        limit: int = Query(default=30, ge=1, le=100),
        runner: TaskRunner = Depends(get_runner),
    ) -> list[TaskSummary]:
        docs = runner.list_tasks(limit=limit)
        return [
            TaskSummary(
                task_id=d["task_id"],
                session_id=d["session_id"],
                prompt=d["prompt"],
                status=d["status"],
                step_count=int(d.get("step_count") or 0),
                has_pending_draft=bool(d.get("pending_draft") and d["status"] == "awaiting_approval"),
                created_at=d["created_at"],
                updated_at=d["updated_at"],
            )
            for d in docs
        ]

    @app.get("/tasks/{task_id}", response_model=TaskResponse)
    def get_task(
        task_id: str,
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        doc = runner.get_task(task_id)
        if not doc:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        return TaskResponse(**doc)

    @app.post("/tasks/{task_id}/approve", response_model=TaskResponse)
    def approve_task(
        task_id: str,
        payload: ApprovalRequest | None = None,
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        note = payload.note if payload else None
        outcome, doc = runner.resolve_approval(task_id=task_id, decision="approved", note=note)
        if outcome == "not_found" or doc is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if outcome == "checkpoint_missing":
            raise HTTPException(
                status_code=409,
                detail="This pending draft's session expired after a server restart. Please re-run the task to create a fresh draft.",
            )
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=f"Task '{task_id}' is not awaiting email draft approval (current status: {doc.get('status')}).",
            )
        return TaskResponse(**doc)

    @app.post("/tasks/{task_id}/reject", response_model=TaskResponse)
    def reject_task(
        task_id: str,
        payload: ApprovalRequest | None = None,
        runner: TaskRunner = Depends(get_runner),
    ) -> TaskResponse:
        note = payload.note if payload else None
        outcome, doc = runner.resolve_approval(task_id=task_id, decision="rejected", note=note)
        if outcome == "not_found" or doc is None:
            raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
        if outcome == "checkpoint_missing":
            raise HTTPException(
                status_code=409,
                detail="This pending draft's session expired after a server restart. Please re-run the task to create a fresh draft.",
            )
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=f"Task '{task_id}' is not awaiting email draft approval (current status: {doc.get('status')}).",
            )
        return TaskResponse(**doc)

    return app


app = create_app()
