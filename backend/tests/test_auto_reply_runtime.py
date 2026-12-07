"""Upgrade and reconcile existing reply records without dispatching new work."""

import sqlite3

import pytest

from app.channels.base import UnifiedMessage
from app.services import auto_reply_runtime, llm_config, message_store, outbound_delivery
from app.services.tenant_context import tenant_scope


@pytest.fixture
def old_database(monkeypatch, tmp_path):
    monkeypatch.setenv("KELLAI_DATA_DIR", str(tmp_path))
    db_path = tmp_path / "kellai.db"
    auto_reply_runtime.ensure_schema()

    def insert(status, *, team=3, lease="old-lease", source_id="inbound-1"):
        with sqlite3.connect(db_path) as db:
            db.execute(
                """INSERT INTO kellai_auto_reply_jobs
                   (team_id, inbound_message_id, customer_id, channel_type, contact_id,
                    reply_content, status, delivery_key, lease_token, available_at,
                    created_at, updated_at)
                   VALUES (?, ?, 7, 'douyin', 'contact-7', '原审批正文', ?, ?, ?, '', '', '')""",
                (team, source_id, status, "auto:" + source_id, lease),
            )
    return insert


@pytest.mark.parametrize(("previous", "current"), [
    ("pending", "cancelled"), ("failed", "cancelled"), ("processing", "unknown"),
    ("sending", "sending"), ("unknown", "unknown"), ("sent", "sent"),
    ("awaiting_persistence", "awaiting_persistence"), ("delivery_failed", "delivery_failed"),
])
def test_upgrade_preserves_one_record_and_never_infers_delivery(old_database, previous, current):
    old_database(previous)
    for _ in range(2):
        status = auto_reply_runtime.runtime_status(team_id=3)
        assert status["enabled"] is False and status["decision_owner"] == "xcagi"
        assert status["counts"] == {current: 1}
    assert not auto_reply_runtime.complete_job("inbound-1", team_id=3, lease_token="old-lease", success=True)
    assert auto_reply_runtime.runtime_status(team_id=9)["counts"] == {}


def test_disabled_after_upgrade_even_when_old_clients_request_enable(old_database):
    with tenant_scope(3):
        llm_config._write_disk({"auto_reply_enabled": True})
        assert llm_config.public_config()["autoReplyEnabled"] is False
        assert llm_config.save_config({"auto_reply_enabled": True})["autoReplyEnabled"] is False
        assert "auto_reply_enabled" not in llm_config._read_disk()


def test_lost_worker_report_uses_original_delivery_without_another_send(old_database, monkeypatch):
    from app.services import growth_loop, workforce_routing
    monkeypatch.setattr(growth_loop, "apply_message_to_growth_loop", lambda _msg: {})
    monkeypatch.setattr(workforce_routing, "touch_assignment", lambda *a, **kw: None)
    old_database("sending")
    old_database("unknown", team=4)
    message = UnifiedMessage(
        id="", customer_id=7, channel_type="douyin", contact_id="contact-7",
        contact_name="Test", direction="outbound", content="原审批正文",
        metadata={"team_id": 3, "auto_reply_inbound_id": "inbound-1"},
        created_at="2026-11-20T00:00:00+00:00",
    )
    reserved = outbound_delivery.prepare_external(message, idempotency_key="auto:inbound-1", team_id=3)
    receipt = outbound_delivery.complete_external(
        idempotency_key="auto:inbound-1", delivery_token=reserved["delivery_token"],
        team_id=3, result={"success": True, "message_id": "provider-original"},
    )
    assert receipt["persisted"] is True
    assert not auto_reply_runtime.complete_job("inbound-1", team_id=3, success=True, lease_token="wrong")
    assert not auto_reply_runtime.complete_job(
        "inbound-1", team_id=3, success=True, lease_token="old-lease", outbound_message_id="other"
    )
    with tenant_scope(3):
        assert not auto_reply_runtime.complete_job("inbound-1", team_id=4, success=True, lease_token="old-lease")
    for _ in range(2):
        assert auto_reply_runtime.runtime_status(team_id=3)["counts"] == {"sent": 1}
    assert auto_reply_runtime.runtime_status(team_id=4)["counts"] == {"unknown": 1}
    assert len(message_store.get_messages(7, team_id=3)) == 1
