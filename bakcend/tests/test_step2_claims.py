import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.db_models import Document, DocumentChunk, DocumentClaim
from src.models.pydantic_models import (
    PageClaimItem,
    PageClaimsOutput,
    DocHeaderProfile,
)
from src.reconciliation.extractor import (
    _ground_and_filter_page_claims,
    _extract_single_doc,
    extract_all_document_claims,
)


class TestStep2ClaimExtraction(unittest.IsolatedAsyncioTestCase):
    def test_grounding_stamps_metadata_snaps_quotes_and_drops_prev_page_bleed(self):
        page2 = DocumentChunk(
            document_id=42,
            chunk_index=1,
            page_number=2,
            searchable_content="...",
            raw_text='3.2 Payment Schedule:   Invoices issued under this SOW are payable on Net 30 terms.',
            tables_html=["<table><tr><td>Lead Architect</td><td>$240/hr</td></tr></table>"],
            image_facts=["March 2026 cumulative spend chart shows $112,000 billed against $100,000 cap."],
            has_images=True,
        )
        prev_tail = "2.9 Confidentiality: All proprietary materials survive termination for 5 years."

        raw_items = [
            # 1. Text claim with normalized whitespace + smart quotes -> snapped to exact raw_text slice
            PageClaimItem(
                section_title="Payment Schedule",
                claim="Client Apex Corp must pay NovaTech LLC invoices within 30 days under SOW-2026-01.pdf.",
                exact_quote="“Invoices issued under this SOW are payable on Net 30 terms.”",
                source_type="TEXT",
            ),
            # 2. Table row claim -> keeps exact table cell quote & TABLE source_type
            PageClaimItem(
                section_title="Labor Rates",
                claim="Lead Architect billing rate under SOW-2026-01.pdf is $240/hr.",
                exact_quote="Lead Architect | $240/hr",
                source_type="TABLE",
            ),
            # 3. Image fact claim -> snapped to exact Vision fact string
            PageClaimItem(
                section_title="Cumulative Spend",
                claim="March 2026 cumulative billed spend in SOW-2026-01.pdf reached $112,000 against a $100,000 cap.",
                exact_quote="March 2026 cumulative spend chart shows $112,000 billed",
                source_type="IMAGE",
            ),
            # 4. Accidental extraction from PREVIOUS PAGE TAIL -> MUST BE DROPPED!
            PageClaimItem(
                section_title="Confidentiality",
                claim="Proprietary materials confidentiality survives termination for 5 years.",
                exact_quote="All proprietary materials survive termination for 5 years.",
                source_type="TEXT",
            ),
        ]

        grounded = _ground_and_filter_page_claims(
            raw_items=raw_items,
            doc_id=42,
            filename="SOW-2026-01.pdf",
            chunk=page2,
            prev_tail=prev_tail,
        )

        # Item #4 from prev_tail must be dropped; 3 valid Page 2 claims kept
        self.assertEqual(len(grounded), 3)
        for cl in grounded:
            self.assertEqual(cl.doc_id, 42)
            self.assertEqual(cl.filename, "SOW-2026-01.pdf")
            self.assertEqual(cl.page_number, 2)
            self.assertEqual(cl.chunk_index, 1)

        # Text quote snapped cleanly without smart quotes and matches raw_text verbatim
        self.assertIn(grounded[0].exact_quote, page2.raw_text)
        self.assertEqual(grounded[1].source_type, "TABLE")
        self.assertEqual(
            grounded[2].exact_quote,
            "March 2026 cumulative spend chart shows $112,000 billed against $100,000 cap.",
        )

    async def test_per_page_parallel_extraction_attaches_exact_page_numbers(self):
        p1 = DocumentChunk(
            document_id=10,
            chunk_index=0,
            page_number=1,
            searchable_content="...",
            raw_text="Master Agreement between Apex Bank (Client) and Orbit Labs (Vendor). Net 45 payment terms.",
            tables_html=[],
            image_facts=[],
            has_images=False,
        )
        p2 = DocumentChunk(
            document_id=10,
            chunk_index=1,
            page_number=2,
            searchable_content="...",
            raw_text="Late payments accrue 1.0% monthly simple interest after day 45.",
            tables_html=[],
            image_facts=[],
            has_images=False,
        )

        profile = DocHeaderProfile(
            doc_type="Master Services Agreement",
            execution_status="SIGNED by both CLOs",
            parties_summary="Client: Apex Bank; Vendor: Orbit Labs",
            governance_summary="MSA governs over SOW unless signed by both CLOs.",
        )

        async def fake_page_call(prompt):
            if "PAGE 1 ONLY" in prompt:
                out = PageClaimsOutput(claims=[
                    PageClaimItem(
                        section_title="Payment Terms",
                        claim="Apex Bank must pay undisputed Orbit Labs invoices on Net 45 terms under MSA.pdf.",
                        exact_quote="Net 45 payment terms.",
                        source_type="TEXT",
                    )
                ])
            else:
                out = PageClaimsOutput(claims=[
                    PageClaimItem(
                        section_title="Late Interest",
                        claim="Apex Bank late payments to Orbit Labs accrue 1.0% monthly simple interest after day 45 under MSA.pdf.",
                        exact_quote="Late payments accrue 1.0% monthly simple interest after day 45.",
                        source_type="TEXT",
                    )
                ])
            return {"parsed": out, "raw": MagicMock(usage_metadata={})}

        with patch("src.reconciliation.extractor.profile_llm") as mock_prof, \
             patch("src.reconciliation.extractor.page_claims_llm") as mock_page:
            mock_prof.ainvoke = AsyncMock(return_value={"parsed": profile, "raw": MagicMock()})
            mock_page.ainvoke = AsyncMock(side_effect=fake_page_call)

            ext = await _extract_single_doc(10, "MSA.pdf", [p1, p2])

        self.assertEqual(len(ext.claims), 2)
        self.assertEqual(ext.claims[0].page_number, 1)
        self.assertEqual(ext.claims[0].exact_quote, "Net 45 payment terms.")
        self.assertEqual(ext.claims[1].page_number, 2)
        self.assertEqual(ext.claims[1].exact_quote, "Late payments accrue 1.0% monthly simple interest after day 45.")

    async def test_extract_all_document_claims_uses_cached_db_rows_when_present(self):
        doc = Document(
            id=55,
            filename="MSA.pdf",
            file_hash="abc",
            storage_path="/tmp/msa.pdf",
            status="PARSED",
            doc_type="MSA",
            execution_status="SIGNED",
            governance_summary="MSA governs.",
        )
        saved_claim = DocumentClaim(
            id=901,
            document_id=55,
            chunk_index=0,
            page_number=1,
            section_title="Payment Terms",
            claim="Apex Bank must pay Orbit Labs within 45 days under MSA.pdf.",
            exact_quote="payable within forty-five (45) days",
            source_type="TEXT",
            status="PENDING",
            embedding=[0.01] * 1536,
        )

        mock_db = AsyncMock()
        docs_result = MagicMock()
        docs_result.scalars.return_value.all.return_value = [doc]
        claims_result = MagicMock()
        claims_result.scalars.return_value.all.return_value = [saved_claim]
        mock_db.execute = AsyncMock(side_effect=[docs_result, claims_result])

        with patch("src.reconciliation.extractor._extract_single_doc") as mock_extract:
            res = await extract_all_document_claims(mock_db, [55])
            mock_extract.assert_not_called()

        self.assertEqual(len(res), 1)
        self.assertEqual(res[0].claims[0].claim_id, 901)
        self.assertEqual(res[0].claims[0].doc_id, 55)
        self.assertEqual(res[0].claims[0].page_number, 1)
        self.assertEqual(res[0].claims[0].exact_quote, "payable within forty-five (45) days")


if __name__ == "__main__":
    unittest.main()
