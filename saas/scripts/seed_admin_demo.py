"""Dummy employees, managers, WhatsApp groups and messages for testing the Admin API.

    python -m scripts.seed_admin_demo            # add (safe to re-run)
    python -m scripts.seed_admin_demo --remove   # delete everything this script created

Uses the same database as the server (.env: ESCALATION_DATABASE_URL, else the SQLite path). Every id starts
with "demo-" so real users are never touched. Then start the server with the admin id allowed:

    $env:ESCALATION_ADMIN_USER_IDS = "demo-admin"
    .venv\\Scripts\\python.exe -m app.serve
    curl.exe http://127.0.0.1:8201/admin/users -H "X-User-Id: demo-admin"
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import time

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / "saas" / ".env", override=False)
load_dotenv(ROOT / ".env", override=False)

from app.core.erp import users  # noqa: E402
from app.core.erp.settings import Settings  # noqa: E402
from app.core.erp.storage.database import Database  # noqa: E402
from app.modules.admin.erp_api import Org  # noqa: E402

ADMIN = "demo-admin"
MANAGERS = {"demo-manager-1": ["demo-emp-1", "demo-emp-2"], "demo-manager-2": ["demo-emp-3"]}

# user -> (WhatsApp number, display name); None = registered but never scanned the QR.
EMPLOYEES = {
    "demo-emp-1": ("919810000001", "Asha Verma"),
    "demo-emp-2": ("919810000002", "Rohit Sharma"),
    "demo-emp-3": ("919810000003", "Neha Gupta"),
    "demo-emp-4": ("919810000004", "Imran Khan"),  # linked, no manager assigned
    "demo-emp-5": None,
}
MANAGER_PHONES = {"demo-manager-1": ("919810000101", "Priya Nair"), "demo-manager-2": ("919810000102", "Karan Mehta")}

GROUPS = [
    ("120363000000000001@g.us", "Delhi Hub - Escalations"),
    ("120363000000000002@g.us", "Mumbai Pickup Issues"),
    ("120363000000000003@g.us", "Bangalore Delivery Team"),
]
CONVERSATION = [
    ("Customer says AWB {awb} still not delivered, 4 attempts made.", "Rider"),
    ("Please escalate {awb}, consignee is threatening RTO.", "Support"),
    ("Called consignee, address landmark is wrong. Updating now.", "Rider"),
    ("{awb} marked NDR - customer not available. Reattempt tomorrow?", "Hub"),
    ("Yes reattempt {awb} first thing in the morning, share POD after.", "Support"),
    ("Weight dispute on {awb}: charged 2kg, actual 0.5kg. Please check.", "Support"),
    ("Pickup for {awb} missed, seller waiting since 11am.", "Hub"),
    ("Delivered {awb}. POD attached.", "Rider"),
]


def org_for(registry) -> Org:
    runtimes = SimpleNamespace(registry=registry)
    return Org(SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(runtimes=runtimes))))


def fake_pairing(private, number, name) -> None:
    path = Path(private.whatsapp_session_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS whatsmeow_device (jid TEXT, push_name TEXT, business_name TEXT, platform TEXT)")
        conn.execute("DELETE FROM whatsmeow_device")
        conn.execute("INSERT INTO whatsmeow_device VALUES (?,?,?,?)", (f"{number}:1@s.whatsapp.net", name, "", "android"))


def seed_workspace(settings, uid, index, phone) -> int:
    private = users.for_user(settings, uid)
    db = Database(private)
    db.initialize()
    now = int(time.time())
    midnight = now - now % 86400  # UTC midnight is close enough for demo "today" counts
    count = 0
    for g, (group_id, group_name) in enumerate(GROUPS):
        db.write("INSERT INTO whatsapp_groups(group_id, group_name, is_active) VALUES(?,?,1) "
                 "ON CONFLICT(group_id) DO NOTHING", (group_id, group_name))
        for n, (text, role) in enumerate(CONVERSATION):
            # Alternate: some messages today, the rest spread over the previous days.
            ts = now - 600 * (n + 1) - 60 * index if n < 5 else midnight - 3600 * (n + g + index)
            awb = f"BS{70000000 + index * 1000 + g * 100 + n // 3}"
            db.write("INSERT INTO messages(wa_id, group_id, group_name, author, author_name, body, msg_type, has_media, timestamp, created_at) "
                     "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                     (f"demo-{uid}-{g}-{n}", group_id, group_name, f"9199000000{n:02d}@s.whatsapp.net",
                      f"{role} {n % 3 + 1}", text.format(awb=awb), "text", 0, ts, now))
            count += 1
    return count


def add(settings) -> None:
    registry = users.Registry(settings)
    org = org_for(registry)
    people = {**{m: MANAGER_PHONES[m] for m in MANAGERS}, **EMPLOYEES}
    for index, (uid, device) in enumerate(people.items(), start=1):
        private = users.for_user(settings, uid)
        registry.add(private)
        if device:
            fake_pairing(private, *device)
        messages = seed_workspace(settings, uid, index, device)
        print(f"  {uid:<16} {'linked ' + device[0] if device else 'not linked':<20} {messages} messages")

    now = int(time.time())

    def hierarchy(conn):
        for manager, staff in MANAGERS.items():
            conn.execute(org.q(f"INSERT INTO {org.t('admin_managers')}(user_id,promoted_by,promoted_at) VALUES(?,?,?) "
                               "ON CONFLICT(user_id) DO NOTHING"), (manager, ADMIN, now))
            for employee in staff:
                conn.execute(org.q(f"INSERT INTO {org.t('admin_assignments')}(employee_id,manager_id,assigned_by,assigned_at) "
                                   "VALUES(?,?,?,?) ON CONFLICT(employee_id) DO NOTHING"), (employee, manager, ADMIN, now))
    org.run(hierarchy)
    print(f"\nDone. Admin id: {ADMIN}   managers: {', '.join(MANAGERS)}")
    print(f"Storage: {'PostgreSQL' if settings.database_url else settings.sqlite_path}")
    print('Start the server with:  $env:ESCALATION_ADMIN_USER_IDS = "demo-admin"; .venv\\Scripts\\python.exe -m app.serve')


def remove(settings) -> None:
    registry = users.Registry(settings)
    org = org_for(registry)
    ids = [u for u in registry.users() if u.startswith("demo-")]

    def work(conn):
        for table, column in (("admin_managers", "user_id"), ("admin_assignments", "employee_id")):
            conn.execute(org.q(f"DELETE FROM {org.t(table)} WHERE {column} LIKE ?"), ("demo-%",))
        conn.execute(org.q(f"DELETE FROM {org.t('admin_audit')} WHERE actor LIKE ?"), ("demo-%",))
    org.run(work)
    for uid in ids:
        private = users.for_user(settings, uid)
        users.remove_session(private)
        users.drop_storage(private)
        registry.remove(uid)
        print(f"  removed {uid}")
    print(f"Removed {len(ids)} demo users.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--remove", action="store_true", help="delete all demo-* users and their data")
    args = parser.parse_args()
    settings = Settings()
    (remove if args.remove else add)(settings)


if __name__ == "__main__":
    main()
