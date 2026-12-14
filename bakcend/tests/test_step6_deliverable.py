import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.pydantic_models import (
    OrganizedDeliverableOutput,
    OrganizedDeliverableSection,
    OrganizedFactItem,
)
from src.reconciliation.deliverable_builder import build_final_deliverable


class TestStep6FinalDeliverable(unittest.IsolatedAsyncioTestCase):
    async def test_blocks_deliverable_build_when_conflicts_are_pending(self):
        db = AsyncMock()
        db.scalar = AsyncMock(return_value=2)

        with self.assertRaises(ValueError) as ctx:
            await build_final_deliverable("thread-pending", db)
        self.assertIn("2 pending conflict(s)", str(ctx.exception))

    async def test_pulls_only_approved_facts_excludes_rejected_and_formats_doc_name_citations(self):
        # Raw sections representing Step 3 Unique + Step 4 Agreement + Step 5 Winner + Rejected items
        raw_sections = [
            # FACT #1: Step 5 User-Selected Winner ($175 across MSA + SOW)
            SimpleNamespace(
                id=1,
                run_thread_id="thread-ok",
                category="Senior Engineer Hourly Rate",
                title="Senior Engineer Hourly Rate",
                committed_markdown="Senior Engineer hourly rate is $175/hr",
                citations_json=[
                    {"claim_id": 101, "doc_id": 1, "page_number": 1, "exact_quote": "Senior Engineer: $175/hr"},
                    {"claim_id": 201, "doc_id": 2, "page_number": 1, "exact_quote": "Sr. Engineer | $175/hr"},
                ],
                created_at=None,
            ),
            # FACT #2: Step 4 Multi-Doc Agreement (MSA p.2 + SOW p.3)
            SimpleNamespace(
                id=2,
                run_thread_id="thread-ok",
                category="Overtime Pre-Approval",
                title="Overtime Pre-Approval",
                committed_markdown="Overtime requires prior written approval from the Client VP.",
                citations_json=[
                    {"claim_id": 110, "doc_id": 1, "page_number": 2, "exact_quote": "Overtime requires prior written Client VP approval."},
                    {"claim_id": 210, "doc_id": 2, "page_number": 3, "exact_quote": "No overtime without prior written Client VP approval."},
                ],
                created_at=None,
            ),
            # FACT #3: Step 3 Unique Fact from Doc 5 (Policy.pdf p.1)
            SimpleNamespace(
                id=3,
                run_thread_id="thread-ok",
                category="Meal Cap",
                title="Meal Cap",
                committed_markdown="Daily meal reimbursement is capped at $50/day.",
                citations_json=[
                    {"claim_id": 501, "doc_id": 5, "page_number": 1, "exact_quote": "capped at $50/day"},
                ],
                created_at=None,
            ),
            # REJECTED CLAIM ROW (claim_id=401 marked REJECTED in document_claims) -> MUST BE LEFT OUT!
            SimpleNamespace(
                id=4,
                run_thread_id="thread-ok",
                category="QA Rate",
                title="QA Rate",
                committed_markdown="QA rate is $185/hr",
                citations_json=[
                    {"claim_id": 401, "doc_id": 4, "page_number": 1, "exact_quote": "$185/hr"},
                ],
                created_at=None,
            ),
            # Legacy rejected note -> MUST BE LEFT OUT!
            SimpleNamespace(
                id=5,
                run_thread_id="thread-ok",
                category="Travel (Rejected)",
                title="Travel (Rejected)",
                committed_markdown="**Clause Rejected / Omitted:** Travel terms rejected.",
                citations_json=[],
                created_at=None,
            ),
        ]

        sec_res = MagicMock()
        sec_res.scalars.return_value.all.return_value = raw_sections

        doc_res = MagicMock()
        doc_res.all.return_value = [
            (1, "MSA.pdf"),
            (2, "SOW.pdf"),
            (4, "INV.pdf"),
            (5, "Policy.pdf"),
        ]

        # Claim #401 is REJECTED in `document_claims`
        rej_res = MagicMock()
        rej_res.scalars.return_value.all.return_value = [401]

        delete_res = MagicMock()

        db = AsyncMock()
        db.scalar = AsyncMock(return_value=0)
        db.execute = AsyncMock(side_effect=[sec_res, doc_res, rej_res, delete_res])
        added_rows = []
        db.add = MagicMock(side_effect=lambda r: added_rows.append(r))
        db.refresh = AsyncMock()

        captured_prompts = []

        async def fake_organize(prompt):
            captured_prompts.append(prompt)
            # Intentionally omit FACT #3 to also test the 100% approved-fact coverage safety net!
            return OrganizedDeliverableOutput(
                document_title="Master Reconciled Services Summary",
                executive_summary="Consolidated commercial and operational terms.",
                sections=[
                    OrganizedDeliverableSection(
                        section_title="1. Compensation & Billing",
                        items=[
                            OrganizedFactItem(fact_ids=[1], text="Senior Engineer hourly rate is $175/hr."),
                            OrganizedFactItem(fact_ids=[2], text="Overtime requires prior written approval from the Client VP."),
                        ],
                    )
                ],
            )

        with patch("src.reconciliation.deliverable_builder.deliverable_organizer_llm") as mock_llm:
            mock_llm.ainvoke = AsyncMock(side_effect=fake_organize)
            result = await build_final_deliverable("thread-ok", db)

        # 1. Rejected claims ($185/hr / INV.pdf / Travel Rejected) NEVER enter the AI prompt
        sent_prompt = captured_prompts[0]
        self.assertNotIn("$185/hr", sent_prompt)
        self.assertNotIn("INV.pdf", sent_prompt)
        self.assertNotIn("Clause Rejected", sent_prompt)

        # 2. Exact `[Document Name, Page X]` inline citations (and combined multi-doc citations)
        md = result["report_markdown"]
        self.assertIn("Senior Engineer hourly rate is $175/hr. [MSA.pdf, Page 1; SOW.pdf, Page 1]", md)
        self.assertIn("Overtime requires prior written approval from the Client VP. [MSA.pdf, Page 2; SOW.pdf, Page 3]", md)

        # 3. Omitted FACT #3 (Policy.pdf unique fact) is preserved via 100% coverage safety net
        self.assertIn("Daily meal reimbursement is capped at $50/day. [Policy.pdf, Page 1]", md)
        self.assertNotIn("INV.pdf", md)


if __name__ == "__main__":
    unittest.main()
