import os
import asyncio
from typing import List, Dict, Any
from openai import AsyncOpenAI
from dotenv import load_dotenv

from sqlalchemy import delete
from ..database import AsyncSessionLocal
from ..models.db_models import Document, DocumentChunk, DocumentClaim
from .partitioner import partition_pdf_by_page
from .content_extractor import extract_chunk_details
from .summarizer import extract_image_facts, generate_ai_summary_if_needed

load_dotenv()

openai_client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))
EMBEDDING_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")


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

            # Step 2: Per-page details, Vision AI image facts, and searchable content
            for i, page_bucket in enumerate(pages):
                details = await asyncio.to_thread(extract_chunk_details, page_bucket, file_path)

                image_facts: List[str] = await extract_image_facts(
                    images=details["images"],
                    page_text=details["text"],
                    page_number=details["page_number"],
                )

                searchable_content = await generate_ai_summary_if_needed(
                    text=details["text"],
                    tables=details["tables"],
                    image_facts=image_facts,
                    page_number=details["page_number"],
                )

                tables_list: List[str] = list(details["tables"]) if details["tables"] else []

                chunk_records.append({
                    "chunk_index": i,
                    "page_number": details["page_number"],
                    "searchable_content": searchable_content,
                    "raw_text": details["text"],
                    "tables_html": tables_list,
                    "image_facts": image_facts,
                    "has_images": len(image_facts) > 0,
                    "metadata_info": {
                        "filename": doc.filename,
                        "types": details["types"],
                        "pages_spanned": [details["page_number"]],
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
