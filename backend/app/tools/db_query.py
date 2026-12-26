from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any, Callable, Literal

import httpx
from langchain_core.tools import tool
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field

from app.db import DatabaseError, get_client

ALLOWED_JOB_STATUSES: tuple[str, ...] = ("open", "closed")
ALLOWED_EMPLOYMENT_TYPES: tuple[str, ...] = ("Full-time", "Internship")
ALLOWED_BRANCHES: tuple[str, ...] = ("CSE", "IT", "AI&DS", "ECE", "ME")

ALLOWED_TABLES: dict[str, set[str]] = {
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

ARRAY_FIELDS: set[str] = {"skills", "skills_required"}

TABLE_SELECT_COLUMNS: dict[str, str] = {
    "candidates": "name,email,skills,cgpa,branch,year,experience_months",
    "job_postings": "code,title,department,location,employment_type,status,skills_required,min_cgpa",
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
_SIMPLE_LITERAL_RE = re.compile(r"^[A-Za-z0-9 .&+-]+$")

_client_provider: Callable[[], Any] = get_client


def set_client_provider(provider: Callable[[], Any]) -> None:
    """Override the Supabase client provider (used by tests)."""
    global _client_provider
    _client_provider = provider


def reset_client_provider() -> None:
    global _client_provider
    _client_provider = get_client


def get_schema_feedback(collection: str | None = None) -> str:
    """Return a concise summary of allowed tables, fields, enums, and operators."""
    ops = ", ".join(sorted(ALLOWED_OPERATORS))
    if collection in FIELD_HINTS:
        return f"Table '{collection}' fields: {FIELD_HINTS[collection]} Allowed operators: {ops}."
    parts = [f"{tbl}: {FIELD_HINTS[tbl]}" for tbl in sorted(ALLOWED_TABLES)]
    return f"Allowed tables -> {' | '.join(parts)} Allowed operators: {ops}."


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
    if isinstance(value, str) and value in ALLOWED_OPERATORS:
        raise ValueError(
            f"Value {value!r} for field '{field}' is an operator name, not a value. "
            f"Wrap operators in an object, e.g. {{\"{field}\": {{\"$eq\": \"...\"}}}}."
        )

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


def validate_db_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> tuple[str, dict[str, Any], int, tuple[str, bool] | None]:
    """Validate and sanitize a read-only Supabase Postgres query with actionable feedback."""
    if not isinstance(collection, str) or collection not in ALLOWED_TABLES:
        raise ValueError(f"Invalid table '{collection}'. {get_schema_feedback()}")

    allowed_fields = ALLOWED_TABLES[collection]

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
            raise ValueError(f"filters must be a JSON object. {get_schema_feedback(collection)}")
        if len(filters) > MAX_FILTER_KEYS:
            raise ValueError(f"Too many filter fields (max {MAX_FILTER_KEYS}).")
        for key, value in filters.items():
            if not isinstance(key, str):
                raise ValueError("Filter keys must be strings.")
            if key.startswith("$"):
                if key in ("$regex", "$options"):
                    raise ValueError(
                        f"Top-level operator '{key}' is not allowed. "
                        "Nest '$regex' and '$options' INSIDE the target field value, e.g. "
                        "{\"name\": {\"$regex\": \"Aarav\", \"$options\": \"i\"}}. "
                        f"{get_schema_feedback(collection)}"
                    )
                raise ValueError(
                    f"Top-level operator '{key}' is not allowed. "
                    "Put multiple field conditions as separate keys in the same filters dict (implicit AND). "
                    f"{get_schema_feedback(collection)}"
                )
            if key not in allowed_fields:
                other_tbls = [c for c, flds in ALLOWED_TABLES.items() if key in flds and c != collection]
                extra = f" Note: '{key}' belongs to table '{other_tbls[0]}'." if other_tbls else ""
                raise ValueError(
                    f"Field '{key}' is not allowed on table '{collection}'.{extra} "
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

    sort_spec: tuple[str, bool] | None = None
    if sort_by is not None and sort_by != "":
        if sort_by not in allowed_fields:
            raise ValueError(
                f"sort_by field '{sort_by}' is not allowed on table '{collection}'. "
                f"Allowed fields: {', '.join(sorted(allowed_fields))}."
            )
        sort_spec = (sort_by, order_norm == "desc")

    return collection, clean_filters, capped_limit, sort_spec


def _normalize_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, Decimal):
            out[k] = float(v)
        else:
            out[k] = v
    return out


def _matches_regex(val: Any, pattern: str, options: str) -> bool:
    if val is None:
        return False
    flags = 0
    if "i" in options:
        flags |= re.IGNORECASE
    if "m" in options:
        flags |= re.MULTILINE
    if "s" in options:
        flags |= re.DOTALL
    if isinstance(val, list):
        return any(re.search(pattern, str(item), flags) for item in val)
    return bool(re.search(pattern, str(val), flags))


def execute_db_query(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> dict[str, Any]:
    """Run a validated read-only Supabase PostgREST select query."""
    try:
        tbl_name, clean_filters, capped_limit, sort_spec = validate_db_query(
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
            "allowed_schema": get_schema_feedback(collection if collection in ALLOWED_TABLES else None),
            "count": 0,
            "results": [],
        }

    try:
        client = _client_provider()
        query = client.table(tbl_name).select(TABLE_SELECT_COLUMNS[tbl_name])
        post_filters: list[tuple[str, str, Any]] = []

        for field, value in clean_filters.items():
            if isinstance(value, dict):
                if "$regex" in value:
                    pat = value["$regex"]
                    opts = value.get("$options", "")
                    if field not in ARRAY_FIELDS and _SIMPLE_LITERAL_RE.match(pat):
                        if "i" in opts:
                            query = query.ilike(field, f"%{pat}%")
                        else:
                            query = query.like(field, f"%{pat}%")
                    else:
                        post_filters.append((field, "regex", (pat, opts)))
                for op, op_val in value.items():
                    if op in ("$regex", "$options"):
                        continue
                    if op == "$gt":
                        query = query.gt(field, op_val)
                    elif op == "$gte":
                        query = query.gte(field, op_val)
                    elif op == "$lt":
                        query = query.lt(field, op_val)
                    elif op == "$lte":
                        query = query.lte(field, op_val)
                    elif op == "$eq":
                        if field in ARRAY_FIELDS:
                            query = query.contains(field, [op_val])
                        elif op_val is None:
                            query = query.is_(field, "null")
                        else:
                            query = query.eq(field, op_val)
                    elif op == "$ne":
                        if field in ARRAY_FIELDS:
                            post_filters.append((field, "ne_array", op_val))
                        elif op_val is None:
                            query = query.not_.is_(field, "null")
                        else:
                            query = query.neq(field, op_val)
                    elif op == "$in":
                        if field in ARRAY_FIELDS:
                            query = query.overlaps(field, [str(x) for x in op_val])
                        else:
                            query = query.in_(field, op_val)
                    elif op == "$nin":
                        if field in ARRAY_FIELDS:
                            post_filters.append((field, "nin_array", set(op_val)))
                        else:
                            post_filters.append((field, "nin", set(op_val)))
            else:
                if field in ARRAY_FIELDS:
                    query = query.contains(field, [value])
                elif value is None:
                    query = query.is_(field, "null")
                else:
                    query = query.eq(field, value)

        if sort_spec is not None:
            query = query.order(sort_spec[0], desc=sort_spec[1])

        # Only apply SQL limit before post-filters when there are no Python-side regex/$nin filters.
        if not post_filters:
            query = query.limit(capped_limit)

        resp = query.execute()
        rows = [_normalize_row(dict(r)) for r in (resp.data or [])]

        if post_filters:
            filtered: list[dict[str, Any]] = []
            for row in rows:
                keep = True
                for field, kind, arg in post_filters:
                    val = row.get(field)
                    if kind == "regex":
                        pat, opts = arg
                        if not _matches_regex(val, pat, opts):
                            keep = False
                            break
                    elif kind == "ne_array":
                        if isinstance(val, list) and arg in val:
                            keep = False
                            break
                    elif kind == "nin_array":
                        if isinstance(val, list) and any(item in arg for item in val):
                            keep = False
                            break
                    elif kind == "nin":
                        if val in arg:
                            keep = False
                            break
                if keep:
                    filtered.append(row)
            rows = filtered[:capped_limit]

        payload: dict[str, Any] = {
            "ok": True,
            "collection": tbl_name,
            "applied_filters": clean_filters,
            "limit": capped_limit,
            "count": len(rows),
            "results": rows,
        }
        if len(rows) == 0:
            payload["hint"] = (
                f"0 results matched in '{tbl_name}'. Available fields: {FIELD_HINTS[tbl_name]} "
                "If this looks unexpected, retry once with a corrected field name, exact enum value, "
                "case-insensitive $regex ({'$regex': '...', '$options': 'i'}), or broader filters."
            )
        return payload
    except DatabaseError as exc:
        return {"ok": False, "error": str(exc), "count": 0, "results": []}
    except (APIError, httpx.HTTPError, RuntimeError, ValueError) as exc:
        return {
            "ok": False,
            "error": f"Database query failed: {type(exc).__name__}",
            "count": 0,
            "results": [],
        }


class DBQueryInput(BaseModel):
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
            "Optional filter dict using implicit AND (do NOT use top-level $and). "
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
        description=f"Maximum rows to return (integer 1-{MAX_QUERY_LIMIT}). Omit if unsure.",
    )
    sort_by: str | None = Field(
        default=None,
        description="Optional allowlisted column name to sort by (e.g. 'cgpa' or 'min_cgpa').",
    )
    sort_order: Literal["asc", "desc"] | None = Field(
        default="desc",
        description="Sort direction: 'asc' or 'desc'.",
    )


@tool("db_query", args_schema=DBQueryInput)
def db_query_tool(
    collection: str,
    filters: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_QUERY_LIMIT,
    sort_by: str | None = None,
    sort_order: str | None = "desc",
) -> str:
    """WHEN TO USE: Read-only lookup of 'candidates' or 'job_postings' in Supabase Postgres.
    WHEN NOT TO USE: Do NOT use for policy/interview/FAQ questions (use document_search).
    Do NOT use instead of email_draft when asked to write/draft/send an email to a given address.
    Cannot delete or modify records.

    candidates fields: name, email, skills (list -> use $in), cgpa (number), branch (CSE/IT/AI&DS/ECE/ME), year, experience_months.
    job_postings fields: code, title, department, location, employment_type ('Full-time'/'Internship'), status ('open'/'closed'), skills_required (list -> use $in), min_cgpa.
    """
    payload = execute_db_query(
        collection=collection,
        filters=filters,
        limit=limit,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return json.dumps(payload, default=str)
