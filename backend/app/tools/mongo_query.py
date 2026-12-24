from __future__ import annotations

import json
import re
from typing import Any, Callable, Literal

from langchain_core.tools import tool
from pydantic import BaseModel, Field
from pymongo import ASCENDING, DESCENDING
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.db import get_db

ALLOWED_JOB_STATUSES: tuple[str, ...] = ("open", "closed")
ALLOWED_EMPLOYMENT_TYPES: tuple[str, ...] = ("Full-time", "Internship")
ALLOWED_BRANCHES: tuple[str, ...] = ("CSE", "IT", "AI&DS", "ECE", "ME")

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

FIELD_HINTS: dict[str, str] = {
    "candidates": (
        "name (string), email (string), skills (list of strings, use $in), "
        "cgpa (number), branch (enum: CSE, IT, AI&DS, ECE, ME), "
        "year (int), experience_months (int)."
    ),
    "job_postings": (
        "code (string), title (string), department (string), location (string), "
        "employment_type (enum: 'Full-time', 'Internship'), "
        "status (enum: 'open', 'closed'), "
        "skills_required (list of strings, use $in), min_cgpa (number)."
    ),
}

NUMERIC_FIELDS: set[str] = {"cgpa", "year", "experience_months", "min_cgpa"}

ENUM_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("job_postings", "status"): ALLOWED_JOB_STATUSES,
    ("job_postings", "employment_type"): ALLOWED_EMPLOYMENT_TYPES,
    ("candidates", "branch"): ALLOWED_BRANCHES,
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
_LOOKS_LIKE_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_db_provider: Callable[[], Database] = get_db


def set_db_provider(provider: Callable[[], Database]) -> None:
    """Override the MongoDB database provider (used by tests)."""
    global _db_provider
    _db_provider = provider


def reset_db_provider() -> None:
    global _db_provider
    _db_provider = get_db


def get_schema_feedback(collection: str | None = None) -> str:
    """Return a concise summary of allowed collections, fields, enums, and operators."""
    ops = ", ".join(sorted(ALLOWED_OPERATORS))
    if collection in FIELD_HINTS:
        return f"Collection '{collection}' fields: {FIELD_HINTS[collection]} Allowed operators: {ops}."
    parts = [f"{coll}: {FIELD_HINTS[coll]}" for coll in sorted(ALLOWED_COLLECTIONS)]
    return f"Allowed collections -> {' | '.join(parts)} Allowed operators: {ops}."


def _check_enum_value(collection: str, field: str, value: Any) -> None:
    allowed = ENUM_FIELDS.get((collection, field))
    if not allowed:
        return
    allowed_str = ", ".join(repr(v) for v in allowed)
    if isinstance(value, str):
        if value not in allowed:
            raise ValueError(
                f"Invalid value {value!r} for '{collection}.{field}'. "
                f"Allowed values (exact case): {allowed_str}."
            )
    elif isinstance(value, dict):
        for op, op_val in value.items():
            if op in ("$eq", "$ne") and isinstance(op_val, str) and op_val not in allowed:
                raise ValueError(
                    f"Invalid value {op_val!r} for '{collection}.{field}'. "
                    f"Allowed values (exact case): {allowed_str}."
                )
            if op in ("$in", "$nin") and isinstance(op_val, list):
                bad = [v for v in op_val if isinstance(v, str) and v not in allowed]
                if bad:
                    raise ValueError(
                        f"Invalid value(s) {bad!r} for '{collection}.{field}'. "
                        f"Allowed values (exact case): {allowed_str}."
                    )


def _check_semantic_mistakes(collection: str, field: str, value: Any) -> None:
    # Catch raw operator strings passed as values, e.g. {"skills": "$eq"}
    if isinstance(value, str) and value in ALLOWED_OPERATORS:
        raise ValueError(
            f"Value {value!r} for field '{field}' is an operator name, not a value. "
            f"Wrap operators in an object, e.g. {{\"{field}\": {{\"$eq\": \"...\"}}}}."
        )

    # Catch email addresses accidentally queried against 'name'
    if collection == "candidates" and field == "name":
        candidate_vals: list[Any] = [value]
        if isinstance(value, dict):
            for op in ("$eq", "$ne", "$regex"):
                if op in value:
                    candidate_vals.append(value[op])
        for v in candidate_vals:
            if isinstance(v, str) and _LOOKS_LIKE_EMAIL_RE.match(v.strip()):
                raise ValueError(
                    f"Value {v!r} looks like an email address. "
                    "Filter on field 'email' instead of 'name'."
                )

    # Catch non-numeric values compared to numeric fields
    if field in NUMERIC_FIELDS:
        to_check: list[Any] = [value]
        if isinstance(value, dict):
            for op, op_val in value.items():
                if op in ("$gt", "$gte", "$lt", "$lte", "$eq", "$ne"):
                    to_check.append(op_val)
        for v in to_check:
            if isinstance(v, str) or isinstance(v, bool):
                raise ValueError(
                    f"Field '{collection}.{field}' expects a number, got {v!r} ({type(v).__name__})."
                )


def validate_mongo_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> tuple[str, dict[str, Any], int, tuple[str, int] | None]:
    """Validate and sanitize a read-only MongoDB query with actionable error feedback."""
    if not isinstance(collection, str) or collection not in ALLOWED_COLLECTIONS:
        raise ValueError(
            f"Invalid collection '{collection}'. {get_schema_feedback()}"
        )

    allowed_fields = ALLOWED_COLLECTIONS[collection]

    if limit is None:
        capped_limit = DEFAULT_QUERY_LIMIT
    elif not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an integer between 1 and 25 (or omitted).")
    elif limit < 1:
        raise ValueError("limit must be at least 1.")
    else:
        capped_limit = min(limit, MAX_QUERY_LIMIT)

    clean_filters: dict[str, Any] = {}
    if filters is not None:
        if not isinstance(filters, dict):
            raise ValueError(
                f"filters must be a JSON object. {get_schema_feedback(collection)}"
            )
        if len(filters) > MAX_FILTER_KEYS:
            raise ValueError(f"Too many filter fields (max {MAX_FILTER_KEYS}).")
        for key, value in filters.items():
            if not isinstance(key, str):
                raise ValueError("Filter keys must be strings.")
            if key.startswith("$"):
                raise ValueError(
                    f"Top-level operator '{key}' is not allowed. "
                    "Put multiple field conditions as separate keys in the same filters dict (implicit AND). "
                    f"{get_schema_feedback(collection)}"
                )
            if key not in allowed_fields:
                other_colls = [c for c, flds in ALLOWED_COLLECTIONS.items() if key in flds and c != collection]
                extra = f" Note: '{key}' belongs to collection '{other_colls[0]}'." if other_colls else ""
                raise ValueError(
                    f"Field '{key}' is not allowed on collection '{collection}'.{extra} "
                    f"Allowed fields: {FIELD_HINTS[collection]}"
                )
            clean_val = _sanitize_value(key, value)
            _check_semantic_mistakes(collection, key, clean_val)
            _check_enum_value(collection, key, clean_val)
            clean_filters[key] = clean_val

    if sort_order is not None and not isinstance(sort_order, str):
        raise ValueError("sort_order must be 'asc' or 'desc'.")
    order_norm = ("desc" if sort_order is None or sort_order == "" else sort_order).lower().strip()
    if order_norm not in ("asc", "desc"):
        raise ValueError("sort_order must be 'asc' or 'desc'.")

    sort_spec: tuple[str, int] | None = None
    if sort_by is not None and sort_by != "":
        if sort_by not in allowed_fields:
            raise ValueError(
                f"sort_by field '{sort_by}' is not allowed on collection '{collection}'. "
                f"Allowed fields: {', '.join(sorted(allowed_fields))}."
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
                raise ValueError(
                    f"Operator '{op}' is not allowed on field '{field}'. "
                    f"Allowed operators: {', '.join(sorted(ALLOWED_OPERATORS))}."
                )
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
    raise ValueError(
        f"Unsupported value type ({type(value).__name__}) for field '{field}'. "
        "Use a scalar value or an operator dict like {\"$in\": [\"Python\"]}."
    )


def execute_mongo_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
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
        return {
            "ok": False,
            "error": str(exc),
            "allowed_schema": get_schema_feedback(collection if collection in ALLOWED_COLLECTIONS else None),
            "count": 0,
            "results": [],
        }

    try:
        db = _db_provider()
        cursor = db[coll_name].find(clean_filters, {"_id": 0})
        if sort_spec is not None:
            cursor = cursor.sort([sort_spec])
        docs = list(cursor.limit(capped_limit))
        payload: dict[str, Any] = {
            "ok": True,
            "collection": coll_name,
            "applied_filters": clean_filters,
            "limit": capped_limit,
            "count": len(docs),
            "results": docs,
        }
        if len(docs) == 0:
            payload["hint"] = (
                f"0 results matched in '{coll_name}'. Available fields: {FIELD_HINTS[coll_name]} "
                "If this looks unexpected, retry once with a corrected field name, exact enum value, "
                "case-insensitive $regex ({'$regex': '...', '$options': 'i'}), or broader filters."
            )
        return payload
    except PyMongoError as exc:
        return {
            "ok": False,
            "error": f"Database query failed: {type(exc).__name__}",
            "count": 0,
            "results": [],
        }


class MongoQueryInput(BaseModel):
    collection: Literal["candidates", "job_postings"] = Field(
        ...,
        description=(
            "REQUIRED. Must be 'candidates' (for people/skills/cgpa/branch/email) "
            "or 'job_postings' (for open/closed roles)."
        ),
    )
    filters: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional MongoDB filter dict using implicit AND (do NOT use top-level $and). "
            "Allowed operators: $gt, $gte, $lt, $lte, $eq, $ne, $in, $nin, $regex, $options. "
            "For 'candidates': name, email, skills (list -> use $in), cgpa (number), "
            "branch (enum: CSE, IT, AI&DS, ECE, ME), year (int), experience_months (int). "
            "For 'job_postings': code, title, department, location, "
            "employment_type (enum: 'Full-time', 'Internship'), "
            "status (enum: 'open', 'closed'), skills_required (list -> use $in), min_cgpa (number)."
        ),
    )
    limit: int | None = Field(
        default=DEFAULT_QUERY_LIMIT,
        ge=1,
        le=MAX_QUERY_LIMIT,
        description=f"Maximum documents to return (integer 1-{MAX_QUERY_LIMIT}). Omit if unsure.",
    )
    sort_by: str | None = Field(
        default=None,
        description="Optional allowlisted field name to sort by (e.g. 'cgpa' or 'min_cgpa').",
    )
    sort_order: Literal["asc", "desc"] | None = Field(
        default="desc",
        description="Sort direction: 'asc' or 'desc'.",
    )


@tool("mongo_query", args_schema=MongoQueryInput)
def mongo_query_tool(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> str:
    """WHEN TO USE: Read-only lookup of 'candidates' or 'job_postings' in MongoDB.
    WHEN NOT TO USE: Do NOT use for policy/interview/FAQ questions (use document_search).
    Do NOT use instead of email_draft when asked to write/draft/send an email to a given address.
    Cannot delete or modify records.

    candidates fields: name, email, skills (list -> use $in), cgpa (number), branch (CSE/IT/AI&DS/ECE/ME), year, experience_months.
    job_postings fields: code, title, department, location, employment_type ('Full-time'/'Internship'), status ('open'/'closed'), skills_required (list -> use $in), min_cgpa.
    """
    payload = execute_mongo_query(
        collection=collection,
        filters=filters,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return json.dumps(payload, default=str)
