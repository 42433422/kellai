"""Explicitly scoped local channel access for the installed XCMAX module."""

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.tenant_context import tenant_scope

router = APIRouter(prefix="/api/kellai/integrations/xcmax", tags=["xcmax"])


class SendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"^\S+$")
    approval_id: str | None = Field(default=None, min_length=1, max_length=256, pattern=r"^\S+$")
    customer_id: int = Field(gt=0)
    channel_type: str = Field(min_length=1, max_length=32)
    contact_id: str = Field(min_length=1, max_length=256)
    content: str = Field(min_length=1, max_length=8000)
    client_request_id: str = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def require_complete_host_context(self):
        if (self.task_id is None) != (self.approval_id is None):
            raise ValueError("宿主任务与审批标识必须同时提供")
        return self


def _connection(request: Request, scope: str) -> dict:
    from app.api.routes import _require_xcmax_loopback
    from app.services.xcmax_integration import authorize_access_token
    return authorize_access_token(_require_xcmax_loopback(request), scope)


@router.get("/channels")
async def channels(request: Request):
    from app.api.routes import list_channels
    connection = _connection(request, "channels.read")
    with tenant_scope(int(connection["team_id"])):
        response = await list_channels()
    return {"success": True, "data": {"channels": response["data"], "host_send_context_version": 1}}


@router.post("/messages/send")
async def send_message(body: SendBody, request: Request):
    from app.api.routes import ChannelSendMessageBody
    from app.services.messaging import send
    connection = _connection(request, "messages.send")
    with tenant_scope(int(connection["team_id"])):
        message = ChannelSendMessageBody(**body.model_dump(exclude={"task_id", "approval_id"}))
        context = {"host_task_id": body.task_id, "host_approval_id": body.approval_id,
                   "host_binding_id": connection["connection_id"]} if body.task_id else None
        return await send(message, user=connection["actor"], native_allowed=False, host_context=context)


@router.get("/messages/requests/{client_request_id}")
def message_receipt(client_request_id: str, request: Request):
    from app.services.messaging import receipt
    connection = _connection(request, "messages.send")
    with tenant_scope(int(connection["team_id"])):
        return receipt(client_request_id, user=connection["actor"])


async def _provider_evidence(client_request_id: str, request: Request, reply_message_id: int | None = None,
                             after_id: int | None = None):
    from app.services.messaging import read_provider_message

    grant = _connection(request, "messages.send")
    _connection(request, "customer_conversations.read")
    with tenant_scope(int(grant["team_id"])):
        evidence = await read_provider_message(client_request_id, user=grant["actor"],
                                               binding_id=grant["connection_id"], reply_message_id=reply_message_id,
                                               after_id=after_id)
    # An operator can revoke access while the remote GET is in progress.
    for scope in ("messages.send", "customer_conversations.read"):
        current = _connection(request, scope)
        if (current["team_id"], current["connection_id"]) != (grant["team_id"], grant["connection_id"]):
            raise HTTPException(status_code=403, detail="授权归属已变更")
    return {"success": True, "data": evidence}


@router.get("/messages/requests/{client_request_id}/provider-message")
async def provider_message(client_request_id: str, request: Request):
    return await _provider_evidence(client_request_id, request)


@router.get("/messages/requests/{client_request_id}/provider-reply")
async def provider_reply(client_request_id: str, request: Request, message_id: int = Query(gt=0, le=2_147_483_647)):
    return await _provider_evidence(client_request_id, request, message_id)


@router.get("/messages/requests/{client_request_id}/provider-replies")
async def provider_replies(client_request_id: str, request: Request,
                           after_id: int = Query(default=0, ge=0, le=9_223_372_036_854_775_807)):
    return await _provider_evidence(client_request_id, request, after_id=after_id)
