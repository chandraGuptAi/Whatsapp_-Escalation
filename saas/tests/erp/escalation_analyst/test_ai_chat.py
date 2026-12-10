"""ERP AI chat (/api/escalation/ai-chat): background answer, masking, sources, sensitive-data hold,
downloads, per-user privacy and billing in usage_log."""
from __future__ import annotations

import io
import os
import re
import time
import uuid
import zipfile
from dataclasses import replace

import pytest
from openpyxl import load_workbook

from app.core.ai.erp_provider import request_options

from .test_core import client, ingest, message  # noqa: F401  (fixture re-export)


def fake_provider(r, sent: list):
    def generate(system, user, meta):
        sent.append((system, user, meta))
        request_options.get()["usage"] = dict(input_tokens=1000, output_tokens=200, estimated_cost_usd=0.000609,
                                              model_name="fake-model")
        r.reports.usage(dict(**meta, model="fake-model", input_tokens=1000, output_tokens=200, cost_usd=0.000609,
                             cost_inr=0.057246))
        name = re.search(r"<NAME_[0-9a-f]{6}>", user).group()
        return f"# Delay report\n\nAWB 12345678 is delayed [1], raised by {name}.\n\n| AWB | Status |\n|---|---|\n| 12345678 | Delayed |"
    r.provider.generate = generate


def wait(client, message_id, headers=None):
    deadline = time.monotonic() + 30  # the answer runs on the shared worker pool
    while time.monotonic() < deadline:
        value = client.get(f"/ai-chat/messages/{message_id}", headers=headers).json()
        if value["status"] != "pending":
            return value
        time.sleep(0.025)
    raise AssertionError("answer still pending")


@pytest.fixture
def pg_client():
    """The same ERP app on a private PostgreSQL schema (production storage). Skipped without a database."""
    url = os.getenv("ESCALATION_TEST_DATABASE_URL")
    if not url:
        pytest.skip("needs ESCALATION_TEST_DATABASE_URL")
    import psycopg
    from fastapi.testclient import TestClient

    from app.erp.application import create_app
    from app.core.erp.settings import Settings

    from app.core.erp.users import for_user

    schema = "chat_test_" + uuid.uuid4().hex[:10]
    settings = replace(Settings(), database_url=url, db_schema=schema, events_redis_url="",
                       whatsapp_autostart=False, ingest_secret="test-secret", legacy_owner_id="operator")
    app = create_app(settings)
    try:
        with TestClient(app) as test_client:
            test_client.headers["X-User-Id"] = "operator"
            yield test_client
    finally:
        with psycopg.connect(url, autocommit=True) as conn:
            for name in (schema, for_user(settings, "other").db_schema):  # the second user the test signs in as
                conn.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')


def test_chat_round_trip_on_postgres(pg_client):
    test_chat_answers_in_background_with_masking_sources_and_billing(pg_client)


def test_chat_answers_in_background_with_masking_sources_and_billing(client):
    ingest(client)
    ingest(client, {**message(), "wa_id": "wa-2", "body": "Customer not reachable, call 9876543210"})
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)

    created = client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["test@g.us"], "days": 7}})
    assert created.status_code == 201
    chat = created.json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "AWB 12345678 ka status kya hai?", "mode": "report"})
    assert asked.status_code == 202
    body = asked.json()
    # Usually still pending; a fast (fake) model may already have finished on the worker pool.
    assert body["answer"]["status"] in ("pending", "complete")
    assert body["conversation"]["title"] == "AWB 12345678 ka status kya hai?"

    answer = wait(client, body["answer"]["id"])
    assert answer["status"] == "complete"
    assert "raised by Seller" in answer["content"]                           # real name restored
    assert [s["ref"] for s in answer["sources"]] == ["1", "DB"]
    assert answer["sources"][0]["groupName"] == "Test group" and answer["sources"][0]["senderName"] == "Seller"
    assert answer["usage"] == {"model": "fake-model", "inputTokens": 1000, "outputTokens": 200,
                               "costUsd": 0.000609, "costInr": 0.000609 * 94,
                               "byModel": [{"model": "fake-model", "inputTokens": 1000, "outputTokens": 200,
                                            "costUsd": 0.000609, "costInr": 0.000609 * 94}]}
    assert answer["basis"]["messageCount"] == 2

    system, user_text, meta = sent[0]
    assert "report" in system.lower() and meta["scope"] == "ai_chat"
    assert "Seller" not in user_text and "9876543210" not in user_text       # masked before the AI
    assert "12345678" in user_text and "| Test group | 2 | 2 |" in user_text  # AWB kept, exact counts + today
    assert "2 messages in 1 groups" in user_text
    from datetime import datetime, timedelta, timezone
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%a %d %b %Y")
    assert f"| {today} | 2 | 1 | 2 |" in user_text                           # per-day row for date questions
    assert user_text.count("| 0 | 0 | 0 |") == 7                             # the other days of the 7-day window

    for fmt, magic in (("xlsx", b"PK"), ("pdf", b"%PDF"), ("docx", b"PK")):
        file = client.get(f"/ai-chat/messages/{answer['id']}/download?format={fmt}")
        assert file.status_code == 200 and file.content.startswith(magic), fmt
        assert "Delay-report" in file.headers["content-disposition"]
    book = load_workbook(io.BytesIO(client.get(f"/ai-chat/messages/{answer['id']}/download?format=xlsx").content))
    assert "Sources" in book.sheetnames
    with zipfile.ZipFile(io.BytesIO(client.get(f"/ai-chat/messages/{answer['id']}/download?format=docx").content)) as z:
        assert "12345678" in z.read("word/document.xml").decode()

    assert client.post(f"/ai-chat/messages/{answer['id']}/feedback", json={"rating": 1}).status_code == 204
    detail = client.get(f"/ai-chat/conversations/{chat['id']}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"] and detail["messages"][1]["feedback"] == 1
    assert detail["usage"]["inputTokens"] == 1000
    assert client.get("/ai-chat/conversations", params={"q": "awb"}).json()["conversations"][0]["id"] == chat["id"]

    usage = client.get("/ai-chat/usage").json()
    assert usage["month"]["calls"] == 1 and usage["month"]["inputTokens"] == 1000
    log = client.get("/usage").json()["log"]                                 # the Usage & Costs page
    assert log[0]["scope"] == "ai_chat" and log[0]["group_name"] == "AWB 12345678 ka status kya hai?"

    other = {"X-User-Id": "other"}
    assert client.get(f"/ai-chat/conversations/{chat['id']}", headers=other).status_code == 404
    assert client.get("/ai-chat/conversations", headers=other).json()["conversations"] == []

    assert client.delete(f"/ai-chat/conversations/{chat['id']}").status_code == 204
    assert client.get("/ai-chat/usage").json()["total"]["calls"] == 1      # billing outlives the chat


def test_sensitive_data_is_held_then_removed_on_confirmation(client):
    ingest(client)
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)
    chat = client.post("/ai-chat/conversations", json={}).json()
    question = "AWB 12345678 delayed, my password: Hunter22!"

    checked = client.post("/ai-chat/check", json={"content": question}).json()
    assert checked["needsConfirmation"] and checked["blockedKinds"] == ["password"]

    held = client.post(f"/ai-chat/conversations/{chat['id']}/messages", json={"content": question})
    assert held.status_code == 409 and held.json()["code"] == "sensitive_data"
    assert "Hunter22!" not in held.text and client.get(f"/ai-chat/conversations/{chat['id']}").json()["messages"] == []

    sent_ok = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                          json={"content": question, "confirmSensitive": True})
    assert sent_ok.status_code == 202
    assert sent_ok.json()["warnings"][0]["kind"] == "password"
    assert sent_ok.json()["question"]["content"].endswith("[PASSWORD REMOVED]")
    wait(client, sent_ok.json()["answer"]["id"])
    assert "Hunter22!" not in sent[0][1]

    only_secret = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                              json={"content": "sk-abcdefghijklmnopqrstuvwxyz123456", "confirmSensitive": True})
    assert only_secret.status_code == 422


def test_failures_are_reported_on_the_answer_and_unknown_groups_rejected(client):
    ingest(client)
    r = client.app.state.runtime

    def broken(*_):
        raise RuntimeError("provider down")
    r.provider.generate = broken
    chat = client.post("/ai-chat/conversations", json={}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages", json={"content": "Summarise today"}).json()
    failed = wait(client, asked["answer"]["id"])
    assert failed["status"] == "error" and "did not answer" in failed["error"]

    assert client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["missing@g.us"]}}).status_code == 404
    assert client.get("/ai-chat/conversations/999").status_code == 404


def test_day_counts_are_answered_by_the_database_without_ai_or_tokens(client):
    ingest(client)
    ingest(client, {**message(), "wa_id": "wa-2", "group_id": "second@g.us", "group_name": "Second group"})
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)
    chat = client.post("/ai-chat/conversations", json={}).json()

    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "aaj kitne group me message aaya"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert sent == []                                                          # no AI call at all
    assert answer["answeredBy"] == "database" and answer["usage"]["inputTokens"] == 0
    assert "**2 messages** aaye, **2 groups** me" in answer["content"]
    assert "| Test group | 1 |" in answer["content"] and answer["exports"] == []
    assert client.get("/ai-chat/usage").json()["total"]["calls"] == 0          # nothing billed

    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "AWB 12345678 ki report pdf me do"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert len(sent) == 1 and answer["answeredBy"] == "ai" and answer["exports"] == ["pdf"]


def test_chat_thinks_with_a_large_output_and_report_tables_come_from_the_database(client):
    ingest(client)
    r = client.app.state.runtime
    sent, options = [], []
    fake_provider(r, sent)
    generate = r.provider.generate

    def spy(system, user, meta):
        options.append(dict(request_options.get()))
        return generate(system, user, meta)
    r.provider.generate = spy
    chat = client.post("/ai-chat/conversations", json={}).json()

    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages", json={"content": "Which team replies slowest?"})
    plain = wait(client, asked.json()["answer"]["id"])
    assert options[-1]["reasoning"] == "high" and options[-1]["max_tokens"] == 32000   # full assistant: thinks, long answers
    assert plain["mode"] == "answer" and plain["exports"] == [] and "Groups overview" not in plain["content"]

    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "Test group ki today report banao"}).json()
    assert asked["question"]["mode"] == "report"                       # "report" in the question is enough
    report = wait(client, asked["answer"]["id"])
    assert options[-1]["reasoning"] == "high" and options[-1]["max_tokens"] == 64000
    assert "do not write those tables" in sent[-1][0].lower()           # the AI is told the tables are added
    assert "## Groups overview (from database)" in report["content"]
    assert "| Test group | 1 | 1 | 0 | 1 |" in report["content"]       # messages, today, urgent, shipment
    assert "## Messages per day (from database)" in report["content"]
    assert report["exports"] == ["xlsx", "pdf", "docx"]
