"""Read and reconcile the previous local reply ledger. XCAGI owns new work."""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from app.services.crm_store import _crm_db_path
from app.services.tenant_context import (
    infer_legacy_owner_team_id,
    resolve_team_id,
)


REALTIME_REPLY_WINDOW_SECONDS = 15 * 60

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return (value or _now()).isoformat()


def ensure_schema() -> None:
    with sqlite3.connect(str(_crm_db_path()), timeout=30) as conn:
        existing = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='kellai_auto_reply_jobs'"
        ).fetchone()
        if existing:
            info = conn.execute("PRAGMA table_info(kellai_auto_reply_jobs)").fetchall()
            primary_key = [
                str(row[1])
                for row in sorted(info, key=lambda item: int(item[5]))
                if int(row[5]) > 0
            ]
            if primary_key != ["team_id", "inbound_message_id"]:
                conn.execute(
                    "ALTER TABLE kellai_auto_reply_jobs "
                    "RENAME TO kellai_auto_reply_jobs_legacy_tenant"
                )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS kellai_auto_reply_jobs (
                team_id INTEGER NOT NULL DEFAULT 0,
                inbound_message_id TEXT NOT NULL,
                customer_id INTEGER NOT NULL,
                channel_type TEXT NOT NULL,
                contact_id TEXT NOT NULL,
                contact_name TEXT NOT NULL DEFAULT '',
                inbound_content TEXT NOT NULL DEFAULT '',
                content_type TEXT NOT NULL DEFAULT 'text',
                stage TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                reply_content TEXT NOT NULL DEFAULT '',
                policy_reason TEXT NOT NULL DEFAULT '',
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at TEXT NOT NULL,
                lease_until TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                outbound_message_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                sent_at TEXT NOT NULL DEFAULT '',
                lease_token TEXT NOT NULL DEFAULT '',
                delivery_key TEXT NOT NULL DEFAULT '',
                inbound_at TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (team_id, inbound_message_id)
            )
            """
        )
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(kellai_auto_reply_jobs)")}
        for name in ("lease_token", "delivery_key", "inbound_at"):
            if name not in columns:
                conn.execute(f"ALTER TABLE kellai_auto_reply_jobs ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
        legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='kellai_auto_reply_jobs_legacy_tenant'"
        ).fetchone()
        if legacy:
            owner_team_id = infer_legacy_owner_team_id()
            conn.execute(
                f"""
                INSERT OR IGNORE INTO kellai_auto_reply_jobs
                    (team_id, inbound_message_id, customer_id, channel_type,
                     contact_id, contact_name, inbound_content, content_type,
                     stage, status, reply_content, policy_reason, attempts,
                     available_at, lease_until, last_error, outbound_message_id,
                     created_at, updated_at, sent_at)
                SELECT CASE WHEN team_id > 0 THEN team_id ELSE {int(owner_team_id or 0)} END,
                       inbound_message_id, customer_id, channel_type, contact_id,
                       contact_name, inbound_content, content_type, stage, status,
                       reply_content, policy_reason, attempts, available_at,
                       lease_until, last_error, outbound_message_id, created_at,
                       updated_at, sent_at
                FROM kellai_auto_reply_jobs_legacy_tenant
                """
            )
            conn.execute("DROP TABLE kellai_auto_reply_jobs_legacy_tenant")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auto_reply_team_status "
            "ON kellai_auto_reply_jobs(team_id, status, available_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_auto_reply_team_contact "
            "ON kellai_auto_reply_jobs(team_id, channel_type, contact_id, created_at)"
        )
        conn.commit()


@contextmanager
def _connect():
    ensure_schema()
    conn = sqlite3.connect(str(_crm_db_path()), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _verified_delivery(row: sqlite3.Row, team_id: int) -> dict[str, Any] | None:
    from app.services import outbound_delivery

    key = str(row["delivery_key"] or "")
    if key != f"auto:{row['inbound_message_id']}":
        return None
    if not outbound_delivery.delivery_matches(
        key, team_id=team_id, customer_id=int(row["customer_id"]),
        channel_type=str(row["channel_type"]), contact_id=str(row["contact_id"]),
        content=str(row["reply_content"]), auto_reply_inbound_id=str(row["inbound_message_id"]),
    ):
        return None
    return outbound_delivery.get_delivery(key, team_id=team_id)


def complete_job(
    inbound_message_id: str, *, success: bool, error: str = "",
    outbound_message_id: str = "", team_id: int = 0,
    lease_token: str = "", delivery_key: str = "",
) -> bool:
    """Complete only the current lease and a matching durable provider receipt."""

    inbound_id = str(inbound_message_id or "").strip()
    if not inbound_id or not lease_token:
        return False
    try:
        team_id = resolve_team_id(team_id, required=True)
    except PermissionError:
        return False
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM kellai_auto_reply_jobs WHERE team_id=? AND inbound_message_id=?",
            (team_id, inbound_id),
        ).fetchone()
    if row is None or not secrets.compare_digest(row["lease_token"], lease_token):
        return False
    if delivery_key and delivery_key != row["delivery_key"]:
        return False
    if row["status"] not in {"processing", "sending", "unknown", "awaiting_persistence", "sent"}:
        return False
    delivery = _verified_delivery(row, team_id)
    now = _now()
    if not delivery:
        return False
    if delivery["status"] == "accepted":
        if outbound_message_id and outbound_message_id != delivery["message_id"]:
            return False
        if row["status"] == "sent" and delivery["persisted"]:
            return True
        status = "sent" if delivery["persisted"] else "awaiting_persistence"
        outbound_message_id = delivery["message_id"]
        error = "" if delivery["persisted"] else "message_persistence_pending"
    elif delivery["status"] == "failed":
        status, error = "delivery_failed", delivery.get("error") or "provider_rejected"
    else:
        status, error = "unknown", "provider_result_unknown"
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE kellai_auto_reply_jobs SET status=?, outbound_message_id=?, sent_at=?, "
            "lease_until='', last_error=?, updated_at=? "
            "WHERE team_id=? AND inbound_message_id=? AND lease_token=? AND status=?",
            (status, str(outbound_message_id or ""), _iso(now) if status == "sent" else str(row["sent_at"]),
             str(error or "")[:1000], _iso(now),
             team_id, inbound_id, lease_token, row["status"]),
        )
        return int(cursor.rowcount or 0) > 0


def reconcile_jobs(team_id: int) -> None:
    """Recover lost worker reports from existing delivery receipts, without send."""

    from app.services import outbound_delivery

    team_id = resolve_team_id(team_id, required=True)
    outbound_delivery.ensure_schema()
    with _connect() as conn:
        # Existing workers may already have acted. Preserve their request and
        # lease for receipt reconciliation, and retire drafts that never started.
        conn.execute(
            "UPDATE kellai_auto_reply_jobs SET status='unknown' WHERE team_id=? AND status='processing'",
            (team_id,),
        )
        conn.execute(
            "UPDATE kellai_auto_reply_jobs SET status='cancelled', last_error='dispatch_moved_to_xcagi' "
            "WHERE team_id=? AND status IN ('pending','failed')",
            (team_id,),
        )
        rows = conn.execute(
            "SELECT job.* FROM kellai_auto_reply_jobs job JOIN kellai_outbound_deliveries delivery "
            "ON delivery.team_id=job.team_id AND delivery.request_id=job.delivery_key "
            "WHERE job.team_id=? AND delivery.status IN ('accepted','failed') "
            "AND job.status IN ('sending', 'unknown', 'awaiting_persistence') "
            "ORDER BY job.updated_at", (team_id,),
        ).fetchall()
    for row in rows:
        complete_job(str(row["inbound_message_id"]), success=False,
                     lease_token=str(row["lease_token"]), team_id=team_id)


def runtime_status(*, team_id: int = 0) -> dict[str, Any]:
    team_id = resolve_team_id(team_id, required=True)
    reconcile_jobs(team_id)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS count FROM kellai_auto_reply_jobs "
            "WHERE team_id = ? GROUP BY status",
            (team_id,),
        ).fetchall()
        latest = conn.execute(
            "SELECT * FROM kellai_auto_reply_jobs WHERE team_id = ? "
            "ORDER BY updated_at DESC LIMIT 1",
            (team_id,),
        ).fetchone()
    counts = {str(row["status"]): int(row["count"] or 0) for row in rows}
    latest_payload: dict[str, Any] = {}
    if latest is not None:
        latest_payload = {
            "inbound_message_id": str(latest["inbound_message_id"]),
            "contact_name": str(latest["contact_name"]),
            "channel_type": str(latest["channel_type"]),
            "status": str(latest["status"]),
            "last_error": str(latest["last_error"]),
            "updated_at": str(latest["updated_at"]),
            "sent_at": str(latest["sent_at"]),
            "policy_reason": str(latest["policy_reason"]),
        }
    return {
        "enabled": False,
        "decision_owner": "xcagi",
        "realtime_window_seconds": REALTIME_REPLY_WINDOW_SECONDS,
        "stages": [],
        "counts": counts,
        "latest": latest_payload,
    }
