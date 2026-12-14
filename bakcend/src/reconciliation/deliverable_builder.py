import asyncio
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.db_models import (
    DeliverableSection,
    Document,
    DocumentChunk,
    DocumentClaim,
    Project,
    ReconciliationRun,
    ReviewItem,
)
from ..models.llm_provider import DELIVERABLE_MODEL, deliverable_organizer_llm
from ..models.pydantic_models import OrganizedDeliverableOutput
from ..storage.pdf_generator import render_deliverable_pdf_bytes
from ..storage.s3_service import sanitize_s3_filename, upload_bytes_to_s3
from .deliverable_media import (
    resolve_exact_images_for_claims,
    slice_approved_tables_for_claims,
)

REPORTS_DIR = os.path.join(os.getcwd(), "storage", "reports")
os.makedirs(REPORTS_DIR, exist_ok=True)

ORGANIZED_CATEGORY_TAG = "ORGANIZED_SECTION"


def format_citation_badge(citations: List[Dict[str, Any]], doc_name_map: Dict[int, str]) -> str:
    """Formats citations as `[Document Name, Page X]` or `[Doc A.pdf, Page 1; Doc B.pdf, Page 4]`."""
    seen: List[str] = []
    for c in citations or []:
        if not isinstance(c, dict):
            continue
        doc_id = c.get("doc_id")
        fname = c.get("filename") or doc_name_map.get(doc_id) or (f"Document {doc_id}" if doc_id else "Document")
        c["filename"] = fname
        page = c.get("page_number", 1)
        label = f"{fname}, Page {page}"
        if label not in seen:
            seen.append(label)
    return f"[{'; '.join(seen)}]" if seen else ""


def _strip_trailing_citation_brackets(text: str) -> str:
    """Strips any LLM-invented trailing `[...]` bracket before appending deterministic citations."""
    cleaned = (text or "").strip()
    cleaned = re.sub(r"\s*\[[^\]]*(?:page|p\.|\.pdf)[^\]]*\]\.?\s*$", "", cleaned, flags=re.IGNORECASE).strip()
    return cleaned


def _table_to_gfm(tbl: Dict[str, Any]) -> str:
    headers = tbl.get("headers") or []
    rows = tbl.get("rows") or []
    if not headers and not rows:
        return ""
    num_cols = max([len(headers)] + [len(r) for r in rows] + [1])
    hdr = headers if headers else [f"Column {i + 1}" for i in range(num_cols)]
    md_lines = [
        "| " + " | ".join(str(c).replace("|", "\\|") for c in hdr) + " |",
        "| " + " | ".join("---" for _ in hdr) + " |",
    ]
    for r in rows:
        padded = list(r) + [""] * (num_cols - len(r))
        md_lines.append("| " + " | ".join(str(c).replace("|", "\\|") for c in padded) + " |")
    if tbl.get("badge"):
        md_lines.append(f"*Source: {tbl['badge']}*")
    return "\n".join(md_lines)


def compile_deliverable_markdown(
    title: str,
    sections: List[Dict[str, Any]],
    doc_name_map: Dict[int, str],
    executive_summary: str = "",
) -> str:
    lines: List[str] = [f"# {title or 'Final Reconciled Deliverable'}"]
    if executive_summary:
        lines.append(f"\n{executive_summary.strip()}\n")
    lines.append("---\n")

    for s in sections:
        sec_title = s.get("title") or s.get("category") or "Section"
        lines.append(f"## {sec_title}\n")
        body = (
            s.get("display_markdown")
            if "display_markdown" in s
            else s.get("committed_markdown")
        )
        body = (body or "").strip()
        cits = s.get("citations") or []

        if body:
            if s.get("category") != ORGANIZED_CATEGORY_TAG and cits:
                badge = format_citation_badge(cits, doc_name_map)
                lines.append(f"- {body} {badge}".strip())
            else:
                for c in cits:
                    if isinstance(c, dict) and not c.get("filename") and c.get("doc_id") in doc_name_map:
                        c["filename"] = doc_name_map[c["doc_id"]]
                lines.append(body)
            lines.append("")

        for tbl in (s.get("exact_tables") or []):
            gfm = _table_to_gfm(tbl)
            if gfm:
                lines.append(gfm)
                lines.append("")

        for img in (s.get("exact_images") or []):
            lines.append(f"![Figure {img.get('badge', '')}]({img.get('image_url', '')})")
            if img.get("badge"):
                lines.append(f"*Source: {img['badge']}*")
            lines.append("")

    return "\n".join(lines).strip() + "\n"


async def _persist_deliverable_pdf_and_complete_run(
    thread_id: str,
    doc_title: str,
    sections: List[Dict[str, Any]],
    executive_summary: str,
    cited_doc_ids: Set[int],
    db: AsyncSession,
) -> Dict[str, Optional[str]]:
    """Renders Deliverable PDF, uploads to Supabase S3, and marks `reconciliation_runs.status = 'COMPLETED'`."""
    run_row = await db.scalar(
        select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
    )
    if not hasattr(run_row, "status"):
        run_row = None

    project_id: Optional[int] = run_row.project_id if run_row else None
    if project_id is None and cited_doc_ids:
        pid = await db.scalar(
            select(Document.project_id).where(Document.id.in_(cited_doc_ids)).limit(1)
        )
        if isinstance(pid, int):
            project_id = pid

    project_name = ""
    if project_id:
        proj = await db.get(Project, project_id)
        if proj and hasattr(proj, "name"):
            project_name = proj.name

    base_label = sanitize_s3_filename(project_name or doc_title or "Deliverable")
    if base_label.lower().endswith(".pdf"):
        base_label = base_label[:-4]
    report_filename = f"{base_label}_Deliverable_Report.pdf"

    pdf_bytes = await asyncio.to_thread(
        render_deliverable_pdf_bytes,
        doc_title,
        sections,
        executive_summary,
        project_name,
        thread_id,
    )

    local_pdf_path = os.path.join(REPORTS_DIR, f"{thread_id}_{report_filename}")
    with open(local_pdf_path, "wb") as f:
        f.write(pdf_bytes)

    s3_key = f"projects/{project_id or 'general'}/reports/{thread_id}/{report_filename}"
    uploaded_s3_key = await asyncio.to_thread(upload_bytes_to_s3, pdf_bytes, s3_key)

    if run_row is not None:
        run_row.project_id = run_row.project_id or project_id
        run_row.status = "COMPLETED"
        run_row.report_filename = report_filename
        run_row.report_s3_key = uploaded_s3_key
        run_row.report_local_path = local_pdf_path
        run_row.completed_at = datetime.utcnow()
        await db.commit()
    elif project_id is not None:
        new_run = ReconciliationRun(
            thread_id=thread_id,
            project_id=project_id,
            status="COMPLETED",
            report_filename=report_filename,
            report_s3_key=uploaded_s3_key,
            report_local_path=local_pdf_path,
            completed_at=datetime.utcnow(),
        )
        db.add(new_run)
        await db.commit()

    return {
        "status": "COMPLETED",
        "report_filename": report_filename,
        "report_s3_key": uploaded_s3_key,
        "report_pdf_url": f"/reconciliation/{thread_id}/report-pdf",
    }


async def build_final_deliverable(
    thread_id: str,
    db: AsyncSession,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    """
    Step 6 — Build the Final Deliverable:
    1. Verifies zero unresolved conflicts remain.
    2. Pulls ONLY Approved facts (Step 3 unique facts + Step 4 auto-approved agreements + Step 5 user-selected winners).
    3. Explicitly filters out any Rejected claims (`document_claims.status == 'REJECTED'`).
    4. Uses AI to organize the approved facts cleanly into thematic sections with `[Document Name, Page X]` inline citations.
    """
    pending_conflicts = await db.scalar(
        select(func.count(ReviewItem.id)).where(
            ReviewItem.run_thread_id == thread_id,
            ReviewItem.item_type.in_(["CONFLICT", "COMPLIANCE"]),
            ReviewItem.status == "PENDING",
        )
    )
    if pending_conflicts:
        raise ValueError(f"Resolve all {pending_conflicts} pending conflict(s) before building the final deliverable.")

    sec_rows = (
        await db.execute(
            select(DeliverableSection)
            .where(DeliverableSection.run_thread_id == thread_id)
            .order_by(DeliverableSection.id)
        )
    ).scalars().all()

    if not sec_rows:
        return {
            "thread_id": thread_id,
            "organized": True,
            "document_title": "Final Reconciled Deliverable",
            "executive_summary": "",
            "total_sections": 0,
            "report_markdown": "",
            "sections": [],
        }

    # Resolve all referenced doc_ids -> filenames in one SQL query
    cited_doc_ids: Set[int] = {
        c.get("doc_id")
        for s in sec_rows
        for c in (s.citations_json or [])
        if isinstance(c, dict) and isinstance(c.get("doc_id"), int)
    }
    doc_name_map: Dict[int, str] = {}
    if cited_doc_ids:
        doc_rows = (
            await db.execute(select(Document.id, Document.filename).where(Document.id.in_(cited_doc_ids)))
        ).all()
        doc_name_map = {d_id: fname for d_id, fname in doc_rows}

    # Load referenced `document_claims` to filter out REJECTED claims and identify TABLE / IMAGE claims
    referenced_claim_ids: Set[int] = {
        c.get("claim_id")
        for s in sec_rows
        for c in (s.citations_json or [])
        if isinstance(c, dict) and isinstance(c.get("claim_id"), int)
    }
    rejected_claim_ids: Set[int] = set()
    active_claims_by_id: Dict[int, Any] = {}
    chunks_by_doc_page: Dict[Tuple[int, int], DocumentChunk] = {}

    if referenced_claim_ids:
        claim_rows = (
            await db.execute(
                select(DocumentClaim).where(DocumentClaim.id.in_(referenced_claim_ids))
            )
        ).scalars().all()
        for r in claim_rows:
            if isinstance(r, int):
                rejected_claim_ids.add(r)
            elif getattr(r, "status", None) == "REJECTED":
                rejected_claim_ids.add(r.id)
            else:
                active_claims_by_id[r.id] = r

    media_doc_pages = {
        (cl.document_id, cl.page_number)
        for cl in active_claims_by_id.values()
        if getattr(cl, "source_type", "TEXT") in ("TABLE", "IMAGE")
    }
    if media_doc_pages:
        pair_filters = [
            and_(DocumentChunk.document_id == d_id, DocumentChunk.page_number == p_num)
            for d_id, p_num in media_doc_pages
        ]
        chunk_rows = (
            await db.execute(select(DocumentChunk).where(or_(*pair_filters)))
        ).scalars().all()
        chunks_by_doc_page = {(c.document_id, c.page_number): c for c in chunk_rows}

    def _attach_media_to_section_dict(s_dict: Dict[str, Any]) -> None:
        t_claims: List[Dict[str, Any]] = []
        i_claims: List[Dict[str, Any]] = []
        for c in (s_dict.get("citations") or []):
            if not isinstance(c, dict):
                continue
            cl_obj = active_claims_by_id.get(c.get("claim_id"))
            if cl_obj is None:
                continue
            c["source_type"] = cl_obj.source_type
            entry = {
                "claim_id": cl_obj.id,
                "doc_id": cl_obj.document_id,
                "page_number": cl_obj.page_number,
                "claim": cl_obj.claim,
                "exact_quote": cl_obj.exact_quote,
            }
            if cl_obj.source_type == "TABLE":
                t_claims.append(entry)
            elif cl_obj.source_type == "IMAGE":
                i_claims.append(entry)
        exact_tables, _ = slice_approved_tables_for_claims(t_claims, chunks_by_doc_page, doc_name_map)
        exact_images, _ = resolve_exact_images_for_claims(i_claims, chunks_by_doc_page, doc_name_map)
        s_dict["exact_tables"] = exact_tables
        s_dict["exact_images"] = exact_images
        s_dict["display_markdown"] = s_dict.get("committed_markdown") or ""

    # Pre-check which TABLE / IMAGE claim_ids resolve to exact tables or images
    all_t_claims = [
        {
            "claim_id": cl.id,
            "doc_id": cl.document_id,
            "page_number": cl.page_number,
            "claim": cl.claim,
            "exact_quote": cl.exact_quote,
        }
        for cl in active_claims_by_id.values()
        if getattr(cl, "source_type", "TEXT") == "TABLE"
    ]
    all_i_claims = [
        {
            "claim_id": cl.id,
            "doc_id": cl.document_id,
            "page_number": cl.page_number,
            "claim": cl.claim,
            "exact_quote": cl.exact_quote,
        }
        for cl in active_claims_by_id.values()
        if getattr(cl, "source_type", "TEXT") == "IMAGE"
    ]
    _, resolved_table_cids = slice_approved_tables_for_claims(all_t_claims, chunks_by_doc_page, doc_name_map)
    _, resolved_image_cids = resolve_exact_images_for_claims(all_i_claims, chunks_by_doc_page, doc_name_map)
    exact_media_cids = resolved_table_cids | resolved_image_cids

    # Return cached organized deliverable immediately if already built
    already_organized = all(s.category == ORGANIZED_CATEGORY_TAG for s in sec_rows)
    if already_organized and not force_rebuild:
        out_sections = [
            {
                "id": s.id,
                "run_thread_id": s.run_thread_id,
                "category": s.category,
                "title": s.title,
                "committed_markdown": s.committed_markdown,
                "citations": s.citations_json or [],
                "created_at": s.created_at,
            }
            for s in sec_rows
        ]
        for s_dict in out_sections:
            _attach_media_to_section_dict(s_dict)
        full_md = compile_deliverable_markdown("Final Reconciled Deliverable", out_sections, doc_name_map)
        pdf_meta = await _persist_deliverable_pdf_and_complete_run(
            thread_id=thread_id,
            doc_title="Final Reconciled Deliverable",
            sections=out_sections,
            executive_summary="",
            cited_doc_ids=cited_doc_ids,
            db=db,
        )
        return {
            "thread_id": thread_id,
            "organized": True,
            "document_title": "Final Reconciled Deliverable",
            "executive_summary": "",
            "total_sections": len(out_sections),
            "report_markdown": full_md,
            "sections": out_sections,
            **pdf_meta,
        }

    approved_facts: Dict[int, Dict[str, Any]] = {}
    fact_idx = 1
    for s in sec_rows:
        body = (s.committed_markdown or "").strip()
        if not body or "**Clause Rejected / Omitted:**" in body:
            continue

        raw_cits = [
            dict(c) for c in (s.citations_json or [])
            if isinstance(c, dict) and c.get("claim_id") not in rejected_claim_ids
        ]
        # Skip if every citation on this row belonged to a rejected claim
        if (s.citations_json and not raw_cits):
            continue

        badge = format_citation_badge(raw_cits, doc_name_map)
        fact_cids = [
            c.get("claim_id") for c in raw_cits if isinstance(c.get("claim_id"), int)
        ]
        is_exact_media_only = bool(fact_cids) and all(cid in exact_media_cids for cid in fact_cids)
        approved_facts[fact_idx] = {
            "topic": s.title or s.category or "Approved Fact",
            "text": body,
            "citations": raw_cits,
            "badge": badge,
            "is_exact_media_only": is_exact_media_only,
        }
        fact_idx += 1

    if not approved_facts:
        await db.execute(delete(DeliverableSection).where(DeliverableSection.run_thread_id == thread_id))
        await db.commit()
        return {
            "thread_id": thread_id,
            "organized": True,
            "document_title": "Final Reconciled Deliverable",
            "executive_summary": "",
            "total_sections": 0,
            "report_markdown": "",
            "sections": [],
        }

    fact_blocks = [
        f"[FACT #{fid}]\nTopic: {f['topic']}\nApproved Fact: {f['text']}\nSource: {f['badge']}"
        for fid, f in approved_facts.items()
    ]

    prompt = f"""You are a Senior Legal & Technical Document Editor building a final reconciled deliverable from strictly approved, verified facts.

APPROVED FACTS ({len(approved_facts)} total — rejected facts have already been excluded):
{chr(10).join(fact_blocks)}

YOUR INSTRUCTIONS:
1. Group and organize ALL {len(approved_facts)} approved facts into clean, logical thematic sections (e.g., '1. Scope & Governance', '2. Payment & Financial Terms', '3. Labor Rates & Resource Caps', '4. Warranties, Liability & Operations').
2. Every `FACT #<id>` from 1 to {len(approved_facts)} MUST be included in `sections` (reference its exact integer ID in `fact_ids`). If two approved facts state the exact same point redundantly, you may combine their `fact_ids` into one crisp bullet.
3. Preserve all exact numbers, dollar amounts, percentages, deadlines, conditions, and party names verbatim. Never invent new terms or alter figures.
4. Write clean, standalone professional statements in `text` WITHOUT trailing `[Doc, Page]` brackets (exact `[Document Name, Page X]` citations are appended automatically from `fact_ids`)."""

    organized: OrganizedDeliverableOutput = await deliverable_organizer_llm.ainvoke(prompt)

    used_fids: Set[int] = set()
    built_sections_data: List[Dict[str, Any]] = []

    for sec in (organized.sections if organized else []):
        bullet_lines: List[str] = []
        sec_citations: List[Dict[str, Any]] = []
        has_any_item = False

        for item in (sec.items or []):
            valid_fids = [fid for fid in dict.fromkeys(item.fact_ids or []) if fid in approved_facts and fid not in used_fids]
            if not valid_fids:
                continue
            used_fids.update(valid_fids)
            has_any_item = True

            merged_cits: List[Dict[str, Any]] = []
            for fid in valid_fids:
                merged_cits.extend(approved_facts[fid]["citations"])
            sec_citations.extend(merged_cits)

            # Omit prose summary bullet when all underlying facts render in exact TABLE / IMAGE form
            if all(approved_facts[fid]["is_exact_media_only"] for fid in valid_fids):
                continue

            badge = format_citation_badge(merged_cits, doc_name_map)
            clean_stmt = _strip_trailing_citation_brackets(item.text) or approved_facts[valid_fids[0]]["text"]
            bullet_lines.append(f"- {clean_stmt} {badge}".strip())

        if has_any_item:
            built_sections_data.append({
                "title": (sec.section_title or "Reconciled Terms").strip(),
                "committed_markdown": "\n".join(bullet_lines),
                "citations": sec_citations,
            })

    # 100% Coverage Safety Net: append any approved fact omitted by the LLM
    leftover_fids = [fid for fid in approved_facts.keys() if fid not in used_fids]
    if leftover_fids:
        extra_lines: List[str] = []
        extra_cits: List[Dict[str, Any]] = []
        for fid in leftover_fids:
            f = approved_facts[fid]
            extra_cits.extend(f["citations"])
            if not f["is_exact_media_only"]:
                stmt = _strip_trailing_citation_brackets(f["text"])
                extra_lines.append(f"- {stmt} {f['badge']}".strip())
        built_sections_data.append({
            "title": "Additional Approved Provisions",
            "committed_markdown": "\n".join(extra_lines),
            "citations": extra_cits,
        })

    # Replace raw rows with the clean organized sections for this thread
    await db.execute(delete(DeliverableSection).where(DeliverableSection.run_thread_id == thread_id))
    new_db_rows: List[DeliverableSection] = []
    for s_data in built_sections_data:
        row = DeliverableSection(
            run_thread_id=thread_id,
            category=ORGANIZED_CATEGORY_TAG,
            title=s_data["title"][:255],
            committed_markdown=s_data["committed_markdown"],
            citations_json=s_data["citations"],
        )
        db.add(row)
        new_db_rows.append(row)

    await db.commit()
    for row in new_db_rows:
        await db.refresh(row)

    doc_title = (organized.document_title if organized and organized.document_title else "Final Reconciled Deliverable").strip()
    exec_summary = (organized.executive_summary if organized and organized.executive_summary else "").strip()

    out_sections = [
        {
            "id": r.id,
            "run_thread_id": r.run_thread_id,
            "category": r.category,
            "title": r.title,
            "committed_markdown": r.committed_markdown,
            "citations": r.citations_json or [],
            "created_at": r.created_at,
        }
        for r in new_db_rows
    ]
    for s_dict in out_sections:
        _attach_media_to_section_dict(s_dict)
    full_md = compile_deliverable_markdown(doc_title, out_sections, doc_name_map, executive_summary=exec_summary)
    pdf_meta = await _persist_deliverable_pdf_and_complete_run(
        thread_id=thread_id,
        doc_title=doc_title,
        sections=out_sections,
        executive_summary=exec_summary,
        cited_doc_ids=cited_doc_ids,
        db=db,
    )

    return {
        "thread_id": thread_id,
        "organized": True,
        "document_title": doc_title,
        "executive_summary": exec_summary,
        "total_sections": len(out_sections),
        "report_markdown": full_md,
        "sections": out_sections,
        **pdf_meta,
    }
