import os
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pypdf
import io

from src.storage.pdf_generator import render_deliverable_pdf_bytes
from src.storage.s3_service import (
    is_s3_configured,
    upload_bytes_to_s3,
    generate_s3_presigned_url,
)
from src.controller.project_controller import get_project_controller
from src.reconciliation.deliverable_builder import _persist_deliverable_pdf_and_complete_run


class TestS3AndCompletedRun(unittest.IsolatedAsyncioTestCase):
    def test_render_deliverable_pdf_bytes_generates_valid_pdf_with_citations(self):
        pdf_bytes = render_deliverable_pdf_bytes(
            title="Master Reconciled Deliverable",
            sections=[
                {
                    "title": "1. Payment & Billing Terms",
                    "committed_markdown": (
                        "- Client pays undisputed invoices Net 45 [MSA.pdf, Page 1]\n"
                        "- Senior Engineer hourly rate is $175/hr — verified “exact” [MSA.pdf, Page 1; SOW.pdf, Page 1]"
                    ),
                }
            ],
            executive_summary="Consolidated commercial terms across project documents.",
            project_name="IT services product",
            thread_id="thread_abc12345",
        )

        self.assertTrue(pdf_bytes.startswith(b"%PDF-"))
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        self.assertGreaterEqual(len(reader.pages), 1)
        extracted_text = reader.pages[0].extract_text()
        self.assertIn("Master Reconciled Deliverable", extracted_text)
        self.assertIn("MSA.pdf, Page 1", extracted_text)

    def test_s3_service_uploads_and_presigns_when_env_configured(self):
        env_vars = {
            "S3_ENDPOINT_URL": "https://example.supabase.co/storage/v1/s3",
            "S3_ACCESS_KEY_ID": "test-access",
            "S3_SECRET_ACCESS_KEY": "test-secret",
            "S3_BUCKET_NAME": "superdocs",
            "S3_REGION": "ap-south-1",
        }
        mock_s3 = MagicMock()
        mock_s3.generate_presigned_url.return_value = "https://signed.example/report.pdf"

        with patch.dict(os.environ, env_vars, clear=False), \
             patch("boto3.client", return_value=mock_s3) as mock_boto:
            self.assertTrue(is_s3_configured())
            key = upload_bytes_to_s3(b"%PDF-test", "projects/3/reports/t1/Report.pdf")
            self.assertEqual(key, "projects/3/reports/t1/Report.pdf")
            mock_s3.put_object.assert_called_once()

            url = generate_s3_presigned_url(key, filename="Report.pdf", inline=True)
            self.assertEqual(url, "https://signed.example/report.pdf")
            _, boto_kwargs = mock_boto.call_args
            self.assertEqual(boto_kwargs["endpoint_url"], "https://example.supabase.co/storage/v1/s3")

    async def test_persist_deliverable_pdf_marks_thread_completed_and_uploads_to_s3(self):
        run_row = SimpleNamespace(
            thread_id="thread_done99",
            project_id=3,
            status="REVIEW_PENDING",
            report_filename=None,
            report_s3_key=None,
            report_local_path=None,
            completed_at=None,
        )
        proj = SimpleNamespace(id=3, name="IT services product")

        db = AsyncMock()
        db.scalar = AsyncMock(return_value=run_row)
        db.get = AsyncMock(return_value=proj)

        with patch(
            "src.reconciliation.deliverable_builder.upload_bytes_to_s3",
            return_value="projects/3/reports/thread_done99/IT_services_product_Deliverable_Report.pdf",
        ):
            meta = await _persist_deliverable_pdf_and_complete_run(
                thread_id="thread_done99",
                doc_title="Final Reconciled Deliverable",
                sections=[{"title": "1. Rates", "committed_markdown": "- Rate is $175/hr [MSA.pdf, Page 1]"}],
                executive_summary="",
                cited_doc_ids={1},
                db=db,
            )

        self.assertEqual(run_row.status, "COMPLETED")
        self.assertEqual(meta["status"], "COMPLETED")
        self.assertEqual(
            run_row.report_s3_key,
            "projects/3/reports/thread_done99/IT_services_product_Deliverable_Report.pdf",
        )
        self.assertTrue(os.path.exists(run_row.report_local_path))

    async def test_get_project_returns_completed_latest_run_for_two_folder_ui(self):
        project = SimpleNamespace(id=3, name="IT services product", org_id=1, created_by_id=1, created_at=None)
        docs = [
            SimpleNamespace(id=97, filename="MSA.pdf", status="PARSED", s3_key="projects/3/documents/97_MSA.pdf", created_at=None),
        ]
        latest_run = SimpleNamespace(
            thread_id="thread_done99",
            status="COMPLETED",
            report_filename="IT_services_product_Deliverable_Report.pdf",
            report_s3_key="projects/3/reports/thread_done99/Report.pdf",
            created_at=None,
            completed_at=None,
        )

        docs_res = MagicMock()
        docs_res.scalars.return_value.all.return_value = docs

        db = AsyncMock()
        db.get = AsyncMock(return_value=project)
        db.execute = AsyncMock(return_value=docs_res)
        db.scalar = AsyncMock(return_value=latest_run)

        payload = await get_project_controller(3, SimpleNamespace(id=1, org_id=1), db)
        self.assertEqual(payload["latest_run"]["status"], "COMPLETED")
        self.assertEqual(payload["latest_run"]["thread_id"], "thread_done99")
        self.assertEqual(payload["latest_run"]["report_pdf_url"], "/reconciliation/thread_done99/report-pdf")
        self.assertEqual(payload["documents"][0]["download_url"], "/documents/97/download")

    def test_run_thread_id_foreign_keys_link_child_tables_to_reconciliation_runs(self):
        from sqlalchemy.orm import configure_mappers
        from src.models.db_models import (
            ComplianceAudit,
            DeliverableSection,
            ReviewItem,
        )

        configure_mappers()
        for model in (ReviewItem, DeliverableSection, ComplianceAudit):
            col = model.__table__.c.run_thread_id
            fks = list(col.foreign_keys)
            self.assertEqual(len(fks), 1, f"{model.__tablename__}.run_thread_id missing FK")
            self.assertEqual(fks[0].target_fullname, "reconciliation_runs.thread_id")
            self.assertEqual(fks[0].ondelete, "CASCADE")


if __name__ == "__main__":
    unittest.main()
