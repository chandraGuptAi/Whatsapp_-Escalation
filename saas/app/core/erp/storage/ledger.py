"""AWB case ledger (PostgreSQL only).

Each group's cases are rebuilt in code from that group's stored messages, using the same rules as the
master report table (app.core.analysis.master_rows). No AI is involved, so a rebuild takes milliseconds.
Reports then read ready-made cases instead of re-analysing every group's raw messages.

Cases raised before the group's oldest retained message are kept frozen: message retention never
erases ledger history.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger("escalation_analyst.ledger")

VERSION = "ledger-2"  # Bump when the case rules change; every group is then rebuilt.
ERROR_BACKOFF_SECONDS = 300


def case_status(row: dict) -> str:
    return "resolved" if row.get("resolutionAt") else "responded" if row.get("responseAt") else "open"


class Ledger:
    def __init__(self, db):
        self.db = db

    @property
    def enabled(self) -> bool:
        return self.db.postgres and self.db.settings.ledger_enabled

    # -- change tracking -------------------------------------------------------------------------

    def message_added(self, conn, group_id: str, message_id: int) -> None:
        """Called inside the ingest transaction, so the pending marker commits with the message."""
        if not self.enabled:
            return
        conn.execute(
            "INSERT INTO ledger_groups(group_id, latest_message_id, latest_at, pending_count) VALUES(%s,%s,%s,1) "
            "ON CONFLICT (group_id) DO UPDATE SET "
            "latest_message_id=GREATEST(ledger_groups.latest_message_id, excluded.latest_message_id), "
            "latest_at=excluded.latest_at, pending_count=ledger_groups.pending_count+1",
            (group_id, message_id, int(time.time())),
        )

    def mark_dirty(self, group_id: str | None = None, author: str | None = None, message_id: int | None = None,
                   everything: bool = False) -> None:
        """Force a rebuild: a message body changed, a sender's phone was learned, or the directory changed."""
        if not self.enabled:
            return
        # dirty_seq only grows: a rebuild clears `dirty` only if no new change arrived while it ran.
        upsert = ("INSERT INTO ledger_groups(group_id, dirty, dirty_seq) {} "
                  "ON CONFLICT (group_id) DO UPDATE SET dirty=TRUE, dirty_seq=ledger_groups.dirty_seq+1")
        if everything:
            self.db.write("UPDATE ledger_groups SET dirty=TRUE, dirty_seq=dirty_seq+1")
        if group_id:
            self.db.write(upsert.format("VALUES(?,TRUE,1)"), (group_id,))
        if message_id is not None:
            self.db.write(upsert.format("SELECT group_id, TRUE, 1 FROM messages WHERE id=?"), (message_id,))
        if author:
            self.db.write(upsert.format("SELECT DISTINCT group_id, TRUE, 1 FROM messages WHERE author=?"), (author,))

    def pending(self, quiet_seconds: int, max_pending: int, limit: int) -> list[str]:
        """Groups needing a rebuild: new messages once the group is quiet (or a large backlog), or forced."""
        if not self.enabled:
            return []
        now = int(time.time())
        rows = self.db.read(
            """SELECT group_id FROM ledger_groups
                WHERE (error_at IS NULL OR error_at < ?)
                  AND ((latest_message_id > processed_message_id AND (latest_at <= ? OR pending_count >= ?))
                       OR dirty OR (processed_at IS NOT NULL AND extractor_version IS DISTINCT FROM ?))
                ORDER BY latest_at LIMIT ?""",
            (now - ERROR_BACKOFF_SECONDS, now - quiet_seconds, max_pending, VERSION, limit),
        )
        return [row["group_id"] for row in rows]

    # -- rebuild ---------------------------------------------------------------------------------

    def rebuild(self, group_id: str, group_name: str, mappings: dict) -> dict | None:
        """Rebuild one group's cases in a single transaction. Returns None if another worker holds it."""
        started_wall, started = int(time.time()), time.monotonic()
        try:
            with self.db.connection() as conn:
                locked = conn.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS ok", ("ledger:" + group_id,)).fetchone()
                if not locked["ok"]:
                    return None
                state = conn.execute("SELECT dirty_seq FROM ledger_groups WHERE group_id=%s", (group_id,)).fetchone()
                seq = state["dirty_seq"] if state else 0
                messages, awbs = self._inputs(conn, group_id)
                processed = max((m["id"] for m in messages), default=0)
                horizon = min((m["timestamp"] for m in messages), default=None)
                at = {m["id"]: m["timestamp"] for m in messages}
                from app.core.analysis import cases as case_rules
                rows = [case_rules.finish(c) for c in case_rules.build(messages, awbs)]
                if horizon is not None:
                    conn.execute("DELETE FROM ledger_cases WHERE group_id=%s AND raised_at >= %s", (group_id, horizon))
                for row in rows:
                    self._insert(conn, group_id, row, at, started_wall)
                conn.execute(
                    """UPDATE ledger_groups SET processed_message_id=GREATEST(processed_message_id, %s),
                           pending_count=CASE WHEN latest_message_id <= %s THEN 0 ELSE pending_count END,
                           dirty=(dirty AND dirty_seq <> %s), extractor_version=%s, processed_at=%s,
                           case_count=%s, duration_ms=%s, error=NULL, error_at=NULL
                       WHERE group_id=%s""",
                    (processed, processed, seq, VERSION, int(time.time()), len(rows),
                     round((time.monotonic() - started) * 1000, 1), group_id),
                )
            return dict(group_id=group_id, cases=len(rows), messages=len(messages))
        except Exception as exc:
            logger.exception("Ledger rebuild failed for %s", group_id)
            self.db.write("UPDATE ledger_groups SET error=?, error_at=? WHERE group_id=?",
                          (str(exc)[:500], int(time.time()), group_id))
            return dict(group_id=group_id, error=str(exc))

    def _inputs(self, conn, group_id: str) -> tuple[list[dict], dict[int, list[dict]]]:
        """The group's messages with their saved facts and sender roles. Messages whose facts are not saved
        yet (just arrived) get rules facts computed here, so a rebuild never waits for the facts worker."""
        from app.core.analysis import facts as rules

        messages = [dict(m) for m in conn.execute(
            """SELECT m.id, m.timestamp, m.author, m.author_name, m.wa_id, m.quoted_wa_id, m.body,
                      f.version AS facts_version, f.ack, f.intent, f.voice, f.category, f.subcategory, f.mile,
                      f.priority, p.effective_role, p.status AS identity_status, p.label
                 FROM messages m
                 LEFT JOIN message_facts f ON f.message_id = m.id
                 LEFT JOIN people p ON p.author = m.author
                WHERE m.group_id = %s ORDER BY m.timestamp, m.id""", (group_id,)).fetchall()]
        awbs: dict[int, list[dict]] = {}
        for row in conn.execute("SELECT message_id, awb, status, line FROM message_awbs WHERE group_id = %s", (group_id,)):
            awbs.setdefault(row["message_id"], []).append(dict(row))
        for m in messages:
            if m["facts_version"] != rules.VERSION:
                found = rules.extract(m["body"])
                awbs[m["id"]] = found["items"]
                m.update(ack=found["ack"], category=found["rule_category"], subcategory=found["rule_subcategory"],
                         priority=found["rule_priority"])
        return messages, awbs

    def _insert(self, conn, group_id: str, row: dict, at: dict, now: int) -> None:
        sources = row["sourceMessageIds"]
        case_id = conn.execute(
            """INSERT INTO ledger_cases(group_id, case_key, awb, seller_key, seller_label, identity_status, raise_count,
                   mile, category, order_status, order_status_source, priority, staff_response, raised_at, last_raised_at,
                   response_at, response_message_id, resolution_at, resolution_message_id, status, source_message_ids,
                   extractor_version, updated_at, resolution_source)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (group_id, f"{row['identityStatus']}|{row['sellerKey']}|{row['awb']}", row["awb"], row["sellerKey"],
             row["sellerLabel"], row["identityStatus"], row["raiseCount"], row["mile"], row.get("categoryLabel", row["category"]),
             row["orderStatus"], row["orderStatusSource"], row["priority"], row["staffResponse"],
             row["raisedAt"], max(at[i] for i in sources), row["responseAt"], row["responseMessageId"],
             row["resolutionAt"], row["resolutionMessageId"], case_status(row), sources, VERSION, now,
             row.get("resolutionSource")),
        ).fetchone()["id"]
        events = [(case_id, group_id, i, "raise", at[i]) for i in sources]
        if row["responseMessageId"]:
            events.append((case_id, group_id, row["responseMessageId"], "response", row["responseAt"]))
        if row["resolutionMessageId"]:
            events.append((case_id, group_id, row["resolutionMessageId"], "resolution", row["resolutionAt"]))
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO ledger_events(case_id, group_id, message_id, kind, ts) VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT DO NOTHING",
                events,
            )

    # -- reads -----------------------------------------------------------------------------------

    def status(self) -> dict:
        if not self.enabled:
            return dict(enabled=False, reason="The AWB ledger needs PostgreSQL (ESCALATION_DATABASE_URL).")
        groups = self.db.read(
            """SELECT COUNT(*) AS groups,
                      COUNT(*) FILTER (WHERE latest_message_id > processed_message_id OR dirty
                                       OR (processed_at IS NOT NULL AND extractor_version IS DISTINCT FROM ?)) AS pending,
                      COUNT(*) FILTER (WHERE error IS NOT NULL) AS errors,
                      MAX(processed_at) AS last_processed_at
                 FROM ledger_groups""",
            (VERSION,),
        )[0]
        cases = self.db.read(
            "SELECT status, identity_status, COUNT(*) AS n FROM ledger_cases GROUP BY status, identity_status"
        )
        return dict(enabled=True, version=VERSION, **groups,
                    cases={f"{r['identity_status']}:{r['status']}": r["n"] for r in cases})

    def stale(self, group_ids: list[str]) -> list[str]:
        """Selected groups whose ledger is behind their messages, ignoring the quiet-period debounce."""
        if not self.enabled or not group_ids:
            return []
        rows = self.db.read(
            """SELECT group_id FROM ledger_groups WHERE group_id = ANY(?)
                 AND (latest_message_id > processed_message_id OR dirty OR extractor_version IS DISTINCT FROM ?)""",
            (list(group_ids), VERSION),
        )
        return [row["group_id"] for row in rows]

    def events(self, window: dict, group_ids: list[str]) -> list[dict]:
        """Raise/response/resolution events inside the window (inclusive) for the given groups, limited to
        cases first raised inside the window so report totals match the rows from cases()."""
        if not self.enabled or not group_ids:
            return []
        return self.db.read(
            """SELECT e.case_id, e.group_id, e.kind, e.ts FROM ledger_events e
                 JOIN ledger_cases c ON c.id = e.case_id
                WHERE e.group_id = ANY(?) AND e.ts >= ? AND e.ts <= ? AND c.raised_at >= ? AND c.raised_at <= ?""",
            (list(group_ids), window["from"], window["to"], window["from"], window["to"]),
        )

    def cases(self, window: dict, group_ids: list[str] | None = None) -> list[dict]:
        """Cases first raised inside the selected window (inclusive), for the ledger-based reports.

        Older cases that were only chased, answered or resolved inside the window are excluded: a report
        for a date shows that date's escalations only.
        """
        if not self.enabled:
            return []
        args: list = [window["from"], window["to"]]
        scope = ""
        if group_ids is not None:
            if not group_ids:
                return []
            scope = " AND c.group_id = ANY(?)"
            args.append(list(group_ids))
        return self.db.read(
            "SELECT c.* FROM ledger_cases c WHERE c.raised_at >= ? AND c.raised_at <= ?"
            + scope + " ORDER BY c.group_id, c.raised_at",
            tuple(args),
        )

    def delete_group(self, conn, group_id: str) -> None:
        if self.db.postgres:
            conn.execute("DELETE FROM ledger_cases WHERE group_id=%s", (group_id,))
            conn.execute("DELETE FROM ledger_groups WHERE group_id=%s", (group_id,))
            conn.execute("DELETE FROM message_facts WHERE group_id=%s", (group_id,))
