import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pypdf
from PIL import Image

from src.reconciliation.deliverable_media import (
    enrich_deliverable_sections_with_exact_media,
    resolve_exact_images_for_claims,
    slice_approved_tables_for_claims,
)
from src.storage.pdf_generator import render_deliverable_pdf_bytes


class TestDeliverableExactTableAndImageMedia(unittest.IsolatedAsyncioTestCase):
    def test_1a_slices_table_header_and_only_approved_rows_excluding_rejected_rows(self):
        raw_table_html = (
            "<table>"
            "<tr><td>Role</td><td>Hourly Rate</td><td>Max Hours</td></tr>"
            "<tr><td>Senior Data Architect</td><td>$240/hr</td><td>80 hrs</td></tr>"
            "<tr><td>QA Engineer</td><td>$185/hr</td><td>40 hrs</td></tr>"
            "<tr><td>Data Engineer</td><td>$195/hr</td><td>120 hrs</td></tr>"
            "</table>"
        )
        chunk = SimpleNamespace(document_id=2, page_number=3, tables_html=[raw_table_html])

        # Only Row 1 ($240/hr) and Row 3 ($195/hr) are approved; Row 2 (QA Engineer $185/hr) was REJECTED
        approved_table_claims = [
            {
                "claim_id": 201,
                "doc_id": 2,
                "page_number": 3,
                "claim": "Senior Data Architect rate is $240/hr capped at 80 hrs.",
                "exact_quote": "Senior Data Architect | $240/hr | 80 hrs",
            },
            {
                "claim_id": 203,
                "doc_id": 2,
                "page_number": 3,
                "claim": "Data Engineer rate is $195/hr capped at 120 hrs.",
                "exact_quote": "Data Engineer | $195/hr | 120 hrs",
            },
        ]

        tables, resolved_ids = slice_approved_tables_for_claims(
            approved_table_claims,
            {(2, 3): chunk},
            {2: "SOW_2026.pdf"},
        )

        self.assertEqual(resolved_ids, {201, 203})
        # Merged under ONE clean table header for (doc_id=2, page=3, table_idx=0)
        self.assertEqual(len(tables), 1)
        tbl = tables[0]
        self.assertEqual(tbl["headers"], ["Role", "Hourly Rate", "Max Hours"])
        self.assertEqual(
            tbl["rows"],
            [
                ["Senior Data Architect", "$240/hr", "80 hrs"],
                ["Data Engineer", "$195/hr", "120 hrs"],
            ],
        )
        # Rejected QA Engineer ($185/hr) row MUST NOT appear!
        self.assertNotIn("QA Engineer", tbl["table_html"])
        self.assertNotIn("$185/hr", tbl["table_html"])
        self.assertIn("<thead><tr><th>Role</th><th>Hourly Rate</th><th>Max Hours</th></tr></thead>", tbl["table_html"])
        self.assertEqual(tbl["badge"], "[SOW_2026.pdf, Page 3]")

    def test_resolves_exact_cropped_image_and_deduplicates_same_chart(self):
        chunk = SimpleNamespace(
            document_id=5,
            page_number=4,
            has_images=True,
            image_facts=["March cloud spend reached $48,500."],
            metadata_info={
                "image_assets": [
                    {
                        "img_index": 0,
                        "url": "/documents/5/pages/4/images/0",
                        "local_path": "/tmp/doc_5_p4_img0.jpg",
                        "facts": ["March cloud spend reached $48,500."],
                    }
                ]
            },
        )
        image_claims = [
            {
                "claim_id": 501,
                "doc_id": 5,
                "page_number": 4,
                "claim": "March cloud spend reached $48,500.",
                "exact_quote": "March cloud spend reached $48,500.",
            },
            {
                "claim_id": 502,
                "doc_id": 5,
                "page_number": 4,
                "claim": "Q1 budget cap on chart is $40,000.",
                "exact_quote": "March cloud spend reached $48,500.",
            },
        ]

        images, resolved_ids = resolve_exact_images_for_claims(
            image_claims,
            {(5, 4): chunk},
            {5: "Cloud_Spend.pdf"},
        )
        self.assertEqual(resolved_ids, {501, 502})
        self.assertEqual(len(images), 1)
        self.assertEqual(images[0]["image_url"], "/documents/5/pages/4/images/0")
        self.assertEqual(images[0]["badge"], "[Cloud_Spend.pdf, Page 4]")

    async def test_enrichment_suppresses_summary_prose_for_table_and_image_facts(self):
        table_claim = SimpleNamespace(
            id=201,
            document_id=2,
            page_number=3,
            source_type="TABLE",
            status="APPROVED",
            claim="Senior Data Architect rate is $240/hr.",
            exact_quote="Senior Data Architect | $240/hr",
        )
        chunk = SimpleNamespace(
            document_id=2,
            page_number=3,
            tables_html=["<table><tr><td>Role</td><td>Rate</td></tr><tr><td>Senior Data Architect</td><td>$240/hr</td></tr></table>"],
            image_facts=[],
            has_images=False,
            metadata_info={},
        )

        claims_res = MagicMock()
        claims_res.scalars.return_value.all.return_value = [table_claim]
        docs_res = MagicMock()
        docs_res.all.return_value = [(2, "SOW.pdf")]
        chunks_res = MagicMock()
        chunks_res.scalars.return_value.all.return_value = [chunk]

        db = AsyncMock()
        db.execute = AsyncMock(side_effect=[claims_res, docs_res, chunks_res])

        sections = [
            {
                "id": 11,
                "category": "Rates",
                "title": "Rates",
                "committed_markdown": "Senior Data Architect rate is $240/hr.",
                "citations": [{"claim_id": 201, "doc_id": 2, "page_number": 3, "exact_quote": "Senior Data Architect | $240/hr"}],
            }
        ]
        enriched = await enrich_deliverable_sections_with_exact_media(sections, db, is_organized=False)
        # Summary prose is suppressed (`display_markdown == ""`) because exact table is available!
        self.assertEqual(enriched[0]["display_markdown"], "")
        self.assertEqual(len(enriched[0]["exact_tables"]), 1)
        self.assertEqual(enriched[0]["exact_tables"][0]["rows"], [["Senior Data Architect", "$240/hr"]])
        self.assertEqual(enriched[0]["citations"][0]["source_type"], "TABLE")

    def test_pdf_generator_renders_exact_table_and_embedded_image(self):
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            img = Image.new("RGB", (320, 180), (235, 242, 255))
            img.save(tmp.name, format="JPEG")
            tmp_path = tmp.name

        try:
            pdf_bytes = render_deliverable_pdf_bytes(
                title="Final Reconciled Deliverable",
                sections=[
                    {
                        "title": "1. Approved Resource Rate Table & Spend Chart",
                        "committed_markdown": "",
                        "display_markdown": "",
                        "exact_tables": [
                            {
                                "headers": ["Role", "Hourly Rate"],
                                "rows": [["Senior Data Architect", "$240/hr"]],
                                "badge": "[SOW.pdf, Page 3]",
                            }
                        ],
                        "exact_images": [
                            {
                                "local_path": tmp_path,
                                "badge": "[Cloud_Spend.pdf, Page 4]",
                            }
                        ],
                    }
                ],
                project_name="Apex Project",
                thread_id="thread_media1",
            )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        text = "\n".join(p.extract_text() or "" for p in reader.pages)
        self.assertIn("Senior Data Architect", text)
        self.assertIn("$240/hr", text)
        self.assertIn("SOW.pdf, Page 3", text)
        self.assertIn("Cloud_Spend.pdf, Page 4", text)


if __name__ == "__main__":
    unittest.main()
