"""Context text, citations and downloads, without a database."""
from __future__ import annotations

import dataclasses
import io
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from xml.dom import minidom

from openpyxl import load_workbook

from app.core.ai.pricing import Pricing
from app.modules.ai_chat import retrieval, service
from app.shared.exports.docx import markdown_docx

NOW = datetime(2026, 11, 27, 10, 30, tzinfo=timezone.utc)
ANSWER = """# Escalations today

Delhivery has the most open escalations [1][2]; COD is waiting on remittance [R1].

| Group | Open | Oldest pending | Top issue |
|---|---|---|---|
| Delhivery Escalations | 18 | 3 days | Delivery delay |
| COD Remittance | 7 | 6 hrs | Payment pending |

- Call the Gurgaon hub about AWB 9123456789
"""


def context() -> retrieval.Context:
    group = uuid.uuid4()
    evidence = [retrieval.Evidence(n=i, message_id=uuid.uuid4(), group_id=group, group_name="Delhivery Escalations",
                                   sender_name=name, sent_at=NOW - timedelta(hours=i), text=text)
                for i, (name, text) in enumerate([("Rohit", "AWB 9123456789 stuck at Gurgaon hub since Friday"),
                                                  ("Priya", "Raised with hub manager, waiting for update")], 1)]
    return retrieval.Context(
        groups=[{"id": group, "name": "Delhivery Escalations", "cluster_id": None}],
        window_start=NOW - timedelta(days=7), window_end=NOW,
        stats=[{"group_id": group, "group_name": "Delhivery Escalations", "messages": 36, "today": 3, "senders": 5,
                "urgent": 4, "shipment_mentions": 20, "media": 1, "first_at": NOW - timedelta(days=6),
                "last_at": NOW}] + [{"group_id": uuid.uuid4(), "group_name": f"Quiet {i}", "messages": 0}
                                    for i in range(45)],
        evidence=evidence,
        reports=[{"id": uuid.uuid4(), "title": "COD weekly", "module_key": "quick_report",
                  "created_at": NOW - timedelta(days=1), "summary": "COD remittance pending for 7 sellers"}],
        awbs=["9123456789"], sender_names={"Rohit", "Priya"},
        daily=[{"day": "2026-11-26", "messages": 33, "groups": 1, "received": 0},
               {"day": "2026-11-27", "messages": 3, "groups": 1, "received": 3}])


def test_search_terms_drop_filler_words_and_keep_operational_ones():
    assert retrieval.search_terms("Delhivery me kya pending hai, NDR reattempt batao") == \
        ["delhivery", "pending", "ndr", "reattempt"]
    assert retrieval.ts_query(["ndr", "rto"]) == "ndr:* | rto:*"


def test_budget_follows_what_the_question_needs():
    assert retrieval.budget_for("kitne group me aaj message aaya", "answer", []).kind == "count"
    assert retrieval.budget_for("How many NDR requests this week?", "answer", []).kind == "count"
    assert retrieval.budget_for("AWB 9123456789 ka status", "answer", ["9123456789"]).kind == "awb"
    assert retrieval.budget_for("Which team replies slowest?", "answer", []).kind == "answer"
    assert retrieval.budget_for("kitne group", "report", []).kind == "report"   # reports always get the full budget
    for budget in retrieval.BUDGETS.values():     # the chat is a full assistant: wide context, long history
        assert budget.chars >= 100_000 and budget.history_turns >= 20


def test_only_the_busiest_groups_are_listed_and_the_rest_summed():
    ctx = context()
    ctx.stats = [{"group_id": uuid.uuid4(), "group_name": f"G{i}", "messages": 100 - i, "today": 1, "urgent": 0}
                 for i in range(30)]
    ctx.budget = dataclasses.replace(retrieval.BUDGETS["count"], stats_rows=20, history_turns=2,
                                     history_chars=400)
    text = retrieval.render(ctx, question="kitne", history=[{"role": "user", "content": "x" * 900}] * 10,
                            mode="answer", now=NOW)
    assert "| G19 |" in text and "| G20 |" not in text
    assert "Other 10 groups with messages: 755 messages, 10 today" in text   # 80+79+...+71
    assert "Totals: 2565 messages in the window from 30 of" in text and "30 messages in 30 groups" in text
    assert text.count("User: ") == 4 and "x" * 401 not in text               # 2 turns = 4 messages, 400 chars each


def test_rendered_context_has_exact_counts_evidence_history_and_question():
    text = retrieval.render(context(), question="Summarise today", history=[
        {"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello"}], mode="answer", now=NOW)
    assert "| Delhivery Escalations | 36 | 3 | 5 | 4 | 20 |" in text
    assert "today (IST, since 27 Nov 12:00 AM): 3 messages in 1 groups" in text
    assert "| Thu 26 Nov 2026 | 33 | 1 | 0 |" in text                # per-day counts for date questions
    assert "Received by the service today" not in text            # nothing arrived late
    ctx = context()
    ctx.stats[0]["received_today"] = 40                            # history sync after a reconnect
    late = retrieval.render(ctx, question="aaj kitne message aaye", history=[], mode="answer", now=NOW)
    assert "Received by the service today: 40 messages" in late and "WhatsApp history sync" in late
    # Groups without messages are one line, not 45 table rows.
    assert "| Quiet" not in text and "No messages in the window (45 groups): Quiet 0" in text and "and 30 more" in text
    assert "[1] " in text and "Rohit: AWB 9123456789 stuck" in text
    assert "[R1] COD weekly" in text
    assert "User: hi" in text and text.rstrip().endswith("## Question\nSummarise today")


def test_only_cited_material_becomes_a_source_plus_the_database():
    sources = retrieval.cited_sources(ANSWER, context())
    assert [s["ref"] for s in sources] == ["1", "2", "R1", "DB"]
    assert sources[0]["sender_name"] == "Rohit" and sources[0]["group_name"] == "Delhivery Escalations"


def test_pricing_is_per_million_tokens_and_converted_to_inr():
    usd, inr = Pricing(0.435, 0.87, 94).cost(1_000_000, 500_000)
    assert float(usd) == 0.87 and float(inr) == 81.78
    assert Pricing().cost(1000, 1000) == (0, 0)


def test_docx_is_a_valid_word_package_with_tables():
    data = markdown_docx(service._with_sources(ANSWER, retrieval.cited_sources(ANSWER, context())),
                         title="Escalations today", subtitle="Delhivery Escalations · 20 Nov – 27 Nov")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert {"[Content_Types].xml", "word/document.xml", "word/styles.xml"} <= set(package.namelist())
        document = minidom.parseString(package.read("word/document.xml"))
    assert len(document.getElementsByTagName("w:tbl")) == 2           # the answer's table + Sources
    text = "".join(node.data for node in document.getElementsByTagName("w:t")[0].childNodes)
    assert text == "Escalations today"


def test_docx_drops_characters_xml_cannot_hold():
    data = markdown_docx("hello\x00 \x07world", title="T")
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        minidom.parseString(package.read("word/document.xml"))


def test_xlsx_and_pdf_exports_use_the_shared_builders():
    from app.shared.exports.quick import quick_workbook
    from app.shared.exports.report_pdf import report_pdf

    markdown = service._with_sources(ANSWER, retrieval.cited_sources(ANSWER, context()))
    book = load_workbook(io.BytesIO(quick_workbook({"request": {"prompt": "Summarise", "groupNames": ["Delhivery"]},
                                                    "result": {"report": markdown, "messageCount": 36},
                                                    "created_at": NOW.timestamp()}, title="Bigship AI Chat Report")))
    assert book["Report"]["A1"].value == "Bigship AI Chat Report"
    assert "Sources" in book.sheetnames
    pdf = report_pdf({"report": markdown, "created_at": NOW.timestamp(), "window_label": "Last 7 days",
                      "message_count": 36, "group_name": "Delhivery"}, title="AI Chat Report")
    assert pdf.startswith(b"%PDF")


def test_sensitive_check_reports_without_values():
    result = service.check("password: Hunter22! for AWB 9123456789")
    assert result["needs_confirmation"] and result["blocked_kinds"] == ["password"]
    assert "Hunter22!" not in result["clean_text"]
