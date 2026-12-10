"""AI chat threads in the user's private escalation store. Every query stays in this repository.

Rows never hold secrets: the chat service removes or masks them before anything is written.
Billing is in usage_log (scope 'ai_chat'), which outlives a deleted chat.
"""
from __future__ import annotations

import json
import time

from app.core.errors import EscalationError

JSON_FIELDS = ("scope", "sources", "warnings", "meta")
STALE_SECONDS = 15 * 60  # a pending answer older than this died with its worker


def _decode(row: dict | None) -> dict | None:
    if row is None:
        return None
    for name in JSON_FIELDS:
        if name in row and isinstance(row[name], str):
            row[name] = json.loads(row[name] or "null")
    return row


class Chats:
    def __init__(self, db):
        self.db = db

    # -------------------------------------------------------------- conversations

    def create(self, title: str, scope: dict) -> dict:
        now = int(time.time())
        conversation_id = self.db.write(
            "INSERT INTO chat_conversations(title,scope,created_at,updated_at) VALUES(?,?,?,?)",
            (title, json.dumps(scope), now, now), returning=True)
        return self.get(conversation_id)

    def get(self, conversation_id: int) -> dict:
        rows = self.db.read(
            """SELECT c.*, COALESCE(SUM(m.input_tokens),0) AS input_tokens, COALESCE(SUM(m.output_tokens),0) AS output_tokens,
                      COALESCE(SUM(m.cost_usd),0) AS cost_usd, COALESCE(SUM(m.cost_inr),0) AS cost_inr,
                      COUNT(m.id) AS message_count
                 FROM chat_conversations c LEFT JOIN chat_messages m ON m.conversation_id=c.id
                WHERE c.id=? GROUP BY c.id,c.title,c.scope,c.created_at,c.updated_at""", (conversation_id,))
        if not rows:
            raise EscalationError(404, "Chat not found")
        return _decode(rows[0])

    def list(self, query: str | None, limit: int) -> list[dict]:
        args: list = []
        where = ""
        if query:
            pattern = "%" + query.lower() + "%"
            where = ("WHERE LOWER(c.title) LIKE ? OR EXISTS (SELECT 1 FROM chat_messages s WHERE s.conversation_id=c.id "
                     "AND s.role='user' AND LOWER(s.content) LIKE ?)")
            args += [pattern, pattern]
        rows = self.db.read(
            f"""SELECT c.*, COALESCE(SUM(m.input_tokens),0) AS input_tokens, COALESCE(SUM(m.output_tokens),0) AS output_tokens,
                       COALESCE(SUM(m.cost_usd),0) AS cost_usd, COALESCE(SUM(m.cost_inr),0) AS cost_inr,
                       COUNT(m.id) AS message_count
                  FROM chat_conversations c LEFT JOIN chat_messages m ON m.conversation_id=c.id {where}
                 GROUP BY c.id,c.title,c.scope,c.created_at,c.updated_at ORDER BY c.updated_at DESC,c.id DESC LIMIT ?""",
            (*args, limit))
        return [_decode(r) for r in rows]

    def update(self, conversation_id: int, title: str | None = None, scope: dict | None = None,
               touch: bool = True) -> dict:
        current = self.get(conversation_id)
        self.db.write("UPDATE chat_conversations SET title=?,scope=?,updated_at=? WHERE id=?",
                      (title or current["title"], json.dumps(scope if scope is not None else current["scope"]),
                       int(time.time()) if touch else current["updated_at"], conversation_id))
        return self.get(conversation_id)

    def delete(self, conversation_id: int) -> None:
        self.get(conversation_id)
        self.db.write("DELETE FROM chat_messages WHERE conversation_id=?", (conversation_id,))
        self.db.write("DELETE FROM chat_conversations WHERE id=?", (conversation_id,))

    # -------------------------------------------------------------- messages

    def add(self, conversation_id: int, role: str, mode: str, content: str, *, status: str = "complete",
            warnings: list | None = None, meta: dict | None = None) -> dict:
        now = int(time.time())
        message_id = self.db.write(
            """INSERT INTO chat_messages(conversation_id,role,mode,status,content,sources,warnings,meta,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (conversation_id, role, mode, status, content, "[]", json.dumps(warnings or []), json.dumps(meta or {}),
             now, now), returning=True)
        return self.message(message_id)

    def message(self, message_id: int) -> dict:
        rows = self.db.read("SELECT * FROM chat_messages WHERE id=?", (message_id,))
        if not rows:
            raise EscalationError(404, "Message not found")
        return self._fresh(_decode(rows[0]))

    def messages(self, conversation_id: int) -> list[dict]:
        rows = self.db.read("SELECT * FROM chat_messages WHERE conversation_id=? ORDER BY id", (conversation_id,))
        return [self._fresh(_decode(r)) for r in rows]

    def history(self, conversation_id: int, before_id: int, turns: int) -> list[dict]:
        rows = self.db.read(
            """SELECT role,content FROM chat_messages WHERE conversation_id=? AND id<? AND status='complete'
                ORDER BY id DESC LIMIT ?""", (conversation_id, before_id, turns * 2))
        return list(reversed(rows))

    def pending(self, conversation_id: int) -> bool:
        cutoff = int(time.time()) - STALE_SECONDS
        return bool(self.db.read(
            "SELECT id FROM chat_messages WHERE conversation_id=? AND status='pending' AND updated_at>=? LIMIT 1",
            (conversation_id, cutoff)))

    def complete(self, message_id: int, content: str, sources: list, meta: dict, usage: dict) -> None:
        self.db.write(
            """UPDATE chat_messages SET status='complete',content=?,sources=?,meta=?,model=?,input_tokens=?,output_tokens=?,
                      cost_usd=?,cost_inr=?,updated_at=? WHERE id=?""",
            (content, json.dumps(sources), json.dumps(meta), usage.get("model"), usage.get("input_tokens", 0),
             usage.get("output_tokens", 0), usage.get("cost_usd", 0.0), usage.get("cost_inr", 0.0), int(time.time()),
             message_id))

    def fail(self, message_id: int, error: str) -> None:
        self.db.write("UPDATE chat_messages SET status='error',error=?,updated_at=? WHERE id=?",
                      (error[:500], int(time.time()), message_id))

    def feedback(self, message_id: int, rating: int) -> None:
        message = self.message(message_id)
        if message["role"] != "assistant":
            raise EscalationError(400, "Only answers can be rated")
        self.db.write("UPDATE chat_messages SET feedback=? WHERE id=?", (rating or None, message_id))

    def _fresh(self, row: dict) -> dict:
        """A pending answer whose worker died (restart) is reported as failed instead of spinning forever."""
        if row["status"] == "pending" and row["updated_at"] < time.time() - STALE_SECONDS:
            row["status"], row["error"] = "error", "The answer was interrupted. Ask again."
        return row

    # -------------------------------------------------------------- tokens

    def tokens_since(self, since: int) -> int:
        row = self.db.read("SELECT COALESCE(SUM(input_tokens),0)+COALESCE(SUM(output_tokens),0) AS n FROM usage_log "
                           "WHERE scope='ai_chat' AND ts>=?", (since,))[0]
        return int(row["n"] or 0)

    def usage_by_model(self, since: int = 0) -> list[dict]:
        return self.db.read(
            """SELECT model, COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS input_tokens,
                      COALESCE(SUM(output_tokens),0) AS output_tokens, COALESCE(SUM(cost_usd),0) AS cost_usd,
                      COALESCE(SUM(cost_inr),0) AS cost_inr FROM usage_log WHERE scope='ai_chat' AND ts>=?
                GROUP BY model ORDER BY model""", (since,))

    def usage(self, since: int = 0) -> dict:
        return self.db.read(
            """SELECT COUNT(*) AS calls, COALESCE(SUM(input_tokens),0) AS input_tokens,
                      COALESCE(SUM(output_tokens),0) AS output_tokens, COALESCE(SUM(cost_usd),0) AS cost_usd,
                      COALESCE(SUM(cost_inr),0) AS cost_inr FROM usage_log WHERE scope='ai_chat' AND ts>=?""",
            (since,))[0]
