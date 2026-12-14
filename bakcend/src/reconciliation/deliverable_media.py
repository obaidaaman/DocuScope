import html
import os
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ingestion.pipeline import IMAGES_DIR
from ..models.db_models import Document, DocumentChunk, DocumentClaim


def _norm(s: str) -> str:
    return " ".join((s or "").split()).strip()


def _tokenize_alnum(s: str) -> List[str]:
    return re.findall(r"[a-z0-9$%.,/-]+", (s or "").lower())


class _SimpleHTMLTableParser(HTMLParser):
    """Parses an HTML `<table>` into header rows and body rows of clean cell text."""

    def __init__(self) -> None:
        super().__init__()
        self.in_thead = False
        self.in_tr = False
        self.in_cell = False
        self.row_has_th = False
        self.current_cell: List[str] = []
        self.current_row: List[str] = []
        self.rows: List[Tuple[bool, List[str]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "thead":
            self.in_thead = True
        elif t == "tr":
            self.in_tr = True
            self.row_has_th = False
            self.current_row = []
        elif t in ("td", "th") and self.in_tr:
            self.in_cell = True
            if t == "th":
                self.row_has_th = True
            self.current_cell = []
        elif t == "br" and self.in_cell:
            self.current_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "thead":
            self.in_thead = False
        elif t in ("td", "th") and self.in_cell:
            self.current_row.append(_norm("".join(self.current_cell)))
            self.current_cell = []
            self.in_cell = False
        elif t == "tr" and self.in_tr:
            if any(c for c in self.current_row):
                is_hdr = self.in_thead or self.row_has_th
                self.rows.append((is_hdr, self.current_row))
            self.in_tr = False
            self.current_row = []

    def handle_data(self, data: str) -> None:
        if self.in_cell:
            self.current_cell.append(data)


def parse_html_table(table_html: str) -> Dict[str, Any]:
    """
    Splits an HTML table into `headers: List[str]` and `body_rows: List[List[str]]`.
    If no explicit `<thead>` or `<th>` tags exist and the table has >= 2 rows, Row 0 is treated as the header.
    """
    parser = _SimpleHTMLTableParser()
    parser.feed(table_html or "")
    parsed_rows = parser.rows
    if not parsed_rows:
        return {"headers": [], "body_rows": []}

    explicit_headers = [cells for is_hdr, cells in parsed_rows if is_hdr]
    explicit_body = [cells for is_hdr, cells in parsed_rows if not is_hdr]

    if explicit_headers:
        headers = explicit_headers[0]
        body_rows = explicit_body
    elif len(parsed_rows) >= 2:
        headers = parsed_rows[0][1]
        body_rows = [cells for _, cells in parsed_rows[1:]]
    else:
        headers = []
        body_rows = [parsed_rows[0][1]]

    num_cols = max(
        [len(headers)] + [len(r) for r in body_rows] + [1]
    )
    norm_headers = (headers + [""] * (num_cols - len(headers))) if headers else []
    norm_body = [r + [""] * (num_cols - len(r)) for r in body_rows]

    return {"headers": norm_headers, "body_rows": norm_body}


def _score_row_match(row_cells: List[str], exact_quote: str, claim_text: str) -> float:
    row_joined = " ".join(c for c in row_cells if c).lower()
    if not row_joined:
        return 0.0

    q_clean = _norm(exact_quote).lower()
    row_pipe = " | ".join(c for c in row_cells if c).lower()

    if q_clean and (q_clean == row_pipe or q_clean == row_joined or q_clean in row_pipe):
        return 100.0

    # Score pipe-separated segments first (extractor formats table quotes as "Cell1 | Cell2 | Cell3")
    score = 0.0
    if "|" in exact_quote:
        segments = [_norm(seg).lower() for seg in exact_quote.split("|") if _norm(seg)]
        if segments:
            seg_hits = sum(1 for seg in segments if seg in row_joined)
            score += (seg_hits / len(segments)) * 60.0

    q_tokens = _tokenize_alnum(exact_quote) or _tokenize_alnum(claim_text)
    if q_tokens:
        row_tokens = set(_tokenize_alnum(row_joined))
        tok_hits = sum(1 for t in q_tokens if t in row_tokens)
        score += (tok_hits / len(q_tokens)) * 40.0

    return score


def build_clean_table_html(headers: List[str], rows: List[List[str]]) -> str:
    parts = ["<table>"]
    if headers:
        ths = "".join(f"<th>{html.escape(h)}</th>" for h in headers)
        parts.append(f"<thead><tr>{ths}</tr></thead>")
    trs = []
    for r in rows:
        tds = "".join(f"<td>{html.escape(c)}</td>" for c in r)
        trs.append(f"<tr>{tds}</tr>")
    parts.append(f"<tbody>{''.join(trs)}</tbody></table>")
    return "".join(parts)


def slice_approved_tables_for_claims(
    claims: List[Dict[str, Any]],
    chunks_by_doc_page: Dict[Tuple[int, int], DocumentChunk],
    doc_name_map: Dict[int, str],
) -> Tuple[List[Dict[str, Any]], Set[int]]:
    """
    Requirement 1A:
    Given approved `TABLE` claims, locates their exact table & data row in `DocumentChunk.tables_html`
    and builds clean HTML tables containing ONLY `<thead>` (Header) + Approved `<tr>` Row(s).
    Any `REJECTED` or unapproved rows in the original PDF table are strictly excluded.
    Returns `(exact_tables_list, resolved_claim_ids)`.
    """
    # Map (doc_id, page_num, table_idx) -> {"parsed": ..., "row_indices": set()}
    grouped: Dict[Tuple[int, int, int], Dict[str, Any]] = {}
    resolved_claim_ids: Set[int] = set()

    for cl in claims:
        doc_id = cl["doc_id"]
        page_num = cl["page_number"]
        chunk = chunks_by_doc_page.get((doc_id, page_num))
        if not chunk or not chunk.tables_html:
            continue

        best_key: Optional[Tuple[int, int, int]] = None
        best_parsed: Optional[Dict[str, Any]] = None
        best_r_idx: int = -1
        best_score: float = 0.0

        for t_idx, raw_t_html in enumerate(chunk.tables_html):
            parsed = parse_html_table(raw_t_html)
            for r_idx, row_cells in enumerate(parsed["body_rows"]):
                sc = _score_row_match(row_cells, cl.get("exact_quote", ""), cl.get("claim", ""))
                if sc > best_score:
                    best_score = sc
                    best_key = (doc_id, page_num, t_idx)
                    best_parsed = parsed
                    best_r_idx = r_idx

        if best_key is not None and best_parsed is not None and best_r_idx >= 0 and best_score >= 22.0:
            entry = grouped.setdefault(best_key, {
                "doc_id": doc_id,
                "page_number": page_num,
                "table_idx": best_key[2],
                "headers": best_parsed["headers"],
                "body_rows": best_parsed["body_rows"],
                "row_indices": set(),
            })
            entry["row_indices"].add(best_r_idx)
            if cl.get("claim_id"):
                resolved_claim_ids.add(cl["claim_id"])

    exact_tables: List[Dict[str, Any]] = []
    for key in sorted(grouped.keys()):
        g = grouped[key]
        approved_rows = [g["body_rows"][idx] for idx in sorted(g["row_indices"])]
        if not approved_rows:
            continue
        fname = doc_name_map.get(g["doc_id"], f"Document {g['doc_id']}")
        exact_tables.append({
            "doc_id": g["doc_id"],
            "filename": fname,
            "page_number": g["page_number"],
            "badge": f"[{fname}, Page {g['page_number']}]",
            "headers": g["headers"],
            "rows": approved_rows,
            "table_html": build_clean_table_html(g["headers"], approved_rows),
        })

    return exact_tables, resolved_claim_ids


def resolve_exact_images_for_claims(
    claims: List[Dict[str, Any]],
    chunks_by_doc_page: Dict[Tuple[int, int], DocumentChunk],
    doc_name_map: Dict[int, str],
) -> Tuple[List[Dict[str, Any]], Set[int]]:
    """
    Matches approved `IMAGE` claims back to their exact cropped visual image (`image_url` + `local_path`)
    so the Deliverable page & PDF display the exact chart/figure instead of Vision AI summary prose.
    """
    seen_images: Set[Tuple[int, int, int]] = set()
    exact_images: List[Dict[str, Any]] = []
    resolved_claim_ids: Set[int] = set()

    for cl in claims:
        doc_id = cl["doc_id"]
        page_num = cl["page_number"]
        chunk = chunks_by_doc_page.get((doc_id, page_num))
        if not chunk:
            continue

        meta = chunk.metadata_info or {}
        assets = [a for a in (meta.get("image_assets") or []) if isinstance(a, dict)]
        quote_norm = _norm(cl.get("exact_quote", "")).lower()

        chosen_asset: Optional[Dict[str, Any]] = None
        if assets:
            for a in assets:
                a_facts = [_norm(f).lower() for f in (a.get("facts") or []) if f]
                if quote_norm and any(quote_norm in af or af in quote_norm for af in a_facts):
                    chosen_asset = a
                    break
            if chosen_asset is None:
                chosen_asset = assets[0]

        if chosen_asset is not None:
            img_idx = int(chosen_asset.get("img_index", 0))
            url = chosen_asset.get("url") or f"/documents/{doc_id}/pages/{page_num}/images/{img_idx}"
            local_path = chosen_asset.get("local_path")
        elif chunk.has_images or chunk.image_facts:
            img_idx = 0
            url = f"/documents/{doc_id}/pages/{page_num}/images/0"
            fallback_p = os.path.join(IMAGES_DIR, f"doc_{doc_id}_p{page_num}_img0.jpg")
            local_path = fallback_p if os.path.exists(fallback_p) else None
        else:
            continue

        if cl.get("claim_id"):
            resolved_claim_ids.add(cl["claim_id"])

        dedupe_key = (doc_id, page_num, img_idx)
        if dedupe_key in seen_images:
            continue
        seen_images.add(dedupe_key)

        fname = doc_name_map.get(doc_id, f"Document {doc_id}")
        exact_images.append({
            "doc_id": doc_id,
            "filename": fname,
            "page_number": page_num,
            "img_index": img_idx,
            "image_url": url,
            "local_path": local_path,
            "badge": f"[{fname}, Page {page_num}]",
        })

    return exact_images, resolved_claim_ids


async def load_media_context_for_claim_ids(
    claim_ids: Set[int],
    db: AsyncSession,
) -> Tuple[Dict[int, DocumentClaim], Dict[Tuple[int, int], DocumentChunk], Dict[int, str]]:
    """Batch-loads `DocumentClaim`, `DocumentChunk`, and `Document.filename` for media resolution."""
    if not claim_ids:
        return {}, {}, {}

    claim_rows = (
        await db.execute(select(DocumentClaim).where(DocumentClaim.id.in_(claim_ids)))
    ).scalars().all()
    claims_by_id = {r.id: r for r in claim_rows if r.status != "REJECTED"}

    doc_page_pairs = {
        (r.document_id, r.page_number)
        for r in claims_by_id.values()
        if r.source_type in ("TABLE", "IMAGE")
    }
    doc_ids = {r.document_id for r in claims_by_id.values()}

    doc_name_map: Dict[int, str] = {}
    if doc_ids:
        doc_rows = (
            await db.execute(select(Document.id, Document.filename).where(Document.id.in_(doc_ids)))
        ).all()
        doc_name_map = {d_id: fname for d_id, fname in doc_rows}

    chunks_by_doc_page: Dict[Tuple[int, int], DocumentChunk] = {}
    if doc_page_pairs:
        pair_filters = [
            and_(DocumentChunk.document_id == d_id, DocumentChunk.page_number == p_num)
            for d_id, p_num in doc_page_pairs
        ]
        chunk_rows = (
            await db.execute(select(DocumentChunk).where(or_(*pair_filters)))
        ).scalars().all()
        chunks_by_doc_page = {(c.document_id, c.page_number): c for c in chunk_rows}

    return claims_by_id, chunks_by_doc_page, doc_name_map


async def enrich_deliverable_sections_with_exact_media(
    sections: List[Dict[str, Any]],
    db: AsyncSession,
    is_organized: bool = False,
) -> List[Dict[str, Any]]:
    """
    Attaches `exact_tables` (Header + Approved Rows only) and `exact_images` (exact cropped image URLs)
    to Deliverable sections, and sets `display_markdown` so `TABLE` and `IMAGE` claims render in their
    exact form rather than summary text on the Deliverable page.
    """
    all_claim_ids: Set[int] = {
        c.get("claim_id")
        for s in sections
        for c in (s.get("citations") or [])
        if isinstance(c, dict) and isinstance(c.get("claim_id"), int) and c["claim_id"] > 0
    }
    claims_by_id, chunks_by_doc_page, doc_name_map = await load_media_context_for_claim_ids(all_claim_ids, db)

    for s in sections:
        cits = s.get("citations") or []
        table_claims: List[Dict[str, Any]] = []
        image_claims: List[Dict[str, Any]] = []
        has_text_or_custom = False

        if not cits:
            has_text_or_custom = True

        for c in cits:
            if not isinstance(c, dict):
                continue
            cid = c.get("claim_id")
            cl_obj = claims_by_id.get(cid) if isinstance(cid, int) else None
            if cl_obj is None:
                has_text_or_custom = True
                continue
            c["source_type"] = cl_obj.source_type
            if cl_obj.source_type == "TABLE":
                table_claims.append({
                    "claim_id": cl_obj.id,
                    "doc_id": cl_obj.document_id,
                    "page_number": cl_obj.page_number,
                    "claim": cl_obj.claim,
                    "exact_quote": cl_obj.exact_quote,
                })
            elif cl_obj.source_type == "IMAGE":
                image_claims.append({
                    "claim_id": cl_obj.id,
                    "doc_id": cl_obj.document_id,
                    "page_number": cl_obj.page_number,
                    "claim": cl_obj.claim,
                    "exact_quote": cl_obj.exact_quote,
                })
            else:
                has_text_or_custom = True

        exact_tables, _ = slice_approved_tables_for_claims(table_claims, chunks_by_doc_page, doc_name_map)
        exact_images, _ = resolve_exact_images_for_claims(image_claims, chunks_by_doc_page, doc_name_map)

        s["exact_tables"] = exact_tables
        s["exact_images"] = exact_images

        if is_organized:
            # In organized sections, build_final_deliverable already excluded TABLE/IMAGE summary bullets
            s["display_markdown"] = s.get("committed_markdown") or ""
        else:
            # In Pre-Build raw facts view, hide summary prose whenever exact table or image is available
            if (exact_tables or exact_images) and not has_text_or_custom:
                s["display_markdown"] = ""
            else:
                s["display_markdown"] = s.get("committed_markdown") or ""

    return sections
