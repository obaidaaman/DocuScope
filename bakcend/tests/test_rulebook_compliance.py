import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.controller.reconciliation_controller import resolve_review_items_controller
from src.models.pydantic_models import (
    ResolveReviewItemsRequest,
    RulebookBundleOutput,
    RulebookContradictionFinding,
)
from src.reconciliation.compliance.rulebook_comparator import (
    _build_topic_bundles,
    _evaluate_bundle_with_gpt6,
    _fetch_hybrid_rulebook_matches,
    _load_raw_approved_facts_and_embeddings,
)


class TestRulebookPreBuildPipeline(unittest.IsolatedAsyncioTestCase):
    async def test_stage1_reuses_stored_claim_embeddings_without_reembedding_and_skips_rejected_claims(self):
        raw_sections = [
            SimpleNamespace(
                id=14,
                title="Payment Window",
                category="Payment Window",
                committed_markdown="Client pays undisputed invoices within Net 60 days.",
                citations_json=[{"claim_id": 101, "doc_id": 1, "filename": "MSA.pdf", "page_number": 2, "exact_quote": "Net 60"}],
            ),
            SimpleNamespace(
                id=15,
                title="QA Rate",
                category="QA Rate",
                committed_markdown="QA rate is $185/hr.",
                citations_json=[{"claim_id": 401, "doc_id": 4, "filename": "INV.pdf", "page_number": 1, "exact_quote": "$185/hr"}],
            ),
        ]
        stored_claims = [
            SimpleNamespace(id=101, status="APPROVED", embedding=[0.11, 0.22]),
            SimpleNamespace(id=401, status="REJECTED", embedding=[0.99, 0.88]),
        ]

        claims_res = MagicMock()
        claims_res.scalars.return_value.all.return_value = stored_claims
        session = AsyncMock()
        session.execute.return_value = claims_res

        with patch("src.reconciliation.compliance.rulebook_comparator.openai_client.embeddings.create") as mock_embed:
            facts = await _load_raw_approved_facts_and_embeddings(session, raw_sections)

        # Zero OpenAI embedding calls because claim #101 already had a stored vector, and rejected claim #401 was excluded!
        mock_embed.assert_not_called()
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0]["fact_id"], 14)  # Real deliverable_sections.id PK!
        self.assertEqual(facts[0]["embedding"], [0.11, 0.22])

    async def test_stage2_executes_single_batched_hybrid_sql_query_with_real_db_ids(self):
        facts = [
            {"fact_id": 14, "clean_text": "Weekly kickoff Tuesday 10 AM", "embedding": [0.1, 0.2]},
            {"fact_id": 18, "clean_text": "Client pays invoices Net 60 days", "embedding": [0.4, 0.5]},
        ]

        fake_row = MagicMock()
        fake_row._mapping = {"fact_id": 18, "rule_id": 901, "similarity": 0.84}
        session = AsyncMock()
        session.execute.return_value = [fake_row]

        rows = await _fetch_hybrid_rulebook_matches(session, facts, rulebook_doc_id=88)

        session.execute.assert_awaited_once()
        sql_str = str(session.execute.await_args.args[0])
        params = session.execute.await_args.args[1]
        self.assertIn("CROSS JOIN LATERAL", sql_str)
        self.assertIn("websearch_to_tsquery", sql_str)
        self.assertEqual(params["rulebook_doc_id"], 88)
        self.assertEqual(params["fact_id_1"], 18)
        self.assertEqual(rows, [{"fact_id": 18, "rule_id": 901, "similarity": 0.84}])

    def test_stage3_expands_same_section_sibling_rules_then_groups_related_facts(self):
        facts = [
            {"fact_id": 11, "topic": "Kickoff", "clean_text": "Kickoff Monday", "claim_ids": [10], "citations": []},
            {"fact_id": 18, "topic": "Payment Window", "clean_text": "Payment Net 60", "claim_ids": [101], "citations": []},
            {"fact_id": 19, "topic": "Late Interest", "clean_text": "Late fee after Day 60", "claim_ids": [102], "citations": []},
        ]
        ordered_rules = [
            SimpleNamespace(id=901, page_number=6, section_title="Payment Policy", claim="Max Net 45", exact_quote="Max Net 45 days."),
            SimpleNamespace(id=902, page_number=6, section_title="Payment Policy", claim="Exception for $500k+", exact_quote="Except >$500k."),
            SimpleNamespace(id=903, page_number=9, section_title="Security Policy", claim="AES-256 required", exact_quote="Use AES-256."),
        ]
        matches = [
            {"fact_id": 18, "rule_id": 901, "similarity": 0.83},
            {"fact_id": 19, "rule_id": 901, "similarity": 0.72},
        ]

        bundles = _build_topic_bundles(facts, matches, ordered_rules)
        self.assertEqual(len(bundles), 1)
        self.assertEqual([f["fact_id"] for f in bundles[0]["facts"]], [18, 19])
        self.assertEqual([r.id for r in bundles[0]["rules"]], [901, 902])

    async def test_stage4_gpt6_ignores_neutral_and_hydrates_db_pointers(self):
        bundle = {
            "topic_title": "4.2 Payment Policy",
            "facts": [
                {"fact_id": 17, "topic": "Invoice Delivery", "clean_text": "Invoices submitted via email", "claim_ids": [99], "citations": []},
                {
                    "fact_id": 18,
                    "topic": "Payment Window",
                    "clean_text": "Client pays undisputed invoices within Net 60 days",
                    "claim_ids": [101],
                    "citations": [{"claim_id": 101, "doc_id": 1, "filename": "MSA.pdf", "page_number": 2, "exact_quote": "Net 60 days"}],
                },
            ],
            "rules": [
                SimpleNamespace(
                    id=901,
                    page_number=6,
                    section_title="4.2 Payment Policy",
                    claim="Maximum permissible payment window is Net 45 days.",
                    exact_quote="Vendor payment terms shall not exceed Net 45 days.",
                )
            ],
        }
        rulebook_doc = SimpleNamespace(id=88, filename="Company_Rulebook.pdf")

        mock_output = RulebookBundleOutput(
            findings=[
                RulebookContradictionFinding(
                    verdict="NEUTRAL",
                    confidence=0.92,
                    severity="LOW",
                    violating_fact_ids=[17],
                    violated_rule_ids=[],
                ),
                RulebookContradictionFinding(
                    verdict="CONTRADICTION",
                    confidence=0.96,
                    severity="HIGH",
                    violating_fact_ids=[18],
                    violated_rule_ids=[901],
                    explanation="Approved fact allows Net 60 days, violating Rulebook's strict Net 45 maximum.",
                    suggested_compliant_clause="Client pays undisputed invoices within Net 45 days.",
                ),
            ]
        )

        with patch("src.reconciliation.compliance.rulebook_comparator.rulebook_judge") as mock_judge:
            mock_judge.ainvoke = AsyncMock(return_value={"parsed": mock_output})
            findings = await _evaluate_bundle_with_gpt6(bundle, rulebook_doc, asyncio.Semaphore(2))

        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["target_section_ids"], [18])
        self.assertEqual(findings[0]["violating_claim_ids"], [101])
        self.assertEqual(findings[0]["adopted_rule_ids"], [901])
        self.assertEqual(findings[0]["rulebook_citations"][0]["filename"], "Company_Rulebook.pdf")
        self.assertEqual(findings[0]["rulebook_citations"][0]["page_number"], 6)

    async def test_adopting_rulebook_rule_rejects_violating_claim_approves_rule_claim_and_updates_raw_fact(self):
        raw_fact_section = SimpleNamespace(
            id=18,
            run_thread_id="thread-rb",
            category="Payment Window",
            title="Payment Window",
            committed_markdown="Client pays undisputed invoices within Net 60 days.",
            citations_json=[{"claim_id": 101, "doc_id": 1, "filename": "MSA.pdf", "page_number": 2, "exact_quote": "Net 60 days"}],
            created_at=None,
        )
        item = SimpleNamespace(
            id=77,
            run_thread_id="thread-rb",
            item_type="COMPLIANCE",
            category="Payment Window",
            severity="HIGH",
            summary="[Confidence: 96%] Net 60 violates max Net 45.",
            status="PENDING",
            resolution_notes=None,
            options_json=[
                {
                    "option_id": "opt_adopt_rulebook",
                    "option_label": "Client pays undisputed invoices within Net 45 days.",
                    "target_section_ids": [18],
                    "violating_claim_ids": [101],
                    "adopted_rule_ids": [901],
                    "citations": [
                        {
                            "claim_id": 901,
                            "doc_id": 88,
                            "filename": "Company_Rulebook.pdf",
                            "page_number": 6,
                            "exact_quote": "Vendor payment terms shall not exceed Net 45 days.",
                        }
                    ],
                }
            ],
            citations_json=[],
        )
        audit = SimpleNamespace(
            source_truth_doc_id=88,
            status="PENDING_COMPLIANCE_REVIEW",
            finalized=False,
            result_json={"checks": []},
        )

        executed_sql = []

        async def fake_execute(stmt):
            executed_sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            res = MagicMock()
            res.scalars.return_value.all.return_value = [item]
            return res

        db = AsyncMock()
        db.get = AsyncMock(side_effect=lambda model, pk: item if pk == 77 else raw_fact_section)
        db.execute = AsyncMock(side_effect=fake_execute)
        db.scalar = AsyncMock(return_value=audit)

        res = await resolve_review_items_controller(
            ResolveReviewItemsRequest(
                thread_id="thread-rb",
                resolutions=[
                    {
                        "review_item_id": 77,
                        "action": "APPROVE_DOC",
                        "chosen_option_id": "opt_adopt_rulebook",
                    }
                ],
            ),
            db,
        )

        sql_blob = "\n".join(executed_sql)
        # Violating claim #101 -> REJECTED; Adopted Rulebook claim #901 -> APPROVED!
        self.assertIn("UPDATE document_claims SET status='REJECTED' WHERE document_claims.id IN (101)", sql_blob)
        self.assertIn("UPDATE document_claims SET status='APPROVED' WHERE document_claims.id IN (901)", sql_blob)
        # Raw fact row updated cleanly for Step 6 final deliverable generation!
        self.assertEqual(
            raw_fact_section.committed_markdown,
            "Client pays undisputed invoices within Net 45 days.",
        )
        self.assertEqual(raw_fact_section.citations_json[0]["filename"], "Company_Rulebook.pdf")
        self.assertEqual(res["compliance_audit"]["status"], "HUMAN_APPROVED")


if __name__ == "__main__":
    unittest.main()
