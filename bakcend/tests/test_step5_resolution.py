import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from src.controller.reconciliation_controller import resolve_review_items_controller
from src.models.pydantic_models import ResolveReviewItemsRequest


class TestStep5ConflictResolution(unittest.IsolatedAsyncioTestCase):
    def _make_conflict_review_item(self):
        return SimpleNamespace(
            id=11,
            run_thread_id="thread-step5",
            item_type="CONFLICT",
            category="Senior Engineer Hourly Rate",
            severity="HIGH",
            summary="Documents state conflicting rates ($175, $165, $185).",
            status="PENDING",
            resolution_notes=None,
            options_json=[
                {
                    "option_id": "opt_1",
                    "option_label": "Senior Engineer hourly rate is $175/hr",
                    "claim_ids": [101, 201],
                    "citations": [
                        {"claim_id": 101, "doc_id": 1, "filename": "MSA.pdf", "page_number": 1, "exact_quote": "Senior Engineer: $175/hr"},
                        {"claim_id": 201, "doc_id": 2, "filename": "SOW.pdf", "page_number": 1, "exact_quote": "Sr. Engineer | $175/hr"},
                    ],
                },
                {
                    "option_id": "opt_2",
                    "option_label": "Senior Engineer hourly rate is $165/hr",
                    "claim_ids": [301],
                    "citations": [
                        {"claim_id": 301, "doc_id": 3, "filename": "CO.pdf", "page_number": 1, "exact_quote": "Senior Engineer: $165/hr"},
                    ],
                },
                {
                    "option_id": "opt_3",
                    "option_label": "Senior Engineer hourly rate is $185/hr",
                    "claim_ids": [401],
                    "citations": [
                        {"claim_id": 401, "doc_id": 4, "filename": "INV.pdf", "page_number": 1, "exact_quote": "Senior Engineer | $185/hr"},
                    ],
                },
            ],
            citations_json=[],
        )

    async def test_adopting_winning_option_approves_winner_claims_rejects_losers_and_merges_citations(self):
        item = self._make_conflict_review_item()
        executed_sql = []
        added_sections = []

        async def fake_execute(stmt):
            executed_sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            res = MagicMock()
            res.scalar_one_or_none.return_value = None
            return res

        db = AsyncMock()
        db.get.return_value = item
        db.execute = AsyncMock(side_effect=fake_execute)
        db.add = MagicMock(side_effect=lambda obj: added_sections.append(obj))

        await resolve_review_items_controller(
            ResolveReviewItemsRequest(
                thread_id="thread-step5",
                resolutions=[{
                    "review_item_id": 11,
                    "action": "APPROVE_DOC",
                    "chosen_doc_id": 1,
                    "chosen_option_id": "opt_1",
                }],
            ),
            db,
        )

        self.assertEqual(item.status, "RESOLVED")
        self.assertIn("MSA.pdf, SOW.pdf", item.resolution_notes)

        # Verify DB status updates: [101, 201] -> APPROVED, [301, 401] -> REJECTED
        approve_sql = next(s for s in executed_sql if "SET status='APPROVED'" in s)
        reject_sql = next(s for s in executed_sql if "SET status='REJECTED'" in s)
        self.assertIn("101", approve_sql)
        self.assertIn("201", approve_sql)
        self.assertIn("301", reject_sql)
        self.assertIn("401", reject_sql)

        # Verify DeliverableSection receives winning label + BOTH agreeing documents' citations
        self.assertEqual(len(added_sections), 1)
        sec = added_sections[0]
        self.assertEqual(sec.committed_markdown, "Senior Engineer hourly rate is $175/hr")
        self.assertEqual([c["filename"] for c in sec.citations_json], ["MSA.pdf", "SOW.pdf"])

    async def test_reject_all_marks_all_conflict_claims_rejected_and_leaves_out_deliverable_section(self):
        item = self._make_conflict_review_item()
        executed_sql = []
        added_sections = []

        async def fake_execute(stmt):
            executed_sql.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
            return MagicMock()

        db = AsyncMock()
        db.get.return_value = item
        db.execute = AsyncMock(side_effect=fake_execute)
        db.add = MagicMock(side_effect=lambda obj: added_sections.append(obj))

        await resolve_review_items_controller(
            ResolveReviewItemsRequest(
                thread_id="thread-step5",
                resolutions=[{
                    "review_item_id": 11,
                    "action": "REJECT",
                }],
            ),
            db,
        )

        self.assertEqual(item.status, "RESOLVED")
        reject_sql = next(s for s in executed_sql if "SET status='REJECTED'" in s)
        for cid in ("101", "201", "301", "401"):
            self.assertIn(cid, reject_sql)

        delete_sql = next(s for s in executed_sql if "DELETE FROM deliverable_sections" in s)
        self.assertIn("Senior Engineer Hourly Rate", delete_sql)
        # Rejected facts are completely left out — zero DeliverableSection added!
        self.assertEqual(len(added_sections), 0)


if __name__ == "__main__":
    unittest.main()
