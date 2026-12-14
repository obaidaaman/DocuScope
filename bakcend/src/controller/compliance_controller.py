import asyncio
import hashlib
import os
import shutil
import sys
from typing import Dict, Any, Optional
from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..ingestion.pipeline import run_document_ingestion
from ..models.db_models import (
    ComplianceAudit,
    DeliverableSection,
    Document,
    ReconciliationRun,
    ReviewItem,
)
from ..models.pydantic_models import ComplianceCheckRequest
from ..reconciliation.compliance import (
    check_and_broadcast_compliance,
    run_rulebook_compliance_pipeline,
)
from ..storage.s3_service import sanitize_s3_filename, upload_file_to_s3

STORAGE_DIR = os.path.join(os.getcwd(), "storage")
os.makedirs(STORAGE_DIR, exist_ok=True)


def _compute_sha256(file_path: str) -> str:
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


# get latest compliance audit for thread
async def get_compliance_audit_controller(
    thread_id: str,
    db: AsyncSession
) -> Dict[str, Any]:
    audit = await db.scalar(
        select(ComplianceAudit).where(ComplianceAudit.run_thread_id == thread_id)
    )
    if not audit:
        return {
            "thread_id": thread_id,
            "source": "Demo grounding-compliance checklist",
            "source_of_truth": "Ingested source documents and cited page text",
            "status": "NOT_RUN",
            "finalized": False,
            "source_truth_doc_id": None,
            "checks": [],
        }

    return {
        **audit.result_json,
        "checked_at": audit.checked_at,
        "finalized": audit.finalized,
        "source_truth_doc_id": audit.source_truth_doc_id,
    }


# validate source doc and run compliance check
async def start_compliance_check_controller(
    thread_id: str,
    request: ComplianceCheckRequest,
    db: AsyncSession,
) -> Dict[str, Any]:
    source_document = await db.get(Document, request.source_truth_doc_id)
    if (
        not source_document
        or source_document.status != "PARSED"
        or source_document.project_id != request.project_id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a parsed document from the active project as the source of truth."
        )

    section_count = await db.scalar(
        select(func.count(DeliverableSection.id)).where(
            DeliverableSection.run_thread_id == thread_id
        )
    )
    if not section_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Create a deliverable before starting the source-of-truth comparison."
        )

    pending_conflicts = await db.scalar(
        select(func.count(ReviewItem.id)).where(
            ReviewItem.run_thread_id == thread_id,
            ReviewItem.item_type == "CONFLICT",
            ReviewItem.status == "PENDING",
        )
    )
    if pending_conflicts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Resolve the reconciliation conflicts before selecting the source of truth."
        )

    rec_ctrl = sys.modules.get("src.controller.reconciliation_controller")
    runner = getattr(rec_ctrl, "check_and_broadcast_compliance", check_and_broadcast_compliance)
    return await runner(
        thread_id,
        request.source_truth_doc_id,
    )


# mark deliverable finalized once all reviews are resolved
async def finalize_deliverable_controller(
    thread_id: str,
    db: AsyncSession,
) -> Dict[str, Any]:
    audit = await db.scalar(
        select(ComplianceAudit).where(ComplianceAudit.run_thread_id == thread_id)
    )
    if not audit:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Run the compliance check before finalizing the deliverable."
        )
    if not audit.source_truth_doc_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Select a source-of-truth document before finalizing."
        )

    pending_count = await db.scalar(
        select(func.count(ReviewItem.id)).where(
            ReviewItem.run_thread_id == thread_id,
            ReviewItem.item_type.in_(["CONFLICT", "COMPLIANCE"]),
            ReviewItem.status == "PENDING",
        )
    )
    if pending_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Resolve all {pending_count} pending review item(s) before finalizing."
        )

    if audit.status not in ("COMPLIANT", "HUMAN_APPROVED"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Deliverable cannot be finalized while compliance status is {audit.status}."
        )

    audit.finalized = True
    audit.result_json = {**audit.result_json, "finalized": True}
    await db.commit()
    return {
        "thread_id": thread_id,
        "status": audit.status,
        "finalized": True,
    }


async def upload_and_compare_rulebook_controller(
    thread_id: str,
    file: UploadFile,
    project_id: Optional[int],
    db: AsyncSession,
) -> Dict[str, Any]:
    """
    Uploads a new Source-of-Truth / Rulebook PDF from the Deliverable page,
    ingests & tags it with `doc_type='RULEBOOK'` (for the Home Screen Rulebook badge),
    and runs the Option 1 Anatoly 4-Stage Semantic Contradiction Pipeline against
    the thread's approved & unique deliverable facts.
    """
    if not file or not file.filename or not file.filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload a valid PDF document as the Source of Truth / Rulebook.",
        )

    section_count = await db.scalar(
        select(func.count(DeliverableSection.id)).where(
            DeliverableSection.run_thread_id == thread_id
        )
    )
    if not section_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No approved facts are ready yet. Run reconciliation before uploading a Rulebook.",
        )

    pending_conflicts = await db.scalar(
        select(func.count(ReviewItem.id)).where(
            ReviewItem.run_thread_id == thread_id,
            ReviewItem.item_type == "CONFLICT",
            ReviewItem.status == "PENDING",
        )
    )
    if pending_conflicts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Resolve all initial document conflicts before running a Rulebook check.",
        )

    run_row = await db.scalar(
        select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
    )
    resolved_project_id = project_id or (run_row.project_id if run_row else None)

    temp_path = os.path.join(STORAGE_DIR, f"temp_rulebook_{thread_id}_{sanitize_s3_filename(file.filename)}")
    with open(temp_path, "wb") as buffer:
        shutil.copyfileobj(file.file, buffer)

    file_hash = _compute_sha256(temp_path)
    final_path = os.path.join(STORAGE_DIR, f"{file_hash}.pdf")

    rulebook_doc = await db.scalar(select(Document).where(Document.file_hash == file_hash))
    if rulebook_doc:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        if rulebook_doc.project_id is None and resolved_project_id is not None:
            rulebook_doc.project_id = resolved_project_id
        rulebook_doc.doc_type = "RULEBOOK"
        if not rulebook_doc.s3_key and os.path.exists(rulebook_doc.storage_path):
            s3_key = (
                f"projects/{resolved_project_id or 'general'}/rulebooks/"
                f"{rulebook_doc.id}_{sanitize_s3_filename(file.filename)}"
            )
            uploaded = await asyncio.to_thread(upload_file_to_s3, rulebook_doc.storage_path, s3_key)
            if uploaded:
                rulebook_doc.s3_key = uploaded
        await db.commit()
        await db.refresh(rulebook_doc)
    else:
        os.rename(temp_path, final_path)
        rulebook_doc = Document(
            filename=file.filename,
            file_hash=file_hash,
            storage_path=final_path,
            status="QUEUED",
            doc_type="RULEBOOK",
            project_id=resolved_project_id,
        )
        db.add(rulebook_doc)
        await db.commit()
        await db.refresh(rulebook_doc)

        s3_key = (
            f"projects/{resolved_project_id or 'general'}/rulebooks/"
            f"{rulebook_doc.id}_{sanitize_s3_filename(file.filename)}"
        )
        uploaded_key = await asyncio.to_thread(upload_file_to_s3, final_path, s3_key)
        if uploaded_key:
            rulebook_doc.s3_key = uploaded_key
            await db.commit()
            await db.refresh(rulebook_doc)

    if rulebook_doc.status != "PARSED" or not os.path.exists(rulebook_doc.storage_path):
        parse_path = rulebook_doc.storage_path if os.path.exists(rulebook_doc.storage_path) else final_path
        await run_document_ingestion(doc_id=rulebook_doc.id, file_path=parse_path)
        await db.refresh(rulebook_doc)
        if rulebook_doc.status != "PARSED":
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Failed to parse Rulebook PDF: {rulebook_doc.error_message or 'Unknown error'}",
            )
        rulebook_doc.doc_type = "RULEBOOK"
        await db.commit()

    return await run_rulebook_compliance_pipeline(
        thread_id=thread_id,
        rulebook_doc_id=rulebook_doc.id,
    )

