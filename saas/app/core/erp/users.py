"""Deterministic private storage locations and the deployment's owner registry."""
from dataclasses import replace
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re
import sqlite3
import time

from app.core.errors import EscalationError


def user_hash(user_id):
    return hashlib.sha256(str(user_id).encode()).hexdigest()[:24]


def events_scope(tenant_id, user_id):
    return f"{tenant_id}:user:{user_hash(user_id)}" if tenant_id else ""


def for_user(settings, user_id):
    user_id = str(user_id).strip()
    if not user_id or len(user_id) > 100:
        raise EscalationError(401, "A valid user identity is required")
    digest = user_hash(user_id)
    values = dict(owner_user_id=user_id, events_scope=events_scope(settings.events_tenant_id, user_id))
    if not settings.legacy_owner_id or user_id != settings.legacy_owner_id:
        path = Path(settings.sqlite_path)
        values.update(db_schema="esc_u_" + digest,
                      sqlite_path=str(path.with_name(f"{path.stem}-u-{digest}.sqlite3")),
                      whatsapp_session_path=str(Path(settings.whatsapp_session_path).parent /
                                                "whatsapp-sessions" / f"{digest}.sqlite3"))
    return replace(settings, **values)


class Registry:
    def __init__(self, settings):
        self.settings = settings

    @contextmanager
    def _connection(self):
        if self.settings.database_url:
            import psycopg
            with psycopg.connect(self.settings.database_url, connect_timeout=10) as conn:
                yield conn
        else:
            path = Path(self.settings.sqlite_path)
            registry = path.with_name(path.stem + "-registry.sqlite3")
            registry.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(registry), timeout=30)
            try:
                with conn:
                    yield conn
            finally:
                conn.close()

    def _table(self, conn):
        if self.settings.database_url:
            conn.execute("CREATE SCHEMA IF NOT EXISTS escalation_registry")
            table = "escalation_registry.users"
        else:
            table = "users"
        conn.execute(f"CREATE TABLE IF NOT EXISTS {table} "
                     "(user_id TEXT PRIMARY KEY, schema_name TEXT NOT NULL, created_at BIGINT NOT NULL)")
        return table

    def add(self, settings):
        with self._connection() as conn:
            table = self._table(conn)
            placeholders = "%s,%s,%s" if self.settings.database_url else "?,?,?"
            conn.execute(f"INSERT INTO {table}(user_id,schema_name,created_at) VALUES({placeholders}) "
                         "ON CONFLICT(user_id) DO NOTHING",
                         (settings.owner_user_id, settings.db_schema, int(time.time())))

    def users(self):
        with self._connection() as conn:
            table = self._table(conn)
            return [row[0] for row in conn.execute(f"SELECT user_id FROM {table}").fetchall()]

    def entries(self):
        """(user_id, created_at) for every registered user, oldest first."""
        with self._connection() as conn:
            table = self._table(conn)
            return [(row[0], int(row[1])) for row in
                    conn.execute(f"SELECT user_id, created_at FROM {table} ORDER BY created_at, user_id").fetchall()]

    def remove(self, user_id):
        with self._connection() as conn:
            table = self._table(conn)
            placeholder = "%s" if self.settings.database_url else "?"
            conn.execute(f"DELETE FROM {table} WHERE user_id={placeholder}", (user_id,))


def linked_device(settings):
    """The WhatsApp account paired with this user's session, or None if no QR scan was completed.

    Read-only: the live worker keeps writing to the session file, so it is opened with mode=ro."""
    path = Path(settings.whatsapp_session_path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT jid, push_name, business_name, platform FROM whatsmeow_device "
                               "WHERE jid IS NOT NULL AND jid <> '' LIMIT 1").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    jid, push_name, business_name, platform = row
    number = str(jid).split("@", 1)[0].split(":", 1)[0].split(".", 1)[0]
    return dict(number=number or None, name=push_name or None, businessName=business_name or None,
                platform=platform or None)


def remove_session(settings):
    path = Path(settings.whatsapp_session_path)
    for suffix in ("", ".lock", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def drop_storage(settings):
    if not re.fullmatch(r"esc_u_[0-9a-f]{24}", settings.db_schema):
        raise EscalationError(409, "Legacy or unrecognised storage cannot be deleted")
    if settings.database_url:
        import psycopg
        from psycopg import sql
        with psycopg.connect(settings.database_url, connect_timeout=10) as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(settings.db_schema)))
    else:
        for suffix in ("", "-wal", "-shm"):
            Path(settings.sqlite_path + suffix).unlink(missing_ok=True)
