"""AWB case ledger. Opt-in: point ESCALATION_TEST_DATABASE_URL ONLY at a disposable database."""
import os
import time
from dataclasses import replace
from uuid import uuid4

import pytest

from app.core.analysis.master_rows import phone_key, same_sender
from app.core.erp.settings import Settings
from app.core.erp.storage.database import Database
from app.core.erp.storage.groups import Groups
from app.core.erp.storage.ledger import Ledger

GROUP = "ledger@g.us"
MAPPINGS = dict(
    employees=[dict(id="E1", name="Staff")],
    sellers=[dict(id="S1", name="Seller")],
    members=[dict(senderId="9876543210", sellerId="S1"), dict(senderId="+91 91111 11111", employeeId="E1")],
    shipments=[],
)


def test_phone_matching_ignores_hidden_ids():
    assert phone_key("9876543210") == phone_key("+919876543210") == phone_key("919876543210@s.whatsapp.net")
    assert phone_key("155357942927479@lid") == ""
    message = dict(author="155357942927479@lid", author_phone="+919876543210")
    assert same_sender("9876543210", message) and same_sender("155357942927479@lid", message)
    assert not same_sender("9876543211", message) and not same_sender("", message)


@pytest.fixture
def store():
    url = os.getenv("ESCALATION_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Requires disposable PostgreSQL database")
    schema = "ledger_test_" + uuid4().hex[:12]
    db = Database(replace(Settings(), database_url=url, db_schema=schema, events_redis_url=""))
    yield db, Groups(db), Ledger(db)
    with db.connection() as conn:
        conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def send(groups, wa_id, author, phone, name, body, ts, quoted=None):
    return groups.ingest_info(dict(wa_id=wa_id, group_id=GROUP, group_name="Ledger group", author=author,
                                   author_name=name, author_phone=phone, body=body, msg_type="chat",
                                   timestamp=ts, quoted_wa_id=quoted))


def test_ledger_tracks_raise_response_and_rebuilds(store):
    db, groups, ledger = store
    now = int(time.time())
    send(groups, "w1", "s@lid", "+919876543210", "Seller", "AWB 12345678901 not delivered yet", now - 600)
    # Not quiet yet: a just-arrived message waits for the debounce, unless the backlog is large.
    assert ledger.pending(quiet_seconds=3600, max_pending=50, limit=10) == []
    assert ledger.pending(quiet_seconds=3600, max_pending=1, limit=10) == [GROUP]
    send(groups, "w2", "e@lid", "+919111111111", "Staff", "AWB 12345678901 is out for delivery today", now - 300, quoted="w1")
    assert ledger.pending(quiet_seconds=0, max_pending=50, limit=10) == [GROUP]

    from app.core.erp.storage.people import People
    People(db, db.settings).rebuild(MAPPINGS)  # Sender roles (the live worker does this every 5 minutes).
    result = ledger.rebuild(GROUP, "Ledger group", MAPPINGS)
    assert result["cases"] == 1 and ledger.pending(quiet_seconds=0, max_pending=50, limit=10) == []
    case = ledger.cases({"from": now - 3600, "to": now})[0]
    assert (case["awb"], case["identity_status"], case["status"]) == ("12345678901", "seller", "responded")
    assert case["response_at"] == now - 300 and case["raised_at"] == now - 600
    kinds = {r["kind"] for r in db.read("SELECT kind FROM ledger_events WHERE case_id=?", (case["id"],))}
    assert kinds == {"raise", "response"}

    # A changed body (media text arriving) forces a rebuild; rebuilding never duplicates cases.
    groups.update_body(case["source_message_ids"][0], "AWB 12345678901 not delivered yet [image]")
    assert ledger.pending(quiet_seconds=3600, max_pending=50, limit=10) == [GROUP]
    ledger.rebuild(GROUP, "Ledger group", MAPPINGS)
    assert len(db.read("SELECT id FROM ledger_cases")) == 1
    assert ledger.pending(quiet_seconds=0, max_pending=50, limit=10) == []  # Same-second change+rebuild settles.
    assert ledger.status()["cases"] == {"seller:responded": 1}


def test_report_window_lists_only_cases_raised_inside_it(store):
    db, groups, ledger = store
    now = int(time.time())
    window = {"from": now - 86400, "to": now}
    send(groups, "o1", "s@lid", "+919876543210", "Seller", "AWB 33333333333 not delivered", now - 3 * 86400)
    send(groups, "o2", "s@lid", "+919876543210", "Seller", "AWB 33333333333 still not delivered why?", now - 900)
    send(groups, "n1", "s@lid", "+919876543210", "Seller", "AWB 44444444444 pickup pending", now - 600)
    send(groups, "r1", "e@lid", "+919111111111", "Staff", "AWB 33333333333 is out for delivery today", now - 300, quoted="o2")
    from app.core.erp.storage.people import People
    People(db, db.settings).rebuild(MAPPINGS)
    ledger.rebuild(GROUP, "Ledger group", MAPPINGS)
    # The older case was chased and answered inside the window, but it was raised before it: excluded.
    assert sorted(r["awb"] for r in db.read("SELECT awb FROM ledger_cases")) == ["33333333333", "44444444444"]
    cases = ledger.cases(window, [GROUP])
    assert [c["awb"] for c in cases] == ["44444444444"]
    assert {e["case_id"] for e in ledger.events(window, [GROUP])} == {cases[0]["id"]}
    assert [c["awb"] for c in ledger.cases({"from": now - 4 * 86400, "to": now}, [GROUP])] == ["33333333333", "44444444444"]


def test_ledger_history_survives_message_retention_and_group_delete_clears_it(store):
    db, groups, ledger = store
    now = int(time.time())
    send(groups, "old", "s@lid", "+919876543210", "Seller", "AWB 11111111111 pickup pending", now - 40 * 86400)
    ledger.rebuild(GROUP, "Ledger group", MAPPINGS)
    send(groups, "new", "s@lid", "+919876543210", "Seller", "AWB 22222222222 delayed", now - 60)
    groups.purge(30)  # Retention removes the old raw message ...
    ledger.rebuild(GROUP, "Ledger group", MAPPINGS)
    assert sorted(r["awb"] for r in db.read("SELECT awb FROM ledger_cases")) == ["11111111111", "22222222222"]  # ... not its case
    assert ledger.cases({"from": now - 3600, "to": now}, [GROUP])[0]["awb"] == "22222222222"
    assert ledger.cases({"from": now - 3600, "to": now}, []) == []

    groups.delete(GROUP)
    assert db.read("SELECT COUNT(*) AS n FROM ledger_cases")[0]["n"] == 0
    assert db.read("SELECT COUNT(*) AS n FROM ledger_groups")[0]["n"] == 0


def test_existing_messages_are_queued_on_first_start(store):
    db, groups, ledger = store
    send(groups, "w1", "s@lid", "+919876543210", "Seller", "AWB 33333333333 delayed", int(time.time()))
    with db.connection() as conn:
        conn.execute("DELETE FROM ledger_groups")
    db._ready = False
    db.initialize()  # Startup seeds a ledger row for every group that has messages.
    assert ledger.pending(quiet_seconds=3600, max_pending=50, limit=10) == [GROUP]


def test_master_report_from_ledger_makes_one_ai_call(store):
    import json as _json
    from app.core.analysis import ledger_master
    from app.core.erp.runtime import Runtime
    from app.shared.ist import resolve_window

    db, _, _ = store
    runtime = Runtime(replace(db.settings, whatsapp_autostart=False, scheduler_enabled=False, master_engine="ledger",
                              ledger_quiet_seconds=3600, api_key="test"))
    try:
        now = int(time.time())
        runtime.db.write("INSERT INTO master_report_directory(id,payload) VALUES(1,?)", (_json.dumps(MAPPINGS),))
        send(runtime.groups, "m1", "s@lid", "+919876543210", "Seller", "AWB 12345678901 not delivered yet", now - 7200)
        send(runtime.groups, "m2", "e@lid", "+919111111111", "Staff", "AWB 12345678901 out for delivery", now - 3600, quoted="m1")
        send(runtime.groups, "m3", "s@lid", "+919876543210", "Seller", "AWB 98765432101 pickup pending", now - 60)
        runtime.people.rebuild(MAPPINGS)
        calls = []

        def narrative(system, user, meta):
            calls.append(_json.loads(user))
            tag = calls[-1]["groups_ranked"][0]["tag"]
            return f"## Executive overview\n{tag} has open AWBs."

        runtime.provider.generate = narrative
        options = {"clusterId": "all", "hours": 24}
        options.update(resolve_window(options))
        job, _ = runtime.jobs.claim("master", "master", options)
        # The ledger was never built (quiet period not reached): the report must catch up by itself.
        result = runtime.analysis.master(options, job["id"])
        assert len(calls) == 1 and result["engine"] == "ledger" and result["counts"]["reused"] == 1
        assert calls[0]["totals"]["touched"] == 2 and calls[0]["totals"]["open"] == 1
        report = runtime.reports.get(result["master_report_id"])
        assert ledger_master.is_ledger_report(report) and "## Groups needing attention" in report["report"]
        assert "{{G:" + GROUP in report["report"]
        rows = ledger_master.report_rows(runtime, report)
        assert sorted(r["awb"] for r in rows) == ["12345678901", "98765432101"]
        responded = next(r for r in rows if r["awb"] == "12345678901")
        assert responded["values"][11] == "1 Hr" and responded["identityStatus"] == "seller"
        assert set(result["performance"]["phase_seconds"]) >= {"groups", "aggregating", "master", "validation"}
    finally:
        runtime.close()


def test_message_facts_rules_then_ai_labels(store, monkeypatch):
    from app.core.ai import facts_ai
    from app.core.erp.storage.facts import Facts

    db, groups, _ = store
    facts = Facts(db, replace(db.settings, gemini_key="test", facts_ai_enabled=True, facts_ai_batch=1, facts_ai_concurrency=2))
    now = int(time.time())
    send(groups, "f1", "s@lid", None, "Seller", "39488811896996 - Out for Pickup\n13090326178783 - PICKUP DONE @155357942927479", now - 50)
    send(groups, "f2", "e@lid", None, "ARAFAT KHAN-123-BIGSHIP", "Noted mam", now - 40)
    send(groups, "f3", "s@lid", None, "Seller", "Kab tak delivery hogi? legal notice bhejenge", now - 30)
    assert facts.rules_step() == 3 and facts.rules_step() == 0
    awbs = {r["awb"]: r["status"] for r in db.read("SELECT awb, status FROM message_awbs")}
    assert awbs == {"39488811896996": "Out for Pickup", "13090326178783": "Picked"}  # @mention is not an AWB
    by_kind = {r["ai_status"]: r["n"] for r in db.read("SELECT ai_status, COUNT(*) AS n FROM message_facts GROUP BY ai_status")}
    assert by_kind == {"pending": 2, "skipped": 1}  # "Noted mam" is an acknowledgement: no AI needed

    calls = []

    def fake(items, settings, client=None):
        calls.append(len(items))
        if any("legal" in i["text"] for i in items):
            raise RuntimeError("provider down")  # Must back off, not lose the message.
        return {i["i"]: dict(voice="seller", intent="new_issue", category="Issues with Pickup",
                             subcategory="Delay Picked", priority="normal") for i in items}, dict(input_tokens=5, output_tokens=5)

    monkeypatch.setattr(facts_ai, "classify_batch", fake)
    assert facts.ai_step() == 2 and sorted(calls) == [1, 1]
    rows = {r["intent"]: r for r in db.read("SELECT * FROM message_facts WHERE ai_status <> 'skipped'")}
    assert rows["new_issue"]["mile"] == "First Mile" and rows["new_issue"]["source"] == "ai"
    retry = db.read("SELECT ai_status, ai_attempts, ai_next_at FROM message_facts WHERE ai_attempts > 0")[0]
    assert retry["ai_status"] == "pending" and retry["ai_next_at"] > now and facts.ai_step() == 0  # backing off

    # A body change (media text arriving) recomputes the message's facts.
    message_id = db.read("SELECT id FROM messages WHERE wa_id='f3'")[0]["id"]
    groups.update_body(message_id, "17079316086150 not delivered yet")
    assert facts.rules_step() == 1
    assert db.read("SELECT awb FROM message_awbs WHERE message_id=?", (message_id,))[0]["awb"] == "17079316086150"
    assert facts.status()["with_facts"] == 3


def test_people_rebuild_marks_changed_groups(store):
    from app.core.erp.storage.people import People

    db, groups, ledger = store
    people = People(db, db.settings)
    send(groups, "p1", "e@lid", None, "ARAFAT KHAN-726-BIGSHIP", "Noted", int(time.time()))
    send(groups, "p2", "u@lid", None, "Rinika", "17079316091816 POD", int(time.time()))
    assert people.rebuild() == {"people": 2, "changed": 1}  # a new sender with no role is not a change
    roles = people.roles()
    assert roles["e@lid"]["effective_role"] == "employee" and roles["u@lid"]["effective_role"] is None
    db.write("UPDATE ledger_groups SET dirty=FALSE")
    db.write("UPDATE messages SET author_name='Rinika Bigship' WHERE author='u@lid'")
    assert people.rebuild()["changed"] == 1 and people.roles()["u@lid"]["effective_role"] == "employee"
    assert ledger.pending(quiet_seconds=3600, max_pending=50, limit=10) == [GROUP]  # role change -> rebuild


def test_rules_upgrade_keeps_ai_labels(store):
    from app.core.erp.storage.facts import Facts

    db, groups, _ = store
    facts = Facts(db, replace(db.settings, gemini_key="test", facts_ai_enabled=True))
    send(groups, "k1", "s@lid", None, "Seller", "13090326161666 delivery kab hogi", int(time.time()))
    facts.rules_step()
    db.write("UPDATE message_facts SET voice='seller', intent='follow_up', category='Shipping Related Queries', "
             "subcategory='Urgent delivery', ai_status='done', source='ai', version='facts-old'")
    assert facts.rules_step() == 1  # Old rules version: recomputed ...
    row = db.read("SELECT * FROM message_facts")[0]
    assert (row["ai_status"], row["intent"], row["mile"]) == ("done", "follow_up", "Last Mile")  # ... AI labels kept
