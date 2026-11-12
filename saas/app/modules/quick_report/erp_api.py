"""Quick reports: a free-form prompt over selected groups, attached files and previous reports."""

from __future__ import annotations

import base64
import binascii
import io
import json
import re
import uuid
import zipfile
from datetime import datetime
from typing import Literal
from xml.etree import ElementTree

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field

from app.core.erp.dependencies import runtime, user
from app.core.erp.schemas import Input
from app.core.analysis.reports import prompt, transcript
from app.core.errors import EscalationError
from app.shared.exports.quick import quick_workbook
from app.shared.documents import export
from app.shared.ist import IST, resolve_window
from app.modules.quick_report import visual

router = APIRouter(dependencies=[Depends(user)], tags=["Escalation quick reports"])

MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_FILE_CHARS = 60_000  # Per file, after extraction; keeps prompts inside the model context.
MAX_TRANSCRIPT_CHARS = 400_000
TEXT_TYPES = (".txt", ".csv", ".md", ".json", ".log", ".tsv")
SUPPORTED = TEXT_TYPES + (".xlsx", ".docx")


class QuickFile(Input):
    name: str = Field(min_length=1, max_length=200)
    data: str = Field(min_length=1, max_length=14_000_000)  # base64 of at most 10 MB


class QuickReport(Input):
    prompt: str = Field(min_length=3, max_length=4000)
    groupIds: list[str] = Field(default_factory=list, max_length=50)
    hours: float | None = Field(default=None, gt=0, le=8760)
    fromDate: str | None = None
    toDate: str | None = None
    contextReportIds: list[int] = Field(default_factory=list, max_length=5)
    outputFormat: Literal["web", "web_excel", "word", "detailed"] = "web"
    voice: bool = False
    files: list[QuickFile] = Field(default_factory=list, max_length=5)
    requestKey: str | None = Field(default=None, max_length=64)


def extract(file: QuickFile) -> str:
    name = file.name.lower()
    if not name.endswith(SUPPORTED):
        raise EscalationError(400, f"{file.name}: unsupported file type. Use TXT, CSV, Excel (.xlsx) or Word (.docx).")
    try:
        raw = base64.b64decode(file.data, validate=True)
    except (binascii.Error, ValueError):
        raise EscalationError(400, f"{file.name}: file data is not valid base64.")
    if len(raw) > MAX_FILE_BYTES:
        raise EscalationError(400, f"{file.name}: file is larger than 10 MB.")
    try:
        if name.endswith(TEXT_TYPES):
            text = raw.decode("utf-8-sig", errors="replace")
        elif name.endswith(".xlsx"):
            from openpyxl import load_workbook

            book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            lines = []
            for sheet in book.worksheets:
                lines.append(f"## Sheet: {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    if any(cell is not None for cell in row):
                        lines.append(" | ".join("" if cell is None else str(cell) for cell in row))
            text = "\n".join(lines)
        else:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                root = ElementTree.fromstring(archive.read("word/document.xml"))
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            text = "\n".join(
                "".join(node.text or "" for node in para.iter(ns + "t")) for para in root.iter(ns + "p")
            )
    except EscalationError:
        raise
    except Exception:
        raise EscalationError(400, f"{file.name}: the file could not be read.")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise EscalationError(400, f"{file.name}: no readable text found.")
    return text[:MAX_FILE_CHARS] + ("\n...(file truncated)..." if len(text) > MAX_FILE_CHARS else "")


def collect(r, config: dict, now: int | None = None) -> tuple[dict, dict, list[dict], str]:
    """The run's window, covered groups {id: name}, their messages and the transcript text.

    `now` is the time the run was made, so a later re-read covers the same rolling window.
    """
    window = resolve_window(config, now)
    query = {**window, "inclusive": True}
    if config.get("allGroups"):
        # Nothing picked: cover every group with capture on that has messages in the period.
        capturing = {g["group_id"]: g["group_name"] for g in r.groups.list() if g["is_active"]}
        messages = [m for m in r.groups.messages(None, query) if m["group_id"] in capturing]
        active = {m["group_id"] for m in messages}
        names = {group_id: name for group_id, name in capturing.items() if group_id in active}
    else:
        names = {group_id: r.groups.get(group_id)["group_name"] for group_id in config["groupIds"]}
        messages = r.groups.messages(None, query, config["groupIds"]) if names else []
    sections = []
    for group_id, name in names.items():
        rows = [m for m in messages if m["group_id"] == group_id]
        sections.append(f"### Group: {name} ({len(rows)} messages)\n" + (transcript(rows) if rows else "(no messages in period)"))
    chats = "\n\n".join(sections)
    if len(chats) > MAX_TRANSCRIPT_CHARS:
        chats = "...(earlier messages trimmed)...\n" + chats[-MAX_TRANSCRIPT_CHARS:]
    return window, names, messages, chats


# The metrics object the prompt asks for, however the model wrapped it: fenced, ```-only or bare.
LOOSE_METRICS = re.compile(r'^\s*(?:```(?:json)?\s*)?(\{[^{}]*"(?:escalations|pending|resolved)"[^{}]*\})\s*(?:```)?\s*', re.S)


def canonical(text: str | None) -> str | None:
    """Rewrites a leading metrics object to a ```json fence, the one form the web page, Excel and Word expect."""
    match = LOOSE_METRICS.match(text or "")
    if not match:
        return text
    try:
        json.loads(match.group(1))
    except ValueError:
        return text
    return "```json\n" + match.group(1).strip() + "\n```\n\n" + text[match.end():]


def period_label(label: str | None) -> str | None:
    """"last 24.0h" -> "Last 24 hours"; "last 168h" -> "Last 7 days". Other labels are kept."""
    match = re.fullmatch(r"last (\d+(?:\.\d+)?)h", label or "")
    if not match:
        return label
    hours = float(match.group(1))
    if hours >= 48 and hours % 24 == 0:
        return f"Last {int(hours // 24)} days"
    return f"Last {hours:g} hour{'' if hours == 1 else 's'}"


def generate(r, config: dict) -> dict | None:
    window, names, messages, chats = collect(r, config)
    if not messages and not config["files"]:
        return None
    user_text = f"Operator request:\n\"\"\"\n{config['prompt']}\n\"\"\"\n\nPeriod: {period_label(window['label'])} ({visual.clock(window['from'])} to {visual.clock(window['to'])} IST)\n"
    if config["outputFormat"] == "detailed":
        user_text += "Depth: detailed analysis. Cover every distinct issue with evidence.\n"
    for report_id in config["contextReportIds"]:
        previous = r.reports.get(report_id)
        user_text += f"\nPrevious report ({previous['window_label']}, {previous.get('group_name') or ''}):\n{previous['report'][:20000]}\n"
    for file in config["files"]:
        user_text += f"\nAttached file: {file['name']}\n\"\"\"\n{file['text']}\n\"\"\"\n"
    if names:
        user_text += f"\nGroup transcripts:\n\"\"\"\n{chats}\n\"\"\""
    system, _ = prompt("quick-report.md")
    text = r.provider.generate(system, user_text, dict(scope="quick", group_id="__quick__", group_name="Quick report"))
    return dict(report=canonical(text), messageCount=len(messages), groupCount=len(names), windowLabel=period_label(window["label"]))


def start(r, config: dict) -> dict:
    job, created = r.start("quick", "quick:" + config["runKey"], config, lambda _: generate(r, config))
    return dict(id=job["id"], reused=not created)


def public(job: dict, full: bool = False) -> dict:
    request, result = job["request"], job["result"] or {}
    row = dict(
        id=job["id"],
        status=job["status"],
        createdAt=job["created_at"],
        updatedAt=job["updated_at"],
        prompt=request["prompt"] if full else request["prompt"][:200],
        inputs=request["inputs"],
        groupIds=request["groupIds"],
        groupNames=request["groupNames"],
        allGroups=bool(request.get("allGroups")),
        fileNames=[f["name"] for f in request["files"]],
        outputFormat=request["outputFormat"],
        windowLabel=period_label(result.get("windowLabel")),  # Older runs saved "last 24.0h".
        messageCount=result.get("messageCount"),
        groupCount=result.get("groupCount"),
        error=job["error"],
    )
    if full:
        row["report"] = canonical(result.get("report"))  # Older runs may hold a bare metrics object.
    return row


def owned(r, job_id: int, owner) -> dict:
    job = r.jobs.get(job_id, "quick")
    if job["request"].get("owner") != owner.id:
        raise EscalationError(404, "Run not found")
    return job


@router.post("/quick-reports", status_code=202)
def create(body: QuickReport, owner=Depends(user), r=Depends(runtime)) -> dict:
    all_groups = not body.groupIds and not body.files
    if (body.fromDate or body.toDate) and body.hours:
        raise EscalationError(400, "Choose either a rolling period or custom dates.")
    groups = [r.groups.get(group_id) for group_id in dict.fromkeys(body.groupIds)]
    for report_id in body.contextReportIds:
        r.reports.get(report_id)
    files = [dict(name=f.name, text=extract(f)) for f in body.files]
    config = dict(
        owner=owner.id,
        prompt=body.prompt,
        groupIds=[g["group_id"] for g in groups],
        groupNames=[g["group_name"] for g in groups],
        allGroups=all_groups,
        hours=body.hours,
        fromDate=body.fromDate,
        toDate=body.toDate,
        contextReportIds=body.contextReportIds,
        outputFormat=body.outputFormat,
        files=files,
        inputs=[k for k, used in (("prompt", True), ("groups", groups or all_groups), ("files", files), ("voice", body.voice)) if used],
        requestKey=body.requestKey,
        runKey=body.requestKey or uuid.uuid4().hex,
    )
    resolve_window(config)  # Reject invalid dates before a job is claimed.
    return start(r, config)


@router.get("/quick-reports")
def history(
    limit: int = Query(10, ge=1, le=50), offset: int = Query(0, ge=0), owner=Depends(user), r=Depends(runtime)
) -> dict:
    rows = [j for j in r.jobs.list("quick") if j["request"].get("owner") == owner.id]
    return dict(runs=[public(j) for j in rows[offset : offset + limit]], total=len(rows), limit=limit, offset=offset)


@router.get("/quick-reports/{job_id}")
def detail(job_id: int, owner=Depends(user), r=Depends(runtime)) -> dict:
    return {"run": public(owned(r, job_id, owner), full=True)}


@router.post("/quick-reports/{job_id}/retry", status_code=202)
def retry(job_id: int, owner=Depends(user), r=Depends(runtime)) -> dict:
    job = owned(r, job_id, owner)
    if job["status"] == "running":
        raise EscalationError(409, "This run is still processing.")
    return start(r, {**job["request"], "requestKey": None, "runKey": uuid.uuid4().hex})


METRICS_BLOCK = r"^\s*```json\s*\{[^`]*\}\s*```\s*"


def visualize(r, source: dict) -> dict:
    """Structured data for the visual report page, consistent with the run's written report."""
    request, result = source["request"], source["result"] or {}
    window, names, _, chats = collect(r, request, now=source["created_at"])
    files = request.get("files", [])
    stamp = lambda ts: datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    user_text = (
        f"Operator request:\n\"\"\"\n{request['prompt']}\n\"\"\"\n\n"
        f"Period: {stamp(window['from'])} to {stamp(window['to'])} IST\n\n"
        f"Written report the operator already has:\n\"\"\"\n{re.sub(METRICS_BLOCK, '', canonical(result.get('report')) or '', count=1)}\n\"\"\"\n"
    )
    for file in files:
        user_text += f"\nAttached file: {file['name']}\n\"\"\"\n{file['text']}\n\"\"\"\n"
    if names:
        user_text += f"\nGroup transcripts:\n\"\"\"\n{chats}\n\"\"\""
    system, _ = prompt("quick-visual.md")
    raw = r.provider.generate(system, user_text, dict(scope="quick", group_id="__quick__", group_name="Quick report"))

    group_names = list(names.values())
    if request.get("allGroups"):
        group = f"All groups ({len(group_names)})"
    elif group_names:
        group = ", ".join(group_names) if len(group_names) <= 2 else f"{group_names[0]} + {len(group_names) - 1} more groups"
    else:
        group = "Attached files"
    meta = dict(
        group=group,
        periodLabel=f"{visual.clock(window['from'])} – {visual.clock(window['to'])} IST",
        source=" and ".join(s for s, used in (("Group transcripts", group_names), ("Attached files", files)) if used) or "Quick report",
        attachments=", ".join(f["name"] for f in files) or "None",
    )
    try:
        return visual.normalize(visual.parse(raw), meta)
    except ValueError as error:
        raise EscalationError(502, f"The visual report could not be built: {error}")


def visual_state(job: dict) -> dict:
    done = job["status"] == "complete"
    return dict(id=job["id"], status=job["status"], error=job["error"], visual=(job["result"] or {}).get("visual") if done else None)


def latest_visual(r, run_id: int) -> dict | None:
    jobs = r.jobs.list("quick-visual", f"quick-visual:{run_id}")
    return jobs[0] if jobs else None


@router.post("/quick-reports/{job_id}/visual", status_code=202)
def start_visual(job_id: int, force: bool = Query(False), owner=Depends(user), r=Depends(runtime)) -> dict:
    """Builds (once) the visual report for a finished run; later calls return the saved one."""
    source = owned(r, job_id, owner)
    if source["status"] != "complete" or not (source["result"] or {}).get("report"):
        raise EscalationError(409, "Only completed reports can be shown as a visual report.")
    current = latest_visual(r, job_id)
    if current and (current["status"] == "running" or (current["status"] == "complete" and not force)):
        return visual_state(current)
    job, _ = r.start(
        "quick-visual", f"quick-visual:{job_id}", dict(owner=owner.id, runId=job_id), lambda _: dict(visual=visualize(r, source))
    )
    return visual_state(job)


@router.get("/quick-reports/{job_id}/visual")
def get_visual(job_id: int, owner=Depends(user), r=Depends(runtime)) -> dict:
    owned(r, job_id, owner)
    current = latest_visual(r, job_id)
    if not current:
        raise EscalationError(404, "This report has no visual version yet.")
    return visual_state(current)


@router.get("/quick-reports/{job_id}/download")
def download(
    job_id: int,
    format: Literal["doc", "md", "csv", "xlsx"] = "doc",
    owner=Depends(user),
    r=Depends(runtime),
) -> Response:
    job = owned(r, job_id, owner)
    text = canonical((job["result"] or {}).get("report"))
    if not text:
        raise EscalationError(404, "This run has no report to download.")
    if format == "xlsx":
        result = {**job["result"], "report": text, "windowLabel": period_label(job["result"].get("windowLabel"))}
        content = quick_workbook({**job, "result": result})
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        # The leading JSON metrics block is for the web tiles and Excel, not for documents.
        content, media = export(re.sub(METRICS_BLOCK, "", text, count=1), format)
    return Response(
        content,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="quick-report-{job_id}.{format}"'},
    )
