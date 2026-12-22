from datetime import datetime, timezone
from typing import Any

from pymongo import ASCENDING, DESCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.config import settings

_client: MongoClient | None = None


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_client() -> MongoClient:
    global _client
    if _client is None:
        _client = MongoClient(
            settings.mongodb_uri,
            serverSelectionTimeoutMS=3000,
            connectTimeoutMS=3000,
            socketTimeoutMS=5000,
        )
    return _client


def get_db() -> Database:
    return get_client()[settings.mongodb_db_name]


def close_client() -> None:
    global _client
    if _client is not None:
        _client.close()
        _client = None


def ping_mongo() -> tuple[bool, str | None]:
    try:
        get_client().admin.command("ping")
        return True, None
    except PyMongoError as exc:
        return False, f"MongoDB unreachable: {type(exc).__name__}"


def ensure_indexes(db: Database | None = None) -> None:
    database = db if db is not None else get_db()
    database["candidates"].create_index([("email", ASCENDING)], unique=True)
    database["candidates"].create_index([("cgpa", DESCENDING)])
    database["candidates"].create_index([("skills", ASCENDING)])
    database["job_postings"].create_index([("code", ASCENDING)], unique=True)
    database["job_postings"].create_index([("status", ASCENDING)])
    database["tasks"].create_index([("task_id", ASCENDING)], unique=True)
    database["tasks"].create_index([("session_id", ASCENDING), ("created_at", DESCENDING)])
    database["tasks"].create_index([("created_at", DESCENDING)])
    database["email_drafts"].create_index([("draft_id", ASCENDING)], unique=True)
    database["email_drafts"].create_index([("task_id", ASCENDING)])


def serialize_doc(doc: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in doc.items():
        if key == "_id":
            out[key] = str(value)
        elif isinstance(value, datetime):
            out[key] = value.isoformat()
        elif isinstance(value, list):
            out[key] = [serialize_doc(v) if isinstance(v, dict) else v for v in value]
        elif isinstance(value, dict):
            out[key] = serialize_doc(value)
        else:
            out[key] = value
    return out
