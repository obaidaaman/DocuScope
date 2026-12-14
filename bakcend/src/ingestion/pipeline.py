import asyncio
import base64
import os
from typing import List, Dict, Any
from sqlalchemy import delete

from ..database import AsyncSessionLocal
from ..models.db_models import Document, DocumentChunk, DocumentClaim
from ..models.llm_provider import openai_client, EMBEDDING_MODEL
from ..storage.s3_service import upload_bytes_to_s3
from .partitioner import partition_pdf_by_page
from .content_extractor import extract_chunk_details
from .summarizer import extract_image_facts, generate_ai_summary_if_needed

IMAGES_DIR = os.path.join(os.getcwd(), "storage", "images")
os.makedirs(IMAGES_DIR, exist_ok=True)


async def run_document_ingestion(doc_id: int, file_path: str):
    """
    Step 1 Ingestion Pipeline for a single PDF document:
    Page-by-Page Partitioning -> HTML Table Preservation -> Vision AI Image Facts ->
    Batch Embeddings -> PostgreSQL (`tables_html=[]`, `image_facts=[]` when empty).
    """
    print(f"[INGESTION START] Doc ID: {doc_id} | Path: {file_path}")

    async with AsyncSessionLocal() as session:
        doc = await session.get(Document, doc_id)
        if not doc:
            print(f"ERROR Doc ID {doc_id} not found in database.")
            return

        doc.status = "PROCESSING"
        await session.commit()

        try:
            # Step 1: Partition PDF page-by-page in background thread (non-blocking)
            pages = await asyncio.to_thread(partition_pdf_by_page, file_path)

            if not pages:
                raise ValueError("No pages or content could be extracted from document.")

            chunk_records: List[Dict[str, Any]] = []
            texts_to_embed: List[str] = []

            # Step 2: Per-page details, Vision AI image facts, exact image persistence, and searchable content
            for i, page_bucket in enumerate(pages):
                details = await asyncio.to_thread(extract_chunk_details, page_bucket, file_path)
                page_num = details["page_number"]
                raw_images_b64: List[str] = details["images"] or []

                image_facts: List[str] = []
                image_assets: List[Dict[str, Any]] = []

                for img_idx, img_b64 in enumerate(raw_images_b64):
                    img_bytes = base64.b64decode(img_b64)
                    img_fname = f"doc_{doc_id}_p{page_num}_img{img_idx}.jpg"
                    local_img_path = os.path.join(IMAGES_DIR, img_fname)
                    with open(local_img_path, "wb") as img_f:
                        img_f.write(img_bytes)

                    s3_img_key = f"projects/{doc.project_id or 'general'}/images/{img_fname}"
                    uploaded_img_key = await asyncio.to_thread(
                        upload_bytes_to_s3,
                        img_bytes,
                        s3_img_key,
                        "image/jpeg",
                    )
                    per_img_facts = await extract_image_facts(
                        images=[img_b64],
                        page_text=details["text"],
                        page_number=page_num,
                    )
                    image_facts.extend(per_img_facts)
                    image_assets.append({
                        "img_index": img_idx,
                        "local_path": local_img_path,
                        "s3_key": uploaded_img_key,
                        "url": f"/documents/{doc_id}/pages/{page_num}/images/{img_idx}",
                        "facts": per_img_facts,
                    })

                searchable_content = await generate_ai_summary_if_needed(
                    text=details["text"],
                    tables=details["tables"],
                    image_facts=image_facts,
                    page_number=page_num,
                )

                tables_list: List[str] = list(details["tables"]) if details["tables"] else []

                chunk_records.append({
                    "chunk_index": i,
                    "page_number": page_num,
                    "searchable_content": searchable_content,
                    "raw_text": details["text"],
                    "tables_html": tables_list,
                    "image_facts": image_facts,
                    "has_images": len(image_assets) > 0 or len(image_facts) > 0,
                    "metadata_info": {
                        "filename": doc.filename,
                        "types": details["types"],
                        "pages_spanned": [page_num],
                        "image_assets": image_assets,
                    },
                })

                texts_to_embed.append(searchable_content)

            # Step 3: Batch Embeddings via OpenAI
            print(f"Generating embeddings for {len(texts_to_embed)} page(s) (Doc {doc_id})...")
            emb_response = await openai_client.embeddings.create(
                model=EMBEDDING_MODEL,
                input=texts_to_embed,
            )
            embeddings = [item.embedding for item in emb_response.data]

            # Step 4: Save 1 row per page to PostgreSQL document_chunks table
            db_chunks = []
            for record, emb in zip(chunk_records, embeddings):
                db_chunks.append(DocumentChunk(
                    document_id=doc_id,
                    chunk_index=record["chunk_index"],
                    page_number=record["page_number"],
                    searchable_content=record["searchable_content"],
                    raw_text=record["raw_text"],
                    tables_html=record["tables_html"],
                    image_facts=record["image_facts"],
                    has_images=record["has_images"],
                    metadata_info=record["metadata_info"],
                    embedding=emb,
                ))

            # Clear any stale chunks/claims from prior retry runs before inserting fresh page records
            await session.execute(delete(DocumentClaim).where(DocumentClaim.document_id == doc_id))
            await session.execute(delete(DocumentChunk).where(DocumentChunk.document_id == doc_id))
            doc.doc_type = None
            doc.execution_status = None
            doc.governance_summary = None

            session.add_all(db_chunks)
            doc.status = "PARSED"
            doc.error_message = None
            await session.commit()
            print(f"Success Ingestion Doc ID {doc_id} ({doc.filename}) parsed & stored across {len(db_chunks)} page(s).")

        except Exception as e:
            import traceback
            traceback.print_exc()
            doc.status = "FAILED"
            doc.error_message = str(e)
            await session.commit()
            print(f"ERROR Ingestion failed for Doc ID {doc_id}: {e}")
