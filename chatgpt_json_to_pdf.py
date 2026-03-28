#!/usr/bin/env python3
"""
chatgpt_json_to_pdf.py

Converts ChatGPT exported JSON conversation files to clean, readable PDFs
suitable for legal counsel review.

Usage:
    python chatgpt_json_to_pdf.py input.json [output.pdf]
    python chatgpt_json_to_pdf.py /path/to/folder/   # batch convert all .json files

If output is omitted, the PDF is written alongside the input with the same base name.
If a folder is given, all .json files in that folder are converted.

Role labels (configurable via ROLE_LABELS dict):
    "user"      -> "User"
    "assistant"  -> "ChatGPT"
"""

import json
import sys
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.colors import HexColor
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, HRFlowable, KeepTogether
)
from reportlab.lib.fonts import addMapping
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
ROLE_LABELS = {
    "user": "User",
    "assistant": "ChatGPT",
}

PAGE_MARGIN = 0.75 * inch

# Colors
COLOR_HEADER_TEXT = HexColor("#333333")
COLOR_ROLE_USER = HexColor("#1a5276")
COLOR_ROLE_ASSISTANT = HexColor("#6c3483")
COLOR_BODY = HexColor("#222222")
COLOR_META = HexColor("#666666")
COLOR_RULE = HexColor("#cccccc")
COLOR_URL = HexColor("#2471a3")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _register_fonts():
    """Try to register DejaVu fonts for better Unicode support; fall back to Helvetica."""
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    if all(os.path.exists(c) for c in candidates):
        pdfmetrics.registerFont(TTFont("DejaVu", candidates[0]))
        pdfmetrics.registerFont(TTFont("DejaVu-Bold", candidates[1]))
        addMapping("DejaVu", 0, 0, "DejaVu")
        addMapping("DejaVu", 1, 0, "DejaVu-Bold")
        return "DejaVu"
    return "Helvetica"


def _escape_xml(text: str) -> str:
    """Escape text for ReportLab Paragraph XML, preserving intentional line breaks."""
    text = text.replace("&", "&amp;")
    text = text.replace("<", "&lt;")
    text = text.replace(">", "&gt;")
    text = text.replace('"', "&quot;")
    text = text.replace("'", "&apos;")
    return text


def _format_timestamp(raw) -> str:
    """Convert a Unix epoch float or ISO string to Pacific time (DST-aware)."""
    if raw is None:
        return ""
    try:
        from zoneinfo import ZoneInfo
        pacific = ZoneInfo("America/Los_Angeles")
        if isinstance(raw, (int, float)):
            dt = datetime.fromtimestamp(raw, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(raw))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        dt_pac = dt.astimezone(pacific)
        tz_abbr = dt_pac.strftime("%Z")  # PST or PDT
        return dt_pac.strftime(f"%Y-%m-%d %H:%M:%S {tz_abbr}")
    except Exception:
        return str(raw)


def _text_to_paragraphs(text: str, style) -> list:
    """
    Split message text into ReportLab Paragraph objects.
    Handles markdown-style headers, code blocks, and regular paragraphs.
    """
    if not text.strip():
        return []

    elements = []
    lines = text.split("\n")
    i = 0
    buffer = []

    def flush_buffer():
        if buffer:
            raw = "\n".join(buffer).strip()
            if raw:
                # Convert newlines within a paragraph to <br/>
                escaped = _escape_xml(raw)
                escaped = escaped.replace("\n", "<br/>")
                elements.append(Paragraph(escaped, style))
            buffer.clear()

    while i < len(lines):
        line = lines[i]

        # Code block (``` fenced)
        if line.strip().startswith("```"):
            flush_buffer()
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if code_lines:
                code_text = _escape_xml("\n".join(code_lines))
                code_text = code_text.replace("\n", "<br/>")
                code_text = code_text.replace(" ", "&nbsp;")
                code_style = ParagraphStyle(
                    "Code",
                    parent=style,
                    fontName="Courier",
                    fontSize=8,
                    leading=10,
                    backColor=HexColor("#f4f4f4"),
                    leftIndent=12,
                    rightIndent=12,
                    spaceBefore=4,
                    spaceAfter=4,
                )
                elements.append(Paragraph(code_text, code_style))
            i += 1
            continue

        # Markdown headers (# ## ###)
        header_match = re.match(r'^(#{1,3})\s+(.*)', line)
        if header_match:
            flush_buffer()
            level = len(header_match.group(1))
            header_text = _escape_xml(header_match.group(2))
            size = {1: 12, 2: 11, 3: 10}.get(level, 10)
            h_style = ParagraphStyle(
                f"H{level}",
                parent=style,
                fontSize=size,
                leading=size + 3,
                spaceBefore=8,
                spaceAfter=2,
                fontName=style.fontName.replace("DejaVu", "DejaVu-Bold").replace("Helvetica", "Helvetica-Bold"),
            )
            elements.append(Paragraph(f"<b>{header_text}</b>", h_style))
            i += 1
            continue

        # Blank line = paragraph break
        if not line.strip():
            flush_buffer()
            elements.append(Spacer(1, 4))
            i += 1
            continue

        buffer.append(line)
        i += 1

    flush_buffer()
    return elements


# ---------------------------------------------------------------------------
# Main conversion
# ---------------------------------------------------------------------------

def convert_json_to_pdf(json_path: str, pdf_path: str = None):
    """Convert a single ChatGPT JSON export to a formatted PDF."""

    json_path = Path(json_path)
    if pdf_path is None:
        pdf_path = json_path.with_suffix(".pdf")
    else:
        pdf_path = Path(pdf_path)

    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    base_font = _register_fonts()
    bold_font = f"{base_font}-Bold" if base_font == "DejaVu" else "Helvetica-Bold"

    # Filter to non-empty messages only
    messages = [m for m in data.get("messages", []) if m.get("text", "").strip()]

    # Reindex messages sequentially (matching the example PDF behavior)
    for seq, msg in enumerate(messages):
        msg["_seq"] = seq

    # ----- Styles -----
    style_title = ParagraphStyle(
        "Title", fontName=bold_font, fontSize=16, leading=20,
        textColor=COLOR_HEADER_TEXT, spaceAfter=4,
    )
    style_meta = ParagraphStyle(
        "Meta", fontName=base_font, fontSize=9, leading=12,
        textColor=COLOR_META, spaceAfter=2,
    )
    style_url = ParagraphStyle(
        "URL", fontName=base_font, fontSize=8, leading=11,
        textColor=COLOR_URL, spaceAfter=10,
    )
    style_role_user = ParagraphStyle(
        "RoleUser", fontName=bold_font, fontSize=10, leading=13,
        textColor=COLOR_ROLE_USER, spaceBefore=10, spaceAfter=2,
    )
    style_role_assistant = ParagraphStyle(
        "RoleAssistant", fontName=bold_font, fontSize=10, leading=13,
        textColor=COLOR_ROLE_ASSISTANT, spaceBefore=10, spaceAfter=2,
    )
    style_body = ParagraphStyle(
        "Body", fontName=base_font, fontSize=9, leading=12,
        textColor=COLOR_BODY, alignment=TA_LEFT,
    )

    # ----- Build story -----
    story = []

    # Header block
    story.append(Paragraph("Chat history", style_title))

    chat_date = _format_timestamp(data.get("create_time"))
    if chat_date:
        story.append(Paragraph(f"Chat date: {chat_date}", style_meta))

    export_time = _format_timestamp(data.get("scraped_at_utc") or data.get("update_time"))
    story.append(Paragraph(f"Exported: {export_time}", style_meta))

    source_file = json_path.name
    story.append(Paragraph(
        f"Messages: {len(messages)} | Source file: {_escape_xml(source_file)}",
        style_meta,
    ))

    url = data.get("url", "")
    if url:
        story.append(Paragraph(_escape_xml(url), style_url))

    story.append(HRFlowable(
        width="100%", thickness=0.5, color=COLOR_RULE,
        spaceBefore=4, spaceAfter=8,
    ))

    # Messages
    for msg in messages:
        role = msg.get("role", "unknown")
        label = ROLE_LABELS.get(role, role.upper())
        seq = msg["_seq"]

        role_style = style_role_user if role == "user" else style_role_assistant
        msg_time = _format_timestamp(msg.get("create_time"))
        if msg_time:
            role_line = f"{_escape_xml(label)} [msg {seq}] <font color='#666666' size='8'>{msg_time}</font>"
        else:
            role_line = f"{_escape_xml(label)} [msg {seq}]"

        msg_elements = [Paragraph(role_line, role_style)]
        msg_elements.extend(_text_to_paragraphs(msg["text"], style_body))

        story.append(KeepTogether(msg_elements[:3]))  # keep label + first content together
        if len(msg_elements) > 3:
            for el in msg_elements[3:]:
                story.append(el)

        story.append(Spacer(1, 6))

    # ----- Build PDF -----
    doc = SimpleDocTemplate(
        str(pdf_path),
        pagesize=letter,
        leftMargin=PAGE_MARGIN,
        rightMargin=PAGE_MARGIN,
        topMargin=PAGE_MARGIN,
        bottomMargin=PAGE_MARGIN,
        title=data.get("title", "Chat History"),
        author="chatgpt-forensic-exporter",
    )
    doc.build(story)
    print(f"  [OK] {pdf_path}")
    return str(pdf_path)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 2:
        print("Usage: python chatgpt_json_to_pdf.py <input.json|folder> [output.pdf]")
        sys.exit(1)

    target = Path(sys.argv[1])

    if target.is_dir():
        json_files = sorted(target.glob("*.json"))
        if not json_files:
            print(f"No .json files found in {target}")
            sys.exit(1)
        print(f"Converting {len(json_files)} JSON files in {target} ...")
        for jf in json_files:
            try:
                convert_json_to_pdf(str(jf))
            except Exception as e:
                print(f"  [FAIL] {jf.name}: {e}")
    else:
        output = sys.argv[2] if len(sys.argv) > 2 else None
        convert_json_to_pdf(str(target), output)


if __name__ == "__main__":
    main()
