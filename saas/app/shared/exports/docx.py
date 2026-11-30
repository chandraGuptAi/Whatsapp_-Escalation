"""Markdown report -> real Word .docx, written directly as Office Open XML (no extra dependency).

Supports what the AI reports use: headings, paragraphs, bullet and numbered lines, and tables
(header row shaded, every cell bordered). Inline Markdown is reduced to plain text by the same
parser the Excel export uses, so both files read the same.
"""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from app.shared.exports.quick import blocks

BRAND = "087F6A"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
# XML 1.0 forbids most control characters; WhatsApp text sometimes carries them.
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
</Types>"""

ROOT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
</Relationships>"""

DOCUMENT_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
</Relationships>"""


def _style(style_id: str, name: str, size: int, *, bold: bool = False, color: str | None = None,
           before: int = 0, after: int = 120, outline: int | None = None) -> str:
    run = f'<w:sz w:val="{size}"/>' + ("<w:b/>" if bold else "") + (f'<w:color w:val="{color}"/>' if color else "")
    level = f'<w:outlineLvl w:val="{outline}"/>' if outline is not None else ""
    return (f'<w:style w:type="paragraph" w:styleId="{style_id}"><w:name w:val="{name}"/>'
            f'<w:basedOn w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="{before}" '
            f'w:after="{after}"/>{level}</w:pPr><w:rPr>{run}</w:rPr></w:style>')


STYLES = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:styles xmlns:w="{W_NS}">'
          '<w:docDefaults><w:rPrDefault><w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:cs="Mangal" '
          'w:eastAsia="Calibri"/><w:sz w:val="21"/><w:szCs w:val="21"/><w:lang w:val="en-IN"/></w:rPr>'
          '</w:rPrDefault><w:pPrDefault><w:pPr><w:spacing w:after="100" w:line="276" w:lineRule="auto"/>'
          '</w:pPr></w:pPrDefault></w:docDefaults>'
          '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:qFormat/></w:style>'
          + _style("Title", "Title", 40, bold=True, color=BRAND, after=60)
          + _style("Subtitle", "Subtitle", 20, color="64748B", after=240)
          + _style("Heading1", "heading 1", 30, bold=True, color=BRAND, before=280, outline=0)
          + _style("Heading2", "heading 2", 26, bold=True, color=BRAND, before=240, outline=1)
          + _style("Heading3", "heading 3", 23, bold=True, color="334155", before=200, outline=2)
          + '</w:styles>')


def _text(value) -> str:
    return escape(_INVALID_XML.sub("", str(value)))


def _paragraph(text: str, style: str | None = None, *, indent: int = 0, bold: bool = False,
               color: str | None = None) -> str:
    props = (f'<w:pStyle w:val="{style}"/>' if style else "") + (f'<w:ind w:left="{indent}" w:hanging="220"/>'
                                                                  if indent else "")
    run_props = ("<w:b/>" if bold else "") + (f'<w:color w:val="{color}"/>' if color else "")
    runs = []
    for i, line in enumerate(str(text).split("\n")):
        if i:
            runs.append("<w:r><w:br/></w:r>")
        runs.append(f'<w:r>{f"<w:rPr>{run_props}</w:rPr>" if run_props else ""}'
                    f'<w:t xml:space="preserve">{_text(line)}</w:t></w:r>')
    return f'<w:p>{f"<w:pPr>{props}</w:pPr>" if props else ""}{"".join(runs)}</w:p>'


def _table(rows: list[list[str]]) -> str:
    columns = max(len(r) for r in rows)
    width = 9600 // columns  # twentieths of a point across an A4 text column
    border = '<w:{0} w:val="single" w:sz="4" w:space="0" w:color="D9E2EC"/>'
    borders = "".join(border.format(side) for side in ("top", "left", "bottom", "right", "insideH", "insideV"))
    grid = f'<w:gridCol w:w="{width}"/>' * columns
    out = [f'<w:tbl><w:tblPr><w:tblW w:w="5000" w:type="pct"/><w:tblBorders>{borders}</w:tblBorders>'
           '<w:tblCellMar><w:left w:w="80" w:type="dxa"/><w:right w:w="80" w:type="dxa"/></w:tblCellMar></w:tblPr>'
           f'<w:tblGrid>{grid}</w:tblGrid>']
    for r, row in enumerate(rows):
        header = r == 0
        cells = []
        for c in range(columns):
            value = row[c] if c < len(row) else ""
            shade = f'<w:shd w:val="clear" w:color="auto" w:fill="{BRAND if header else ("F7FAFC" if r % 2 == 0 else "FFFFFF")}"/>'
            cells.append(f'<w:tc><w:tcPr><w:tcW w:w="{width}" w:type="dxa"/>{shade}</w:tcPr>'
                         + _paragraph(value, bold=header, color="FFFFFF" if header else None) + "</w:tc>")
        repeat = "<w:trPr><w:tblHeader/></w:trPr>" if header else ""
        out.append(f"<w:tr>{repeat}{''.join(cells)}</w:tr>")
    out.append("</w:tbl>")
    return "".join(out) + "<w:p/>"


def markdown_docx(markdown: str, *, title: str, subtitle: str = "") -> bytes:
    body = [_paragraph(title, "Title")]
    if subtitle:
        body.append(_paragraph(subtitle, "Subtitle"))
    for block in blocks(markdown):
        kind = block[0]
        if kind == "heading":
            level, text = block[1], block[2]
            if level == 1 and text.strip().casefold() == title.strip().casefold():
                continue  # the title is already on the page
            body.append(_paragraph(text, f"Heading{min(3, max(1, level))}"))
        elif kind == "table":
            body.append(_table(block[2]))
        elif kind == "bullet":
            body.append(_paragraph(block[1], indent=440))
        elif kind == "para":
            body.append(_paragraph(block[1]))
        elif kind == "metrics":
            body.append(_table([["Metric", "Value"]] + [[str(k), str(v)] for k, v in block[1].items()]))
    section = ('<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" '
               'w:left="1134" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr>')
    document = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="{W_NS}">'
                f'<w:body>{"".join(body)}{section}</w:body></w:document>')
    created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties '
            'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
            f'<dc:title>{_text(title)}</dc:title><dc:creator>Bigship Escalation Analyst</dc:creator>'
            f'<dcterms:created xsi:type="dcterms:W3CDTF">{created}</dcterms:created></cp:coreProperties>')
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", CONTENT_TYPES)
        package.writestr("_rels/.rels", ROOT_RELS)
        package.writestr("word/_rels/document.xml.rels", DOCUMENT_RELS)
        package.writestr("word/document.xml", document)
        package.writestr("word/styles.xml", STYLES)
        package.writestr("docProps/core.xml", core)
    return output.getvalue()
