"""/v1/ai_chat: chats, questions, sensitive-data checks, downloads and token usage."""
from __future__ import annotations

from datetime import date, datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.core.auth import require_scope, tenant_conn
from app.core.security.rate_limit import check_key
from app.core.tenancy import Principal

from . import service
from .schemas import CheckRequest, ConversationCreate, ConversationUpdate, Feedback, SendMessage, UsageQuery

router = APIRouter(tags=["ai_chat"])
ASKS_PER_MINUTE = 20
SUGGESTIONS = [
    "Summarise today's escalations",
    "Unanswered customer messages",
    "Track an AWB",
    "Which team replies slowest?",
    "NDR reattempt requests this week",
    "Weekly escalation report",
]

read = require_scope("reports:read")
write = require_scope("reports:write")


@router.get("/suggestions")
async def suggestions(_: Principal = Depends(read)):
    return {"suggestions": SUGGESTIONS}


@router.post("/check")
async def check(body: CheckRequest, _: Principal = Depends(read)):
    """Live warning while the user types: nothing is saved or sent anywhere."""
    return service.check(body.content)


@router.get("/conversations")
async def list_conversations(q: str | None = Query(default=None, max_length=200),
                             limit: int = Query(default=50, ge=1, le=200), before: datetime | None = None,
                             principal: Principal = Depends(read), conn=Depends(tenant_conn)):
    return {"conversations": await service.list_conversations(conn, principal, q=q, limit=limit, before=before)}


@router.post("/conversations", status_code=201)
async def create_conversation(body: ConversationCreate, principal: Principal = Depends(write),
                              conn=Depends(tenant_conn)):
    return await service.create_conversation(conn, principal, body)


@router.get("/conversations/{conversation_id}")
async def get_conversation(conversation_id: UUID, principal: Principal = Depends(read), conn=Depends(tenant_conn)):
    return await service.conversation_detail(conn, principal, conversation_id)


@router.patch("/conversations/{conversation_id}")
async def update_conversation(conversation_id: UUID, body: ConversationUpdate, principal: Principal = Depends(write),
                              conn=Depends(tenant_conn)):
    return await service.update_conversation(conn, principal, conversation_id, body)


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: UUID, principal: Principal = Depends(write),
                              conn=Depends(tenant_conn)):
    await service.delete_conversation(conn, principal, conversation_id)
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages")
async def ask(conversation_id: UUID, body: SendMessage, request: Request, principal: Principal = Depends(write)):
    """Deliberately no tenant_conn: the service opens short transactions so none stays open during the AI call.
    409 sensitive_data: the question holds secrets or personal data; resend with confirm_sensitive=true."""
    owner = principal.user_id or principal.api_key_id
    await check_key(request.app.state.redis, f"ai_chat:{principal.tenant_id}:{owner}", ASKS_PER_MINUTE)
    ip = request.client.host if request.client else None
    return await service.ask(request.app.state.db, request.app.state.services["ai"], principal, conversation_id,
                             body, ip=ip)


@router.post("/messages/{message_id}/feedback", status_code=204)
async def feedback(message_id: UUID, body: Feedback, principal: Principal = Depends(read), conn=Depends(tenant_conn)):
    await service.set_feedback(conn, principal, message_id, body.rating)
    return Response(status_code=204)


@router.get("/messages/{message_id}/export")
async def export(message_id: UUID, format: Literal["xlsx", "pdf", "docx"] = Query(default="xlsx"),
                 principal: Principal = Depends(read), conn=Depends(tenant_conn)):
    content, media_type, filename = await service.export_message(conn, principal, message_id, format)
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store"})


def _usage_query(start: date | None = None, end: date | None = None,
                 scope: Literal["me", "tenant"] = "me",
                 group_by: Literal["day", "month", "user", "purpose", "model", "conversation"] = "day") -> UsageQuery:
    return UsageQuery(start=start, end=end, scope=scope, group_by=group_by)


@router.get("/usage")
async def usage(request: Request, query: UsageQuery = Depends(_usage_query), principal: Principal = Depends(read),
                conn=Depends(tenant_conn)):
    """Tokens and cost of every AI call (chat and reports). scope=tenant needs billing:read (owner/admin)."""
    return await service.usage_report(conn, principal, query, request.app.state.services["ai"].pricing)


@router.get("/usage/calls")
async def usage_calls(query: UsageQuery = Depends(_usage_query), limit: int = Query(default=100, ge=1, le=500),
                      before: datetime | None = None, principal: Principal = Depends(read),
                      conn=Depends(tenant_conn)):
    return {"calls": await service.usage_calls(conn, principal, query, limit=limit, before=before)}
