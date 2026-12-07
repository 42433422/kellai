"""Synchronize authorized inboxes while preserving the desktop relay cursor."""

from __future__ import annotations

import asyncio
import logging

from app.services.tenant_context import tenant_scope

logger = logging.getLogger(__name__)


def _owners() -> list[dict]:
    from app.services.auth import _conn
    with _conn() as connection:
        rows = connection.execute(
            "SELECT id, team_id, role FROM kellai_users "
            "WHERE is_active=1 AND team_id>0 AND role IN ('owner','admin') ORDER BY id"
        ).fetchall()
    owners: dict[int, dict] = {}
    for row in rows:
        owners.setdefault(int(row["team_id"]), dict(row))
    return list(owners.values())


async def run_once() -> dict:
    from app.channels import ChannelRegistry
    from app.channels.config_store import get_all
    from app.services.auto_reply_runtime import reconcile_jobs
    from app.services.channel_ingest import sync_inbox
    from app.services.douyin_channel import bridge_server_enabled

    summary = {"tenants": 0, "jobs": 0, "errors": 0}
    for owner in _owners():
        team_id = int(owner["team_id"])
        with tenant_scope(team_id):
            try:
                for row in ChannelRegistry().list_channels():
                    kind = row["channel_type"]
                    # The remote inbox has one downstream acknowledgement
                    # cursor. Its bridge process must leave ownership with the
                    # desktop/CRM consumer, just like the webhook ingress does.
                    if kind == "douyin" and bridge_server_enabled():
                        continue
                    capability = row.get("capabilities") or {}
                    config = get_all(kind)
                    if not config.get("enabled"):
                        continue
                    if capability.get("receive"):
                        synced = await sync_inbox(team_id=team_id, channel_type=kind)
                        if not synced.get("success"):
                            summary["errors"] += 1
                await asyncio.to_thread(reconcile_jobs, team_id)
                summary["tenants"] += 1
            except Exception:
                logger.exception("渠道工作循环失败: team=%s", team_id)
                summary["errors"] += 1
    return summary


async def run(stop: asyncio.Event, *, interval: float = 5.0) -> None:
    while not stop.is_set():
        try:
            await run_once()
        except Exception:
            logger.exception("渠道工作循环暂不可用")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
