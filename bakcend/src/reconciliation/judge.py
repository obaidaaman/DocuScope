import os
import asyncio
from typing import List, Dict, Set
from langchain_openai import ChatOpenAI
from dotenv import load_dotenv

from ..models.pydantic_models import (
    TopicCluster,
    SectionClaim,
    EvidenceItem,
    ConflictOption,
    BucketJudgeOutput,
    JudgeVerdict,
)

load_dotenv()

JUDGE_MODEL = os.getenv("OPENAI_JUDGE_MODEL", "gpt-6-sol")
llm = ChatOpenAI(
    model=JUDGE_MODEL,
    reasoning_effort="medium",
    use_responses_api=True,
)
structured_judge = llm.with_structured_output(BucketJudgeOutput, include_raw=True)


def _est_tokens(text_str: str) -> int:
    try:
        return llm.get_num_tokens(text_str)
    except Exception:
        return max(1, len(text_str) // 4)


JUDGE_SYSTEM_PROMPT = """You are a meticulous, impartial Cross-Document Reconciliation Judge.
You receive ONE topic bucket containing standalone atomic claims from 2 or more documents. Each claim has a unique `CLAIM #<id>` along with its document name, page number, fact text, and verbatim quote.

YOUR 4 MANDATORY BUCKET RULES:

1. AUTO-APPROVE EXTRA NON-CLASHING DETAILS (`approved_groups`):
   - Any claim in this bucket that provides additional scope, operational detail, or policy that does NOT clash with any other document MUST be placed in `approved_groups` so it is auto-approved.
   - Normal chronological dates or valid, properly authorized amendments are NOT conflicts — auto-approve them.

2. AUTO-APPROVE MULTI-DOCUMENT AGREEMENTS & COMBINE CITATIONS (`approved_groups`):
   - Whenever 2 or more claims from different documents agree on the same fact without contradiction, group ALL of their `claim_ids` together into ONE `JudgeApprovedGroup` with a clean, standalone `statement` so their citations combine (e.g., [Doc A p.1, Doc B p.4]).

3. ONE CONFLICT FOR 3+ DOCUMENT DISAGREEMENTS + MERGE SAME-ANSWER DOCS (`conflicts`):
   - When 2, 3, 4, or more documents disagree on the SAME topic/attribute (e.g., Senior Engineer hourly rate, or Invoice Payment Net Days), put ALL of them into ONE SINGLE `JudgeConflictItem`.
   - NEVER split a multi-document disagreement into separate pair-by-pair conflicts (e.g., NEVER output "Doc A vs Doc B" and "Doc B vs Doc C" as two conflicts).
   - Inside `options`, MERGE all claims/documents that give the SAME answer/value into ONE single `JudgeConflictOption` containing all of their `claim_ids` (for example, if 2 docs say $175/hr, 1 doc says $165/hr, and 1 doc says $185/hr, output 1 conflict with 3 options: Option 1 has both $175 claim_ids, Option 2 has the $165 claim_id, Option 3 has the $185 claim_id).
   - Check the GLOBAL DOCUMENT GOVERNANCE CONTEXT: if a subordinate or draft document attempts to override a governing document without satisfying explicit amendment/signatory rules, treat that deviation as a genuine `CONFLICT`.

4. KEEP SEPARATE ITEMS SEPARATE (NEVER LUMP DIFFERENT ITEMS TOGETHER):
   - Different items, different job roles, or distinct contractual attributes that landed in the same bucket (for example, Senior Engineer hourly rate vs QA Analyst hourly rate, or Payment Window vs Late Interest Percentage) MUST be separate entries in `conflicts` / `approved_groups` — NEVER lump different items into a single conflict card.

STRICT CLAIM ID ACCOUNTING:
- Reference ONLY valid `claim_id` integers listed in the prompt.
- Every `claim_id` in the bucket must be accounted for in either `approved_groups` or `conflicts`.
- A `claim_id` may appear in AT MOST ONE conflict option (never duplicate a `claim_id` across multiple conflicts or options)."""


def _claim_to_evidence(cl: SectionClaim) -> EvidenceItem:
    return EvidenceItem(
        claim_id=cl.claim_id if cl.claim_id and cl.claim_id > 0 else None,
        doc_id=int(cl.doc_id or 0),
        filename=cl.filename,
        page_number=cl.page_number,
        exact_quote=cl.exact_quote or cl.claim,
    )


def _hydrate_bucket_output(
    cluster: TopicCluster,
    claim_map: Dict[int, SectionClaim],
    parsed: BucketJudgeOutput,
) -> List[JudgeVerdict]:
    """
    Deterministically hydrates `claim_id` pointers into grounded EvidenceItems,
    enforces disjoint claim ownership (preventing pairwise duplicate conflict cards),
    merges citations per option/agreement, and auto-approves any unaccounted non-clashing claims.
    """
    verdicts: List[JudgeVerdict] = []
    used_in_conflict: Set[int] = set()
    used_in_approved: Set[int] = set()

    # 1. Hydrate Conflicts (enforcing disjoint claim_ids across conflicts & options)
    for conflict in (parsed.conflicts or []):
        seen_in_this_conflict: Set[int] = set()
        candidate_options: List[tuple[str, List[int]]] = []
        conflict_docs: Set[int] = set()

        for raw_opt in (conflict.options or []):
            opt_cids = [
                cid for cid in dict.fromkeys(raw_opt.claim_ids or [])
                if cid in claim_map
                and cid not in used_in_conflict
                and cid not in seen_in_this_conflict
            ]
            if not opt_cids:
                continue
            seen_in_this_conflict.update(opt_cids)
            for cid in opt_cids:
                if claim_map[cid].doc_id is not None:
                    conflict_docs.add(int(claim_map[cid].doc_id))
            label = (raw_opt.option_label or "").strip() or claim_map[opt_cids[0]].claim
            candidate_options.append((label, opt_cids))

        # Real conflict requires >= 2 distinct competing options across >= 2 documents
        if len(candidate_options) < 2 or len(conflict_docs) < 2:
            continue

        used_in_conflict.update(seen_in_this_conflict)

        hydrated_options: List[ConflictOption] = []
        all_conflict_citations: List[EvidenceItem] = []
        all_conflict_cids: List[int] = []

        for idx, (label, opt_cids) in enumerate(candidate_options, 1):
            opt_citations = [_claim_to_evidence(claim_map[cid]) for cid in opt_cids]
            hydrated_options.append(ConflictOption(
                option_id=f"opt_{idx}",
                option_label=label,
                claim_ids=[cid for cid in opt_cids if cid > 0],
                citations=opt_citations,
            ))
            all_conflict_citations.extend(opt_citations)
            all_conflict_cids.extend(cid for cid in opt_cids if cid > 0)

        verdicts.append(JudgeVerdict(
            topic_name=(conflict.topic_name or cluster.topic_hint or "Conflicting Term").strip(),
            status="CONFLICT",
            severity=conflict.severity,
            explanation=(conflict.explanation or "").strip(),
            claim_ids=all_conflict_cids,
            options=hydrated_options,
            evidence=all_conflict_citations,
        ))

    # 2. Hydrate Approved Groups (extra non-clashing details + multi-doc agreements with combined citations)
    for grp in (parsed.approved_groups or []):
        valid_cids = [
            cid for cid in dict.fromkeys(grp.claim_ids or [])
            if cid in claim_map
            and cid not in used_in_conflict
            and cid not in used_in_approved
        ]
        if not valid_cids:
            continue
        used_in_approved.update(valid_cids)
        combined_citations = [_claim_to_evidence(claim_map[cid]) for cid in valid_cids]
        statement = (grp.statement or "").strip() or claim_map[valid_cids[0]].claim
        title = (grp.topic_name or claim_map[valid_cids[0]].section_title or cluster.topic_hint or "Agreed Fact").strip()

        verdicts.append(JudgeVerdict(
            topic_name=title,
            status="AGREEMENT",
            severity="NONE",
            explanation=statement,
            claim_ids=[cid for cid in valid_cids if cid > 0],
            options=[],
            evidence=combined_citations,
        ))

    # 3. 100% Claim Accounting Safety Net: auto-approve any non-conflicting claim omitted by the LLM
    for cid, cl in claim_map.items():
        if cid not in used_in_conflict and cid not in used_in_approved:
            used_in_approved.add(cid)
            verdicts.append(JudgeVerdict(
                topic_name=(cl.section_title or cluster.topic_hint or "Additional Detail").strip(),
                status="AGREEMENT",
                severity="NONE",
                explanation=cl.claim,
                claim_ids=[cid] if cid > 0 else [],
                options=[],
                evidence=[_claim_to_evidence(cl)],
            ))

    return verdicts


def _build_bucket_claim_map(cluster: TopicCluster) -> Dict[int, SectionClaim]:
    claim_map: Dict[int, SectionClaim] = {}
    if cluster.claims:
        for idx, cl in enumerate(cluster.claims, 1):
            cid = cl.claim_id if cl.claim_id is not None else -idx
            claim_map[cid] = cl
    else:
        # Backwards-compatible fallback if a caller passes only passages
        for idx, p in enumerate(cluster.passages, 1):
            cid = -idx
            claim_map[cid] = SectionClaim(
                claim_id=None,
                doc_id=p.doc_id,
                filename=p.filename,
                chunk_index=p.chunk_index,
                page_number=p.page_number,
                section_title=cluster.topic_hint or f"Bucket #{cluster.dabba_id}",
                claim=p.extracted_claim or p.text,
                exact_quote=p.text,
            )
    return claim_map


async def evaluate_single_dabba(
    cluster: TopicCluster,
    semaphore: asyncio.Semaphore,
) -> List[JudgeVerdict]:
    claim_map = _build_bucket_claim_map(cluster)
    if not claim_map:
        return []

    async with semaphore:
        claim_blocks = []
        for cid, cl in claim_map.items():
            doc_label = f"Doc {cl.doc_id}: {cl.filename}" if cl.filename else f"Doc {cl.doc_id}"
            claim_blocks.append(
                f"[CLAIM #{cid} | {doc_label} | Page {cl.page_number} | Section: {cl.section_title}]\n"
                f"Fact: {cl.claim}\n"
                f'Exact Quote: "{cl.exact_quote}"'
            )

        formatted_claims = "\n\n".join(claim_blocks)
        topic_header = f"TOPIC BUCKET #{cluster.dabba_id}: {cluster.topic_hint}" if cluster.topic_hint else f"TOPIC BUCKET #{cluster.dabba_id}"
        gov_block = (
            f"GLOBAL DOCUMENT GOVERNANCE & HIERARCHY CONTEXT:\n{cluster.governance_context}\n\n"
            if cluster.governance_context
            else ""
        )

        prompt = f"""{JUDGE_SYSTEM_PROMPT}

{gov_block}{topic_header}
CLAIMS IN THIS BUCKET:
{formatted_claims}

Evaluate all claims in this bucket according to the 4 mandatory rules:"""

        est_in = _est_tokens(prompt)
        print(
            f"[STEP 4 JUDGE -> START] Model: {JUDGE_MODEL} | Dabba #{cluster.dabba_id} "
            f"({cluster.topic_hint}) | Claims: {list(claim_map.keys())} | Est Input Tokens: {est_in}"
        )

        try:
            raw_res = await structured_judge.ainvoke(prompt)
            parsed: BucketJudgeOutput = raw_res["parsed"]
            usage = getattr(raw_res.get("raw"), "usage_metadata", None) or {}
            in_tok = usage.get("input_tokens", "N/A")
            out_tok = usage.get("output_tokens", "N/A")
            hydrated = _hydrate_bucket_output(cluster, claim_map, parsed or BucketJudgeOutput())
            print(
                f"[STEP 4 JUDGE -> DONE]  Dabba #{cluster.dabba_id} ({cluster.topic_hint}) | "
                f"Conflicts: {sum(1 for v in hydrated if v.status == 'CONFLICT')} | "
                f"Approved: {sum(1 for v in hydrated if v.status == 'AGREEMENT')} | "
                f"Input Tokens: {in_tok} | Output Tokens: {out_tok}"
            )
            return hydrated
        except Exception as e:
            print(f"[JUDGE ERROR] Failed to evaluate Dabba #{cluster.dabba_id}: {e}")
            return []


async def run_llm_judge_pipeline(
    clusters: List[TopicCluster],
    max_concurrency: int = 5,
) -> List[JudgeVerdict]:
    if not clusters:
        return []

    semaphore = asyncio.Semaphore(max_concurrency)
    tasks = [evaluate_single_dabba(c, semaphore) for c in clusters]
    raw_results = await asyncio.gather(*tasks, return_exceptions=True)

    verdicts: List[JudgeVerdict] = []
    for res in raw_results:
        if isinstance(res, list):
            verdicts.extend(res)
        elif isinstance(res, JudgeVerdict):
            verdicts.append(res)

    return verdicts
