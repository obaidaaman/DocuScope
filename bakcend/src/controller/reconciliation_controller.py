import asyncio
import os
import uuid
import hashlib
from typing import Dict, Any, List, Optional, Set
from fastapi import HTTPException, status
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.db_models import (
    ComplianceAudit,
    DeliverableSection,
    Document,
    DocumentClaim,
    ReconciliationRun,
    ReviewItem,
)
from ..storage.s3_service import generate_s3_presigned_url
from ..models.pydantic_models import (
    ComplianceCheckRequest,
    ReconciliationRequest,
    ReconciliationResponse,
    JudgeVerdict,
    ResolveReviewItemsRequest
)
from ..reconciliation.compliance import check_and_broadcast_compliance
from ..reconciliation.clusterer import build_topic_clusters
from ..reconciliation.deliverable_builder import (
    ORGANIZED_CATEGORY_TAG,
    build_final_deliverable,
    compile_deliverable_markdown,
)
from ..reconciliation.deliverable_media import enrich_deliverable_sections_with_exact_media
from ..reconciliation.graph import reconciliation_graph
from .compliance_controller import (
    get_compliance_audit_controller,
    start_compliance_check_controller,
    finalize_deliverable_controller,
)

async def preview_clusters_controller(
    request: ReconciliationRequest,
    db: AsyncSession
) -> Dict[str, Any]:
    stmt = select(Document.id, Document.filename, Document.status).where(Document.id.in_(request.doc_ids))
    res = await db.execute(stmt)
    found_docs = res.fetchall()

    if len(found_docs) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At least 2 valid documents must be provided. Found: {[d[0] for d in found_docs]}"
        )

    clusters = await build_topic_clusters(
        db=db,
        doc_ids=request.doc_ids,
        similarity_threshold=request.similarity_threshold,
        max_pairs=request.max_pairs
    )

    return {
        "doc_ids": request.doc_ids,
        "total_clusters": len(clusters),
        "clusters": [c.model_dump() for c in clusters]
    }

async def upsert_reconciliation_run(
    db: AsyncSession,
    thread_id: str,
    project_id: Optional[int],
    run_status: str = "RUNNING",
) -> None:
    existing = await db.scalar(
        select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
    )
    if existing:
        existing.status = run_status
        if project_id is not None:
            existing.project_id = project_id
    else:
        db.add(ReconciliationRun(
            thread_id=thread_id,
            project_id=project_id,
            status=run_status,
        ))
    await db.commit()


async def run_reconciliation_controller(
    request: ReconciliationRequest,
    db: AsyncSession
) -> ReconciliationResponse:
    stmt = select(Document.id, Document.filename, Document.status, Document.project_id).where(Document.id.in_(request.doc_ids))
    res = await db.execute(stmt)
    found_docs = res.fetchall()

    if len(found_docs) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"At least 2 valid documents must be provided. Found: {[d[0] for d in found_docs]}"
        )

    thread_id = request.thread_id or str(uuid.uuid4())
    project_id = next((d[3] for d in found_docs if d[3] is not None), None)
    await upsert_reconciliation_run(db, thread_id=thread_id, project_id=project_id, run_status="RUNNING")

    initial_state = {
        "thread_id": thread_id,
        "doc_ids": request.doc_ids,
        "doc_paths": None,
        "similarity_threshold": request.similarity_threshold,
        "max_pairs": request.max_pairs,
        "clusters": [],
        "verdicts": [],
        "review_items": [],
        "error": None
    }

    final_state = await reconciliation_graph.ainvoke(initial_state)

    if final_state.get("error"):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=final_state["error"]
        )

    raw_verdicts = final_state.get("verdicts", [])
    verdicts = [JudgeVerdict(**v) for v in raw_verdicts]
    clusters = final_state.get("clusters", [])

    conflicts = sum(1 for v in verdicts if v.status == "CONFLICT")
    agreements = sum(1 for v in verdicts if v.status == "AGREEMENT")
    final_thread_id = final_state.get("thread_id") or thread_id

    return ReconciliationResponse(
        thread_id=final_thread_id,
        total_dabbe=len(clusters),
        conflicts_count=conflicts,
        agreements_count=agreements,
        verdicts=verdicts,
        dabbe_preview=clusters
    )

async def get_review_items_controller(
    thread_id: str,
    db: AsyncSession
) -> List[Dict[str, Any]]:
    stmt = (
        select(ReviewItem)
        .where(ReviewItem.run_thread_id == thread_id)
        .order_by(ReviewItem.id)
    )
    res = await db.execute(stmt)
    items = res.scalars().all()
    return [
        {
            "id": item.id,
            "run_thread_id": item.run_thread_id,
            "item_type": item.item_type,
            "category": item.category,
            "severity": item.severity,
            "summary": item.summary,
            "options": item.options_json or [],
            "citations": item.citations_json,
            "status": item.status,
            "resolution_notes": item.resolution_notes,
            "created_at": item.created_at
        }
        for item in items
    ]

async def get_deliverable_sections_controller(
    thread_id: str,
    db: AsyncSession
) -> List[Dict[str, Any]]:
    stmt = (
        select(DeliverableSection)
        .where(DeliverableSection.run_thread_id == thread_id)
        .order_by(DeliverableSection.id)
    )
    res = await db.execute(stmt)
    sections = res.scalars().all()

    cited_doc_ids = {
        c.get("doc_id")
        for s in sections
        for c in (s.citations_json or [])
        if isinstance(c, dict) and isinstance(c.get("doc_id"), int)
    }
    doc_name_map: Dict[int, str] = {}
    if cited_doc_ids:
        doc_res = await db.execute(
            select(Document.id, Document.filename).where(Document.id.in_(cited_doc_ids))
        )
        doc_name_map = {d_id: fname for d_id, fname in doc_res.all()}

    out = []
    for s in sections:
        cits = []
        for c in (s.citations_json or []):
            if isinstance(c, dict):
                c_copy = dict(c)
                if not c_copy.get("filename") and c_copy.get("doc_id") in doc_name_map:
                    c_copy["filename"] = doc_name_map[c_copy["doc_id"]]
                cits.append(c_copy)
        out.append({
            "id": s.id,
            "run_thread_id": s.run_thread_id,
            "category": s.category,
            "title": s.title,
            "committed_markdown": s.committed_markdown,
            "citations": cits,
            "created_at": s.created_at,
        })
    is_organized = bool(out) and all(item["category"] == ORGANIZED_CATEGORY_TAG for item in out)
    return await enrich_deliverable_sections_with_exact_media(out, db, is_organized=is_organized)


async def build_final_deliverable_controller(
    thread_id: str,
    db: AsyncSession,
    force_rebuild: bool = False,
) -> Dict[str, Any]:
    try:
        return await build_final_deliverable(thread_id=thread_id, db=db, force_rebuild=force_rebuild)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))


async def download_report_pdf_controller(
    thread_id: str,
    db: AsyncSession,
    inline: bool = True,
):
    run_row = await db.scalar(
        select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
    )
    if not run_row or run_row.status != "COMPLETED":
        # Attempt to build on the fly if conflicts are resolved
        await build_final_deliverable_controller(thread_id=thread_id, db=db, force_rebuild=False)
        run_row = await db.scalar(
            select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
        )

    if not run_row:
        raise HTTPException(status_code=404, detail="Deliverable report not found for this thread.")

    filename = run_row.report_filename or f"Deliverable_{thread_id}.pdf"
    if run_row.report_s3_key:
        signed_url = await asyncio.to_thread(
            generate_s3_presigned_url,
            run_row.report_s3_key,
            filename,
            inline,
        )
        if signed_url:
            return RedirectResponse(url=signed_url, status_code=307)

    if run_row.report_local_path and os.path.exists(run_row.report_local_path):
        disposition = "inline" if inline else "attachment"
        return FileResponse(
            path=run_row.report_local_path,
            media_type="application/pdf",
            filename=filename,
            content_disposition_type=disposition,
        )

    raise HTTPException(status_code=404, detail="Deliverable PDF file could not be found.")


# compile all deliverable sections into a single comprehensive report
async def get_deliverable_report_controller(
    thread_id: str,
    db: AsyncSession
) -> Dict[str, Any]:
    sections = await get_deliverable_sections_controller(thread_id, db)
    doc_name_map = {
        c["doc_id"]: c["filename"]
        for s in sections
        for c in (s.get("citations") or [])
        if isinstance(c, dict) and c.get("doc_id") and c.get("filename")
    }
    full_markdown = compile_deliverable_markdown("Final Reconciled Deliverable", sections, doc_name_map)
    return {
        "thread_id": thread_id,
        "total_sections": len(sections),
        "report_markdown": full_markdown,
        "sections": sections,
    }


# handle phase 2 compliance item resolution on raw approved facts before Step 6 final deliverable build
async def _resolve_compliance_review_item(
    thread_id: str,
    item: ReviewItem,
    res_action: Any,
    db: AsyncSession
) -> None:
    options_list = getattr(item, "options_json", None) or []
    target_section_ids: List[int] = []
    violating_claim_ids: List[int] = []
    adopted_rule_ids: List[int] = []

    for opt in options_list:
        if isinstance(opt, dict) and opt.get("target_section_ids"):
            target_section_ids = sorted({
                int(sid) for sid in (opt.get("target_section_ids") or []) if isinstance(sid, int) and sid > 0
            })
            violating_claim_ids = sorted({
                int(cid) for cid in (opt.get("violating_claim_ids") or []) if isinstance(cid, int) and cid > 0
            })
            if opt.get("adopted_rule_ids"):
                adopted_rule_ids = sorted({
                    int(rid) for rid in (opt.get("adopted_rule_ids") or []) if isinstance(rid, int) and rid > 0
                })
            break

    # Pre-build Rulebook raw fact & claim-status resolution
    if target_section_ids:
        primary_section = await db.get(DeliverableSection, target_section_ids[0])
        if not primary_section:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Approved fact '{item.category}' was not found.",
            )
        extra_section_ids = target_section_ids[1:]
        chosen_opt_id = getattr(res_action, "chosen_option_id", None)

        # 1. Keep Deliverable Fact As-Is (Approved Exception / Waiver)
        if res_action.action == "APPROVE_AS_IS" or (
            res_action.action == "APPROVE_DOC" and chosen_opt_id == "opt_keep_deliverable"
        ):
            content_hash = hashlib.sha256((primary_section.committed_markdown or "").encode("utf-8")).hexdigest()
            item.resolution_notes = f"Action: APPROVE_AS_IS (Waiver) | SHA256:{content_hash}"
            return

        # 2. Adopt Rulebook Rule (Violating claims -> REJECTED, Rulebook rules -> APPROVED)
        if res_action.action == "APPROVE_DOC":
            adopt_opt = next(
                (
                    o for o in options_list
                    if isinstance(o, dict)
                    and (o.get("option_id") == chosen_opt_id or o.get("option_id") == "opt_adopt_rulebook")
                ),
                None,
            )
            if not adopt_opt:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No Rulebook option found to adopt.",
                )

            if violating_claim_ids:
                await db.execute(
                    update(DocumentClaim)
                    .where(DocumentClaim.id.in_(violating_claim_ids))
                    .values(status="REJECTED")
                )
            if adopted_rule_ids:
                await db.execute(
                    update(DocumentClaim)
                    .where(DocumentClaim.id.in_(adopted_rule_ids))
                    .values(status="APPROVED")
                )

            clause = (adopt_opt.get("option_label") or "").strip()
            rule_cits = adopt_opt.get("citations") or []
            primary_section.title = item.category
            primary_section.committed_markdown = clause
            primary_section.citations_json = rule_cits

            if extra_section_ids:
                await db.execute(
                    delete(DeliverableSection).where(DeliverableSection.id.in_(extra_section_ids))
                )

            content_hash = hashlib.sha256(clause.encode("utf-8")).hexdigest()
            item.resolution_notes = f"Action: ADOPT_RULEBOOK | {clause} | SHA256:{content_hash}"
            return

        # 3. Custom Compliant Clause (Violating claims -> REJECTED, custom fact stored)
        if res_action.action == "CUSTOM_RESOLUTION" and res_action.custom_text:
            clean_custom = res_action.custom_text.strip()
            if violating_claim_ids:
                await db.execute(
                    update(DocumentClaim)
                    .where(DocumentClaim.id.in_(violating_claim_ids))
                    .values(status="REJECTED")
                )
            primary_section.title = item.category
            primary_section.committed_markdown = (
                f"**Analyst Approved Compliance Resolution:**\n\n{clean_custom}"
            )
            primary_section.citations_json = []
            if extra_section_ids:
                await db.execute(
                    delete(DeliverableSection).where(DeliverableSection.id.in_(extra_section_ids))
                )
            content_hash = hashlib.sha256(primary_section.committed_markdown.encode("utf-8")).hexdigest()
            item.resolution_notes = f"Action: CUSTOM_RESOLUTION | {clean_custom} | SHA256:{content_hash}"
            return

        # 4. Reject / Remove Violating Fact (Violating claims -> REJECTED, raw fact deleted)
        if res_action.action == "REJECT":
            if violating_claim_ids:
                await db.execute(
                    update(DocumentClaim)
                    .where(DocumentClaim.id.in_(violating_claim_ids))
                    .values(status="REJECTED")
                )
            await db.execute(
                delete(DeliverableSection).where(DeliverableSection.id.in_(target_section_ids))
            )
            item.resolution_notes = "Action: REJECT | Violating fact excluded from deliverable"
            return

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose adopt rulebook rule, keep as-is, custom resolution, or reject.",
        )

    # Legacy section-level compliance fallback
    section_result = await db.execute(
        select(DeliverableSection).where(
            DeliverableSection.run_thread_id == thread_id,
            DeliverableSection.category == item.category,
        )
    )
    section = section_result.scalar_one_or_none()
    if not section:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Deliverable section {item.category} was not found."
        )

    if res_action.action == "APPROVE_AS_IS":
        content_hash = hashlib.sha256(
            section.committed_markdown.encode("utf-8")
        ).hexdigest()
        item.resolution_notes = f"Action: APPROVE_AS_IS | SHA256:{content_hash}"

    elif res_action.action == "CUSTOM_RESOLUTION" and res_action.custom_text:
        section.title = item.category
        section.committed_markdown = (
            "**Analyst Approved Compliance Resolution:**\n\n"
            f"{res_action.custom_text}"
        )
        section.citations_json = []
        content_hash = hashlib.sha256(
            section.committed_markdown.encode("utf-8")
        ).hexdigest()
        item.resolution_notes = f"Action: CUSTOM_RESOLUTION | SHA256:{content_hash}"

    elif res_action.action == "REJECT":
        section.title = f"{item.category} (Rejected)"
        section.committed_markdown = (
            "**Clause Rejected / Omitted:**\n\n"
            "An analyst rejected this section during compliance review and omitted "
            "it from the final deliverable."
        )
        section.citations_json = []
        content_hash = hashlib.sha256(
            section.committed_markdown.encode("utf-8")
        ).hexdigest()
        item.resolution_notes = f"Action: REJECT | SHA256:{content_hash}"

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose approve as-is, provide a custom resolution, or reject the section."
        )


# handle phase 1 reconciliation conflict resolution, sync document_claims.status, and update deliverable_sections
async def _resolve_initial_conflict_item(
    thread_id: str,
    item: ReviewItem,
    res_action: Any,
    db: AsyncSession
) -> None:
    if res_action.action == "APPROVE_AS_IS":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Approve-as-is is only available for compliance review items."
        )

    options_list = getattr(item, "options_json", None) or []
    citations_list = getattr(item, "citations_json", None) or []

    # Collect every claim_id participating in this conflict across all options/citations
    all_conflict_claim_ids: Set[int] = set()
    for opt in options_list:
        if isinstance(opt, dict):
            for cid in (opt.get("claim_ids") or []):
                if isinstance(cid, int) and cid > 0:
                    all_conflict_claim_ids.add(cid)
            for cit in (opt.get("citations") or []):
                cid = cit.get("claim_id") if isinstance(cit, dict) else None
                if isinstance(cid, int) and cid > 0:
                    all_conflict_claim_ids.add(cid)
    for cit in citations_list:
        cid = cit.get("claim_id") if isinstance(cit, dict) else None
        if isinstance(cid, int) and cid > 0:
            all_conflict_claim_ids.add(cid)

    section_title = item.category
    matching_citations: List[Dict[str, Any]] = []
    committed_text = ""

    # 1. APPROVE_DOC: Adopt 1 winning option/doc (winner claims -> APPROVED, all other options -> REJECTED)
    if res_action.action == "APPROVE_DOC" and (res_action.chosen_option_id or res_action.chosen_doc_id):
        chosen_opt_id = getattr(res_action, "chosen_option_id", None)
        winning_opt = None

        if options_list:
            if chosen_opt_id:
                winning_opt = next(
                    (o for o in options_list if isinstance(o, dict) and o.get("option_id") == chosen_opt_id),
                    None,
                )
            if winning_opt is None and res_action.chosen_doc_id:
                winning_opt = next(
                    (
                        o for o in options_list
                        if isinstance(o, dict)
                        and any(
                            isinstance(c, dict) and c.get("doc_id") == res_action.chosen_doc_id
                            for c in (o.get("citations") or [])
                        )
                    ),
                    None,
                )

        winning_claim_ids: Set[int] = set()

        if winning_opt is not None:
            for cid in (winning_opt.get("claim_ids") or []):
                if isinstance(cid, int) and cid > 0:
                    winning_claim_ids.add(cid)
            matching_citations = list(winning_opt.get("citations") or [])
            for cit in matching_citations:
                cid = cit.get("claim_id") if isinstance(cit, dict) else None
                if isinstance(cid, int) and cid > 0:
                    winning_claim_ids.add(cid)

            doc_labels = list(dict.fromkeys(
                (c.get("filename") or f"Doc #{c.get('doc_id')}")
                for c in matching_citations
                if isinstance(c, dict)
            ))
            adopted_label = ", ".join(doc_labels) if doc_labels else (chosen_opt_id or "Selected Option")
            committed_text = (winning_opt.get("option_label") or "").strip()
            if not committed_text and matching_citations:
                quotes_text = "\n\n".join(
                    f'"{c.get("exact_quote")}"' for c in matching_citations if c.get("exact_quote")
                )
                committed_text = f"**Adopted Term from {adopted_label}:**\n\n{quotes_text}"
            item.resolution_notes = f"Action: APPROVE_DOC | Adopted: {adopted_label}"
        else:
            chosen_doc = await db.get(Document, res_action.chosen_doc_id) if res_action.chosen_doc_id else None
            doc_name = chosen_doc.filename if chosen_doc else f"Doc #{res_action.chosen_doc_id}"
            matching_citations = [
                c for c in citations_list
                if isinstance(c, dict) and c.get("doc_id") == res_action.chosen_doc_id
            ]
            for cit in matching_citations:
                cid = cit.get("claim_id")
                if isinstance(cid, int) and cid > 0:
                    winning_claim_ids.add(cid)

            if matching_citations:
                quotes_text = "\n\n".join(
                    f'"{c.get("exact_quote")}"' for c in matching_citations if c.get("exact_quote")
                )
                committed_text = f"**Adopted Term from {doc_name}:**\n\n{quotes_text}"
            else:
                committed_text = f"**Adopted Term from {doc_name}**"
            item.resolution_notes = f"Action: APPROVE_DOC | Adopted: {doc_name}"

        losing_claim_ids = all_conflict_claim_ids - winning_claim_ids
        if winning_claim_ids:
            await db.execute(
                update(DocumentClaim)
                .where(DocumentClaim.id.in_(list(winning_claim_ids)))
                .values(status="APPROVED")
            )
        if losing_claim_ids:
            await db.execute(
                update(DocumentClaim)
                .where(DocumentClaim.id.in_(list(losing_claim_ids)))
                .values(status="REJECTED")
            )

    # 2. CUSTOM_RESOLUTION: Analyst provided explicit negotiated clause
    elif res_action.action == "CUSTOM_RESOLUTION" and res_action.custom_text:
        if all_conflict_claim_ids:
            await db.execute(
                update(DocumentClaim)
                .where(DocumentClaim.id.in_(list(all_conflict_claim_ids)))
                .values(status="REJECTED")
            )
        committed_text = f"**Analyst Negotiated Resolution:**\n\n{res_action.custom_text}"
        matching_citations = []
        item.resolution_notes = f"Action: CUSTOM_RESOLUTION | {res_action.custom_text}"

    # 3. REJECT: All options/claims in this conflict are marked REJECTED and omitted from deliverable
    elif res_action.action == "REJECT":
        if all_conflict_claim_ids:
            await db.execute(
                update(DocumentClaim)
                .where(DocumentClaim.id.in_(list(all_conflict_claim_ids)))
                .values(status="REJECTED")
            )
        await db.execute(
            delete(DeliverableSection).where(
                DeliverableSection.run_thread_id == thread_id,
                DeliverableSection.category == item.category,
            )
        )
        item.resolution_notes = "Action: REJECT | Excluded from Deliverable"
        return

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a winning option/document to adopt or reject the conflict."
        )

    # Idempotent: Update existing DeliverableSection or insert a new one for approved conflict winner
    stmt = select(DeliverableSection).where(
        DeliverableSection.run_thread_id == thread_id,
        DeliverableSection.category == item.category
    )
    res = await db.execute(stmt)
    existing_section = res.scalar_one_or_none()

    if existing_section:
        existing_section.title = section_title
        existing_section.committed_markdown = committed_text
        existing_section.citations_json = matching_citations
    else:
        new_section = DeliverableSection(
            run_thread_id=thread_id,
            category=item.category,
            title=section_title,
            committed_markdown=committed_text,
            citations_json=matching_citations
        )
        db.add(new_section)


# refresh compliance audit counts if a compliance item was resolved
async def _update_audit_after_resolution(
    thread_id: str,
    db: AsyncSession
) -> Dict[str, Any] | None:
    audit = await db.scalar(
        select(ComplianceAudit).where(
            ComplianceAudit.run_thread_id == thread_id
        )
    )
    if not audit or not audit.source_truth_doc_id:
        return None

    review_result = await db.execute(
        select(ReviewItem).where(
            ReviewItem.run_thread_id == thread_id,
            ReviewItem.item_type.in_(["CONFLICT", "COMPLIANCE"]),
        )
    )
    review_items = review_result.scalars().all()
    pending_conflicts = sum(
        item.status == "PENDING" and item.item_type == "CONFLICT"
        for item in review_items
    )
    pending_compliance = sum(
        item.status == "PENDING" and item.item_type == "COMPLIANCE"
        for item in review_items
    )
    audit.status = (
        "PENDING_REVIEW" if pending_conflicts
        else "PENDING_COMPLIANCE_REVIEW" if pending_compliance
        else "HUMAN_APPROVED"
    )
    audit.finalized = False
    audit.result_json = {
        **audit.result_json,
        "status": audit.status,
        "finalized": False,
        "pending_conflicts": pending_conflicts,
        "pending_compliance_reviews": pending_compliance,
        "compliance_review_items": [
            {
                "id": item.id,
                "category": item.category,
                "summary": item.summary,
                "status": item.status,
                "resolution_notes": item.resolution_notes,
            }
            for item in review_items
            if item.item_type == "COMPLIANCE"
        ],
    }
    await db.commit()
    return audit.result_json


async def resolve_review_items_controller(
    request: ResolveReviewItemsRequest,
    db: AsyncSession
) -> Dict[str, Any]:
    resolved_count = 0
    resolved_compliance_item = False

    for res_action in request.resolutions:
        item = await db.get(ReviewItem, res_action.review_item_id)
        if not item or item.run_thread_id != request.thread_id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Review item {res_action.review_item_id} was not found for this run."
            )

        item.status = "RESOLVED"
        if item.item_type == "COMPLIANCE":
            resolved_compliance_item = True
            await _resolve_compliance_review_item(request.thread_id, item, res_action, db)
        else:
            await _resolve_initial_conflict_item(request.thread_id, item, res_action, db)

        resolved_count += 1

    await db.commit()

    compliance_audit = None
    if resolved_compliance_item:
        compliance_audit = await _update_audit_after_resolution(request.thread_id, db)

    return {
        "thread_id": request.thread_id,
        "resolved_items_count": resolved_count,
        "status": "COMPLETED",
        "compliance_audit": compliance_audit,
    }
