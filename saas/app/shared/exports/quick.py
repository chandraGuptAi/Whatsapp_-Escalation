"""Styled Excel workbook for a quick report: a readable summary sheet plus one sheet per table."""

from __future__ import annotations

import io
import json
import math
import re
from datetime import datetime

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.shared.ist import IST
from app.shared.logistics.workbook import safe

BRAND = "FF087F6A"
BRAND_LIGHT = "FFE6F4F1"
ZEBRA = "FFF7FAFC"
LINE = Side(style="thin", color="FFD9E2EC")
BOX = Border(left=LINE, right=LINE, top=LINE, bottom=LINE)
WRAP = Alignment(wrap_text=True, vertical="top")
TEXT_WIDTH = 110  # Column B on the summary sheet.
METRICS = (("escalations", "Issues raised"), ("pending", "Pending"), ("resolved", "Resolved"), ("groups", "Groups with issues"))
TONES = (  # (pattern, fill, font) for status and priority cells; same colours as the web report.
    (r"(resolved|closed|delivered|done|completed|low)\b", "FFE3F6EC", "FF18794E"),
    (r"(escalated|urgent|failed|critical|high|rto)\b", "FFFDE8E8", "FFC22727"),
    (r"(in progress|processing|medium)\b", "FFE6F0FF", "FF1F5FBF"),
    (r"(pending|open|no update|no confirmed|awaiting|not resolved|unresolved)\b", "FFFFF4DC", "FFA35C00"),
)


def tone(value: str):
    text = str(value).strip().lower()
    return next(((fill, font) for pattern, fill, font in TONES if re.match(pattern, text)), None)


def group_names(text: str) -> str:
    """Master-report group tokens {{G:<id>|<name>}} shown as their name (before any '|' split)."""
    return re.sub(r"\{\{G:[^|{}]*\|([^{}]*)\}\}", r"\1", text)


def plain(text: str) -> str:
    """Markdown inline markup removed."""
    text = group_names(text)
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"\1", text)
    return text.replace("`", "").strip()


def cells(line: str) -> list[str]:
    row = group_names(line).strip().replace("\\|", "\0").strip("|").split("|")
    return [plain(c.replace("\0", "|")) for c in row]


def is_rule(line: str) -> bool:
    row = cells(line)
    return len(row) > 1 and all(re.fullmatch(r":?-{3,}:?", c.replace(" ", "")) for c in row)


def blocks(text: str) -> list[tuple]:
    """('heading', level, text) | ('bullet', text) | ('para', text) | ('table', title, rows)."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    out, i, heading = [], 0, ""
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("```"):
            code = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1
            try:
                value = json.loads("\n".join(code))
            except ValueError:
                value = None
            if isinstance(value, dict):
                out.append(("metrics", value))
            else:
                out.extend(("para", plain(c)) for c in code if c.strip())
            continue
        if not line or re.fullmatch(r"([-*_])\1{2,}", line):
            i += 1
            continue
        if i + 1 < len(lines) and is_rule(lines[i + 1]):
            rows = [cells(line)]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append(cells(lines[i]))
                i += 1
            out.append(("table", heading, rows))
            continue
        match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if match:
            heading = plain(match.group(2))
            out.append(("heading", len(match.group(1)), heading))
        elif re.match(r"^[-*+]\s+", line):
            out.append(("bullet", "•  " + plain(re.sub(r"^[-*+]\s+", "", line))))
        elif re.match(r"^\d+[.)]\s+", line):
            out.append(("bullet", plain(line)))
        else:
            out.append(("para", plain(line)))
        i += 1
    return out


def height(text: str, width: int) -> float:
    per_line = max(10, int(width * 1.15))
    lines = sum(max(1, math.ceil(len(part) / per_line)) for part in str(text).split("\n"))
    return max(18, lines * 15 + 4)


def sheet_title(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\]", "", name).strip()[:28] or "Table"
    title, n = base, 2
    while title.lower() in used:
        title = f"{base[:25]} ({n})"
        n += 1
    used.add(title.lower())
    return title


def table_sheet(book: Workbook, title: str, heading: str, rows: list[list[str]]) -> None:
    sheet = book.create_sheet(title)
    columns = max(len(r) for r in rows)
    sheet.sheet_view.showGridLines = False
    sheet.cell(1, 1, heading or title).font = Font(size=13, bold=True, color=BRAND)
    widths = [10] * columns
    badge = [bool(re.fullmatch(r"(current\s+)?(status|priority)", h.strip(), re.I)) for h in rows[0]] + [False] * columns
    for r, row in enumerate(rows):
        for c in range(columns):
            value = row[c] if c < len(row) else ""
            cell = sheet.cell(r + 3, c + 1, safe(value))
            cell.border = BOX
            cell.alignment = WRAP
            widths[c] = max(widths[c], min(60, len(str(value)) + 3))
            if r == 0:
                cell.font = Font(bold=True, color="FFFFFFFF")
                cell.fill = PatternFill("solid", fgColor=BRAND)
                cell.alignment = Alignment(wrap_text=True, vertical="center")
            elif badge[c] and tone(value):
                fill, font = tone(value)
                cell.fill = PatternFill("solid", fgColor=fill)
                cell.font = Font(bold=True, color=font)
            elif r % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=ZEBRA)
    for c, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(c)].width = width
    sheet.row_dimensions[3].height = 24
    for r, row in enumerate(rows[1:], 4):
        sheet.row_dimensions[r].height = max(height(v, widths[c]) for c, v in enumerate(row[:columns])) if row else 18
    sheet.freeze_panes = "A4"
    sheet.auto_filter.ref = f"A3:{get_column_letter(columns)}{len(rows) + 2}"


def quick_workbook(job: dict, title: str = "Bigship Quick Report") -> bytes:
    request, result = job["request"], job["result"] or {}
    report = result.get("report") or ""
    book = Workbook()
    book.properties.title = title
    book.properties.creator = "Bigship Escalation Analyst"
    sheet = book.active
    sheet.title = "Report"
    sheet.sheet_view.showGridLines = False
    sheet.column_dimensions["A"].width = 22
    sheet.column_dimensions["B"].width = TEXT_WIDTH

    sheet.merge_cells("A1:B1")
    banner = sheet.cell(1, 1, title)
    banner.font = Font(size=16, bold=True, color="FFFFFFFF")
    banner.fill = PatternFill("solid", fgColor=BRAND)
    banner.alignment = Alignment(vertical="center", indent=1)
    sheet.row_dimensions[1].height = 32

    created = datetime.fromtimestamp(job["created_at"], IST).strftime("%d %b %Y, %I:%M %p IST")
    groups = request.get("groupNames") or []
    if request.get("allGroups"):
        group_text = f"All groups with messages ({result.get('groupCount', 0)})"
    else:
        group_text = ", ".join(groups) or "None"
    details = [
        ("Request", request.get("prompt", "")),
        ("Period", result.get("windowLabel") or "-"),
        ("Groups", group_text),
        ("Messages analysed", result.get("messageCount") if result.get("messageCount") is not None else "-"),
        ("Attached files", ", ".join(f["name"] for f in request.get("files", [])) or "None"),
        ("Generated", created),
    ]
    parsed = blocks(report)
    metrics = next((b[1] for b in parsed if b[0] == "metrics"), {})
    details += [(label, metrics[key]) for key, label in METRICS if isinstance(metrics.get(key), int)]
    row = 3
    for label, value in details:
        a, b = sheet.cell(row, 1, label), sheet.cell(row, 2, safe(value))
        a.font = Font(bold=True, color="FF334155")
        a.fill = b.fill = PatternFill("solid", fgColor=BRAND_LIGHT)
        a.border = b.border = BOX
        a.alignment, b.alignment = Alignment(vertical="top", indent=1), Alignment(wrap_text=True, vertical="top", horizontal="left")
        sheet.row_dimensions[row].height = height(value, TEXT_WIDTH)
        row += 1

    row += 1
    used, table_links = {"report"}, []
    for block in parsed:
        kind = block[0]
        if kind == "metrics":
            continue
        if kind == "table":
            title = sheet_title(block[1] or f"Table {len(table_links) + 1}", used)
            table_sheet(book, title, block[1], block[2])
            count = len(block[2]) - 1
            link = sheet.cell(row, 2, f"Table: {block[1] or title} ({count} row{'' if count == 1 else 's'}) - see sheet \"{title}\"")
            link.hyperlink = f"#'{title}'!A1"
            link.font = Font(color="FF0563C1", underline="single")
            table_links.append(title)
            row += 1
            continue
        text = block[-1]
        if kind == "heading":
            row += 1  # Breathing space above each section.
            cell = sheet.cell(row, 2, safe(text))
            cell.font = Font(size=13 if block[1] <= 2 else 12, bold=True, color=BRAND)
            cell.border = Border(bottom=Side(style="medium", color=BRAND))
            sheet.row_dimensions[row].height = 22
        else:
            cell = sheet.cell(row, 2, safe(text))
            cell.alignment = Alignment(wrap_text=True, vertical="top", indent=1 if kind == "bullet" else 0)
            sheet.row_dimensions[row].height = height(cell.value, TEXT_WIDTH)
        row += 1
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
