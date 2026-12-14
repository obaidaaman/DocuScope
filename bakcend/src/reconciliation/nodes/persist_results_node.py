import uuid
from typing import Dict, Any, List, Set
from sqlalchemy import delete, select, update

from ...database import AsyncSessionLocal
from ...models.db_models import (
    ComplianceAudit,
    ReviewItem,
    DeliverableSection,
    DocumentClaim,
    Document,
    ReconciliationRun,
)
from ...websocket.manager import ws_manager
from ...models.pydantic_models import ReconciliationState


# node 5 - save conflicts (with merged options) to review_items, and auto-approved unique + agreed facts to deliverable_sections
async def persist_results_node(state: ReconciliationState) -> Dict[str, Any]:
    thread_id = state.get("thread_id") or str(uuid.uuid4())
    if state.get("error"):
        return {"thread_id": thread_id, "review_items": []}

    verdicts = state.get("verdicts", [])
    doc_ids = state.get("doc_ids", [])

    created_review_items: List[Dict[str, Any]] = []
    async with AsyncSessionLocal() as session:
        try:
            run_row = await session.scalar(
                select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
            )
            if run_row:
                run_row.status = "REVIEW_PENDING"
            else:
                project_id = None
                if doc_ids:
                    project_id = await session.scalar(
                        select(Document.project_id)
                        .where(Document.id.in_(doc_ids), Document.project_id.is_not(None))
                        .limit(1)
                    )
                run_row = ReconciliationRun(
                    thread_id=thread_id,
                    project_id=project_id,
                    status="REVIEW_PENDING",
                )
                session.add(run_row)
                await session.flush()

            await session.execute(delete(ReviewItem).where(ReviewItem.run_thread_id == thread_id))
            await session.execute(delete(DeliverableSection).where(DeliverableSection.run_thread_id == thread_id))
            await session.execute(delete(ComplianceAudit).where(ComplianceAudit.run_thread_id == thread_id))

            # 1. Capture Step 3's already-approved unique claims BEFORE updating Step 4 agreement claims
            unique_rows = []
            if doc_ids:
                unique_stmt = (
                    select(DocumentClaim, Document.filename)
                    .join(Document, DocumentClaim.document_id == Document.id)
                    .where(
                        DocumentClaim.document_id.in_(doc_ids),
                        DocumentClaim.status == "APPROVED",
                    )
                    .order_by(DocumentClaim.document_id, DocumentClaim.page_number, DocumentClaim.id)
                )
                unique_rows = (await session.execute(unique_stmt)).all()

            # 2. Persist Step 4 Judge verdicts: Conflicts -> ReviewItem (with merged options), Agreements -> DeliverableSection
            judge_approved_claim_ids: Set[int] = set()

            for v in verdicts:
                status = v.get("status")
                topic_name = v.get("topic_name", "Untitled Topic")
                explanation = v.get("explanation", "")
                evidence = v.get("evidence", [])
                options = v.get("options", [])
                claim_ids = v.get("claim_ids", [])
                severity = v.get("severity", "NONE")

                if status == "CONFLICT":
                    item = ReviewItem(
                        run_thread_id=thread_id,
                        item_type="CONFLICT",
                        category=topic_name,
                        severity=severity,
                        summary=explanation,
                        options_json=options,
                        citations_json=evidence,
                        status="PENDING",
                    )
                    session.add(item)
                    await session.flush()
                    created_review_items.append({
                        "id": item.id,
                        "category": item.category,
                        "severity": item.severity,
                        "summary": item.summary,
                        "options": item.options_json or [],
                        "citations": item.citations_json or [],
                        "status": item.status,
                    })
                else:
                    for cid in claim_ids:
                        if isinstance(cid, int) and cid > 0:
                            judge_approved_claim_ids.add(cid)

                    section = DeliverableSection(
                        run_thread_id=thread_id,
                        category=topic_name,
                        title=topic_name,
                        committed_markdown=explanation,
                        citations_json=evidence,
                    )
                    session.add(section)

            if judge_approved_claim_ids:
                await session.execute(
                    update(DocumentClaim)
                    .where(DocumentClaim.id.in_(list(judge_approved_claim_ids)))
                    .values(status="APPROVED")
                )

            # 3. Persist Step 3 auto-approved unique claims across ALL documents (1..N)
            for cl, fname in unique_rows:
                if cl.id in judge_approved_claim_ids:
                    continue
                sec_title = cl.section_title or f"{fname} — Page {cl.page_number}"
                unique_citation = [{
                    "claim_id": cl.id,
                    "doc_id": cl.document_id,
                    "filename": fname,
                    "page_number": cl.page_number,
                    "exact_quote": cl.exact_quote,
                }]
                section = DeliverableSection(
                    run_thread_id=thread_id,
                    category=sec_title,
                    title=sec_title,
                    committed_markdown=cl.claim,
                    citations_json=unique_citation,
                )
                session.add(section)

            await session.commit()

            conflicts_count = len(created_review_items)
            agreements_count = len(verdicts) - conflicts_count

            if thread_id:
                await ws_manager.broadcast(thread_id, "STAGE_CHANGED", {
                    "stage": "REVIEW_GATE",
                    "message": f"Reconciliation graph finished. {conflicts_count} conflicts awaiting review."
                })
                await ws_manager.broadcast(thread_id, "REVIEW_GATE_READY", {
                    "thread_id": thread_id,
                    "conflicts_count": conflicts_count,
                    "agreements_count": agreements_count,
                    "review_items": created_review_items,
                    "verdicts": verdicts,
                })

            return {
                "thread_id": thread_id,
                "review_items": created_review_items,
            }
        except Exception as e:
            await session.rollback()
            error_msg = f"Persistence error: {str(e)}"
            if thread_id:
                await ws_manager.broadcast(thread_id, "PIPELINE_ERROR", {"message": error_msg})
            return {"error": error_msg}
