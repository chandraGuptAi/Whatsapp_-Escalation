"""Group names, assignments and captured-message queries."""

from __future__ import annotations

import time
from app.core.errors import EscalationError
from app.shared.ist import day, midnight


class Groups:
    def __init__(self, db):
        self.db = db

    def list(self, window: dict | None = None, group_id: str | None = None) -> list[dict]:
        start = midnight(day(time.time()))
        rows = self.db.read(
            """SELECT g.group_id,
            COALESCE(o.name,l.name,g.group_name,g.group_id) AS group_name,g.is_active,c.cluster_id,
            COUNT(m.id) AS total_messages, COALESCE(SUM(CASE WHEN m.timestamp>=? THEN 1 ELSE 0 END),0) AS today_messages,
            MAX(m.timestamp) AS last_message_ts, COALESCE(MAX(m.id),0) AS last_message_id
            FROM whatsapp_groups g LEFT JOIN messages m ON m.group_id=g.group_id
            LEFT JOIN group_name_overrides o ON o.group_id=g.group_id
            LEFT JOIN group_names_learned l ON l.group_id=g.group_id
            LEFT JOIN group_clusters c ON c.group_id=g.group_id
            """ + ("WHERE g.group_id=? " if group_id else "") + """GROUP BY g.group_id,g.group_name,g.is_active,c.cluster_id,o.name,l.name
            ORDER BY last_message_ts DESC,g.group_id""",
            (start, group_id) if group_id else (start,),
        )
        policy = self.policy()
        for row in rows:
            inactive = (
                policy["enabled"] and (row["last_message_ts"] or 0) < time.time() - policy["days"] * 86400
            )
            row.update(activity_status="inactive" if inactive else "active", inactivity_days=policy["days"])
            if window:
                items = self.messages(row["group_id"], window)
                row.update(
                    date_messages=len(items),
                    date_last_message_ts=max((m["timestamp"] for m in items), default=None),
                )
        # Active groups first, inactive after; stable sort keeps most-recent-message order within each.
        rows.sort(key=lambda row: (not row["is_active"], row["activity_status"] == "inactive"))
        return rows

    def get(self, group_id: str) -> dict:
        group = next(iter(self.list(group_id=group_id)), None)
        if not group:
            raise EscalationError(404, "Group not found")
        return group

    def learn(self, group_id: str, name: str) -> None:
        changed = self.db.write(
            "INSERT INTO whatsapp_groups(group_id,group_name) VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET group_name=excluded.group_name WHERE whatsapp_groups.group_name IS DISTINCT FROM excluded.group_name",
            (group_id, name),
        )
        if name and name != group_id:
            self.db.write(
                "INSERT INTO group_names_learned(group_id,name) VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET name=excluded.name",
                (group_id, name),
            )
        if changed:
            self.db.events.changed()

    def name(self, group_id: str, name: str) -> None:
        previous = self.get(group_id)
        self.db.write(
            "INSERT INTO group_name_overrides(group_id,name) VALUES(?,?) ON CONFLICT(group_id) DO UPDATE SET name=excluded.name",
            (group_id, name),
        )
        if previous['group_name'] != name:
            self.db.events.changed()

    def status(self, group_id: str, active: bool) -> dict:
        previous = self.get(group_id)
        self.db.write("UPDATE whatsapp_groups SET is_active=? WHERE group_id=?", (int(active), group_id))
        if bool(previous['is_active']) != active:
            self.db.events.changed()
        return self.get(group_id)

    def ingest(self, data: dict) -> bool:
        # Every report window is in epoch seconds; a millisecond stamp would hide the message from all reports.
        if data["timestamp"] > 10**11:
            data = {**data, "timestamp": data["timestamp"] // 1000}
        self.learn(data["group_id"], data.get("group_name") or data["group_id"])
        keys = ("wa_id", "group_id", "group_name", "author", "author_name", "author_phone", "body", "msg_type", "timestamp", "quoted_wa_id")
        self.db.initialize()
        with self.db.connection() as conn:
            # Serialize commits within each group BEFORE allocating its next id. Otherwise a
            # slower transaction could commit a lower id after a client has advanced its cursor.
            query = "SELECT is_active FROM whatsapp_groups WHERE group_id=?" + (" FOR UPDATE" if self.db.postgres else "")
            if not self.db.postgres:
                conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(self.db.sql(query), (data["group_id"],)).fetchone()
            if not active["is_active"]:
                return False
            row = conn.execute(self.db.sql(
                "INSERT INTO messages(wa_id,group_id,group_name,author,author_name,author_phone,body,msg_type,timestamp,quoted_wa_id,has_media,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(wa_id) WHERE wa_id IS NOT NULL DO NOTHING RETURNING id"),
                tuple(data.get(k) for k in keys)
                + (int(bool(data.get("media") or data.get("has_media"))), int(time.time())),
            ).fetchone()
            if row:
                from app.core.erp.storage.ledger import Ledger
                Ledger(self.db).message_added(conn, data["group_id"], row["id"])
        if row:
            self.db.events.message(data['group_id'], row['id'], data['timestamp'])  # transaction has committed
        return row is not None

    def delta(self, group_id: str, after: int, limit: int, window: dict | None = None) -> dict:
        conditions, args = ["group_id=?", "id>?"], [group_id, after]
        if window:
            conditions.extend(["timestamp>=?", "timestamp<?"])
            args.extend([window['from'], window['to']])
        rows = self.db.read("SELECT * FROM messages WHERE " + " AND ".join(conditions) + " ORDER BY id LIMIT ?",
                            (*args, limit + 1))
        page = rows[:limit]
        return {"messages": page, "hasMore": len(rows) > limit,
                "next_after": page[-1]['id'] if page else after}

    def unnamed_authors(self) -> list[str]:
        return [row["author"] for row in self.db.read(
            "SELECT DISTINCT author FROM messages WHERE author IS NOT NULL AND author<>'' AND (author_name IS NULL OR author_name='' OR author_name=author)"
        )]

    def rename_author(self, author: str, name: str) -> int:
        return self.db.write(
            "UPDATE messages SET author_name=? WHERE author=? AND (author_name IS NULL OR author_name='' OR author_name=author)",
            (name, author),
        ) or 0

    def authors_without_phone(self) -> list[str]:
        return [row["author"] for row in self.db.read(
            "SELECT DISTINCT author FROM messages WHERE author LIKE ? AND (author_phone IS NULL OR author_phone='')",
            ("%@lid",),
        )]

    def set_author_phone(self, author: str, phone: str) -> int:
        changed = self.db.write(
            "UPDATE messages SET author_phone=? WHERE author=? AND (author_phone IS NULL OR author_phone='')", (phone, author)
        ) or 0
        if changed:
            # Sender roles depend on the phone; affected groups' AWB ledgers must be rebuilt.
            from app.core.erp.storage.ledger import Ledger
            Ledger(self.db).mark_dirty(author=author)
        return changed

    def has_message_key(self, group_id: str, prefix: str) -> bool:
        return bool(self.db.read(
            "SELECT id FROM messages WHERE group_id=? AND (wa_id=? OR substr(wa_id,1,?)=?) LIMIT 1",
            (group_id, prefix, len(prefix) + 1, prefix + "_"),
        ))

    def messages(
        self, group_id: str | None, window: dict | None = None, group_ids: list | None = None
    ) -> list[dict]:
        conditions, args = [], []
        if group_id:
            conditions.append("group_id=?")
            args.append(group_id)
        if group_ids is not None:
            if not group_ids:
                return []
            conditions.append("group_id IN (" + ",".join("?" for _ in group_ids) + ")")
            args.extend(group_ids)
        if window:
            conditions.append("timestamp>=? AND timestamp" + ("<=?" if window.get("inclusive") else "<?"))
            args.extend((window["from"], window["to"]))
        return self.db.read(
            "SELECT * FROM messages"
            + (" WHERE " + " AND ".join(conditions) if conditions else "")
            + " ORDER BY timestamp,id",
            tuple(args),
        )

    def window_counts(self, group_ids: list[str], window: dict) -> dict[str, int]:
        """Messages per group inside an inclusive window, in one query."""
        counts = {}
        for start in range(0, len(group_ids), 500):  # Stay under SQLite's bound-parameter limit.
            chunk = group_ids[start : start + 500]
            rows = self.db.read(
                "SELECT group_id,COUNT(*) AS n FROM messages WHERE timestamp>=? AND timestamp<=? AND group_id IN ("
                + ",".join("?" for _ in chunk)
                + ") GROUP BY group_id",
                (window["from"], window["to"], *chunk),
            )
            counts.update({row["group_id"]: row["n"] for row in rows})
        return counts

    def delete(self, group_id: str) -> dict:
        self.get(group_id)
        self.db.initialize()
        with self.db.connection() as conn:
            counts = {
                table: conn.execute(
                    self.db.sql(f"DELETE FROM {table} WHERE group_id=?"), (group_id,)
                ).rowcount
                for table in ("messages", "reports")
            }
            for table in ("group_clusters", "group_name_overrides", "group_names_learned", "whatsapp_groups"):
                conn.execute(self.db.sql(f"DELETE FROM {table} WHERE group_id=?"), (group_id,))
            from app.core.erp.storage.ledger import Ledger
            Ledger(self.db).delete_group(conn, group_id)
        self.db.events.changed()
        return counts

    def policy(self) -> dict:
        row = self.db.read("SELECT days,enabled FROM group_activity_policy WHERE id=1")[0]
        return {**row, "enabled": bool(row["enabled"]), "source": "settings"}

    def set_policy(self, days: int, enabled: bool) -> dict:
        self.db.write("UPDATE group_activity_policy SET days=?,enabled=? WHERE id=1", (days, int(enabled)))
        self.db.events.changed()
        return self.policy()

    def purge(self, days: int) -> int:
        return (
            self.db.write("DELETE FROM messages WHERE timestamp<?", (int(time.time()) - days * 86400,))
            if days > 0
            else 0
        )

    def transport_info(self, group_id: str) -> dict:
        groups = self.db.read("SELECT * FROM whatsapp_groups WHERE group_id=?", (group_id,))
        override = self.db.read("SELECT name FROM group_name_overrides WHERE group_id=?", (group_id,))
        learned = self.db.read("SELECT name FROM group_names_learned WHERE group_id=?", (group_id,))
        last = self.db.read("SELECT MAX(timestamp) AS ts FROM messages WHERE group_id=?", (group_id,))[0][
            "ts"
        ]
        return dict(
            is_active=groups[0]["is_active"] if groups else 1,
            name=(
                override[0]["name"]
                if override
                else learned[0]["name"] if learned else groups[0]["group_name"] if groups else group_id
            ),
            override=override[0]["name"] if override else None,
            learned=learned[0]["name"] if learned else None,
            last_message_ts=last,
        )

    def ingest_info(self, data: dict) -> dict:
        inserted = self.ingest(data)
        rows = self.db.read("SELECT id FROM messages WHERE wa_id=?", (data["wa_id"],))
        return {"id": rows[0]["id"] if rows else None, "inserted": inserted}

    def update_body(self, message_id: int, body: str) -> None:
        self.db.write("UPDATE messages SET body=? WHERE id=?", (body, message_id))
        from app.core.erp.storage.ledger import Ledger
        Ledger(self.db).mark_dirty(message_id=message_id)  # e.g. media text arrived: the AWB may be in it
        from app.core.erp.storage.facts import Facts
        Facts(self.db, self.db.settings).forget(message_id)  # Recompute this message's facts from the new text.
        if self.db.events.enabled:
            for row in self.db.read("SELECT group_id FROM messages WHERE id=?", (message_id,)):
                self.db.events.emit({"type": "message_updated", "group_id": row['group_id'], "message_id": message_id})
