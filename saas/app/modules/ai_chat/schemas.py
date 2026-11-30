from __future__ import annotations

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

MAX_QUESTION = 4000


class Scope(BaseModel):
    """Empty lists mean every active group. days: how far back the chat looks (1-90)."""
    group_ids: list[UUID] = Field(default_factory=list, max_length=500)
    cluster_ids: list[UUID] = Field(default_factory=list, max_length=100)
    days: int = Field(default=7, ge=1, le=90)


class ConversationCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    scope: Scope = Field(default_factory=Scope)


class ConversationUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    scope: Scope | None = None


class CheckRequest(BaseModel):
    content: str = Field(max_length=MAX_QUESTION)


class SendMessage(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_QUESTION)
    mode: Literal["answer", "report"] = "answer"
    # Required after the user has seen a sensitive-data warning and chosen to send anyway.
    confirm_sensitive: bool = False
    # Optional one-off scope for this question; the conversation's scope is used otherwise.
    scope: Scope | None = None

    @field_validator("content")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Type a question")
        return value


class Feedback(BaseModel):
    rating: Literal[-1, 0, 1]   # 0 clears it


class UsageQuery(BaseModel):
    start: date | None = None
    end: date | None = None
    scope: Literal["me", "tenant"] = "me"
    group_by: Literal["day", "month", "user", "purpose", "model", "conversation"] = "day"
