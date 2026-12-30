"""Explicit operator script to archive aged outbox_events rows without losing audit payloads.

Defaults to --dry-run (prints counts only). Pass --apply to move eligible rows into
public.outbox_events_archive via the archive_outbox_events() PostgreSQL RPC.

Never deletes from public.task_events, public.task_retry_history, or active/failed/dead_letter
internal_draft_audit rows.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db import close_client, get_db


def count_eligible(destination: str, older_than_days: int) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, older_than_days))).isoformat()
    target_status = "pending" if destination == "event_bus" else "delivered"
    resp = (
        get_db()
        .table("outbox_events")
        .select("event_id", count="exact")
        .eq("destination", destination)
        .eq("status", target_status)
        .lte("created_at", cutoff)
        .execute()
    )
    return int(resp.count or len(resp.data or []))


def main() -> int:
    parser = argparse.ArgumentParser(description="Archive aged outbox_events rows into outbox_events_archive.")
    parser.add_argument(
        "--destination",
        choices=("event_bus", "internal_draft_audit"),
        default="event_bus",
        help="Outbox destination to inspect/archive (default: event_bus).",
    )
    parser.add_argument(
        "--older-than-days",
        type=int,
        default=14,
        help="Minimum row age in days before archiving (default: 14).",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=500,
        help="Maximum rows moved per RPC call (default: 500, max: 5000).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute archival RPC. Without this flag, runs in read-only --dry-run mode.",
    )
    args = parser.parse_args()

    try:
        if not args.apply:
            eligible = count_eligible(args.destination, args.older_than_days)
            print(
                f"[DRY-RUN] destination={args.destination} older_than_days={args.older_than_days} "
                f"eligible_rows={eligible}"
            )
            return 0

        resp = (
            get_db()
            .rpc(
                "archive_outbox_events",
                {
                    "p_destination": args.destination,
                    "p_older_than_days": args.older_than_days,
                    "p_max_batch": args.batch_size,
                },
            )
            .execute()
        )
        moved = int(resp.data or 0)
        print(
            f"[OK] Archived {moved} row(s) from destination={args.destination} "
            f"(older_than_days={args.older_than_days})."
        )
        return 0
    except Exception as exc:
        print(f"[ERROR] Outbox maintenance failed: {exc}")
        return 1
    finally:
        close_client()


if __name__ == "__main__":
    raise SystemExit(main())
