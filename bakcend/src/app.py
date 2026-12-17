import os
from fastapi import FastAPI
from contextlib import asynccontextmanager
from sqlalchemy import text

from .database import engine, Base
from .routers import (
    document_router,
    reconciliation_router,
    auth_router,
    project_router
)

@asynccontextmanager
async def lifespan(app: FastAPI):
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector;"))
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "ALTER TABLE compliance_audits "
            "ADD COLUMN IF NOT EXISTS finalized BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        await conn.execute(text(
            "ALTER TABLE compliance_audits "
            "ADD COLUMN IF NOT EXISTS source_truth_doc_id INTEGER "
            "REFERENCES documents(id) ON DELETE SET NULL"
        ))
        await conn.execute(text(
            "UPDATE document_chunks SET tables_html = '[]'::jsonb WHERE tables_html IS NULL"
        ))
        await conn.execute(text(
            "ALTER TABLE document_chunks "
            "ALTER COLUMN tables_html SET DEFAULT '[]'::jsonb, "
            "ALTER COLUMN tables_html SET NOT NULL"
        ))
        await conn.execute(text(
            "ALTER TABLE document_chunks "
            "ADD COLUMN IF NOT EXISTS image_facts JSONB NOT NULL DEFAULT '[]'::jsonb"
        ))
        await conn.execute(text(
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS doc_type VARCHAR(255)"
        ))
        await conn.execute(text(
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS execution_status TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE documents ADD COLUMN IF NOT EXISTS governance_summary TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE document_claims "
            "ADD COLUMN IF NOT EXISTS status VARCHAR(30) NOT NULL DEFAULT 'PENDING'"
        ))
        await conn.execute(text(
            "ALTER TABLE review_items "
            "ADD COLUMN IF NOT EXISTS options_json JSONB"
        ))
        await conn.execute(text(
            "ALTER TABLE documents "
            "ADD COLUMN IF NOT EXISTS s3_key VARCHAR(500)"
        ))
        # Backfill any pre-existing run_thread_id values before enforcing FK constraints
        await conn.execute(text(
            "INSERT INTO reconciliation_runs (thread_id, status) "
            "SELECT DISTINCT run_thread_id, 'REVIEW_PENDING' FROM ("
            "  SELECT run_thread_id FROM review_items "
            "  UNION SELECT run_thread_id FROM deliverable_sections "
            "  UNION SELECT run_thread_id FROM compliance_audits"
            ") AS existing_threads "
            "WHERE run_thread_id IS NOT NULL "
            "ON CONFLICT (thread_id) DO NOTHING"
        ))
        await conn.execute(text(
            "DO $$ BEGIN "
            "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_review_items_run_thread_id') THEN "
            "  ALTER TABLE review_items "
            "  ADD CONSTRAINT fk_review_items_run_thread_id "
            "  FOREIGN KEY (run_thread_id) REFERENCES reconciliation_runs(thread_id) ON DELETE CASCADE; "
            "END IF; "
            "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_deliverable_sections_run_thread_id') THEN "
            "  ALTER TABLE deliverable_sections "
            "  ADD CONSTRAINT fk_deliverable_sections_run_thread_id "
            "  FOREIGN KEY (run_thread_id) REFERENCES reconciliation_runs(thread_id) ON DELETE CASCADE; "
            "END IF; "
            "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_compliance_audits_run_thread_id') THEN "
            "  ALTER TABLE compliance_audits "
            "  ADD CONSTRAINT fk_compliance_audits_run_thread_id "
            "  FOREIGN KEY (run_thread_id) REFERENCES reconciliation_runs(thread_id) ON DELETE CASCADE; "
            "END IF; "
            "END $$;"
        ))
    yield
    await engine.dispose()

from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(
    title="SuperDocs Analyst Ingestion Engine",
    description="Multimodal Document Ingestion, Auth, Multi-Tenancy & Reconciliation with pgvector",
    version="1.0.0",
    lifespan=lifespan
)

_raw_cors = (os.getenv("CORS_ORIGINS") or "").strip()
_explicit_origins = [o.strip().rstrip("/") for o in _raw_cors.split(",") if o.strip() and o.strip() != "*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_explicit_origins,
    allow_origin_regex=None if _explicit_origins else r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(project_router)
app.include_router(document_router)
app.include_router(reconciliation_router)

@app.api_route("/health", methods=["GET", "HEAD"], tags=["system"])
async def health_check():
    return {"status": "healthy", "service": "SuperDocs Analyst Engine"}
