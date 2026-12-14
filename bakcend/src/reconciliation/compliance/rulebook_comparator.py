import asyncio
import re
import networkx as nx
from typing import Any, Dict, List, Optional, Set
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ...database import AsyncSessionLocal
from ...models.db_models import (
    ComplianceAudit,
    DeliverableSection,
    Document,
    DocumentClaim,
    ReconciliationRun,
    ReviewItem,
)
from ...models.llm_provider import (
    EMBEDDING_MODEL,
    JUDGE_MODEL,
    openai_client,
    rulebook_judge,
)
from ...models.pydantic_models import RulebookBundleOutput
from ...websocket.manager import ws_manager
from ..extractor import extract_all_document_claims

_HYBRID_VECTOR_LIMIT = 3
_HYBRID_KEYWORD_LIMIT = 3
_MIN_CLAIM_SIMILARITY = 0.58
_JUDGE_CONCURRENCY = 5

_HEADER_PREFIX_RE = re.compile(r"^\*\*[^*]+:\*\*\s*", re.MULTILINE)

RULEBOOK_INVERSION_PROMPT = """You are a Senior Compliance & Source-of-Truth Contradiction Judge.
Compare the APPROVED & UNIQUE DELIVERABLE FACTS against the AUTHORITATIVE RULEBOOK RULES below.

This is a strict 3-way Natural Language Inference (NLI) task:
1. ENTAILMENT: The approved fact complies with and satisfies the rulebook rules.
2. NEUTRAL: The rulebook rules do not prohibit or govern this project-specific fact (unique project details that do NOT violate any rulebook rule MUST be classified as NEUTRAL, never as a contradiction).
3. CONTRADICTION: An approved fact directly violates, exceeds a cap/limit, omits a mandatory requirement on that exact clause, or states the opposite of an authoritative rulebook rule.

MANDATORY RULES:
- Treat the RULEBOOK RULES as the authoritative policy/rulebook baseline.
- Only emit `verdict = "CONTRADICTION"` when there is a genuine substantive violation or logical inversion (e.g., Net 60 vs max Net 45, 5-year retention vs mandatory 90-day deletion, uncapped liability vs mandatory cap, missing encryption standard vs required AES-256).
- Check any adjacent sibling rulebook rules for exceptions/thresholds ("unless...", "except...") before flagging a contradiction.
- Reference ONLY exact integer `FACT #<id>` numbers in `violating_fact_ids` and exact integer `RULE #<id>` numbers in `violated_rule_ids`.
- For every `CONTRADICTION`, write a crisp `explanation` and a drop-in `suggested_compliant_clause` that brings the violating fact(s) into full compliance with the cited rulebook rule while preserving party names and context (do NOT append `[Doc, Page]` brackets)."""


def _clean_fact_text(markdown_body: str) -> str:
    cleaned = _HEADER_PREFIX_RE.sub("", (markdown_body or "").strip()).strip()
    if cleaned.startswith(("- ", "* ", "• ")):
        cleaned = cleaned[2:].strip()
    return cleaned


async def _load_raw_approved_facts_and_embeddings(
    session: AsyncSession,
    sections: List[DeliverableSection],
) -> List[Dict[str, Any]]:
    """
    Stage 1 (Pre-Build Raw Approved & Unique Facts):
    Each raw `DeliverableSection` row (`fact_id = section.id`, real DB primary key!) represents one
    approved/unique fact from Steps 3-5.
    - Reuses existing `vector(1536)` embeddings directly from `document_claims` ($0 cost!).
    - Filters out any row whose referenced claims are `REJECTED`.
    - Only calls OpenAI embeddings for analyst-authored custom clauses that have no `claim_id` vector.
    """
    all_claim_ids: Set[int] = {
        c.get("claim_id")
        for s in sections
        for c in (s.citations_json or [])
        if isinstance(c, dict) and isinstance(c.get("claim_id"), int) and c["claim_id"] > 0
    }

    claims_by_id: Dict[int, DocumentClaim] = {}
    if all_claim_ids:
        claim_rows = (
            await session.execute(
                select(DocumentClaim).where(DocumentClaim.id.in_(all_claim_ids))
            )
        ).scalars().all()
        claims_by_id = {cl.id: cl for cl in claim_rows}

    facts: List[Dict[str, Any]] = []
    missing_emb_indices: List[int] = []

    for sec in sections:
        body = (sec.committed_markdown or "").strip()
        if not body or "**Clause Rejected / Omitted:**" in body:
            continue

        raw_cits = [dict(c) for c in (sec.citations_json or []) if isinstance(c, dict)]
        active_cits: List[Dict[str, Any]] = []
        active_claim_ids: List[int] = []
        reused_embedding: Optional[List[float]] = None

        for c in raw_cits:
            cid = c.get("claim_id")
            if isinstance(cid, int) and cid in claims_by_id:
                cl_obj = claims_by_id[cid]
                if cl_obj.status == "REJECTED":
                    continue
                active_claim_ids.append(cid)
                if reused_embedding is None and cl_obj.embedding is not None:
                    reused_embedding = list(cl_obj.embedding)
            active_cits.append(c)

        if raw_cits and not active_cits:
            continue

        clean_txt = _clean_fact_text(body)
        if not clean_txt:
            continue

        fact_entry = {
            "fact_id": sec.id,  # Real PostgreSQL PK of deliverable_sections!
            "topic": (sec.title or sec.category or "Approved Fact").strip(),
            "clean_text": clean_txt,
            "claim_ids": active_claim_ids,
            "citations": active_cits,
            "embedding": reused_embedding,
        }
        if reused_embedding is None:
            missing_emb_indices.append(len(facts))
        facts.append(fact_entry)

    # Embed ONLY custom human-typed facts that did not come from document_claims
    if missing_emb_indices:
        texts_to_embed = [facts[idx]["clean_text"] for idx in missing_emb_indices]
        emb_res = await openai_client.embeddings.create(
            model=EMBEDDING_MODEL,
            input=texts_to_embed,
        )
        for idx, emb_item in zip(missing_emb_indices, emb_res.data):
            facts[idx]["embedding"] = emb_item.embedding

    return facts


async def _fetch_hybrid_rulebook_matches(
    session: AsyncSession,
    facts: List[Dict[str, Any]],
    rulebook_doc_id: int,
) -> List[Dict[str, Any]]:
    """
    Stage 2: Executes ONE single batched PostgreSQL query comparing all raw approved facts
    (`fact_id = deliverable_sections.id`) against Rulebook rules (`rule_id = document_claims.id`):
      - pgvector cosine similarity (`>= 0.58`, Top-3 per fact)
      - UNION PostgreSQL Full-Text Search (`to_tsvector @@ websearch_to_tsquery`, Top-3 per fact)
    Returns `[{"fact_id": int, "rule_id": int, "similarity": float}]`.
    """
    valid_facts = [f for f in facts if f.get("embedding") is not None]
    if not valid_facts:
        return []

    values_clauses: List[str] = []
    params: Dict[str, Any] = {
        "rulebook_doc_id": rulebook_doc_id,
        "min_similarity": _MIN_CLAIM_SIMILARITY,
        "vec_limit": _HYBRID_VECTOR_LIMIT,
        "kw_limit": _HYBRID_KEYWORD_LIMIT,
    }

    for idx, fact in enumerate(valid_facts):
        values_clauses.append(
            f"(CAST(:fact_id_{idx} AS INTEGER), CAST(:emb_{idx} AS vector), CAST(:qtxt_{idx} AS TEXT))"
        )
        params[f"fact_id_{idx}"] = fact["fact_id"]
        params[f"emb_{idx}"] = f"[{','.join(str(v) for v in fact['embedding'])}]"
        params[f"qtxt_{idx}"] = fact["clean_text"][:600]

    sql = text(f"""
        WITH deliv_facts(fact_id, embedding, query_text) AS (
            VALUES {", ".join(values_clauses)}
        ),
        vector_hits AS (
            SELECT
                df.fact_id,
                rc.id AS rule_id,
                (1 - (rc.embedding <=> df.embedding)) AS similarity
            FROM deliv_facts df
            CROSS JOIN LATERAL (
                SELECT id, embedding
                FROM document_claims
                WHERE document_id = :rulebook_doc_id
                  AND embedding IS NOT NULL
                  AND (1 - (embedding <=> df.embedding)) >= :min_similarity
                ORDER BY embedding <=> df.embedding ASC
                LIMIT :vec_limit
            ) rc
        ),
        keyword_hits AS (
            SELECT
                df.fact_id,
                rc.id AS rule_id,
                0.60 AS similarity
            FROM deliv_facts df
            CROSS JOIN LATERAL (
                SELECT
                    id,
                    ts_rank_cd(
                        to_tsvector('english', claim || ' ' || exact_quote),
                        websearch_to_tsquery('english', df.query_text)
                    ) AS lex_rank
                FROM document_claims
                WHERE document_id = :rulebook_doc_id
                  AND to_tsvector('english', claim || ' ' || exact_quote)
                      @@ websearch_to_tsquery('english', df.query_text)
                ORDER BY lex_rank DESC
                LIMIT :kw_limit
            ) rc
        )
        SELECT
            fact_id,
            rule_id,
            MAX(similarity) AS similarity
        FROM (
            SELECT fact_id, rule_id, similarity FROM vector_hits
            UNION ALL
            SELECT fact_id, rule_id, similarity FROM keyword_hits
        ) combined
        GROUP BY fact_id, rule_id
        ORDER BY fact_id ASC, similarity DESC;
    """)

    res = await session.execute(sql, params)
    return [dict(row._mapping) for row in res]


def _build_topic_bundles(
    facts: List[Dict[str, Any]],
    matches: List[Dict[str, Any]],
    ordered_rules: List[DocumentClaim],
) -> List[Dict[str, Any]]:
    """
    Stage 3 (Anatoly Order — Expand FIRST, Deduplicate SECOND):
    1. Micro-Neighbor Expansion: For every matched Rulebook `rule_id`, include `±1` adjacent sibling
       rules from the same `(page_number, section_title)` so exceptions ("unless...", "except...")
       stay attached without sending full pages.
    2. Connected-Topic Deduplication: Any approved facts whose expanded Rulebook rules overlap
       are grouped into ONE compact topic bundle (~300-450 tokens) so related facts (e.g., Net 60 +
       Day 61 late fee) are judged together once.
    """
    fact_by_id = {f["fact_id"]: f for f in facts}
    rule_by_id = {r.id: r for r in ordered_rules}
    rule_index_by_id = {r.id: idx for idx, r in enumerate(ordered_rules)}

    expanded_rules_per_fact: Dict[int, Set[int]] = {}
    for m in matches:
        fid = int(m["fact_id"])
        rid = int(m["rule_id"])
        if fid not in fact_by_id or rid not in rule_by_id:
            continue

        target_rule = rule_by_id[rid]
        r_idx = rule_index_by_id[rid]
        rule_set = expanded_rules_per_fact.setdefault(fid, set())
        rule_set.add(rid)

        for neighbor_offset in (-1, 1):
            n_idx = r_idx + neighbor_offset
            if 0 <= n_idx < len(ordered_rules):
                neighbor = ordered_rules[n_idx]
                if (
                    neighbor.page_number == target_rule.page_number
                    and neighbor.section_title == target_rule.section_title
                ):
                    rule_set.add(neighbor.id)

    if not expanded_rules_per_fact:
        return []

    # Bipartite graph between ("F", fact_id) and ("R", rule_id) collapses overlapping rule hits
    bipartite = nx.Graph()
    for fid, rids in expanded_rules_per_fact.items():
        for rid in rids:
            bipartite.add_edge(("F", fid), ("R", rid))

    bundles: List[Dict[str, Any]] = []
    for comp in nx.connected_components(bipartite):
        fids = sorted(node[1] for node in comp if node[0] == "F")
        rids = sorted(
            (node[1] for node in comp if node[0] == "R"),
            key=lambda rid: (rule_by_id[rid].page_number, rid),
        )
        if not fids or not rids:
            continue
        bundle_rules = [rule_by_id[rid] for rid in rids]
        bundle_facts = [fact_by_id[fid] for fid in fids]
        topic_title = bundle_rules[0].section_title or bundle_facts[0]["topic"]
        bundles.append({
            "topic_title": topic_title,
            "facts": bundle_facts,
            "rules": bundle_rules,
        })

    bundles.sort(key=lambda b: b["facts"][0]["fact_id"])
    return bundles


async def _evaluate_bundle_with_gpt6(
    bundle: Dict[str, Any],
    rulebook_doc: Document,
    semaphore: asyncio.Semaphore,
) -> List[Dict[str, Any]]:
    """Stage 4: Runs pointer-based `gpt-6-sol` inversion check on a single deduplicated bundle."""
    fact_map = {f["fact_id"]: f for f in bundle["facts"]}
    rule_map = {r.id: r for r in bundle["rules"]}

    fact_lines = [
        f"[FACT #{f['fact_id']} | Topic: {f['topic']}] {f['clean_text']}"
        for f in bundle["facts"]
    ]
    rule_lines = [
        f"[RULE #{r.id} | {rulebook_doc.filename} | Page {r.page_number} | Section: {r.section_title}]\n"
        f"  Rule: {r.claim}\n"
        f'  Exact Quote: "{r.exact_quote}"'
        for r in bundle["rules"]
    ]

    prompt = (
        f"{RULEBOOK_INVERSION_PROMPT}\n\n"
        f"=== APPROVED & UNIQUE FACTS (BUNDLE: {bundle['topic_title']}) ===\n"
        f"{chr(10).join(fact_lines)}\n\n"
        f"=== AUTHORITATIVE RULEBOOK RULES ({rulebook_doc.filename}) ===\n"
        f"{chr(10).join(rule_lines)}\n\n"
        "Classify the approved facts against the rulebook rules:"
    )

    async with semaphore:
        print(
            f"[RULEBOOK JUDGE -> START] Model: {JUDGE_MODEL} | Topic: {bundle['topic_title']} | "
            f"Fact IDs: {list(fact_map.keys())} | Rule IDs: {list(rule_map.keys())}"
        )
        try:
            raw_res = await rulebook_judge.ainvoke(prompt)
            parsed: RulebookBundleOutput = (
                raw_res["parsed"] if isinstance(raw_res, dict) and "parsed" in raw_res else raw_res
            )
        except Exception as e:
            print(f"[RULEBOOK JUDGE ERROR] Topic '{bundle['topic_title']}': {e}")
            return []

    findings_out: List[Dict[str, Any]] = []
    items = parsed.findings if parsed and parsed.findings else []

    for f_item in items:
        if f_item.verdict != "CONTRADICTION":
            continue

        valid_fids = [fid for fid in f_item.violating_fact_ids if fid in fact_map]
        valid_rids = [rid for rid in f_item.violated_rule_ids if rid in rule_map]
        if not valid_fids or not valid_rids:
            continue

        violating_facts = [fact_map[fid] for fid in valid_fids]
        violated_rules = [rule_map[rid] for rid in valid_rids]

        target_section_ids = sorted({vf["fact_id"] for vf in violating_facts})
        violating_claim_ids = sorted({
            cid for vf in violating_facts for cid in (vf.get("claim_ids") or [])
        })
        adopted_rule_ids = [vr.id for vr in violated_rules]

        deliverable_quotes: List[Dict[str, Any]] = []
        for vf in violating_facts:
            if vf.get("citations"):
                for c in vf["citations"]:
                    deliverable_quotes.append({
                        "claim_id": c.get("claim_id"),
                        "doc_id": c.get("doc_id", 0),
                        "filename": c.get("filename") or f"Approved Fact ({vf['topic']})",
                        "page_number": c.get("page_number", 1),
                        "exact_quote": vf["clean_text"],
                    })
            else:
                deliverable_quotes.append({
                    "doc_id": 0,
                    "filename": f"Approved Fact ({vf['topic']})",
                    "page_number": 1,
                    "exact_quote": vf["clean_text"],
                })

        rulebook_citations = [
            {
                "claim_id": vr.id,
                "doc_id": rulebook_doc.id,
                "filename": rulebook_doc.filename,
                "page_number": vr.page_number,
                "exact_quote": vr.exact_quote,
            }
            for vr in violated_rules
        ]

        suggested = _clean_fact_text(f_item.suggested_compliant_clause or violated_rules[0].claim)
        topic_label = violating_facts[0]["topic"] or bundle["topic_title"]

        findings_out.append({
            "topic_title": topic_label,
            "severity": f_item.severity,
            "confidence": round(float(f_item.confidence), 2),
            "explanation": f_item.explanation.strip() or "Approved fact contradicts the authoritative Rulebook.",
            "suggested_compliant_clause": suggested,
            "target_section_ids": target_section_ids,
            "violating_claim_ids": violating_claim_ids,
            "adopted_rule_ids": adopted_rule_ids,
            "violating_statements": [vf["clean_text"] for vf in violating_facts],
            "deliverable_quotes": deliverable_quotes,
            "rulebook_citations": rulebook_citations,
        })

    print(
        f"[RULEBOOK JUDGE -> DONE]  Topic: {bundle['topic_title']} | "
        f"Contradictions Found: {len(findings_out)}"
    )
    return findings_out


async def run_rulebook_compliance_pipeline(
    thread_id: str,
    rulebook_doc_id: int,
) -> Dict[str, Any]:
    """
    Pre-Deliverable Option 1 Anatoly 4-Stage Rulebook Pipeline:
    Runs BEFORE Step 6 (`build_final_deliverable`) directly on raw Approved & Unique facts:
    1. Extracts Rulebook atomic rules into `document_claims` (`doc_type='RULEBOOK'`).
    2. Reuses existing `document_claims` embeddings for raw approved facts ($0 re-embedding!).
    3. Runs 1 single batched PostgreSQL hybrid query (`fact_id = deliverable_sections.id` <-> `rule_id = document_claims.id`).
    4. Expands sibling Rulebook rules (`±1`), groups overlapping facts, and runs `gpt-6-sol` pointer-based Inversion Detection.
    5. Saves `CONTRADICTION` items to `review_items` (`item_type='COMPLIANCE'`) for resolution before Step 6 builds the Final Deliverable & PDF.
    """
    async with AsyncSessionLocal() as session:
        rulebook_doc = await session.get(Document, rulebook_doc_id)
        if not rulebook_doc or rulebook_doc.status != "PARSED":
            raise ValueError(f"Rulebook document #{rulebook_doc_id} is not parsed.")

        await extract_all_document_claims(session, [rulebook_doc_id])
        rulebook_doc = await session.get(Document, rulebook_doc_id)
        rulebook_doc.doc_type = "RULEBOOK"
        await session.commit()

        run_row = await session.scalar(
            select(ReconciliationRun).where(ReconciliationRun.thread_id == thread_id)
        )
        if not run_row:
            run_row = ReconciliationRun(
                thread_id=thread_id,
                project_id=rulebook_doc.project_id,
                status="REVIEW_PENDING",
            )
            session.add(run_row)
            await session.flush()

        sections = (
            await session.execute(
                select(DeliverableSection)
                .where(DeliverableSection.run_thread_id == thread_id)
                .order_by(DeliverableSection.id)
            )
        ).scalars().all()
        if not sections:
            raise ValueError("No approved facts found for this thread.")

        ordered_rules = (
            await session.execute(
                select(DocumentClaim)
                .where(DocumentClaim.document_id == rulebook_doc_id)
                .order_by(DocumentClaim.page_number, DocumentClaim.id)
            )
        ).scalars().all()

        # Stage 1: Load raw approved facts & reuse stored embeddings from document_claims
        facts = await _load_raw_approved_facts_and_embeddings(session, list(sections))
        matches: List[Dict[str, Any]] = []
        bundles: List[Dict[str, Any]] = []

        if facts and ordered_rules:
            # Stage 2: 1 Single Batched Hybrid SQL Query (Vector UNION Keyword)
            matches = await _fetch_hybrid_rulebook_matches(
                session=session,
                facts=facts,
                rulebook_doc_id=rulebook_doc_id,
            )

            # Stage 3: Micro-Neighbor Expansion FIRST -> Connected Topic Deduplication SECOND
            bundles = _build_topic_bundles(
                facts=facts,
                matches=matches,
                ordered_rules=list(ordered_rules),
            )

        # Stage 4: Parallel gpt-6-sol Inversion Detection on surviving bundles
        sem = asyncio.Semaphore(_JUDGE_CONCURRENCY)
        per_bundle = await asyncio.gather(
            *[_evaluate_bundle_with_gpt6(b, rulebook_doc, sem) for b in bundles]
        )
        contradictions = [item for sublist in per_bundle for item in sublist]

        await session.execute(
            delete(ReviewItem).where(
                ReviewItem.run_thread_id == thread_id,
                ReviewItem.item_type == "COMPLIANCE",
            )
        )

        created_items: List[Dict[str, Any]] = []
        for c_item in contradictions:
            conf_pct = int(round(c_item["confidence"] * 100))
            summary_text = f"[Confidence: {conf_pct}%] {c_item['explanation']}"
            options_payload = [
                {
                    "option_id": "opt_adopt_rulebook",
                    "option_label": c_item["suggested_compliant_clause"],
                    "action_hint": "ADOPT_RULEBOOK",
                    "target_section_ids": c_item["target_section_ids"],
                    "violating_claim_ids": c_item["violating_claim_ids"],
                    "adopted_rule_ids": c_item["adopted_rule_ids"],
                    "citations": c_item["rulebook_citations"],
                },
                {
                    "option_id": "opt_keep_deliverable",
                    "option_label": (
                        "Keep Approved Fact As-Is (Exception / Waiver): "
                        + " | ".join(c_item["violating_statements"])
                    ),
                    "action_hint": "KEEP_DELIVERABLE",
                    "target_section_ids": c_item["target_section_ids"],
                    "violating_claim_ids": c_item["violating_claim_ids"],
                    "citations": c_item["deliverable_quotes"],
                },
            ]
            combined_citations = [*c_item["deliverable_quotes"], *c_item["rulebook_citations"]]

            rev = ReviewItem(
                run_thread_id=thread_id,
                item_type="COMPLIANCE",
                category=c_item["topic_title"],
                severity=c_item["severity"],
                summary=summary_text,
                options_json=options_payload,
                citations_json=combined_citations,
                status="PENDING",
            )
            session.add(rev)
            await session.flush()
            created_items.append({
                "id": rev.id,
                "category": rev.category,
                "severity": rev.severity,
                "summary": rev.summary,
                "options": options_payload,
                "citations": combined_citations,
                "status": rev.status,
            })

        audit_status = "PENDING_COMPLIANCE_REVIEW" if created_items else "COMPLIANT"
        is_finalized = len(created_items) == 0

        audit_payload: Dict[str, Any] = {
            "thread_id": thread_id,
            "source": "Anatoly 4-Stage Semantic Contradiction Pipeline (Pre-Build Option 1)",
            "source_of_truth": rulebook_doc.filename,
            "source_truth_doc_id": rulebook_doc.id,
            "status": audit_status,
            "finalized": is_finalized,
            "total_deliverable_facts": len(facts),
            "total_rulebook_rules": len(ordered_rules),
            "hybrid_candidate_pairs": len(matches),
            "bundles_judged": len(bundles),
            "pending_compliance_reviews": len(created_items),
            "compliance_review_items": created_items,
            "checks": [
                {
                    "rule_id": "rulebook_semantic_inversion_check",
                    "requirement": (
                        f"Approved & unique facts must not contradict {rulebook_doc.filename}."
                    ),
                    "status": "FAIL" if created_items else "PASS",
                    "findings": [
                        {
                            "section": ci["category"],
                            "message": ci["summary"],
                        }
                        for ci in created_items
                    ],
                }
            ],
        }

        existing_audit = await session.scalar(
            select(ComplianceAudit).where(ComplianceAudit.run_thread_id == thread_id)
        )
        if existing_audit:
            existing_audit.status = audit_status
            existing_audit.result_json = audit_payload
            existing_audit.source_truth_doc_id = rulebook_doc.id
            existing_audit.finalized = is_finalized
        else:
            session.add(ComplianceAudit(
                run_thread_id=thread_id,
                status=audit_status,
                result_json=audit_payload,
                source_truth_doc_id=rulebook_doc.id,
                finalized=is_finalized,
            ))

        await session.commit()

    await ws_manager.broadcast(thread_id, "COMPLIANCE_CHECK_COMPLETE", audit_payload)
    return audit_payload
