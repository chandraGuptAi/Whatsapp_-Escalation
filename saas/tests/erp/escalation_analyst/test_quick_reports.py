"""Quick report contract: validation, owner scoping, file extraction, run lifecycle and exports."""

import base64
import io
import time
import zipfile
from unittest.mock import Mock

from openpyxl import Workbook, load_workbook

from .test_core import client, ingest  # noqa: F401  (fixture re-export)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def wait(client, run_id, headers=None):
    for _ in range(100):
        run = client.get(f"/quick-reports/{run_id}", headers=headers).json()["run"]
        if run["status"] != "running":
            return run
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def xlsx() -> bytes:
    book = Workbook()
    book.active.append(["AWB", "Issue"])
    book.active.append(["12345678", "Delayed pickup"])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def docx() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Seller escalation notes</w:t></w:r></w:p></w:body></w:document>",
        )
    return out.getvalue()


REPORT = "Summary\n\n| AWB | Issue |\n| --- | --- |\n| 12345678 | Delayed |"


def test_validation(client):
    assert client.post("/quick-reports", json={"prompt": "Summarise", "groupIds": ["missing@g.us"]}).status_code == 404
    bad = {"prompt": "Summarise", "files": [{"name": "scan.pdf", "data": b64(b"%PDF")}]}
    response = client.post("/quick-reports", json=bad)
    assert response.status_code == 400 and "unsupported" in response.json()["error"]


def test_group_run_lifecycle_owner_scope_and_exports(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    started = client.post(
        "/quick-reports",
        json={"prompt": "Find key issues", "groupIds": ["test@g.us"], "hours": 24, "voice": True, "outputFormat": "web_excel"},
    )
    assert started.status_code == 202
    run = wait(client, started.json()["id"])
    assert run["status"] == "complete" and run["report"] == REPORT
    assert run["inputs"] == ["prompt", "groups", "voice"] and run["groupNames"] == ["Test group"]
    system, user_text, _ = r.provider.generate.call_args.args
    assert "Find key issues" in user_text and "AWB 12345678 delayed" in user_text

    listed = client.get("/quick-reports").json()
    assert listed["total"] == 1 and listed["runs"][0]["id"] == run["id"]
    assert client.get("/quick-reports", headers={"X-User-Id": "other"}).json()["total"] == 0
    assert client.get(f"/quick-reports/{run['id']}", headers={"X-User-Id": "other"}).status_code == 404

    assert client.get(f"/quick-reports/{run['id']}/download?format=doc").status_code == 200
    excel = client.get(f"/quick-reports/{run['id']}/download?format=xlsx")
    assert excel.status_code == 200 and excel.content[:2] == b"PK"
    book = load_workbook(io.BytesIO(excel.content))
    assert book.sheetnames == ["Report", "Table 1"]
    summary = [c.value for row in book["Report"].iter_rows() for c in row if c.value]
    assert "Find key issues" in summary and "Test group" in summary and "Summary" in summary
    table = book["Table 1"]
    assert [c.value for c in table[3]] == ["AWB", "Issue"] and [c.value for c in table[4]] == ["12345678", "Delayed"]

    again = client.post(f"/quick-reports/{run['id']}/retry")
    assert again.status_code == 202 and again.json()["id"] != run["id"]
    assert wait(client, again.json()["id"])["status"] == "complete"


def test_files_only_run_extracts_excel_and_word(client):
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value="File summary")
    started = client.post(
        "/quick-reports",
        json={
            "prompt": "Summarise the attachments",
            "files": [{"name": "awbs.xlsx", "data": b64(xlsx())}, {"name": "notes.docx", "data": b64(docx())}],
        },
    )
    run = wait(client, started.json()["id"])
    assert run["status"] == "complete" and run["fileNames"] == ["awbs.xlsx", "notes.docx"]
    user_text = r.provider.generate.call_args.args[1]
    assert "12345678 | Delayed pickup" in user_text and "Seller escalation notes" in user_text


def test_groups_without_messages_finish_empty(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    started = client.post(
        "/quick-reports",
        json={"prompt": "Summarise", "groupIds": ["test@g.us"], "fromDate": "2020-01-01", "toDate": "2020-01-02"},
    )
    assert wait(client, started.json()["id"])["status"] == "empty"
    r.provider.generate.assert_not_called()


def test_no_groups_or_files_analyses_all_groups_with_messages(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    started = client.post("/quick-reports", json={"prompt": "Summarise everything", "hours": 24})
    assert started.status_code == 202
    run = wait(client, started.json()["id"])
    assert run["status"] == "complete" and run["allGroups"] is True and run["groupCount"] == 1
    assert run["inputs"] == ["prompt", "groups"] and run["groupNames"] == []
    assert "### Group: Test group" in r.provider.generate.call_args.args[1]
    excel = client.get(f"/quick-reports/{run['id']}/download?format=xlsx")
    summary = [c.value for row in load_workbook(io.BytesIO(excel.content))["Report"].iter_rows() for c in row if c.value]
    assert "All groups with messages (1)" in summary


def test_no_groups_paused_or_quiet_groups_finish_empty(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    started = client.post("/quick-reports", json={"prompt": "Summarise", "fromDate": "2020-01-01", "toDate": "2020-01-02"})
    assert wait(client, started.json()["id"])["status"] == "empty"
    r.provider.generate.assert_not_called()


VISUAL = """Here is the data:
```json
{"kpis": [{"value": 1, "label": "AWBs flagged", "color": "navy"}, {"value": 2, "label": "Bad colour", "color": "pink"}],
 "summary": "One AWB delayed.",
 "requestsByType": [{"type": "Hold reason", "count": 1}, {"type": "Urgent RTO", "count": 3}],
 "escalations": [{"awb": "AWB 12345678", "issue": "Delayed", "lastUpdate": "05 Nov, 12:16 pm", "status": "escalated", "statusNote": "With ops"},
                 {"awb": "99", "issue": "Images", "lastUpdate": "05 Nov", "status": "weird", "statusNote": ""}],
 "observations": [{"headline": "Delay unresolved.", "detail": "No reply."}, {"headline": "", "detail": "dropped"}],
 "timeline": [{"date": "2026-11-05", "time": "9:05", "from": "Seller", "message": "Where is it?", "awb": "12345678", "isQuote": true},
              {"date": "05-11-2026", "time": "10:00", "from": "Support", "message": "bad date is dropped"},
              {"date": "2026-11-05", "time": "08:00", "from": "Prabhat (KAM)", "message": "Escalated", "isHighlight": true}]}
```"""


def test_visual_report_is_built_once_from_an_existing_run(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    run = wait(client, client.post("/quick-reports", json={"prompt": "Find key issues", "groupIds": ["test@g.us"]}).json()["id"])
    assert client.get(f"/quick-reports/{run['id']}/visual").status_code == 404

    r.provider.generate = Mock(return_value=VISUAL)
    started = client.post(f"/quick-reports/{run['id']}/visual")
    assert started.status_code == 202
    for _ in range(100):
        state = client.get(f"/quick-reports/{run['id']}/visual").json()
        if state["status"] != "running":
            break
        time.sleep(0.05)
    assert state["status"] == "complete", state
    v = state["visual"]
    assert v["group"] == "Test group" and v["source"] == "Group transcripts" and v["attachments"] == "None"
    assert [k["color"] for k in v["kpis"]] == ["navy", "accent"]
    assert [x["type"] for x in v["requestsByType"]] == ["Urgent RTO", "Hold reason"]
    assert [(e["awb"], e["status"]) for e in v["escalations"]] == [("12345678", "ESCALATED"), ("99", "OPEN")]
    assert [s["count"] for s in v["statusBreakdown"]] == [1, 1, 0]
    assert len(v["observations"]) == 1
    assert [(e["time"], e["from"]) for e in v["timeline"]] == [("08:00", "Prabhat (KAM)"), ("09:05", "Seller")]
    assert v["timeline"][1]["isQuote"] is True and v["timeline"][0]["isHighlight"] is True
    user_text = r.provider.generate.call_args.args[1]
    assert "Written report the operator already has" in user_text and "AWB 12345678 delayed" in user_text

    # Saved: asking again does not call the AI again; force rebuilds.
    again = client.post(f"/quick-reports/{run['id']}/visual").json()
    assert again["id"] == state["id"] and r.provider.generate.call_count == 1
    assert client.post(f"/quick-reports/{run['id']}/visual?force=true").json()["id"] != state["id"]
    assert client.get(f"/quick-reports/{run['id']}/visual", headers={"X-User-Id": "other"}).status_code == 404


def test_visual_report_rejects_unfinished_runs_and_bad_ai_replies(client):
    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=REPORT)
    run = wait(client, client.post("/quick-reports", json={"prompt": "Summarise", "groupIds": ["test@g.us"], "fromDate": "2020-01-01", "toDate": "2020-01-02"}).json()["id"])
    assert run["status"] == "empty" and client.post(f"/quick-reports/{run['id']}/visual").status_code == 409

    run = wait(client, client.post("/quick-reports", json={"prompt": "Summarise", "groupIds": ["test@g.us"]}).json()["id"])
    r.provider.generate = Mock(return_value="Sorry, no JSON here")
    client.post(f"/quick-reports/{run['id']}/visual")
    for _ in range(100):
        state = client.get(f"/quick-reports/{run['id']}/visual").json()
        if state["status"] != "running":
            break
        time.sleep(0.05)
    assert state["status"] == "error" and "no JSON" in state["error"]


def test_bare_metrics_object_and_period_label_are_cleaned(client):
    from app.modules.quick_report.erp_api import canonical, period_label

    bare = '{"escalations": 5, "pending": 5, "resolved": 0, "groups": 1}\n\nSummary text.'
    assert canonical(bare) == '```json\n{"escalations": 5, "pending": 5, "resolved": 0, "groups": 1}\n```\n\nSummary text.'
    assert canonical('```\n{"pending": 1}\n```\nText').startswith('```json\n{"pending": 1}\n```')
    assert canonical("Plain report {not json}") == "Plain report {not json}"
    assert canonical(None) is None
    assert period_label("last 24.0h") == "Last 24 hours" and period_label("last 168h") == "Last 7 days"
    assert period_label("last 1h") == "Last 1 hour" and period_label("05 Nov - 06 Nov") == "05 Nov - 06 Nov"

    ingest(client)
    r = client.app.state.runtime
    r.provider.generate = Mock(return_value=bare)
    run = wait(client, client.post("/quick-reports", json={"prompt": "Summarise", "groupIds": ["test@g.us"], "hours": 24}).json()["id"])
    assert run["report"].startswith("```json\n") and run["windowLabel"] == "Last 24 hours"
    assert b"escalations" not in client.get(f"/quick-reports/{run['id']}/download?format=doc").content
