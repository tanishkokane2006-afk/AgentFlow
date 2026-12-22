from __future__ import annotations

import json
import re
from typing import Any, Callable

from langchain_core.tools import tool
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.db import get_db

ALLOWED_COLLECTIONS: dict[str, set[str]] = {
    "candidates": {
        "name",
        "email",
        "skills",
        "cgpa",
        "branch",
        "year",
        "experience_months",
    },
    "job_postings": {
        "code",
        "title",
        "department",
        "location",
        "employment_type",
        "status",
        "skills_required",
        "min_cgpa",
    },
}

ALLOWED_OPERATORS: set[str] = {
    "$gt",
    "$gte",
    "$lt",
    "$lte",
    "$eq",
    "$ne",
    "$in",
    "$nin",
    "$regex",
    "$options",
}

MAX_QUERY_LIMIT = 25
DEFAULT_QUERY_LIMIT = 10
MAX_FILTER_KEYS = 8
MAX_REGEX_LEN = 64

_UNSAFE_REGEX_RE = re.compile(r"\([^)]*[+*][^)]*\)[+*]|\(\?|\{\d+,\d*\}\s*[+*]")

_db_provider: Callable[[], Database] = get_db


def set_db_provider(provider: Callable[[], Database]) -> None:
    """Override the MongoDB database provider (used by tests)."""
    global _db_provider
    _db_provider = provider


def reset_db_provider() -> None:
    global _db_provider
    _db_provider = get_db


def validate_mongo_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> tuple[str, dict[str, Any], int, tuple[str, int] | None]:
    """Validate and sanitize a read-only MongoDB query."""
    if not isinstance(collection, str) or collection not in ALLOWED_COLLECTIONS:
        allowed = ", ".join(sorted(ALLOWED_COLLECTIONS))
        raise ValueError(f"Invalid collection '{collection}'. Allowed collections: {allowed}.")

    allowed_fields = ALLOWED_COLLECTIONS[collection]

    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an integer.")
    if limit < 1:
        raise ValueError("limit must be at least 1.")
    capped_limit = min(limit, MAX_QUERY_LIMIT)

    clean_filters: dict[str, Any] = {}
    if filters is not None:
        if not isinstance(filters, dict):
            raise ValueError("filters must be a JSON object.")
        if len(filters) > MAX_FILTER_KEYS:
            raise ValueError(f"Too many filter fields (max {MAX_FILTER_KEYS}).")
        for key, value in filters.items():
            if not isinstance(key, str):
                raise ValueError("Filter keys must be strings.")
            if key.startswith("$"):
                raise ValueError(f"Top-level operator '{key}' is not allowed.")
            if key not in allowed_fields:
                raise ValueError(
                    f"Field '{key}' is not allowed on collection '{collection}'. "
                    f"Allowed fields: {', '.join(sorted(allowed_fields))}."
                )
            clean_filters[key] = _sanitize_value(key, value)

    if sort_order is not None and not isinstance(sort_order, str):
        raise ValueError("sort_order must be 'asc' or 'desc'.")
    order_norm = ("desc" if sort_order is None or sort_order == "" else sort_order).lower().strip()
    if order_norm not in ("asc", "desc"):
        raise ValueError("sort_order must be 'asc' or 'desc'.")

    sort_spec: tuple[str, int] | None = None
    if sort_by is not None and sort_by != "":
        if sort_by not in allowed_fields:
            raise ValueError(
                f"sort_by field '{sort_by}' is not allowed on collection '{collection}'."
            )
        sort_spec = (sort_by, ASCENDING if order_norm == "asc" else DESCENDING)

    return collection, clean_filters, capped_limit, sort_spec


def _sanitize_value(field: str, value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        if not value:
            raise ValueError(f"Empty operator object for field '{field}' is not allowed.")
        clean_op: dict[str, Any] = {}
        for op, op_val in value.items():
            if op not in ALLOWED_OPERATORS:
                raise ValueError(f"Operator '{op}' is not allowed on field '{field}'.")
            if op in ("$in", "$nin"):
                if not isinstance(op_val, list) or len(op_val) == 0 or len(op_val) > 25:
                    raise ValueError(f"Operator '{op}' requires a non-empty list (max 25 items).")
                if not all(isinstance(x, (str, int, float, bool)) for x in op_val):
                    raise ValueError(f"Operator '{op}' list values must be primitives.")
                clean_op[op] = op_val
            elif op == "$regex":
                if not isinstance(op_val, str) or not op_val:
                    raise ValueError("$regex value must be a non-empty string.")
                if len(op_val) > MAX_REGEX_LEN:
                    raise ValueError(f"$regex pattern exceeds max length ({MAX_REGEX_LEN}).")
                if _UNSAFE_REGEX_RE.search(op_val):
                    raise ValueError("Unsafe regex pattern rejected.")
                try:
                    re.compile(op_val)
                except re.error as exc:
                    raise ValueError(f"Invalid regex pattern: {exc}") from exc
                clean_op[op] = op_val
            elif op == "$options":
                if not isinstance(op_val, str) or set(op_val) - {"i", "m", "s"}:
                    raise ValueError("$options may only contain 'i', 'm', or 's'.")
                clean_op[op] = op_val
            else:
                if not isinstance(op_val, (str, int, float, bool)) and op_val is not None:
                    raise ValueError(f"Operator '{op}' requires a scalar value.")
                clean_op[op] = op_val
        if "$options" in clean_op and "$regex" not in clean_op:
            raise ValueError("$options can only be used together with $regex.")
        return clean_op
    raise ValueError(f"Unsupported value type for field '{field}'.")


def execute_mongo_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> dict[str, Any]:
    """Run a validated read-only find query and return a structured result dict."""
    try:
        coll_name, clean_filters, capped_limit, sort_spec = validate_mongo_query(
            collection=collection,
            filters=filters,
            limit=limit,
            sort_by=sort_by,
            sort_order=sort_order,
        )
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "count": 0, "results": []}

    try:
        db = _db_provider()
        cursor = db[coll_name].find(clean_filters, {"_id": 0})
        if sort_spec is not None:
            cursor = cursor.sort([sort_spec])
        docs = list(cursor.limit(capped_limit))
        return {
            "ok": True,
            "collection": coll_name,
            "applied_filters": clean_filters,
            "limit": capped_limit,
            "count": len(docs),
            "results": docs,
        }
    except PyMongoError as exc:
        return {
            "ok": False,
            "error": f"Database query failed: {type(exc).__name__}",
            "count": 0,
            "results": [],
        }


class MongoQueryInput(BaseModel):
    collection: str = Field(
        ...,
        description="Collection to query. Allowed values: 'candidates' or 'job_postings'.",
    )
    filters: dict[str, Any] | None = Field(
        default=None,
        description=(
            "MongoDB read-only filter dict using allowlisted fields and operators "
            "($gt, $gte, $lt, $lte, $eq, $ne, $in, $nin, $regex, $options). "
            "Example for candidates: {\"skills\": {\"$in\": [\"Python\"]}, \"cgpa\": {\"$gt\": 7.5}}. "
            "Example for open jobs: {\"status\": \"open\"}."
        ),
    )
    limit: int = Field(
        default=DEFAULT_QUERY_LIMIT,
        ge=1,
        le=MAX_QUERY_LIMIT,
        description=f"Maximum documents to return (capped at {MAX_QUERY_LIMIT}).",
    )
    sort_by: str | None = Field(
        default=None,
        description="Optional allowlisted field name to sort by (e.g. 'cgpa' or 'min_cgpa').",
    )
    sort_order: str | None = Field(
        default="desc",
        description="Sort direction: 'asc' or 'desc'.",
    )


@tool("mongo_query", args_schema=MongoQueryInput)
def mongo_query_tool(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> str:
    """Run a safe, read-only MongoDB query against 'candidates' or 'job_postings'.

    candidates fields: name, email, skills (list), cgpa (float), branch, year, experience_months.
    job_postings fields: code, title, department, location, employment_type, status ('open'/'closed'), skills_required (list), min_cgpa.
    """
    payload = execute_mongo_query(
        collection=collection,
        filters=filters,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return json.dumps(payload, default=str)
