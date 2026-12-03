"""Per-message facts store (PostgreSQL only): rules for every message, then AI labels in batches.

Each message is processed once. A changed body (media text arriving later) or a new rules VERSION
recomputes it. The AI step never blocks message capture or report generation.
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor

from app.core.analysis import facts as rules
from app.shared.logistics import taxonomy

logger = logging.getLogger("escalation_analyst.facts")
MAX_AI_ATTEMPTS = 3
AI_TEXT_LIMIT = 600


def mile_for(category: str | None, statuses: list[str | None]) -> str | None:
    """Only 'First Mile' or 'Last Mile' (or unknown): the category decides, else the shipment states."""
    mile = taxonomy.mile_of(category)
    if mile:
        return mile
    if any(s in ("Picked", "Out for Pickup", "Pickup Pending") for s in statuses):
        return "First Mile"
    if any(s in ("Delivered", "Out for Delivery", "In-Transit", "Undelivered", "RTO", "Reattempt / On Hold") for s in statuses):
        return "Last Mile"
    return None


class Facts:
    def __init__(self, db, settings, usage=None):
        self.db, self.settings, self.usage = db, settings, usage

    @property
    def enabled(self) -> bool:
        return self.db.postgres and self.settings.ledger_enabled

    @property
    def ai_enabled(self) -> bool:
        return self.enabled and self.settings.facts_ai_enabled and bool(self.settings.gemini_key)

    def hidden_ids(self) -> set[str]:
        """Digits of hidden WhatsApp sender ids: a bare copy of one is a person, not an AWB."""
        rows = self.db.read("SELECT DISTINCT split_part(author, '@', 1) AS id FROM messages WHERE author LIKE ?", ("%@lid",))
        return {row["id"] for row in rows}

    def forget(self, message_id: int) -> None:
        """A message body changed: drop its facts so the next step recomputes them."""
        if self.enabled:
            self.db.write("DELETE FROM message_facts WHERE message_id=?", (message_id,))

    # -- rules -----------------------------------------------------------------------------------

    def rules_step(self, limit: int = 5000) -> int:
        if not self.enabled:
            return 0
        rows = self.db.read(
            """SELECT m.id, m.group_id, m.timestamp, m.body FROM messages m
                 LEFT JOIN message_facts f ON f.message_id = m.id
                WHERE f.message_id IS NULL OR f.version <> ?
                ORDER BY m.id LIMIT ?""",
            (rules.VERSION, limit),
        )
        if not rows:
            return 0
        hidden, now = self.hidden_ids(), int(time.time())
        # Queued even without a key yet: once GEMINI_API_KEY is configured the backlog is labelled.
        ai = self.settings.facts_ai_enabled
        # A rules-version upgrade keeps AI labels already paid for: they depend on the text, not the rules.
        # (A changed body deletes the row first, see forget(), so its labels are redone.)
        labelled = {r["message_id"]: r for r in self.db.read(
            """SELECT message_id, voice, intent, category, subcategory, priority FROM message_facts
                WHERE ai_status = 'done' AND message_id = ANY(?)""", ([m["id"] for m in rows],))}
        fact_rows, awb_rows = [], []
        for m in rows:
            found = rules.extract(m["body"], hidden)
            statuses = [i["status"] for i in found["items"]]
            kept = labelled.get(m["id"])
            if kept:
                labels = (kept["voice"], kept["intent"], kept["category"], kept["subcategory"],
                          mile_for(kept["category"], statuses), kept["priority"], "ai", "done")
            else:
                labels = ("unclear" if not found["ack"] else None, "acknowledgement" if found["ack"] else None,
                          found["rule_category"], found["rule_subcategory"], mile_for(found["rule_category"], statuses),
                          found["rule_priority"], "rules", "pending" if found["needs_ai"] and ai else "skipped")
            fact_rows.append((m["id"], m["group_id"], m["timestamp"], rules.VERSION, found["kind"], found["ack"],
                              len(found["items"]), *labels, now))
            awb_rows.extend((m["id"], m["group_id"], m["timestamp"], i["awb"], i["status"], i["line"], i["confidence"])
                            for i in found["items"])
        with self.db.connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM message_facts WHERE message_id = ANY(%s)", ([m["id"] for m in rows],))
            cur.executemany(
                """INSERT INTO message_facts(message_id, group_id, ts, version, kind, ack, awb_count, voice, intent,
                       category, subcategory, mile, priority, source, ai_status, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                fact_rows,
            )
            cur.executemany(
                "INSERT INTO message_awbs(message_id, group_id, ts, awb, status, line, confidence) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                awb_rows,
            )
        return len(rows)

    # -- AI labels -------------------------------------------------------------------------------

    def ai_step(self) -> int:
        """Label one round of pending messages (batch x concurrency). Returns how many were attempted."""
        if not self.ai_enabled:
            return 0
        from app.core.ai.facts_ai import classify_batch

        size, workers = self.settings.facts_ai_batch, self.settings.facts_ai_concurrency
        rows = self.db.read(
            """SELECT f.message_id, f.ai_attempts, m.body, m.author_name, q.body AS quoted,
                      COALESCE(o.name, l.name, g.group_name, m.group_id) AS group_name
                 FROM message_facts f
                 JOIN messages m ON m.id = f.message_id
                 LEFT JOIN messages q ON q.wa_id = m.quoted_wa_id
                 LEFT JOIN whatsapp_groups g ON g.group_id = m.group_id
                 LEFT JOIN group_name_overrides o ON o.group_id = m.group_id
                 LEFT JOIN group_names_learned l ON l.group_id = m.group_id
                WHERE f.ai_status = 'pending' AND (f.ai_next_at IS NULL OR f.ai_next_at <= ?)
                ORDER BY f.message_id DESC LIMIT ?""",  # Newest first: today's reports benefit soonest.
            (int(time.time()), size * workers),
        )
        if not rows:
            return 0
        batches = [rows[i:i + size] for i in range(0, len(rows), size)]

        def run(batch):
            items = [dict(i=n, group=r["group_name"], sender=r["author_name"] or "",
                          reply_to=(rules.clean(r["quoted"])[:200] if r["quoted"] else None),
                          text=self._ai_text(r["body"])) for n, r in enumerate(batch)]
            try:
                labels, usage = classify_batch(items, self.settings)
            except Exception as exc:
                logger.warning("Facts AI batch failed: %s", exc)
                return batch, {}, None
            return batch, labels, usage

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="escalation-facts-ai") as pool:
            for batch, labels, usage in pool.map(run, batches):
                self._save_ai(batch, labels)
                if usage and self.usage:
                    usd = (usage.get("input_tokens", 0) / 1e6 * self.settings.facts_ai_price_input
                           + usage.get("output_tokens", 0) / 1e6 * self.settings.facts_ai_price_output)
                    self.usage(dict(scope="facts", model=self.settings.facts_ai_model,
                                    cost_usd=usd, cost_inr=usd * self.settings.usd_inr, **usage))
        return len(rows)

    @staticmethod
    def _ai_text(body: str) -> str:
        found = rules.SHEET.search(body or "")
        if found:  # Caption plus the sheet header and a few rows: enough to judge, far fewer tokens.
            sheet = (body[found.end():]).splitlines()[:4]
            return (body[:found.start()].strip() + " [attached spreadsheet: " + " / ".join(sheet) + "]")[:AI_TEXT_LIMIT]
        return rules.clean(body)[:AI_TEXT_LIMIT]

    def _save_ai(self, batch: list[dict], labels: dict[int, dict]) -> None:
        now = int(time.time())
        done, retry = [], []
        for n, row in enumerate(batch):
            label = labels.get(n)
            if label:
                done.append((label["voice"], label["intent"], label["category"], label["subcategory"],
                             label["category"], label["priority"], now, row["message_id"]))
            else:
                attempts = row["ai_attempts"] + 1
                retry.append(("failed" if attempts >= MAX_AI_ATTEMPTS else "pending", attempts,
                              now + 60 * 2 ** attempts, now, row["message_id"]))
        with self.db.connection() as conn, conn.cursor() as cur:
            if done:
                # Mile: taxonomy first; otherwise keep the rules mile (from shipment states).
                cur.executemany(
                    """UPDATE message_facts SET voice=%s, intent=%s, category=%s, subcategory=%s,
                           mile=COALESCE(CASE %s WHEN 'Issues with Pickup' THEN 'First Mile'
                                                 WHEN 'Shipping Related Queries' THEN 'Last Mile' END, mile),
                           priority=%s, source='ai', ai_status='done', updated_at=%s
                       WHERE message_id=%s""",
                    done,
                )
            if retry:
                cur.executemany(
                    "UPDATE message_facts SET ai_status=%s, ai_attempts=%s, ai_next_at=%s, updated_at=%s WHERE message_id=%s",
                    retry,
                )

    # -- reads -----------------------------------------------------------------------------------

    def status(self) -> dict:
        if not self.enabled:
            return dict(enabled=False)
        counts = self.db.read(
            """SELECT (SELECT COUNT(*) FROM messages) AS messages, COUNT(*) AS with_facts,
                      COUNT(*) FILTER (WHERE ai_status='pending') AS ai_pending,
                      COUNT(*) FILTER (WHERE ai_status='done') AS ai_done,
                      COUNT(*) FILTER (WHERE ai_status='failed') AS ai_failed,
                      COUNT(*) FILTER (WHERE ack) AS acknowledgements,
                      (SELECT COUNT(*) FROM message_awbs) AS awb_mentions
                 FROM message_facts""")[0]
        return dict(enabled=True, ai_enabled=self.ai_enabled, version=rules.VERSION, **counts)
