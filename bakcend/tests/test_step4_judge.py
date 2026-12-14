import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.pydantic_models import (
    TopicCluster,
    SectionClaim,
    BucketJudgeOutput,
    JudgeApprovedGroup,
    JudgeConflictItem,
    JudgeConflictOption,
)
from src.reconciliation.judge import evaluate_single_dabba, _hydrate_bucket_output


class TestStep4BucketJudge(unittest.IsolatedAsyncioTestCase):
    def _make_rates_bucket(self) -> TopicCluster:
        return TopicCluster(
            dabba_id=1,
            topic_hint="Hourly Billing Rates & Policies",
            governance_context="- Doc #1 (MSA.pdf) [MSA | SIGNED]",
            document_ids=[1, 2, 3, 4],
            claims=[
                # Senior Engineer across 4 docs: $175, $175, $165, $185
                SectionClaim(claim_id=101, doc_id=1, filename="MSA.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="Senior Engineer hourly rate is $175/hr under MSA.pdf.", exact_quote="Senior Engineer: $175/hr"),
                SectionClaim(claim_id=201, doc_id=2, filename="SOW.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="Senior Engineer hourly rate is $175/hr under SOW.pdf.", exact_quote="Sr. Engineer | $175/hr"),
                SectionClaim(claim_id=301, doc_id=3, filename="CO.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="Senior Engineer hourly rate is $165/hr under CO.pdf.", exact_quote="Senior Engineer: $165/hr"),
                SectionClaim(claim_id=401, doc_id=4, filename="INV.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="Senior Engineer billed at $185/hr on INV.pdf.", exact_quote="Senior Engineer | $185/hr"),
                # Separate job role in SAME bucket: QA Analyst ($120 vs $135)
                SectionClaim(claim_id=105, doc_id=1, filename="MSA.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="QA Analyst hourly rate is $120/hr under MSA.pdf.", exact_quote="QA Analyst: $120/hr"),
                SectionClaim(claim_id=405, doc_id=4, filename="INV.pdf", chunk_index=0, page_number=1, section_title="Rates", claim="QA Analyst billed at $135/hr on INV.pdf.", exact_quote="QA Analyst | $135/hr"),
                # Multi-doc agreement in SAME bucket: Overtime approval
                SectionClaim(claim_id=110, doc_id=1, filename="MSA.pdf", chunk_index=1, page_number=2, section_title="Overtime", claim="Overtime requires prior written Client VP approval under MSA.pdf.", exact_quote="Overtime requires prior written Client VP approval."),
                SectionClaim(claim_id=210, doc_id=2, filename="SOW.pdf", chunk_index=1, page_number=3, section_title="Overtime", claim="No overtime may be billed without prior written Client VP approval under SOW.pdf.", exact_quote="No overtime without prior written Client VP approval."),
                # Extra non-clashing detail in SAME bucket: Friday timesheets
                SectionClaim(claim_id=205, doc_id=2, filename="SOW.pdf", chunk_index=1, page_number=3, section_title="Timesheets", claim="Timesheets must be submitted every Friday by 5:00 PM EST under SOW.pdf.", exact_quote="Timesheets due every Friday by 5:00 PM EST."),
            ],
        )

    async def test_bucket_judge_handles_all_four_rules_and_merges_options(self):
        bucket = self._make_rates_bucket()

        # Simulate Judge output (intentionally omitting #205 to also verify Rule 1 Python safety net!)
        judge_out = BucketJudgeOutput(
            approved_groups=[
                JudgeApprovedGroup(
                    topic_name="Overtime Pre-Approval",
                    statement="Overtime requires prior written approval from the Client VP.",
                    claim_ids=[110, 210],
                )
            ],
            conflicts=[
                JudgeConflictItem(
                    topic_name="Senior Engineer Hourly Rate",
                    severity="HIGH",
                    explanation="Documents state three conflicting hourly rates for Senior Engineer ($175/hr, $165/hr, $185/hr).",
                    options=[
                        JudgeConflictOption(option_label="Senior Engineer hourly rate is $175/hr", claim_ids=[101, 201]),
                        JudgeConflictOption(option_label="Senior Engineer hourly rate is $165/hr", claim_ids=[301]),
                        JudgeConflictOption(option_label="Senior Engineer hourly rate is $185/hr", claim_ids=[401]),
                    ],
                ),
                JudgeConflictItem(
                    topic_name="QA Analyst Hourly Rate",
                    severity="HIGH",
                    explanation="MSA sets QA Analyst at $120/hr while Invoice bills $135/hr.",
                    options=[
                        JudgeConflictOption(option_label="QA Analyst hourly rate is $120/hr", claim_ids=[105]),
                        JudgeConflictOption(option_label="QA Analyst hourly rate is $135/hr", claim_ids=[405]),
                    ],
                ),
            ],
        )

        with patch("src.reconciliation.judge.structured_judge") as mock_judge:
            mock_judge.ainvoke = AsyncMock(return_value={"parsed": judge_out, "raw": MagicMock(usage_metadata={})})
            verdicts = await evaluate_single_dabba(bucket, asyncio.Semaphore(2))

        conflicts = [v for v in verdicts if v.status == "CONFLICT"]
        agreements = [v for v in verdicts if v.status == "AGREEMENT"]

        # Rule 3 & Rule 4: Exactly 2 separate conflict cards (Senior Engineer + QA Analyst)
        self.assertEqual(len(conflicts), 2)

        sr_card = conflicts[0]
        self.assertEqual(sr_card.topic_name, "Senior Engineer Hourly Rate")
        # 4 disagreeing docs ($175, $175, $165, $185) -> 1 card with 3 merged choices!
        self.assertEqual(len(sr_card.options), 3)
        self.assertEqual(sr_card.options[0].claim_ids, [101, 201])
        self.assertEqual([c.filename for c in sr_card.options[0].citations], ["MSA.pdf", "SOW.pdf"])
        self.assertEqual(sr_card.options[1].claim_ids, [301])
        self.assertEqual(sr_card.options[2].claim_ids, [401])

        qa_card = conflicts[1]
        self.assertEqual(qa_card.topic_name, "QA Analyst Hourly Rate")
        self.assertEqual(len(qa_card.options), 2)

        # Rule 2 (Multi-doc agreement with combined citations) + Rule 1 (Extra non-clashing #205 auto-approved!)
        self.assertEqual(len(agreements), 2)
        overtime_agreed = agreements[0]
        self.assertEqual(overtime_agreed.claim_ids, [110, 210])
        self.assertEqual([(c.filename, c.page_number) for c in overtime_agreed.evidence], [("MSA.pdf", 2), ("SOW.pdf", 3)])

        extra_detail = agreements[1]
        self.assertEqual(extra_detail.claim_ids, [205])
        self.assertIn("Friday by 5:00 PM EST", extra_detail.explanation)

    def test_disjoint_claim_guard_blocks_redundant_pairwise_conflict(self):
        bucket = TopicCluster(
            dabba_id=2,
            topic_hint="Payment Terms",
            document_ids=[1, 2, 3],
            claims=[
                SectionClaim(claim_id=1, doc_id=1, filename="MSA.pdf", chunk_index=0, page_number=1, section_title="Payment", claim="Net 45", exact_quote="Net 45"),
                SectionClaim(claim_id=2, doc_id=2, filename="SOW.pdf", chunk_index=0, page_number=1, section_title="Payment", claim="Net 30", exact_quote="Net 30"),
                SectionClaim(claim_id=3, doc_id=3, filename="INV.pdf", chunk_index=0, page_number=1, section_title="Payment", claim="Net 15", exact_quote="Net 15"),
            ],
        )
        claim_map = {c.claim_id: c for c in bucket.claims}

        # Suppose LLM emits main conflict [1, 2, 3] AND also tries a duplicate pairwise [1 vs 3]
        bad_out = BucketJudgeOutput(
            approved_groups=[],
            conflicts=[
                JudgeConflictItem(
                    topic_name="Payment Terms",
                    severity="HIGH",
                    explanation="Net 45 vs Net 30 vs Net 15",
                    options=[
                        JudgeConflictOption(option_label="Net 45", claim_ids=[1]),
                        JudgeConflictOption(option_label="Net 30", claim_ids=[2]),
                        JudgeConflictOption(option_label="Net 15", claim_ids=[3]),
                    ],
                ),
                JudgeConflictItem(
                    topic_name="Invoice Net 15 vs MSA Net 45",
                    severity="HIGH",
                    explanation="Duplicate pairwise card",
                    options=[
                        JudgeConflictOption(option_label="Net 45", claim_ids=[1]),
                        JudgeConflictOption(option_label="Net 15", claim_ids=[3]),
                    ],
                ),
            ],
        )

        hydrated = _hydrate_bucket_output(bucket, claim_map, bad_out)
        conflicts = [v for v in hydrated if v.status == "CONFLICT"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(len(conflicts[0].options), 3)


if __name__ == "__main__":
    unittest.main()
