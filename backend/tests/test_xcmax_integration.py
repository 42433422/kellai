from __future__ import annotations

import json
from pathlib import Path
from urllib.request import Request

import pytest

from app.services import xcmax_integration


class _Response:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self._payload).encode("utf-8")


def test_xcmax_request_stays_on_loopback_and_marks_enterprise_client_plane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[Request] = []

    def fake_urlopen(request: Request, timeout: int):
        assert timeout == 4
        captured.append(request)
        return _Response({"success": True, "data": {"state": "pending"}})

    monkeypatch.setenv("KELLAI_XCMAX_API_BASE", "http://127.0.0.1:17500")
    monkeypatch.setattr(xcmax_integration.urllib.request, "urlopen", fake_urlopen)

    payload = xcmax_integration._xcmax_request("/api/kellai/binding/pending")

    assert payload["data"]["state"] == "pending"
    assert len(captured) == 1
    request = captured[0]
    headers = {key.lower(): value for key, value in request.header_items()}
    assert request.full_url == "http://127.0.0.1:17500/api/kellai/binding/pending"
    assert headers["x-kellai-local-pairing"] == "1"
    assert headers["x-xcmax-client-shell"] == "enterprise"


def test_xcmax_base_rejects_non_loopback_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KELLAI_XCMAX_API_BASE", "https://example.com")
    with pytest.raises(RuntimeError, match="本机回环地址"):
        xcmax_integration._xcmax_base()


def test_local_connection_file_and_public_status_never_expose_access_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("KELLAI_DATA_DIR", str(tmp_path))
    xcmax_integration._write(
        {
            "version": 1,
            "connection": {
                "connection_id": "local-connection",
                "access_token": "secret-token-must-stay-local",
                "authorized_scopes": ["customer_profiles.read"],
                "authorized_by": {"id": "owner-1"},
            },
        }
    )

    stored_path = tmp_path / "integrations" / "xcmax.json"
    assert stored_path.stat().st_mode & 0o777 == 0o600
    public = xcmax_integration._public_connection(xcmax_integration._read()["connection"])
    assert public is not None
    assert "access_token" not in public


def test_approved_pairing_keeps_only_a_verifier_and_survives_reload(monkeypatch, tmp_path):
    import hashlib
    from fastapi import HTTPException
    from app.services.tenant_context import tenant_scope

    monkeypatch.setenv("KELLAI_DATA_DIR", str(tmp_path))
    host = {}

    def host_request(path, *, method, data):
        assert method == "POST" and path.endswith("/approve")
        host.update(data)
        return {"data": {"connection_id": data["request_id"]}}

    monkeypatch.setattr(xcmax_integration, "_xcmax_request", host_request)
    with tenant_scope(8):
        xcmax_integration.approve_authorization(request_id="test-request", authorization_secret="fixture",
                                              accepted_scopes=["channels.read"], current_user={"id": 21})
    token = host["access_token"]
    deposit = tmp_path / "tenants/8/integrations/xcmax.json"
    text = deposit.read_text()
    assert token not in text and '"access_token"' not in text
    digest = json.loads(text)["connection"]["access_token_sha256"]
    assert digest == hashlib.sha256(token.encode()).hexdigest()
    verified = xcmax_integration.authorize_access_token(token, "channels.read")
    assert verified["team_id"] == 8 and not any("access_token" in key for key in verified)
    with pytest.raises(HTTPException) as denied:
        xcmax_integration.authorize_access_token(digest, "channels.read")
    assert denied.value.status_code == 401


@pytest.mark.parametrize("current", [None, "replacement", "corrupt", "migration_marker"])
def test_current_tenant_record_supersedes_legacy_archive(monkeypatch, tmp_path, current):
    from fastapi import HTTPException
    from app.services import tenant_context

    monkeypatch.setenv("KELLAI_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tenant_context, "infer_legacy_owner_team_id", lambda: 8)
    legacy = {"access_token": "old-fixture", "authorized_scopes": ["channels.read"]}
    archive = tmp_path / "integrations/xcmax.json"
    archive.parent.mkdir()
    archive.write_text(json.dumps({"connection": legacy}))
    assert xcmax_integration.authorize_access_token("old-fixture", "channels.read")["team_id"] == 8
    with tenant_context.tenant_scope(8):
        if current == "migration_marker":
            (xcmax_integration._store_path().parents[1] / ".legacy-tenant-migration-v1.json").write_text("{}")
        elif current == "corrupt":
            xcmax_integration._store_path().write_text("{")
        else:
            xcmax_integration._write({"connection": {**legacy, "access_token": current} if current else None})
    with pytest.raises(HTTPException) as denied:
        xcmax_integration.authorize_access_token("old-fixture", "channels.read")
    assert denied.value.status_code == 401
    if current == "replacement":
        assert xcmax_integration.authorize_access_token(current, "channels.read")["team_id"] == 8


def test_duplicate_credentials_across_workspaces_are_ambiguous(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from app.services.tenant_context import tenant_scope

    monkeypatch.setenv("KELLAI_DATA_DIR", str(tmp_path))
    for team in (3, 4):
        with tenant_scope(team):
            xcmax_integration._write({"connection": {
                "access_token": "shared-fixture", "authorized_scopes": ["channels.read"], "team_id": team,
            }})
    with pytest.raises(HTTPException) as denied:
        xcmax_integration.authorize_access_token("shared-fixture", "channels.read")
    assert denied.value.status_code == 401
