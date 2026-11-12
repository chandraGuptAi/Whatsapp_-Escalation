"""Sender identities (PostgreSQL only), recomputed from messages, AI speaker labels and the directory.

A full recompute is cheap (one aggregate over messages), so there is no incremental state to drift.
Groups whose senders changed role are marked for a ledger rebuild.
"""

from __future__ import annotations

import time

from app.core.analysis import identity


class People:
    def __init__(self, db, settings):
        self.db, self.settings = db, settings
        self._last = 0.0

    @property
    def enabled(self) -> bool:
        return self.db.postgres and self.settings.ledger_enabled

    def due(self, every: float = 300) -> bool:
        return self.enabled and time.monotonic() - self._last >= every

    def rebuild(self, mappings: dict | None = None) -> dict:
        """Recompute every sender. mappings: the master directory (optional, authoritative when present)."""
        self._last = time.monotonic()
        if not self.enabled:
            return {}
        rows = self.db.read(
            """SELECT m.author, (ARRAY_AGG(m.author_name ORDER BY m.id DESC))[1] AS name,
                      MAX(m.author_phone) AS phone, COUNT(*) AS messages,
                      COUNT(*) FILTER (WHERE f.voice = 'staff') AS staff_votes,
                      COUNT(*) FILTER (WHERE f.voice = 'seller') AS seller_votes
                 FROM messages m LEFT JOIN message_facts f ON f.message_id = m.id
                WHERE m.author IS NOT NULL AND m.author <> ''
                GROUP BY m.author"""
        )
        tags = {f"{r['lid']}@lid": r for r in self.db.read(
            r"""SELECT t[1] AS lid, COUNT(*) FILTER (WHERE f.voice = 'seller') AS by_seller,
                       COUNT(*) FILTER (WHERE f.voice = 'staff') AS by_staff
                  FROM messages m JOIN message_facts f ON f.message_id = m.id,
                       regexp_matches(m.body, '@(\d{8,20})', 'g') AS t
                 GROUP BY 1""")}
        for row in rows:
            tag = tags.get(row["author"], {})
            row["tagged_by_seller"], row["tagged_by_staff"] = tag.get("by_seller", 0), tag.get("by_staff", 0)
        check = None
        if mappings and (mappings.get("sellers") or mappings.get("employees")):
            from app.core.analysis.master_rows import identity as directory_identity

            def check(person):
                message = dict(author=person["author"], author_name=person["name"], author_phone=person["phone"], group_id=None)
                return directory_identity(message, mappings)["role"]
        decided = identity.decide_all(rows, check)
        counts = {r["author"]: r["messages"] for r in rows}
        names = {r["author"]: (r["name"], r["phone"]) for r in rows}
        previous = {r["author"]: r["effective_role"] for r in self.db.read("SELECT author, effective_role FROM people")}
        now = int(time.time())
        with self.db.connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM people")
            cur.executemany(
                """INSERT INTO people(author, name, phone, status, verified_role, inferred_role, effective_role, person_id,
                       sign, label, messages, staff_votes, seller_votes, version, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                [(p["author"], names[p["author"]][0], names[p["author"]][1], p["status"], p["verified_role"],
                  p["inferred_role"], p["effective_role"], p["person_id"], p["sign"], p["label"], counts[p["author"]],
                  p["staff_votes"], p["seller_votes"], identity.VERSION, now) for p in decided],
            )
        changed = [p["author"] for p in decided if previous.get(p["author"]) != p["effective_role"]]
        if changed and previous:
            from app.core.erp.storage.ledger import Ledger
            ledger = Ledger(self.db)
            for author in changed:
                ledger.mark_dirty(author=author)
        return dict(people=len(decided), changed=len(changed))

    def roles(self) -> dict[str, dict]:
        """author -> {effective_role, status, label} for ledger building."""
        if not self.enabled:
            return {}
        return {r["author"]: r for r in self.db.read("SELECT author, effective_role, status, label FROM people")}

    def status(self) -> dict:
        if not self.enabled:
            return dict(enabled=False)
        rows = self.db.read(
            "SELECT status, effective_role, COUNT(*) AS people, SUM(messages) AS messages FROM people GROUP BY 1, 2 ORDER BY 1, 2")
        return dict(enabled=True, version=identity.VERSION,
                    groups=[{**r, "messages": int(r["messages"] or 0)} for r in rows])
