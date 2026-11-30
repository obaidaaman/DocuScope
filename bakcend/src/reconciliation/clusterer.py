import os
from collections import Counter
from typing import List, Dict, Any, Optional, Set
import networkx as nx
from sqlalchemy import text, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from dotenv import load_dotenv

from ..models.db_models import Document, DocumentChunk, DocumentClaim
from ..models.pydantic_models import (
    TopicCluster,
    Passage,
    SectionClaim,
)
from .extractor import (
    _extract_single_doc,
    extract_all_document_claims,
    EMBEDDING_MODEL,
    openai_client,
)

load_dotenv()


async def fetch_matching_claim_pairs(
    db: AsyncSession,
    doc_ids: List[int],
    similarity_threshold: float = 0.65,
) -> List[Dict[str, Any]]:
    """Finds all cross-document claim pairs whose pgvector cosine similarity meets the threshold."""
    sql = text("""
        SELECT
            c1.id AS claim_a,
            c2.id AS claim_b,
            (1 - (c1.embedding <=> c2.embedding)) AS similarity
        FROM document_claims c1
        JOIN document_claims c2
          ON c1.document_id < c2.document_id
        WHERE c1.document_id = ANY(:doc_ids)
          AND c2.document_id = ANY(:doc_ids)
          AND c1.embedding IS NOT NULL
          AND c2.embedding IS NOT NULL
          AND (1 - (c1.embedding <=> c2.embedding)) >= :threshold;
    """)
    res = await db.execute(sql, {
        "doc_ids": doc_ids,
        "threshold": similarity_threshold,
    })
    return [dict(row._mapping) for row in res]


async def build_topic_clusters(
    db: AsyncSession,
    doc_ids: List[int],
    similarity_threshold: float = 0.65,
    max_pairs: int = 500,
    doc_extractions: Optional[List[Dict[str, Any]]] = None
) -> List[TopicCluster]:
    """
    Step 3 — Group Same-Topic Facts Together & Trust Unique Facts:
    1. Ensures every claim across `doc_ids` is saved & embedded in `document_claims` (pgvector).
    2. Queries cross-document matching claim pairs via pgvector cosine similarity.
    3. Chains 2, 3, or N documents' matching claims into ONE single TopicCluster via `nx.connected_components`.
    4. Automatically marks all unmatched unique claims (across ALL documents 1..N) as `status = 'APPROVED'`.
    """
    if len(doc_ids) < 2:
        return []

    # Ensure claims and pgvector embeddings exist in PostgreSQL for all selected documents
    await extract_all_document_claims(db, doc_ids)

    # Reset claim statuses for this batch before computing unique approvals vs topic buckets
    await db.execute(
        update(DocumentClaim)
        .where(DocumentClaim.document_id.in_(doc_ids))
        .values(status="PENDING")
    )
    await db.flush()

    # Pull all full claims + document metadata in one query
    rows = (
        await db.execute(
            select(DocumentClaim, Document)
            .join(Document, DocumentClaim.document_id == Document.id)
            .where(DocumentClaim.document_id.in_(doc_ids))
            .order_by(DocumentClaim.document_id, DocumentClaim.page_number, DocumentClaim.id)
        )
    ).all()

    if not rows:
        return []

    claim_lookup: Dict[int, tuple[DocumentClaim, Document]] = {}
    docs_seen: Dict[int, Document] = {}
    for cl_row, doc_row in rows:
        claim_lookup[cl_row.id] = (cl_row, doc_row)
        docs_seen[doc_row.id] = doc_row

    governance_lines = []
    for d_id in sorted(docs_seen.keys()):
        d = docs_seen[d_id]
        gov_info = f" | GOVERNANCE: {d.governance_summary}" if d.governance_summary else ""
        governance_lines.append(
            f"- Doc #{d.id} ({d.filename}) [{d.doc_type or 'Document'} | {d.execution_status or 'UNKNOWN'}]{gov_info}"
        )
    global_governance_context = "\n".join(governance_lines)

    # Cross-document pgvector similarity match
    pairs = await fetch_matching_claim_pairs(
        db=db,
        doc_ids=doc_ids,
        similarity_threshold=similarity_threshold,
    )

    graph = nx.Graph()
    for p in pairs:
        a_id = int(p["claim_a"])
        b_id = int(p["claim_b"])
        if a_id in claim_lookup and b_id in claim_lookup:
            graph.add_edge(a_id, b_id, weight=float(p["similarity"]))

    components = list(nx.connected_components(graph))

    matched_claim_ids: Set[int] = set()
    valid_components: List[List[int]] = []
    for comp in components:
        comp_docs = {claim_lookup[cid][0].document_id for cid in comp if cid in claim_lookup}
        if len(comp_docs) >= 2:
            sorted_cids = sorted(
                comp,
                key=lambda cid: (
                    claim_lookup[cid][0].document_id,
                    claim_lookup[cid][0].page_number,
                    cid,
                ),
            )
            valid_components.append(sorted_cids)
            matched_claim_ids.update(sorted_cids)

    # Auto-approve all unique claims (mentioned in only 1 document with no match elsewhere)
    unique_claim_ids = [cid for cid in claim_lookup.keys() if cid not in matched_claim_ids]
    if unique_claim_ids:
        await db.execute(
            update(DocumentClaim)
            .where(DocumentClaim.id.in_(unique_claim_ids))
            .values(status="APPROVED")
        )
    await db.commit()

    print(
        f"[STEP 3 CLUSTERER] Docs: {doc_ids} | Total Claims: {len(claim_lookup)} | "
        f"Cross-Doc Pairs: {len(pairs)} | Topic Buckets: {len(valid_components)} | "
        f"Auto-Approved Unique Claims: {len(unique_claim_ids)}"
    )

    # Deterministic ordering of topic buckets
    valid_components.sort(
        key=lambda cids: (
            claim_lookup[cids[0]][0].document_id,
            claim_lookup[cids[0]][0].page_number,
            cids[0],
        )
    )

    clusters: List[TopicCluster] = []
    for dabba_id, cids in enumerate(valid_components, 1):
        bucket_claims: List[SectionClaim] = []
        bucket_passages: List[Passage] = []
        bucket_docs: Set[int] = set()
        titles: List[str] = []

        for cid in cids:
            cl_row, doc_row = claim_lookup[cid]
            bucket_docs.add(cl_row.document_id)
            if cl_row.section_title:
                titles.append(cl_row.section_title)

            sec_claim = SectionClaim(
                claim_id=cl_row.id,
                doc_id=cl_row.document_id,
                filename=doc_row.filename,
                chunk_index=cl_row.chunk_index,
                page_number=cl_row.page_number,
                section_title=cl_row.section_title,
                claim=cl_row.claim,
                exact_quote=cl_row.exact_quote,
                source_type=cl_row.source_type if cl_row.source_type in ("TEXT", "TABLE", "IMAGE") else "TEXT",
                status="PENDING",
            )
            bucket_claims.append(sec_claim)

            bucket_passages.append(Passage(
                doc_id=cl_row.document_id,
                filename=doc_row.filename,
                doc_type=doc_row.doc_type,
                execution_status=doc_row.execution_status,
                chunk_index=cl_row.chunk_index,
                page_number=cl_row.page_number,
                extracted_claim=f"[{cl_row.section_title}] {cl_row.claim}",
                text=cl_row.exact_quote,
            ))

        topic_hint = Counter(titles).most_common(1)[0][0] if titles else f"Topic Bucket #{dabba_id}"

        clusters.append(TopicCluster(
            dabba_id=dabba_id,
            topic_hint=topic_hint,
            governance_context=global_governance_context,
            document_ids=sorted(bucket_docs),
            claims=bucket_claims,
            passages=bucket_passages,
            total_chunks=len(bucket_claims),
        ))

    return clusters


# previous outline + pgvector anchor approach
# async def extract_document_outlines(db: AsyncSession, doc_ids: List[int]) -> str:
#     stmt = (
#         select(Document.id, Document.filename, DocumentChunk.chunk_index, DocumentChunk.page_number, DocumentChunk.raw_text)
#         .join(DocumentChunk, Document.id == DocumentChunk.document_id)
#         .where(Document.id.in_(doc_ids))
#         .order_by(Document.id, DocumentChunk.chunk_index)
#     )
#     res = await db.execute(stmt)
#     rows = res.fetchall()
#
#     doc_outlines: Dict[int, Dict[str, Any]] = {}
#     for doc_id, filename, chunk_idx, page_num, raw_text in rows:
#         if doc_id not in doc_outlines:
#             doc_outlines[doc_id] = {
#                 "filename": filename,
#                 "headings": []
#             }
#
#         lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
#         heading_snippet = " | ".join(lines[:2]) if lines else "Untitled Section"
#         if len(heading_snippet) > 160:
#             heading_snippet = heading_snippet[:157] + "..."
#
#         doc_outlines[doc_id]["headings"].append(
#             f"  - Chunk {chunk_idx} (Page {page_num}): {heading_snippet}"
#         )
#
#     formatted_docs = []
#     for doc_id, data in doc_outlines.items():
#         headings_text = "\n".join(data["headings"])
#         formatted_docs.append(f"=== DOCUMENT ID: {doc_id} ({data['filename']}) ===\n{headings_text}")
#
#     return "\n\n".join(formatted_docs)
#
#
# async def discover_dynamic_topic_anchors(outlines_text: str):
#     system_prompt = """You are a Legal & Commercial Reconciliation Architect.
# Given the document structures and headings across interrelated documents (MSA, SOW, Amendments, Invoices), identify 3 to 6 key comparative topics where commercial, financial, operational, or legal terms must be cross-reconciled.
#
# For each topic:
# 1. topic_name: Professional topic title (e.g., 'Hourly Billing Rates & Rate Caps', 'Payment Window & Late Penalties', 'Travel & Expense Reimbursements', 'Service Level Agreement', 'Intellectual Property Ownership').
# 2. description: Brief rationale of what is being compared.
# 3. search_query: A rich, keyword-dense semantic search query combining contract terms, role titles, and invoice line-item keywords so vector search can pull the relevant chunks from every document.
# """
#
#     prompt = f"""{system_prompt}
#
# DOCUMENTS SECTION HEADINGS:
# {outlines_text}
#
# Provide 3 to 6 key comparative topics:"""
#
#     try:
#         discovered = await structured_topic_llm.ainvoke(prompt)
#         if discovered and discovered.topics:
#             return discovered.topics
#     except Exception as e:
#         print(f"[TOPIC DISCOVERY WARNING] Error discovering topics: {e}. Falling back to default anchors.")
#
#     return []
#
#
# async def build_topic_clusters_anchor_legacy(
#     db: AsyncSession,
#     doc_ids: List[int],
#     similarity_threshold: float = 0.45,
#     max_pairs: int = 500
# ) -> List[TopicCluster]:
#     if len(doc_ids) < 2:
#         return []
#
#     outlines = await extract_document_outlines(db, doc_ids)
#     if not outlines:
#         return []
#
#     anchors = await discover_dynamic_topic_anchors(outlines)
#     if not anchors:
#         return []
#
#     queries = [a.search_query for a in anchors]
#     emb_res = await openai_client.embeddings.create(model=EMBEDDING_MODEL, input=queries)
#     query_embeddings = [item.embedding for item in emb_res.data]
#
#     clusters: List[TopicCluster] = []
#     dabba_counter = 1
#
#     for anchor, q_emb in zip(anchors, query_embeddings):
#         vector_str = f"[{','.join(str(x) for x in q_emb)}]"
#
#         sql = text("""
#             SELECT DISTINCT ON (document_id)
#                 document_id,
#                 chunk_index,
#                 page_number,
#                 (1 - (embedding <=> CAST(:topic_vec AS vector))) AS similarity
#             FROM document_chunks
#             WHERE document_id = ANY(:doc_ids)
#               AND embedding IS NOT NULL
#               AND (1 - (embedding <=> CAST(:topic_vec AS vector))) >= :threshold
#             ORDER BY
#                 document_id,
#                 (embedding <=> CAST(:topic_vec AS vector)) ASC;
#         """)
#
#         res = await db.execute(sql, {
#             "doc_ids": doc_ids,
#             "topic_vec": vector_str,
#             "threshold": similarity_threshold
#         })
#         matched_rows = res.fetchall()
#
#         if len(matched_rows) < 2:
#             continue
#
#         all_dabba_passages: List[Passage] = []
#         total_chunks = 0
#         matched_doc_ids: List[int] = []
#
#         for row in matched_rows:
#             d_id = row[0]
#             target_idx = row[1]
#             page_num = row[2]
#             matched_doc_ids.append(d_id)
#
#             candidate_indices = [idx for idx in [target_idx - 1, target_idx, target_idx + 1] if idx >= 0]
#
#             stmt = (
#                 select(DocumentChunk)
#                 .where(
#                     DocumentChunk.document_id == d_id,
#                     DocumentChunk.chunk_index.in_(candidate_indices)
#                 )
#                 .order_by(DocumentChunk.chunk_index)
#             )
#             c_res = await db.execute(stmt)
#             fetched_chunks = c_res.scalars().all()
#
#             if fetched_chunks:
#                 total_chunks += len(fetched_chunks)
#                 combined_text = "\n\n".join([c.raw_text for c in fetched_chunks])
#                 first_page = fetched_chunks[0].page_number
#
#                 all_dabba_passages.append(Passage(
#                     doc_id=d_id,
#                     chunk_index=target_idx,
#                     page_number=first_page,
#                     text=combined_text
#                 ))
#
#         if len(all_dabba_passages) >= 2:
#             clusters.append(TopicCluster(
#                 dabba_id=dabba_counter,
#                 topic_hint=anchor.topic_name,
#                 document_ids=matched_doc_ids,
#                 passages=all_dabba_passages,
#                 total_chunks=total_chunks
#             ))
#             dabba_counter += 1
#
#     return clusters



# Graph-Based Connected Components Clustering 

async def fetch_matching_pairs(
    db: AsyncSession,
    doc_ids: List[int],
    similarity_threshold: float = 0.78,
    limit: int = 500
) -> List[Dict[str, Any]]:
    sql = text("""
        SELECT 
            c1.document_id AS doc_a, c1.chunk_index AS idx_a,
            c2.document_id AS doc_b, c2.chunk_index AS idx_b,
            (1 - (c1.embedding <=> c2.embedding)) AS similarity
        FROM document_chunks c1
        JOIN document_chunks c2 ON c1.document_id < c2.document_id
        WHERE c1.document_id = ANY(:doc_ids) 
          AND c2.document_id = ANY(:doc_ids)
          AND c1.embedding IS NOT NULL
          AND c2.embedding IS NOT NULL
          AND (1 - (c1.embedding <=> c2.embedding)) >= :threshold
        ORDER BY similarity DESC
        LIMIT :limit;
    """)
    res = await db.execute(sql, {
        "doc_ids": doc_ids,
        "threshold": similarity_threshold,
        "limit": limit
    })
    return [dict(row._mapping) for row in res]


async def build_topic_clusters_graph_legacy(
    db: AsyncSession,
    doc_ids: List[int],
    similarity_threshold: float = 0.78,
    max_pairs: int = 500
) -> List[TopicCluster]:
    pairs = await fetch_matching_pairs(
        db=db,
        doc_ids=doc_ids,
        similarity_threshold=similarity_threshold,
        limit=max_pairs
    )

    if not pairs:
        return []

    graph = nx.Graph()
    for p in pairs:
        node_a = (p["doc_a"], p["idx_a"])
        node_b = (p["doc_b"], p["idx_b"])
        graph.add_edge(node_a, node_b, weight=float(p["similarity"]))

    components = list(nx.connected_components(graph))
    clusters: List[TopicCluster] = []
    dabba_counter = 1

    for comp in components:
        doc_to_indices: Dict[int, List[int]] = {}
        for (d_id, c_idx) in comp:
            doc_to_indices.setdefault(d_id, []).append(c_idx)

        if len(doc_to_indices) < 2:
            continue

        all_dabba_passages: List[Passage] = []
        total_chunks = 0

        for d_id, indices in doc_to_indices.items():
            sorted_indices = sorted(indices)
            total_chunks += len(sorted_indices)

            stmt = (
                select(DocumentChunk)
                .where(
                    DocumentChunk.document_id == d_id,
                    DocumentChunk.chunk_index.in_(sorted_indices)
                )
                .order_by(DocumentChunk.chunk_index)
            )
            c_res = await db.execute(stmt)
            fetched_chunks = c_res.scalars().all()

            if fetched_chunks:
                combined_text = "\n\n".join([c.raw_text for c in fetched_chunks])
                first_page = fetched_chunks[0].page_number
                
                all_dabba_passages.append(Passage(
                    doc_id=d_id,
                    chunk_index=sorted_indices[0],
                    page_number=first_page,
                    text=combined_text
                ))

        if len(all_dabba_passages) >= 2:
            clusters.append(TopicCluster(
                dabba_id=dabba_counter,
                topic_hint=None,
                document_ids=list(doc_to_indices.keys()),
                passages=all_dabba_passages,
                total_chunks=total_chunks
            ))
            dabba_counter += 1

    return clusters
