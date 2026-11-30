import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src.models.db_models import Document, DocumentClaim
from src.reconciliation.clusterer import build_topic_clusters
from src.reconciliation.extractor import _embed_claim_texts
from src.reconciliation.nodes.build_clusters_node import build_topic_clusters_node


class TestStep3Clustering(unittest.IsolatedAsyncioTestCase):
    async def test_batch_embed_claim_texts_stores_1536_dim_vectors(self):
        fake_emb_1 = MagicMock(embedding=[0.1] * 1536)
        fake_emb_2 = MagicMock(embedding=[0.2] * 1536)
        fake_resp = MagicMock(data=[fake_emb_1, fake_emb_2])

        with patch("src.reconciliation.extractor.openai_client") as mock_client:
            mock_client.embeddings.create = AsyncMock(return_value=fake_resp)
            vecs = await _embed_claim_texts([
                "Payment Terms: Client pays Net 45.",
                "Hourly Rates: Senior Engineer rate is $175/hr.",
            ])

        self.assertEqual(len(vecs), 2)
        self.assertEqual(len(vecs[0]), 1536)
        mock_client.embeddings.create.assert_awaited_once()

    async def test_five_doc_chaining_forms_one_bucket_and_approves_all_unique_facts(self):
        docs = {
            1: Document(id=1, filename="MSA.pdf", file_hash="h1", storage_path="/1.pdf", status="PARSED", doc_type="MSA", execution_status="SIGNED"),
            2: Document(id=2, filename="SOW.pdf", file_hash="h2", storage_path="/2.pdf", status="PARSED", doc_type="SOW", execution_status="SIGNED"),
            3: Document(id=3, filename="CO.pdf", file_hash="h3", storage_path="/3.pdf", status="PARSED", doc_type="Change Order", execution_status="DRAFT"),
            4: Document(id=4, filename="INV.pdf", file_hash="h4", storage_path="/4.pdf", status="PARSED", doc_type="Invoice", execution_status="ISSUED"),
            5: Document(id=5, filename="Policy.pdf", file_hash="h5", storage_path="/5.pdf", status="PARSED", doc_type="Addendum", execution_status="SIGNED"),
        }

        claims = [
            # 4 claims across Docs 1..4 on Senior Engineer rate ($175, $175, $165, $185)
            DocumentClaim(id=101, document_id=1, chunk_index=0, page_number=1, section_title="Hourly Rates", claim="Senior Engineer rate is $175/hr under MSA.pdf.", exact_quote="Senior Engineer: $175/hr", source_type="TABLE", status="PENDING", embedding=[0.1] * 1536),
            DocumentClaim(id=102, document_id=1, chunk_index=1, page_number=2, section_title="Encryption", claim="All backups must use AES-256 encryption under MSA.pdf.", exact_quote="AES-256 encryption", source_type="TEXT", status="PENDING", embedding=[0.9] * 1536),
            DocumentClaim(id=201, document_id=2, chunk_index=0, page_number=1, section_title="Hourly Rates", claim="Senior Engineer rate is $175/hr under SOW.pdf.", exact_quote="Sr. Engineer | $175/hr", source_type="TABLE", status="PENDING", embedding=[0.1] * 1536),
            DocumentClaim(id=301, document_id=3, chunk_index=0, page_number=1, section_title="Hourly Rates", claim="Senior Engineer rate is $165/hr under CO.pdf.", exact_quote="Senior Engineer: $165/hr", source_type="TEXT", status="PENDING", embedding=[0.1] * 1536),
            DocumentClaim(id=401, document_id=4, chunk_index=0, page_number=1, section_title="Hourly Rates", claim="Senior Engineer billed at $185/hr on INV.pdf.", exact_quote="Senior Engineer | $185/hr", source_type="TABLE", status="PENDING", embedding=[0.1] * 1536),
            # Unique fact in Doc 5 (NOT doc_ids[0]!)
            DocumentClaim(id=501, document_id=5, chunk_index=0, page_number=1, section_title="Meal Cap", claim="Daily meal reimbursement is capped at $50/day under Policy.pdf.", exact_quote="capped at $50/day", source_type="TEXT", status="PENDING", embedding=[0.5] * 1536),
        ]

        joined_rows = [(cl, docs[cl.document_id]) for cl in claims]

        executed_statements = []

        async def fake_db_execute(stmt, *args, **kwargs):
            executed_statements.append(stmt)
            res = MagicMock()
            res.all.return_value = joined_rows
            return res

        mock_db = AsyncMock()
        mock_db.execute = AsyncMock(side_effect=fake_db_execute)

        # Notice 301 and 401 do NOT directly match each other — they chain via 101 and 201!
        chained_pairs = [
            {"claim_a": 101, "claim_b": 201, "similarity": 0.94},
            {"claim_a": 201, "claim_b": 301, "similarity": 0.86},
            {"claim_a": 101, "claim_b": 401, "similarity": 0.84},
        ]

        with patch("src.reconciliation.clusterer.extract_all_document_claims", new=AsyncMock(return_value=[])), \
             patch("src.reconciliation.clusterer.fetch_matching_claim_pairs", new=AsyncMock(return_value=chained_pairs)):
            clusters = await build_topic_clusters(mock_db, [1, 2, 3, 4, 5], similarity_threshold=0.65)

        # 1. All 4 documents' rate claims must chain into ONE single TopicCluster (not pairwise!)
        self.assertEqual(len(clusters), 1)
        bucket = clusters[0]
        self.assertEqual(bucket.document_ids, [1, 2, 3, 4])
        self.assertEqual([c.claim_id for c in bucket.claims], [101, 201, 301, 401])
        self.assertEqual([c.filename for c in bucket.claims], ["MSA.pdf", "SOW.pdf", "CO.pdf", "INV.pdf"])

        # 2. Unique claims from BOTH Doc 1 (102) and Doc 5 (501) must be auto-approved via SQL UPDATE
        # Statements: [0]=reset PENDING, [1]=SELECT claims+docs, [2]=UPDATE unique claims APPROVED
        self.assertEqual(len(executed_statements), 3)
        compiled_approve_sql = str(executed_statements[2].compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("UPDATE document_claims SET status='APPROVED'", compiled_approve_sql)
        self.assertIn("102", compiled_approve_sql)
        self.assertIn("501", compiled_approve_sql)
        self.assertNotIn("101", compiled_approve_sql)

    async def test_zero_overlapping_topics_succeeds_without_pipeline_error(self):
        fake_session_cm = AsyncMock()
        fake_session_cm.__aenter__.return_value = AsyncMock()
        fake_session_cm.__aexit__.return_value = None

        with patch("src.reconciliation.nodes.build_clusters_node.AsyncSessionLocal", return_value=fake_session_cm), \
             patch("src.reconciliation.nodes.build_clusters_node.build_topic_clusters", new=AsyncMock(return_value=[])):
            out = await build_topic_clusters_node({
                "thread_id": None,
                "doc_ids": [1, 2],
                "similarity_threshold": 0.65,
            })

        self.assertIsNone(out["error"])
        self.assertEqual(out["clusters"], [])


if __name__ == "__main__":
    unittest.main()
