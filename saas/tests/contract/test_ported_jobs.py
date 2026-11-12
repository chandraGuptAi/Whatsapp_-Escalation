"""Ported SaaS jobs must execute the real engines, preserve evidence, and save results."""
import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest

from app.modules.performance import jobs as performance
from app.modules.logistics import jobs as logistics
from app.modules.quick_report import jobs as quick
from app.core.queue import JobEmpty


def context():
    return SimpleNamespace(options={"group_ids": [str(uuid4())],
                                   "window_start": "2026-10-01T00:00:00+00:00",
                                   "window_end": "2026-10-02T00:00:00+00:00"},
                           progress=AsyncMock(), services={}, db=object(), tenant_id=uuid4(), job_id=uuid4())


def messages():
    return [dict(id=1, wa_id="m1", group_id="g@g.us", group_name="Test group", author="seller",
                 author_name="Seller", body="AWB 12345678 delayed", timestamp=1790816400,
                 msg_type="chat", quoted_wa_id=None, has_media=0, created_at=1790816400)]


@pytest.mark.parametrize("module", [performance, logistics])
def test_deterministic_job_builds_and_saves_evidence(monkeypatch, module):
    ctx = context()
    monkeypatch.setattr(module, "messages_for_run", AsyncMock(return_value=messages()))
    save = AsyncMock()
    monkeypatch.setattr(module, "save_result", save)
    asyncio.run(module.generate(ctx))
    result = save.call_args.args[1]
    records = result.get("snapshot", result)["records"]
    assert records[0]["awb"] == "12345678"
    assert records[0]["sourceMessages"][0]["id"] == 1


@pytest.mark.parametrize("module", [performance, logistics, quick])
def test_empty_source_is_not_a_successful_report(monkeypatch, module):
    ctx = context()
    monkeypatch.setattr(module, "messages_for_run", AsyncMock(return_value=[]))
    with pytest.raises(JobEmpty):
        asyncio.run(module.generate(ctx))


def test_quick_report_supports_file_only_input_through_the_gateway(monkeypatch):
    ctx = context()
    ctx.options.update(prompt="Summarize shipment delays", group_ids=[],
                       files=[{"name": "delays.txt", "text": "AWB 12345678 delayed"}])
    gateway = SimpleNamespace(complete_text=AsyncMock(return_value="One delayed shipment."),
                              provider=SimpleNamespace(model="test-model"))
    ctx.services["ai"] = gateway
    monkeypatch.setattr(quick, "messages_for_run", AsyncMock(return_value=[]))
    save = AsyncMock()
    monkeypatch.setattr(quick, "save_result", save)
    asyncio.run(quick.generate(ctx))
    request = gateway.complete_text.call_args.args[2]
    assert "delays.txt" in request.text
    assert "12345678" in request.keep_values
    assert save.call_args.args[1]["report"] == "One delayed shipment."
    assert "You are an escalation analyst" in request.system_prompt


def test_quick_api_enqueues_full_request_instead_of_scaffold_fields(monkeypatch):
    from app.modules.quick_report import api
    from app.modules.quick_report.schemas import QuickRunRequest
    from app.core.tenancy import Principal

    job_id = uuid4()
    enqueue = AsyncMock(return_value=({"id": job_id, "status": "queued"}, True))
    monkeypatch.setattr(api, "enqueue", enqueue)
    monkeypatch.setattr(api, "require_groups", AsyncMock())
    body = QuickRunRequest(prompt="Summarize shipment delays", requestKey="click-1",
                           files=[{"name": "delays.txt", "data": base64.b64encode(b"AWB 12345678 delayed").decode()}])
    principal = Principal(tenant_id=uuid4(), role="analyst", scopes=frozenset({"reports:write"}), user_id=uuid4())
    result = asyncio.run(api.start_run(body, principal, object()))
    options = enqueue.call_args.kwargs["options"]
    assert result.job_id == job_id
    assert options["files"] == [{"name": "delays.txt", "text": "AWB 12345678 delayed"}]
    assert options["prompt"] == body.prompt
    assert str(principal.user_id) in enqueue.call_args.kwargs["idempotency_key"]
