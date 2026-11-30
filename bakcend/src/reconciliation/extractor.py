import os
import re
import asyncio
from typing import List, Dict, Any, Optional
from openai import AsyncOpenAI
from langchain_openai import ChatOpenAI
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from dotenv import load_dotenv

from ..models.db_models import Document, DocumentChunk, DocumentClaim
from ..models.pydantic_models import (
    DocHeaderProfile,
    PageClaimItem,
    PageClaimsOutput,
    SectionClaim,
    DocumentExtraction,
)

load_dotenv()

EXTRACTOR_MODEL = os.getenv("OPENAI_EXTRACTOR_MODEL", "gpt-4o-mini")
EMBEDDING_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
_PAGE_CONCURRENCY = 8
_EMBED_BATCH_SIZE = 500

openai_client = AsyncOpenAI(api_key=os.getenv("OPENAI_API_KEY"))


async def _embed_claim_texts(texts: List[str]) -> List[List[float]]:
    """Generates 1536-dim pgvector embeddings for atomic claims in batches."""
    if not texts:
        return []
    vectors: List[List[float]] = []
    for start in range(0, len(texts), _EMBED_BATCH_SIZE):
        batch = texts[start : start + _EMBED_BATCH_SIZE]
        resp = await openai_client.embeddings.create(model=EMBEDDING_MODEL, input=batch)
        vectors.extend(item.embedding for item in resp.data)
    return vectors

_extractor_base = ChatOpenAI(model=EXTRACTOR_MODEL, temperature=0)
profile_llm = _extractor_base.with_structured_output(DocHeaderProfile, include_raw=True)
page_claims_llm = _extractor_base.with_structured_output(PageClaimsOutput, include_raw=True)


def _norm_ws(s: str) -> str:
    return " ".join((s or "").split())


def _strip_html(html_str: str) -> str:
    text = re.sub(r"</?(?:td|th|tr|li|p|div|br)[^>]*>", " | ", html_str or "", flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return _norm_ws(text)


def _snap_verbatim_text_quote(quote: str, raw_text: str) -> str:
    """If quote matches raw_text ignoring whitespace/smart-quote differences, return the exact slice from raw_text."""
    q = (quote or "").strip().strip('“”"')
    if not q or not raw_text:
        return (quote or "").strip()
    if q in raw_text:
        return q

    # Build a whitespace-tolerant regex from tokens to snap to exact source characters
    tokens = [re.escape(tok) for tok in q.split() if tok]
    if len(tokens) >= 2:
        pattern = r"\s+".join(tokens)
        match = re.search(pattern, raw_text, flags=re.IGNORECASE)
        if match:
            return match.group(0)
    return (quote or "").strip()


def _ground_and_filter_page_claims(
    raw_items: List[PageClaimItem],
    doc_id: int,
    filename: str,
    chunk: DocumentChunk,
    prev_tail: str,
) -> List[SectionClaim]:
    """
    Deterministically stamps `doc_id`, `filename`, `chunk_index`, and `page_number`,
    snaps quotes to exact source characters when possible, and drops any quote
    accidentally pulled from the read-only previous-page tail.
    """
    raw_text = chunk.raw_text or ""
    tables_html = chunk.tables_html if isinstance(chunk.tables_html, list) else []
    image_facts = chunk.image_facts if isinstance(getattr(chunk, "image_facts", None), list) else []

    corpus_parts = [
        _norm_ws(raw_text).lower(),
        " ".join(_norm_ws(t).lower() for t in tables_html),
        " ".join(_strip_html(t).lower() for t in tables_html),
        " ".join(_norm_ws(f).lower() for f in image_facts),
    ]
    current_page_norm = " ".join(p for p in corpus_parts if p)
    prev_tail_norm = _norm_ws(prev_tail).lower()

    grounded: List[SectionClaim] = []
    for item in raw_items or []:
        claim_text = _norm_ws(item.claim)
        quote_text = (item.exact_quote or "").strip()
        if not claim_text or not quote_text:
            continue

        quote_norm = _norm_ws(quote_text.strip('“”"')).lower()

        # Guard: drop if LLM extracted from previous-page context tail instead of current page
        if (
            prev_tail_norm
            and quote_norm
            and quote_norm not in current_page_norm
            and quote_norm in prev_tail_norm
        ):
            continue

        src_type = item.source_type if item.source_type in ("TEXT", "TABLE", "IMAGE") else "TEXT"
        if src_type == "TEXT":
            quote_text = _snap_verbatim_text_quote(quote_text, raw_text)
        elif src_type == "IMAGE" and image_facts:
            for fact in image_facts:
                if quote_norm in _norm_ws(fact).lower() or _norm_ws(fact).lower() in quote_norm:
                    quote_text = fact.strip()
                    break

        grounded.append(SectionClaim(
            doc_id=doc_id,
            filename=filename,
            chunk_index=chunk.chunk_index,
            page_number=chunk.page_number,
            section_title=_norm_ws(item.section_title) or f"Page {chunk.page_number}",
            claim=claim_text,
            exact_quote=quote_text,
            source_type=src_type,
        ))

    return grounded


async def _extract_doc_header_profile(filename: str, chunks: List[DocumentChunk]) -> DocHeaderProfile:
    """Extracts document role, execution/signature status, party names, and governance rules from boundary pages."""
    if not chunks:
        return DocHeaderProfile(
            doc_type="Document",
            execution_status="UNKNOWN",
            parties_summary=filename,
            governance_summary="",
        )

    boundary_chunks = [chunks[0]] + ([chunks[-1]] if len(chunks) > 1 else [])
    blocks = []
    for c in boundary_chunks:
        parts = [f"[PAGE {c.page_number}]"]
        if c.raw_text and c.raw_text.strip():
            parts.append(c.raw_text.strip())
        if c.tables_html:
            parts.append("\n".join(c.tables_html))
        if getattr(c, "image_facts", None):
            parts.append("\n".join(f"- {f}" for f in c.image_facts if f))
        blocks.append("\n".join(parts))

    prompt = f"""Identify this document's profile, parties, execution status, and governance rules.
DOCUMENT FILENAME: {filename}

{chr(10).join(blocks)}"""

    raw_res = await profile_llm.ainvoke(prompt)
    return raw_res["parsed"]


async def _extract_single_page_claims(
    doc_id: int,
    filename: str,
    profile: DocHeaderProfile,
    chunk: DocumentChunk,
    prev_tail: str,
    prev_page_num: Optional[int],
    semaphore: asyncio.Semaphore,
) -> List[SectionClaim]:
    """Extracts standalone atomic claims + verbatim quotes from ONE single PDF page."""
    raw_text = (chunk.raw_text or "").strip()
    tables_html = [t for t in (chunk.tables_html or []) if t and t.strip()]
    image_facts = [f for f in (getattr(chunk, "image_facts", None) or []) if f and f.strip()]

    if not raw_text and not tables_html and not image_facts:
        return []

    target_sections = []
    if raw_text:
        target_sections.append(f"[CURRENT PAGE {chunk.page_number} — TEXT]:\n{raw_text}")
    if tables_html:
        tables_str = "\n\n".join(f"Table {i}:\n{t}" for i, t in enumerate(tables_html, 1))
        target_sections.append(f"[CURRENT PAGE {chunk.page_number} — HTML TABLES]:\n{tables_str}")
    if image_facts:
        facts_str = "\n".join(f"- {f}" for f in image_facts)
        target_sections.append(f"[CURRENT PAGE {chunk.page_number} — IMAGE & CHART FACTS]:\n{facts_str}")

    prev_block = ""
    if prev_tail and prev_page_num is not None:
        prev_block = (
            f"\n[PREVIOUS PAGE {prev_page_num} TAIL — READ-ONLY FOR SPLIT HEADINGS/PRONOUNS ONLY; "
            f"DO NOT EXTRACT ANY CLAIM FROM THIS TAIL]:\n{prev_tail}\n"
        )

    prompt = f"""Extract every atomic, standalone factual claim from Page {chunk.page_number} of "{filename}".

=== READ-ONLY DOCUMENT CONTEXT (USE ONLY TO RESOLVE NAMES & PRONOUNS) ===
Document Filename: {filename}
Document Type: {profile.doc_type}
Execution Status: {profile.execution_status}
Parties: {profile.parties_summary}
{prev_block}
=== TARGET CONTENT TO EXTRACT FROM (PAGE {chunk.page_number} ONLY) ===
{chr(10).join(target_sections)}

=== MANDATORY EXTRACTION RULES ===
1. ATOMIC SINGLE FACTS:
   - Pull out separate individual claims for every sub-clause, bullet item, rate, fee, deadline, cap, prohibition, date, signature block, HTML table row, and chart/image fact on Page {chunk.page_number}.
   - Never squash multiple table rows or multiple distinct obligations into one claim.
2. STANDALONE & PRONOUN-FREE (DECONTEXTUALIZATION):
   - Every `claim` MUST make complete sense on its own when read out of context.
   - NEVER use vague words like "it", "they", "their", "this Agreement", "the Vendor", or "the Client" when names are known — replace them with explicit party/entity names and "{filename}".
   - Keep any condition, threshold, scope, or exception (e.g., "only for Enterprise tier", "after day 45", "unless approved in writing by both CLOs") attached inside the claim.
3. EXACT VERBATIM QUOTES (`exact_quote`):
   - For `TEXT`: copy the exact contiguous wording character-for-character from `[CURRENT PAGE {chunk.page_number} — TEXT]`. Do NOT paraphrase or insert `...`.
   - For `TABLE`: copy the exact cell values from that row in `[CURRENT PAGE {chunk.page_number} — HTML TABLES]` (e.g., "Senior Data Architect (Kowalski) | $240/hr | 80 hrs") without altering numbers or labels.
   - For `IMAGE`: copy the exact statement verbatim from `[CURRENT PAGE {chunk.page_number} — IMAGE & CHART FACTS]`."""

    async with semaphore:
        raw_res = await page_claims_llm.ainvoke(prompt)
        parsed: PageClaimsOutput = raw_res["parsed"]
        items = parsed.claims if parsed and parsed.claims else []
        return _ground_and_filter_page_claims(
            raw_items=items,
            doc_id=doc_id,
            filename=filename,
            chunk=chunk,
            prev_tail=prev_tail,
        )


async def _extract_single_doc(
    doc_id: int,
    filename: str,
    chunks: List[DocumentChunk],
    semaphore: Optional[asyncio.Semaphore] = None,
) -> DocumentExtraction:
    """
    Step 2 Extractor for a single document:
    1. Identifies document profile & party names.
    2. Extracts standalone atomic claims + verbatim quotes per page in parallel.
    """
    sem = semaphore or asyncio.Semaphore(_PAGE_CONCURRENCY)
    print(f"[STEP 2 EXTRACTOR -> START] Model: {EXTRACTOR_MODEL} | Doc #{doc_id} ({filename}) | Pages: {len(chunks)}")

    profile = await _extract_doc_header_profile(filename, chunks)

    page_tasks = []
    for idx, c in enumerate(chunks):
        prev_tail = ""
        prev_page_num: Optional[int] = None
        if idx > 0 and chunks[idx - 1].raw_text and chunks[idx - 1].raw_text.strip():
            prev_tail = chunks[idx - 1].raw_text.strip()[-300:]
            prev_page_num = chunks[idx - 1].page_number

        page_tasks.append(
            _extract_single_page_claims(
                doc_id=doc_id,
                filename=filename,
                profile=profile,
                chunk=c,
                prev_tail=prev_tail,
                prev_page_num=prev_page_num,
                semaphore=sem,
            )
        )

    per_page_results = await asyncio.gather(*page_tasks)
    all_claims: List[SectionClaim] = [cl for page_list in per_page_results for cl in page_list]

    print(
        f"[STEP 2 EXTRACTOR -> DONE]  Doc #{doc_id} ({filename}) | "
        f"Pages: {len(chunks)} | Atomic Claims Extracted: {len(all_claims)}"
    )

    return DocumentExtraction(
        doc_id=doc_id,
        filename=filename,
        doc_type=profile.doc_type,
        execution_status=profile.execution_status,
        governance_summary=profile.governance_summary,
        claims=all_claims,
    )


async def extract_all_document_claims(
    db: AsyncSession,
    doc_ids: List[int],
    force_reextract: bool = False,
) -> List[DocumentExtraction]:
    """
    Loads already-extracted claims from PostgreSQL `document_claims` when available,
    and runs Step 2 per-page extraction + DB persistence for any unextracted documents.
    """
    if not doc_ids:
        return []

    docs_res = await db.execute(select(Document).where(Document.id.in_(doc_ids)))
    docs_by_id: Dict[int, Document] = {d.id: d for d in docs_res.scalars().all()}

    existing_claims_by_doc: Dict[int, List[DocumentClaim]] = {}
    if not force_reextract:
        claims_res = await db.execute(
            select(DocumentClaim)
            .where(DocumentClaim.document_id.in_(doc_ids))
            .order_by(DocumentClaim.document_id, DocumentClaim.page_number, DocumentClaim.id)
        )
        for row in claims_res.scalars().all():
            existing_claims_by_doc.setdefault(row.document_id, []).append(row)

    cached_extractions: Dict[int, DocumentExtraction] = {}
    docs_needing_extraction: List[int] = []

    for d_id in doc_ids:
        doc = docs_by_id.get(d_id)
        if not doc:
            continue
        saved_rows = existing_claims_by_doc.get(d_id)
        if saved_rows and doc.doc_type and not force_reextract:
            # Backfill pgvector embeddings if any cached claim row has embedding IS NULL
            unembedded_rows = [r for r in saved_rows if r.embedding is None]
            if unembedded_rows:
                inputs = [f"{r.section_title}: {r.claim}" for r in unembedded_rows]
                vecs = await _embed_claim_texts(inputs)
                for r, vec in zip(unembedded_rows, vecs):
                    r.embedding = vec
                await db.commit()

            cached_extractions[d_id] = DocumentExtraction(
                doc_id=d_id,
                filename=doc.filename,
                doc_type=doc.doc_type,
                execution_status=doc.execution_status or "UNKNOWN",
                governance_summary=doc.governance_summary or "",
                claims=[
                    SectionClaim(
                        claim_id=r.id,
                        doc_id=r.document_id,
                        filename=doc.filename,
                        chunk_index=r.chunk_index,
                        page_number=r.page_number,
                        section_title=r.section_title,
                        claim=r.claim,
                        exact_quote=r.exact_quote,
                        source_type=r.source_type if r.source_type in ("TEXT", "TABLE", "IMAGE") else "TEXT",
                        status=r.status or "PENDING",
                    )
                    for r in saved_rows
                ],
            )
        else:
            docs_needing_extraction.append(d_id)

    if docs_needing_extraction:
        chunk_rows = (
            await db.execute(
                select(DocumentChunk)
                .where(DocumentChunk.document_id.in_(docs_needing_extraction))
                .order_by(DocumentChunk.document_id, DocumentChunk.chunk_index)
            )
        ).scalars().all()

        chunks_by_doc: Dict[int, List[DocumentChunk]] = {}
        for c in chunk_rows:
            chunks_by_doc.setdefault(c.document_id, []).append(c)

        shared_sem = asyncio.Semaphore(_PAGE_CONCURRENCY)
        tasks = [
            _extract_single_doc(
                doc_id=d_id,
                filename=docs_by_id[d_id].filename,
                chunks=chunks_by_doc.get(d_id, []),
                semaphore=shared_sem,
            )
            for d_id in docs_needing_extraction
            if d_id in chunks_by_doc
        ]
        fresh_extractions: List[DocumentExtraction] = list(await asyncio.gather(*tasks))

        # Batch-embed all newly extracted claims across all fresh documents in one go
        flat_claims: List[SectionClaim] = [cl for ext in fresh_extractions for cl in ext.claims]
        embed_inputs = [f"{cl.section_title}: {cl.claim}" for cl in flat_claims]
        all_vectors = await _embed_claim_texts(embed_inputs)
        vec_iter = iter(all_vectors)

        for ext in fresh_extractions:
            doc = docs_by_id[ext.doc_id]
            doc.doc_type = ext.doc_type
            doc.execution_status = ext.execution_status
            doc.governance_summary = ext.governance_summary

            await db.execute(delete(DocumentClaim).where(DocumentClaim.document_id == ext.doc_id))

            db_claim_rows: List[DocumentClaim] = []
            for cl in ext.claims:
                row = DocumentClaim(
                    document_id=ext.doc_id,
                    chunk_index=cl.chunk_index,
                    page_number=cl.page_number,
                    section_title=cl.section_title[:255],
                    claim=cl.claim,
                    exact_quote=cl.exact_quote,
                    source_type=cl.source_type,
                    status="PENDING",
                    embedding=next(vec_iter, None),
                )
                db.add(row)
                db_claim_rows.append(row)

            await db.flush()
            for cl, row in zip(ext.claims, db_claim_rows):
                cl.claim_id = row.id
                cl.doc_id = ext.doc_id
                cl.filename = ext.filename
                cl.status = row.status

            cached_extractions[ext.doc_id] = ext

        await db.commit()

    return [cached_extractions[d_id] for d_id in doc_ids if d_id in cached_extractions]
