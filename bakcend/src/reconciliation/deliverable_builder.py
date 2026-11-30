import asyncio
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Set
from langchain_openai import ChatOpenAI
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from dotenv import load_dotenv

from ..models.db_models import (
    DeliverableSection,
    Document,
    DocumentClaim,
    Project,
    ReconciliationRun,
    ReviewItem,
)
from ..models.pydantic_models import OrganizedDeliverableOutput
from ..storage.pdf_generator import render_deliverable_pdf_bytes
from ..storage.s3_service import sanitize_s3_filename, upload_bytes_to_s3

load_dotenv()

REPORTS_DIR = os.path.join(os.getcwd(), "storage", "reports")
os.makedirs(REPORTS_DIR, exist_ok=True)

DELIVERABLE_MODEL = os.getenv("OPENAI_DELIVERABLE_MODEL") or os.getenv("OPENAI_EXTRACTOR_MODEL", "gpt-4o-mini")
_deliverable_base = ChatOpenAI(model=DELIVERABLE_MODEL, temperature=0)
deliverable_organizer_llm = _deliverable_base.with_structured_output(OrganizedDeliverableOutput)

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
        body = (s.get("committed_markdown") or "").strip()
        cits = s.get("citations") or []

        # If this section hasn't had inline `[Document Name, Page X]` badges embedded yet, append them
        if s.get("category") != ORGANIZED_CATEGORY_TAG and cits:
            badge = format_citation_badge(cits, doc_name_map)
            lines.append(f"- {body} {badge}".strip())
        else:
            for c in cits:
                if isinstance(c, dict) and not c.get("filename") and c.get("doc_id") in doc_name_map:
                    c["filename"] = doc_name_map[c["doc_id"]]
            lines.append(body)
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
            ReviewItem.item_type == "CONFLICT",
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

    # Cross-check `document_claims` so ZERO `REJECTED` claims can ever enter Step 6
    referenced_claim_ids: Set[int] = {
        c.get("claim_id")
        for s in sec_rows
        for c in (s.citations_json or [])
        if isinstance(c, dict) and isinstance(c.get("claim_id"), int)
    }
    rejected_claim_ids: Set[int] = set()
    if referenced_claim_ids:
        rej_rows = (
            await db.execute(
                select(DocumentClaim.id).where(
                    DocumentClaim.id.in_(referenced_claim_ids),
                    DocumentClaim.status == "REJECTED",
                )
            )
        ).scalars().all()
        rejected_claim_ids = set(rej_rows)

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
        approved_facts[fact_idx] = {
            "topic": s.title or s.category or "Approved Fact",
            "text": body,
            "citations": raw_cits,
            "badge": badge,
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

        for item in (sec.items or []):
            valid_fids = [fid for fid in dict.fromkeys(item.fact_ids or []) if fid in approved_facts and fid not in used_fids]
            if not valid_fids:
                continue
            used_fids.update(valid_fids)

            merged_cits: List[Dict[str, Any]] = []
            for fid in valid_fids:
                merged_cits.extend(approved_facts[fid]["citations"])

            badge = format_citation_badge(merged_cits, doc_name_map)
            clean_stmt = _strip_trailing_citation_brackets(item.text) or approved_facts[valid_fids[0]]["text"]
            bullet_lines.append(f"- {clean_stmt} {badge}".strip())
            sec_citations.extend(merged_cits)

        if bullet_lines:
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
            stmt = _strip_trailing_citation_brackets(f["text"])
            extra_lines.append(f"- {stmt} {f['badge']}".strip())
            extra_cits.extend(f["citations"])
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
