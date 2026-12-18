"""Render Traza_ERD.md's Mermaid data model into synchronized SVG and PDF.

Uses only Python's standard library so the editable Markdown remains the source
and rendering does not add a project dependency.
"""

from __future__ import annotations

import re
import textwrap
import unicodedata
import xml.etree.ElementTree as ET
from html import escape
from pathlib import Path


HERE = Path(__file__).resolve().parent
SOURCE = HERE / "Traza_ERD.md"
SVG_PATH = HERE / "Traza_ERD.svg"
PDF_PATH = HERE / "Traza_ERD.pdf"
COLORS = {
    "access": ("#dbeafe", "#2563eb"),
    "operator": ("#d1fae5", "#059669"),
    "production": ("#fef3c7", "#d97706"),
    "audit": ("#f3e8ff", "#7c3aed"),
    "finance": ("#ede9fe", "#6d28d9"),
    "notify": ("#ccfbf1", "#0f766e"),
}
GROUPS = {
    "User": "access", "Factory": "access", "Membership": "access", "Role": "access",
    "Permission": "access", "RolePermission": "access", "AuthSession": "access",
    "Operator": "operator", "Terminal": "operator", "OperatorSession": "operator",
    "OperatorAuthThrottle": "operator",
    "BatchTemplate": "production", "Batch": "production", "BatchVariant": "production",
    "Operation": "production", "OperationVariant": "production", "Contribution": "production",
    "OperationNote": "audit", "AuditLog": "audit",
    "CompensationRule": "finance", "CompensationStatement": "finance",
    "CompensationStatementItem": "finance", "CompensationAdjustment": "finance", "Payment": "finance",
    "Notification": "notify",
}


def parse_model(markdown: str) -> tuple[list[dict[str, object]], list[str]]:
    diagram = markdown.split("```mermaid", 1)[1].split("```", 1)[0]
    entities: list[dict[str, object]] = []
    relationships: list[str] = []
    current: dict[str, object] | None = None
    for line in diagram.splitlines():
        stripped = line.strip()
        entity_match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]*)\s*\{", stripped)
        if entity_match:
            current = {"name": entity_match.group(1), "fields": []}
            entities.append(current)
            continue
        if current is not None and stripped == "}":
            current = None
            continue
        if current is not None and stripped:
            field_match = re.fullmatch(
                r'([A-Za-z][A-Za-z0-9_]*(?:\([^)]*\))?(?:\[\])?)\s+'
                r'([A-Za-z][A-Za-z0-9_]*)\s*'
                r'([A-Z, ]*)\s*'
                r'(?:"([^"]*)")?',
                stripped,
            )
            if field_match:
                kind, name, keys, rule = field_match.groups()
                fields = current["fields"]
                assert isinstance(fields, list)
                fields.append((name, kind, keys.strip(), rule or ""))
                continue
        relation_match = re.fullmatch(
            r"([A-Za-z][A-Za-z0-9_]*)\s+(\S+)\s+"
            r"([A-Za-z][A-Za-z0-9_]*)\s*:\s*(.*)",
            stripped,
        )
        if relation_match:
            left, cardinality, right, label = relation_match.groups()
            relationships.append(f"{left} {cardinality} {right}: {label}")
    return entities, relationships


def section_bullets(markdown: str, heading: str) -> list[str]:
    marker = f"## {heading}"
    if marker not in markdown:
        return []
    section = markdown.split(marker, 1)[1].split("\n## ", 1)[0]
    bullets = [line.strip()[2:] for line in section.splitlines() if line.strip().startswith("- ")]
    if bullets:
        return bullets
    paragraph = " ".join(line.strip() for line in section.splitlines() if line.strip())
    return [paragraph] if paragraph else []


def svg_text(x: float, y: float, value: str, css: str = "small", color: str | None = None) -> str:
    fill = f' fill="{color}"' if color else ""
    return f'<text x="{x:.1f}" y="{y:.1f}" class="{css}"{fill}>{escape(value)}</text>'


def generate_svg(markdown: str) -> str:
    entities, relationships = parse_model(markdown)
    if not entities:
        raise ValueError("No Mermaid entities found in Traza_ERD.md")
    unknown = sorted({str(item["name"]) for item in entities}.difference(GROUPS))
    if unknown:
        raise ValueError(f"Add entity group colors for: {', '.join(unknown)}")

    width, columns = 5200, 5
    margin, gap, card_width = 55, 24, 1000
    top = 155
    row_heights: list[int] = []
    for start in range(0, len(entities), columns):
        row = entities[start:start + columns]
        row_heights.append(max(112 + 25 * len(item["fields"]) for item in row))
    rows_top: list[int] = []
    cursor_y = top
    for height in row_heights:
        rows_top.append(cursor_y)
        cursor_y += height + 34

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="1" viewBox="0 0 {width} 1">',
        '<defs><style>',
        'text{font-family:Arial,Helvetica,sans-serif;fill:#182230}',
        '.title{font-size:42px;font-weight:700}.subtitle{font-size:19px;fill:#526078}',
        '.section{font-size:25px;font-weight:700}.entity{font-size:22px;font-weight:700;fill:#fff}',
        '.field{font-size:16px}.small{font-size:14px}.tiny{font-size:12px}',
        '.panel{fill:#fff;stroke:#aab4c5;stroke-width:2}',
        '</style></defs><rect x="0" y="0" width="100%" height="100%" fill="#f5f7fb"/>',
        svg_text(55, 57, "Traza ERD - Approved Logical Data Model", "title"),
        svg_text(55, 92, "Visual export generated from the editable Traza_ERD.md Mermaid source.", "subtitle"),
        svg_text(55, 121, "PK primary key | FK foreign key | UQ unique | Nullability and documented constraints are shown per field.", "small"),
    ]

    for index, item in enumerate(entities):
        row, col = divmod(index, columns)
        name = str(item["name"])
        fields = item["fields"]
        assert isinstance(fields, list)
        x, y = margin + col * (card_width + gap), rows_top[row]
        height = 93 + 25 * len(fields)
        tint, stroke = COLORS[GROUPS[name]]
        out.append(f'<rect x="{x}" y="{y}" width="{card_width}" height="{height}" rx="10" fill="#fff" stroke="{stroke}" stroke-width="2"/>')
        out.append(f'<rect x="{x}" y="{y}" width="{card_width}" height="46" fill="{stroke}"/>')
        out.append(svg_text(x + 16, y + 31, name, "entity"))
        out.append(f'<rect x="{x + 10}" y="{y + 48}" width="{card_width - 20}" height="25" fill="{tint}"/>')
        out.extend([
            svg_text(x + 16, y + 66, "KEY", "tiny"),
            svg_text(x + 125, y + 66, "ATTRIBUTE", "tiny"),
            svg_text(x + 410, y + 66, "TYPE", "tiny"),
            svg_text(x + 570, y + 66, "NULLABILITY / RULE", "tiny"),
        ])
        for field_index, (field_name, kind, keys, rule) in enumerate(fields):
            fy = y + 94 + field_index * 25
            if field_index % 2 == 0:
                out.append(f'<rect x="{x + 10}" y="{fy - 17}" width="{card_width - 20}" height="23" fill="#f7f9fc"/>')
            out.extend([
                svg_text(x + 16, fy, keys or "", "tiny", stroke),
                svg_text(x + 125, fy, field_name, "field"),
                svg_text(x + 410, fy, kind, "small"),
                svg_text(x + 570, fy, rule, "tiny"),
            ])

    cursor_y += 5
    panel_x, panel_width = 55, width - 110
    relation_cols = [relationships[i::3] for i in range(3)]
    relation_height = 55 + max(map(len, relation_cols), default=0) * 22
    out.append(f'<rect class="panel" x="{panel_x}" y="{cursor_y}" width="{panel_width}" height="{relation_height}" rx="12"/>')
    out.append(svg_text(panel_x + 22, cursor_y + 35, "RELATIONSHIPS AND CARDINALITIES", "section"))
    col_width = (panel_width - 50) / 3
    for col, values in enumerate(relation_cols):
        for row, value in enumerate(values):
            out.append(svg_text(panel_x + 25 + col * col_width, cursor_y + 67 + row * 22, value, "small"))
    cursor_y += relation_height + 24

    note_groups = [
        ("UNIQUE, QUANTITY, FINANCIAL, AND STATE RULES", section_bullets(markdown, "Unique constraints and cross-row invariants")),
        ("TENANT INTEGRITY", section_bullets(markdown, "Tenant-integrity implementation notes")),
        ("SECURITY AND SCOPE", section_bullets(markdown, "Security and scope notes")),
    ]
    for heading, notes in note_groups:
        note_cols = [notes[i::3] for i in range(3)]
        wrapped_cols = [
            [line for note in values for line in textwrap.wrap(note, width=225)]
            for values in note_cols
        ]
        panel_height = 58 + max(map(len, wrapped_cols), default=0) * 18
        out.append(f'<rect class="panel" x="{panel_x}" y="{cursor_y}" width="{panel_width}" height="{panel_height}" rx="12"/>')
        out.append(svg_text(panel_x + 22, cursor_y + 35, heading, "section"))
        note_col_width = (panel_width - 50) / 3
        for col, values in enumerate(wrapped_cols):
            for row, value in enumerate(values):
                out.append(svg_text(panel_x + 25 + col * note_col_width, cursor_y + 66 + row * 18, value, "tiny"))
        cursor_y += panel_height + 24

    cursor_y += 15
    out[0] = f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{cursor_y}" viewBox="0 0 {width} {cursor_y}">'
    out.append('</svg>')
    return "\n".join(out)


def pdf_text(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = "".join(char for char in normalized if not unicodedata.combining(char))
    return (ascii_value.replace("→", "->").replace("≤", "<=").replace("≥", ">=")
            .replace("–", "-").replace("—", "-").encode("ascii", "replace").decode("ascii"))


def pdf_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_pdf(svg_text: str) -> None:
    root = ET.fromstring(svg_text)
    width = int(root.attrib["width"])
    height = int(root.attrib["height"])
    scale = 0.42
    page_width, page_height = width * scale, height * scale
    class_sizes = {"title": 42, "subtitle": 19, "section": 25, "entity": 22, "field": 16, "small": 14, "tiny": 12}
    operations: list[str] = []

    def rgb(hex_color: str) -> tuple[float, float, float]:
        raw = hex_color.lstrip("#")
        if len(raw) == 3:
            raw = "".join(char * 2 for char in raw)
        return tuple(int(raw[pos:pos + 2], 16) / 255 for pos in (0, 2, 4))  # type: ignore[return-value]

    for child in root:
        local_name = child.tag.rsplit("}", 1)[-1]
        if local_name == "rect":
            x = float(child.get("x", "0")) * scale
            raw_width, raw_height = child.get("width", "0"), child.get("height", "0")
            w = (width if raw_width == "100%" else float(raw_width)) * scale
            h = (height if raw_height == "100%" else float(raw_height)) * scale
            y = page_height - float(child.get("y", "0")) * scale - h
            fill, stroke = child.get("fill"), child.get("stroke")
            if fill:
                r, g, b = rgb(fill)
                operations.append(f"{r:.4f} {g:.4f} {b:.4f} rg")
            if stroke:
                r, g, b = rgb(stroke)
                operations.append(f"{r:.4f} {g:.4f} {b:.4f} RG {float(child.get('stroke-width', '1')) * scale:.2f} w")
            operations.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re {'B' if fill and stroke else ('f' if fill else 'S')}")
        elif local_name == "text":
            css = child.get("class", "small")
            size = class_sizes.get(css, 14) * scale
            x = float(child.get("x", "0")) * scale
            y = page_height - float(child.get("y", "0")) * scale
            color = child.get(
                "fill",
                "#ffffff" if css == "entity" else ("#526078" if css == "subtitle" else "#182230"),
            )
            r, g, b = rgb(color)
            font = "F2" if css in {"title", "section", "entity"} else "F1"
            value = pdf_escape(pdf_text("".join(child.itertext())))
            operations.append(f"{r:.4f} {g:.4f} {b:.4f} rg BT /{font} {size:.2f} Tf 1 0 0 1 {x:.2f} {y:.2f} Tm ({value}) Tj ET")

    stream = "\n".join(operations)
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width:.2f} {page_height:.2f}] /Resources << /Font << /F1 4 0 R /F2 5 0 R >> >> /Contents 6 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
        f"<< /Length {len(stream.encode('ascii'))} >>\nstream\n{stream}\nendstream",
    ]
    pdf = "%PDF-1.4\n%Traza ERD vector export\n"
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(pdf.encode("ascii")))
        pdf += f"{index} 0 obj\n{obj}\nendobj\n"
    xref = len(pdf.encode("ascii"))
    pdf += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n"
    pdf += "".join(f"{offset:010d} 00000 n \n" for offset in offsets[1:])
    pdf += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    PDF_PATH.write_bytes(pdf.encode("ascii"))


def main() -> None:
    markdown = SOURCE.read_text(encoding="utf-8")
    svg = generate_svg(markdown)
    SVG_PATH.write_text(svg, encoding="utf-8")
    write_pdf(svg)
    print(f"Rendered {len(parse_model(markdown)[0])} entities to {SVG_PATH.name} and {PDF_PATH.name}.")


if __name__ == "__main__":
    main()
