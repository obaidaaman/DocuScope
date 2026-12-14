import os
from datetime import datetime
from typing import Any, Dict, List


# Normalize common Unicode punctuation so core PDF Helvetica renders cleanly without external font files
_UNICODE_ASCII_MAP = str.maketrans({
    "\u2018": "'",
    "\u2019": "'",
    "\u201c": '"',
    "\u201d": '"',
    "\u2013": "-",
    "\u2014": "--",
    "\u2022": "-",
    "\u2026": "...",
    "\u00a0": " ",
    "\u2192": "->",
    "\u2713": "[OK]",
})


def _pdf_safe(text: str) -> str:
    cleaned = (text or "").translate(_UNICODE_ASCII_MAP)
    return cleaned.encode("latin-1", errors="replace").decode("latin-1")


def render_deliverable_pdf_bytes(
    title: str,
    sections: List[Dict[str, Any]],
    executive_summary: str = "",
    project_name: str = "",
    thread_id: str = "",
) -> bytes:
    """Renders the AI-organized Final Deliverable into a clean PDF document in memory."""
    from fpdf import FPDF

    pdf = FPDF(orientation="P", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(18, 18, 18)
    pdf.add_page()

    # Document Title
    pdf.set_font("Helvetica", "B", 18)
    pdf.set_text_color(9, 9, 11)
    pdf.multi_cell(0, 9, _pdf_safe(title or "Final Reconciled Deliverable"))

    # Metadata subtitle
    meta_parts = []
    if project_name:
        meta_parts.append(f"Project: {project_name}")
    if thread_id:
        meta_parts.append(f"Run ID: {thread_id}")
    meta_parts.append(f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}")
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(100, 100, 110)
    pdf.cell(0, 6, _pdf_safe("  |  ".join(meta_parts)), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Divider line
    y = pdf.get_y()
    pdf.set_draw_color(220, 220, 225)
    pdf.line(18, y, 192, y)
    pdf.ln(5)

    # Optional Executive Summary
    if executive_summary and executive_summary.strip():
        pdf.set_fill_color(248, 248, 250)
        pdf.set_font("Helvetica", "I", 10.5)
        pdf.set_text_color(35, 35, 40)
        pdf.multi_cell(0, 6, _pdf_safe(executive_summary.strip()), fill=True)
        pdf.ln(5)

    # Organized Thematic Sections
    for sec in sections or []:
        sec_title = sec.get("title") or sec.get("category") or "Reconciled Terms"
        pdf.set_font("Helvetica", "B", 13)
        pdf.set_text_color(9, 9, 11)
        pdf.multi_cell(0, 8, _pdf_safe(sec_title))
        pdf.ln(1)

        body_md = (
            sec.get("display_markdown")
            if "display_markdown" in sec
            else sec.get("committed_markdown")
        )
        raw_lines = [
            line.strip().lstrip("-*").strip()
            for line in (body_md or "").splitlines()
            if line.strip()
        ]
        pdf.set_font("Helvetica", "", 10.5)
        pdf.set_text_color(28, 28, 32)
        for line in raw_lines:
            pdf.set_x(21)
            pdf.multi_cell(171, 6, _pdf_safe(f"-  {line}"))
            pdf.ln(1.5)

        # Exact HTML Tables (Header + Approved Rows only)
        for tbl in (sec.get("exact_tables") or []):
            headers = tbl.get("headers") or []
            rows = tbl.get("rows") or []
            if not headers and not rows:
                continue
            pdf.ln(1.5)
            pdf.set_font("Helvetica", "", 9.5)
            pdf.set_draw_color(200, 200, 208)
            pdf.set_fill_color(242, 242, 246)
            with pdf.table(
                width=174,
                line_height=6.5,
                padding=2.0,
                first_row_as_headings=bool(headers),
            ) as pdf_tbl:
                if headers:
                    hdr_row = pdf_tbl.row()
                    for h_cell in headers:
                        hdr_row.cell(_pdf_safe(str(h_cell)))
                for r_cells in rows:
                    d_row = pdf_tbl.row()
                    for d_cell in r_cells:
                        d_row.cell(_pdf_safe(str(d_cell)))
            if tbl.get("badge"):
                pdf.set_font("Helvetica", "I", 8.5)
                pdf.set_text_color(100, 100, 110)
                pdf.cell(0, 5, _pdf_safe(f"Source: {tbl['badge']}"), new_x="LMARGIN", new_y="NEXT")
                pdf.set_text_color(28, 28, 32)
            pdf.ln(2)

        # Exact Cropped Visual Figures / Charts
        for img in (sec.get("exact_images") or []):
            local_p = img.get("local_path")
            if local_p and os.path.exists(local_p):
                pdf.ln(1.5)
                try:
                    pdf.image(local_p, x=21, w=145)
                except Exception:
                    pass
                if img.get("badge"):
                    pdf.set_font("Helvetica", "I", 8.5)
                    pdf.set_text_color(100, 100, 110)
                    pdf.cell(0, 5, _pdf_safe(f"Source: {img['badge']}"), new_x="LMARGIN", new_y="NEXT")
                    pdf.set_text_color(28, 28, 32)
                pdf.ln(2)

        pdf.ln(3)

    out = pdf.output()
    return bytes(out) if isinstance(out, (bytes, bytearray)) else out.encode("latin-1")
