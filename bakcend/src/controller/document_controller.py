import os
import base64
import shutil
import hashlib
import asyncio
from typing import List, Dict, Any, Optional
from fastapi import UploadFile, HTTPException, BackgroundTasks
from fastapi.responses import FileResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from ..models.db_models import Document, DocumentChunk, Project
from ..ingestion.content_extractor import extract_page_visuals
from ..ingestion.pipeline import IMAGES_DIR, run_document_ingestion
from ..storage.s3_service import (
    upload_file_to_s3,
    generate_s3_presigned_url,
    sanitize_s3_filename,
)

STORAGE_DIR = os.path.join(os.getcwd(), "storage")
os.makedirs(STORAGE_DIR, exist_ok=True)

def compute_sha256(file_path: str) -> str:
    hasher = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hasher.update(chunk)
    return hasher.hexdigest()

async def dispatch_parallel_ingestion(tasks: List[Dict[str, Any]]):
    coroutines = [
        run_document_ingestion(doc_id=t["doc_id"], file_path=t["file_path"])
        for t in tasks
    ]
    await asyncio.gather(*coroutines, return_exceptions=True)

async def upload_documents_controller(
    files: List[UploadFile],
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    project_id: Optional[int] = None
) -> Dict[str, Any]:
    if not project_id:
        raise HTTPException(
            status_code=400,
            detail="Project ID is required. Please create or select a project folder before uploading documents."
        )

    project = await db.get(Project, project_id)
    if not project:
        raise HTTPException(
            status_code=404,
            detail=f"Project with ID {project_id} not found."
        )

    if not project.org_id:
        raise HTTPException(
            status_code=400,
            detail="Organization not found for this project. An organization must be created before starting document ingestion."
        )

    queued_tasks: List[Dict[str, Any]] = []
    response_items: List[Dict[str, Any]] = []

    for file in files:
        if not file.filename.lower().endswith(".pdf"):
            raise HTTPException(
                status_code=400,
                detail="Only PDF documents are supported"
            )

        temp_path = os.path.join(STORAGE_DIR, f"temp_{file.filename}")
        with open(temp_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        file_hash = compute_sha256(temp_path)
        final_path = os.path.join(STORAGE_DIR, f"{file_hash}.pdf")

        existing_doc = await db.scalar(
            select(Document).where(Document.file_hash == file_hash)
        )
        if existing_doc:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            if existing_doc.project_id is None:
                existing_doc.project_id = project_id
            if not existing_doc.s3_key and os.path.exists(existing_doc.storage_path):
                s3_key = f"projects/{project_id}/documents/{existing_doc.id}_{sanitize_s3_filename(file.filename)}"
                uploaded = await asyncio.to_thread(upload_file_to_s3, existing_doc.storage_path, s3_key)
                if uploaded:
                    existing_doc.s3_key = uploaded
            await db.commit()
            await db.refresh(existing_doc)
            response_items.append({
                "filename": file.filename,
                "status": "ALREADY_EXISTS",
                "document_id": existing_doc.id,
                "current_status": existing_doc.status,
                "s3_key": existing_doc.s3_key,
            })
            continue

        os.rename(temp_path, final_path)

        new_doc = Document(
            filename=file.filename,
            file_hash=file_hash,
            storage_path=final_path,
            status="QUEUED",
            project_id=project_id
        )
        db.add(new_doc)
        await db.commit()
        await db.refresh(new_doc)

        s3_key = f"projects/{project_id}/documents/{new_doc.id}_{sanitize_s3_filename(file.filename)}"
        uploaded_key = await asyncio.to_thread(upload_file_to_s3, final_path, s3_key)
        if uploaded_key:
            new_doc.s3_key = uploaded_key
            await db.commit()
            await db.refresh(new_doc)

        queued_tasks.append({
            "doc_id": new_doc.id,
            "file_path": final_path
        })
        response_items.append({
            "filename": file.filename,
            "status": "QUEUED",
            "document_id": new_doc.id,
            "s3_key": new_doc.s3_key,
        })

    if queued_tasks:
        background_tasks.add_task(dispatch_parallel_ingestion, queued_tasks)

    return {
        "message": f"{len(queued_tasks)} document(s) accepted and queued for ingestion",
        "documents": response_items
    }

async def get_document_status_controller(
    document_id: int,
    db: AsyncSession
) -> Dict[str, Any]:
    doc = await db.get(Document, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    chunks_query = select(DocumentChunk).where(DocumentChunk.document_id == document_id)
    result = await db.execute(chunks_query)
    chunks_count = len(result.scalars().all())

    return {
        "id": doc.id,
        "filename": doc.filename,
        "status": doc.status,
        "chunks_count": chunks_count,
        "error_message": doc.error_message,
        "created_at": doc.created_at
    }

async def get_document_chunks_controller(
    document_id: int,
    db: AsyncSession
) -> Dict[str, Any]:
    doc = await db.get(Document, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    chunks_query = (
        select(DocumentChunk)
        .where(DocumentChunk.document_id == document_id)
        .order_by(DocumentChunk.chunk_index)
    )
    result = await db.execute(chunks_query)
    chunks = result.scalars().all()

    return {
        "document_id": doc.id,
        "filename": doc.filename,
        "total_chunks": len(chunks),
        "chunks": [
            {
                "chunk_index": c.chunk_index,
                "page_number": c.page_number,
                "raw_text_preview": (
                    c.raw_text[:200] + "..." if len(c.raw_text) > 200
                    else (c.raw_text or ("[Table / Visual Page]" if (c.tables_html or c.image_facts) else ""))
                ),
                "tables_html": c.tables_html if c.tables_html is not None else [],
                "image_facts": c.image_facts if getattr(c, "image_facts", None) is not None else [],
                "has_tables": bool(c.tables_html),
                "has_images": bool(getattr(c, "image_facts", None)) or c.has_images,
                "searchable_content_preview": c.searchable_content[:200] + "..."
            }
            for c in chunks
        ]
    }

async def retry_document_controller(
    document_id: int,
    background_tasks: BackgroundTasks,
    db: AsyncSession
) -> Dict[str, Any]:
    doc = await db.get(Document, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.status not in ["FAILED", "QUEUED"]:
        return {"message": f"Document is in status '{doc.status}', retry not required."}

    doc.status = "QUEUED"
    doc.error_message = None
    await db.commit()

    background_tasks.add_task(
        run_document_ingestion,
        doc_id=doc.id,
        file_path=doc.storage_path
    )

    return {"message": f"Document ID {doc.id} queued for retry."}


async def download_document_controller(
    document_id: int,
    db: AsyncSession,
    inline: bool = True,
):
    doc = await db.get(Document, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    if doc.s3_key:
        signed_url = await asyncio.to_thread(
            generate_s3_presigned_url,
            doc.s3_key,
            doc.filename,
            inline,
        )
        if signed_url:
            return RedirectResponse(url=signed_url, status_code=307)

    if doc.storage_path and os.path.exists(doc.storage_path):
        disposition = "inline" if inline else "attachment"
        return FileResponse(
            path=doc.storage_path,
            media_type="application/pdf",
            filename=doc.filename,
            content_disposition_type=disposition,
        )

    raise HTTPException(status_code=404, detail="Stored PDF file could not be found.")


async def get_document_page_image_controller(
    document_id: int,
    page_number: int,
    image_index: int,
    db: AsyncSession,
):
    doc = await db.get(Document, document_id)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")

    chunk = await db.scalar(
        select(DocumentChunk).where(
            DocumentChunk.document_id == document_id,
            DocumentChunk.page_number == page_number,
        )
    )
    meta = (chunk.metadata_info or {}) if chunk else {}
    assets = meta.get("image_assets") or []
    asset = next(
        (a for a in assets if isinstance(a, dict) and a.get("img_index") == image_index),
        None,
    )

    img_fname = f"doc_{document_id}_p{page_number}_img{image_index}.jpg"
    if asset:
        if asset.get("s3_key"):
            signed_url = await asyncio.to_thread(
                generate_s3_presigned_url,
                asset["s3_key"],
                img_fname,
                True,
                3600,
                "image/jpeg",
            )
            if signed_url:
                return RedirectResponse(url=signed_url, status_code=307)

        local_p = asset.get("local_path")
        if local_p and os.path.exists(local_p):
            return FileResponse(path=local_p, media_type="image/jpeg", filename=img_fname)

    # Fallback for pre-existing ingested PDFs: crop page visual on demand and cache locally
    fallback_path = os.path.join(IMAGES_DIR, img_fname)
    if os.path.exists(fallback_path):
        return FileResponse(path=fallback_path, media_type="image/jpeg", filename=img_fname)

    if doc.storage_path and os.path.exists(doc.storage_path):
        crops_b64 = await asyncio.to_thread(extract_page_visuals, doc.storage_path, page_number, [])
        if 0 <= image_index < len(crops_b64):
            img_bytes = base64.b64decode(crops_b64[image_index])
            with open(fallback_path, "wb") as f:
                f.write(img_bytes)
            return Response(content=img_bytes, media_type="image/jpeg")

    raise HTTPException(status_code=404, detail="Extracted visual image not found.")
