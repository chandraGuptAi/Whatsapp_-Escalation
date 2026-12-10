"""ERP routes for AI chat, mounted at /api/escalation/ai-chat (reached through the AI Box API gateway).

Each ERP user has a private store, so every chat here belongs to the caller.
POST .../messages returns 202 with a pending answer; poll GET /ai-chat/messages/{id} until it is
'complete' or 'error'. 409 code=sensitive_data: show the findings, then resend with confirmSensitive.
"""
from __future__ import annotations

import time
from decimal import Decimal
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import JSONResponse
from pydantic import Field

from app.core.erp.dependencies import runtime, user
from app.core.erp.schemas import Input
from app.core.errors import EscalationError
from app.shared.ist import day, midnight

from . import erp_service, service
from .api import SUGGESTIONS
from .schemas import MAX_QUESTION

router = APIRouter(prefix="/ai-chat", dependencies=[Depends(user)], tags=["Escalation AI chat"])


class ChatScope(Input):
    groupIds: list[str] = Field(default_factory=list, max_length=500)
    clusterIds: list[str] = Field(default_factory=list, max_length=100)
    days: int = Field(default=7, ge=1, le=90)


class NewChat(Input):
    title: str | None = Field(default=None, max_length=200)
    scope: ChatScope = Field(default_factory=ChatScope)


class ChatUpdate(Input):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    scope: ChatScope | None = None


class Check(Input):
    content: str = Field(max_length=MAX_QUESTION)


class Ask(Input):
    content: str = Field(min_length=1, max_length=MAX_QUESTION)
    mode: Literal["answer", "report"] = "answer"
    confirmSensitive: bool = False
    scope: ChatScope | None = None


class Rating(Input):
    rating: Literal[-1, 0, 1]


def _num(value):
    return float(value) if isinstance(value, Decimal) else value


def _source(s: dict) -> dict:
    out = {"type": s.get("type"), "ref": s.get("ref")}
    if s.get("type") == "message":
        from datetime import datetime

        out.update(messageId=s.get("message_id"), groupId=s.get("group_id"), groupName=s.get("group_name"),
                   senderName=s.get("sender_name"), sentAt=int(datetime.fromisoformat(s["sent_at"]).timestamp()),
                   snippet=s.get("snippet"))
    elif s.get("type") == "report":
        out.update(reportId=s.get("report_id"), title=s.get("title"), createdAt=s.get("created_at"))
    else:
        out.update(title=s.get("title"), detail=s.get("detail"), live=bool(s.get("live")))
    return out


def public_message(m: dict) -> dict:
    meta = m.get("meta") or {}
    row = dict(id=m["id"], conversationId=m["conversation_id"], role=m["role"], mode=m["mode"], status=m["status"],
               content=m["content"], sources=[_source(s) for s in m.get("sources") or []], warnings=m.get("warnings") or [],
               error=m.get("error"), feedback=m.get("feedback"), createdAt=m["created_at"], updatedAt=m["updated_at"],
               basis=None, usage=None, exports=[], answeredBy=None)
    if m["role"] == "assistant" and m["status"] == "complete":
        # Downloads only when the question asked for a report or a file format; "database" = no AI call.
        row["exports"] = meta.get("exports", [])
        row["answeredBy"] = meta.get("answered_by", "ai")
        # Usage stays in the API and in usage_log (Usage & Costs page); the chat page does not show it.
        row["usage"] = dict(model=m.get("model"), inputTokens=_num(m.get("input_tokens") or 0),
                            outputTokens=_num(m.get("output_tokens") or 0), costUsd=_num(m.get("cost_usd") or 0),
                            costInr=_num(m.get("cost_inr") or 0),
                            byModel=[dict(model=u.get("model"), inputTokens=u.get("input_tokens", 0),
                                          outputTokens=u.get("output_tokens", 0), costUsd=u.get("cost_usd", 0),
                                          costInr=u.get("cost_inr", 0)) for u in meta.get("usage_by_model") or []])
        row["basis"] = dict(messageCount=meta.get("message_count"), evidenceCount=meta.get("evidence_count"),
                            groupCount=meta.get("group_count"), windowLabel=meta.get("window_label"))
    return row


def public_chat(c: dict) -> dict:
    return dict(id=c["id"], title=c["title"], scope=c["scope"], createdAt=c["created_at"], updatedAt=c["updated_at"],
                messageCount=_num(c.get("message_count") or 0),
                usage=dict(inputTokens=_num(c.get("input_tokens") or 0), outputTokens=_num(c.get("output_tokens") or 0),
                           costUsd=_num(c.get("cost_usd") or 0), costInr=_num(c.get("cost_inr") or 0)))


@router.get("/suggestions")
def suggestions() -> dict:
    return {"suggestions": SUGGESTIONS}


@router.post("/check")
def check(body: Check) -> dict:
    """Warnings while the user types; nothing is saved or sent."""
    result = service.check(body.content)
    return dict(findings=result["findings"], needsConfirmation=result["needs_confirmation"],
                blockedKinds=result["blocked_kinds"], cleanText=result["clean_text"])


@router.get("/conversations")
def list_chats(q: str | None = Query(default=None, max_length=200), limit: int = Query(default=50, ge=1, le=200),
               r=Depends(runtime)) -> dict:
    return {"conversations": [public_chat(c) for c in r.chat.list(q, limit)]}


@router.post("/conversations", status_code=201)
def create_chat(body: NewChat, r=Depends(runtime)) -> dict:
    scope = body.scope.model_dump()
    erp_service.resolve_groups(r, scope, "")
    return public_chat(r.chat.create((body.title or "").strip() or erp_service.DEFAULT_TITLE, scope))


@router.get("/conversations/{conversation_id}")
def get_chat(conversation_id: int, r=Depends(runtime)) -> dict:
    chat = public_chat(r.chat.get(conversation_id))
    chat["messages"] = [public_message(m) for m in r.chat.messages(conversation_id)]
    return chat


@router.patch("/conversations/{conversation_id}")
def update_chat(conversation_id: int, body: ChatUpdate, r=Depends(runtime)) -> dict:
    scope = body.scope.model_dump() if body.scope else None
    if scope is not None:
        erp_service.resolve_groups(r, scope, "")
    return public_chat(r.chat.update(conversation_id, title=body.title, scope=scope, touch=False))


@router.delete("/conversations/{conversation_id}", status_code=204)
def delete_chat(conversation_id: int, r=Depends(runtime)) -> Response:
    r.chat.delete(conversation_id)
    return Response(status_code=204)


@router.post("/conversations/{conversation_id}/messages", status_code=202)
def ask(conversation_id: int, body: Ask, r=Depends(runtime)):
    try:
        asked, pending, warnings = erp_service.ask(r, conversation_id, body.content, body.mode, body.confirmSensitive,
                                                   body.scope.model_dump() if body.scope else None)
    except erp_service.SensitiveData as exc:
        return JSONResponse(status_code=409, content=dict(
            error=exc.message, code="sensitive_data", findings=[f.public() for f in exc.scan.findings],
            blockedKinds=exc.scan.blocked_kinds, cleanText=exc.scan.clean_text))
    return dict(question=public_message(asked), answer=public_message(pending), warnings=warnings,
                conversation=public_chat(r.chat.get(conversation_id)))


@router.get("/messages/{message_id}")
def get_message(message_id: int, r=Depends(runtime)) -> dict:
    return public_message(r.chat.message(message_id))


@router.post("/messages/{message_id}/feedback", status_code=204)
def feedback(message_id: int, body: Rating, r=Depends(runtime)) -> Response:
    r.chat.feedback(message_id, body.rating)
    return Response(status_code=204)


@router.get("/messages/{message_id}/download")
def download(message_id: int, format: Literal["xlsx", "pdf", "docx"] = Query(default="xlsx"),
             r=Depends(runtime)) -> Response:
    message = r.chat.message(message_id)
    if message["role"] != "assistant" or message["status"] != "complete":
        raise EscalationError(400, "Only finished answers can be downloaded")
    question = next((m["content"] for m in reversed(r.chat.messages(message["conversation_id"]))
                     if m["role"] == "user" and m["id"] < message_id), "AI chat report")
    content, media_type, filename = service.build_export(format, answer=message["content"],
                                                         sources=message["sources"] or [], question=question,
                                                         meta=message["meta"] or {}, created=message["created_at"])
    return Response(content, media_type=media_type, headers={
        "Content-Disposition": f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}",
        "Cache-Control": "no-store"})


@router.get("/usage")
def usage(r=Depends(runtime)) -> dict:
    """AI chat tokens and cost; every call is also listed on the Usage & Costs page (scope ai_chat)."""
    def pack(row: dict) -> dict:
        return {"calls": _num(row["calls"]), "inputTokens": _num(row["input_tokens"]),
                "outputTokens": _num(row["output_tokens"]), "costUsd": _num(row["cost_usd"]),
                "costInr": _num(row["cost_inr"])}

    def totals(since: int) -> dict:
        # byModel: DeepSeek (answers) and Gemini (Google Search) separately
        return {**pack(r.chat.usage(since)),
                "byModel": [{"model": row["model"], **pack(row)} for row in r.chat.usage_by_model(since)]}

    return dict(rate=r.settings.usd_inr, today=totals(midnight(day(time.time()))),
                month=totals(erp_service._month_start()), total=totals(0),
                monthlyTokenLimit=r.settings.chat_monthly_token_limit or None)
