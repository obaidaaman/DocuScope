import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from PIL import Image, ImageDraw

from src.ingestion.partitioner import partition_pdf_by_page
from src.ingestion.content_extractor import _is_meaningful_visual, extract_chunk_details
from src.ingestion.summarizer import extract_image_facts, generate_ai_summary_if_needed
from src.models.db_models import DocumentChunk
from src.reconciliation.clusterer import _extract_single_doc
from src.reconciliation.schemas import SectionClaim


class TestStep1Ingestion(unittest.IsolatedAsyncioTestCase):
    def test_partition_pdf_by_page_isolates_html_tables_and_keeps_empty_lists(self):
        fake_elements = [
            {
                "element_id": "1",
                "type": "Title",
                "text": "1. Payment Terms",
                "metadata": {"page_number": 1},
            },
            {
                "element_id": "2",
                "type": "NarrativeText",
                "text": "Invoices are due Net 45.",
                "metadata": {"page_number": 1},
            },
            {
                "element_id": "3",
                "type": "Title",
                "text": "2. Rate Schedule",
                "metadata": {"page_number": 2},
            },
            {
                "element_id": "4",
                "type": "Table",
                "text": "Role Rate Senior Engineer $175",
                "metadata": {
                    "page_number": 2,
                    "text_as_html": "<table><tr><td>Role</td><td>Rate</td></tr><tr><td>Senior Engineer</td><td>$175</td></tr></table>",
                },
            },
        ]

        mock_response = MagicMock()
        mock_response.elements = fake_elements
        mock_reader = MagicMock()
        mock_reader.pages = [MagicMock(), MagicMock()]

        with patch("src.ingestion.partitioner.UNSTRUCTURED_API_KEY", "test-key"), \
             patch("src.ingestion.partitioner.TransformClient") as mock_client_cls, \
             patch("src.ingestion.partitioner.pypdf.PdfReader", return_value=mock_reader), \
             patch("builtins.open", unittest.mock.mock_open(read_data=b"%PDF-1.4")):
            mock_client_cls.return_value.parse.run.return_value = mock_response
            pages = partition_pdf_by_page("dummy.pdf")

            # Verify Unstructured API was called with table_html + coordinates
            _, call_kwargs = mock_client_cls.return_value.parse.run.call_args
            self.assertEqual(call_kwargs["include"], ["table_html", "coordinates"])

        self.assertEqual(len(pages), 2)

        p1 = extract_chunk_details(pages[0], file_path=None)
        self.assertEqual(p1["page_number"], 1)
        self.assertEqual(p1["tables"], [])
        self.assertEqual(p1["images"], [])
        self.assertIn("Invoices are due Net 45.", p1["text"])

        p2 = extract_chunk_details(pages[1], file_path=None)
        self.assertEqual(p2["page_number"], 2)
        self.assertEqual(len(p2["tables"]), 1)
        self.assertTrue(p2["tables"][0].startswith("<table>"))
        # Flattened table text must NOT pollute raw page text
        self.assertNotIn("Senior Engineer $175", p2["text"])

    def test_decorative_logo_and_icon_filter(self):
        page_area = 1224 * 1584

        # Small corner company logo -> rejected
        logo = Image.new("RGB", (180, 110), (255, 255, 255))
        ImageDraw.Draw(logo).rectangle([10, 10, 170, 100], fill=(0, 50, 180))
        self.assertFalse(_is_meaningful_visual(logo, page_area))

        # Decorative thin divider banner -> rejected
        banner = Image.new("RGB", (1000, 110), (255, 255, 255))
        ImageDraw.Draw(banner).rectangle([0, 20, 1000, 90], fill=(20, 20, 20))
        self.assertFalse(_is_meaningful_visual(banner, page_area))

        # Substantive chart region -> accepted
        chart = Image.new("RGB", (640, 440), (255, 255, 255))
        draw = ImageDraw.Draw(chart)
        for i, bar_h in enumerate([110, 230, 190, 320]):
            draw.rectangle([50 + i * 130, 400 - bar_h, 130 + i * 130, 400], fill=(30, 90, 200))
        self.assertTrue(_is_meaningful_visual(chart, page_area))

    async def test_vision_image_facts_and_downstream_wiring(self):
        # Empty images -> [] with zero LLM calls
        self.assertEqual(await extract_image_facts([]), [])

        # Plain text summary -> returns text directly with zero LLM calls
        summary = await generate_ai_summary_if_needed("Clause 1", [], [], page_number=1)
        self.assertEqual(summary, "Clause 1")

        # Downstream _extract_single_doc receives previous-page tail, HTML tables, and Vision image facts
        c1 = DocumentChunk(
            document_id=7,
            chunk_index=0,
            page_number=1,
            searchable_content="4. Hourly Billing Rates (USD):",
            raw_text="4. Hourly Billing Rates (USD):",
            tables_html=[],
            image_facts=[],
            has_images=False,
        )
        c2 = DocumentChunk(
            document_id=7,
            chunk_index=1,
            page_number=2,
            searchable_content="Table + chart",
            raw_text="",
            tables_html=["<table><tr><td>Senior Engineer</td><td>$175/hr</td></tr></table>"],
            image_facts=["Q1 2026 spend bar chart shows March cloud spend reached $48,500 against a $40,000 cap."],
            has_images=True,
        )

        captured_page_prompts = []

        async def fake_profile_invoke(prompt):
            parsed = MagicMock()
            parsed.doc_type = "SOW"
            parsed.execution_status = "SIGNED"
            parsed.parties_summary = "Client: Apex Corp; Vendor: NovaTech LLC"
            parsed.governance_summary = ""
            return {"parsed": parsed, "raw": MagicMock(usage_metadata={})}

        async def fake_page_invoke(prompt):
            captured_page_prompts.append(prompt)
            item = MagicMock()
            item.section_title = "Rates"
            item.claim = "NovaTech LLC bills Senior Engineer at $175/hr under SOW.pdf."
            item.exact_quote = "Senior Engineer | $175/hr"
            item.source_type = "TABLE"
            parsed = MagicMock()
            parsed.claims = [item]
            return {"parsed": parsed, "raw": MagicMock(usage_metadata={})}

        with patch("src.reconciliation.extractor.profile_llm") as mock_prof, \
             patch("src.reconciliation.extractor.page_claims_llm") as mock_page:
            mock_prof.ainvoke = AsyncMock(side_effect=fake_profile_invoke)
            mock_page.ainvoke = AsyncMock(side_effect=fake_page_invoke)
            await _extract_single_doc(7, "SOW.pdf", [c1, c2])

        page2_prompt = captured_page_prompts[1]
        self.assertIn("PREVIOUS PAGE 1 TAIL", page2_prompt)
        self.assertIn("4. Hourly Billing Rates (USD):", page2_prompt)
        self.assertIn("<table><tr><td>Senior Engineer</td><td>$175/hr</td></tr></table>", page2_prompt)
        self.assertIn("Q1 2026 spend bar chart shows March cloud spend reached $48,500", page2_prompt)


if __name__ == "__main__":
    unittest.main()
