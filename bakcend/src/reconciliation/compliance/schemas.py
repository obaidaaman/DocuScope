from ...models.pydantic_models import (
    SectionComplianceAssessment,
    BatchComplianceVerdict,
)

DEMO_COMPLIANCE_SOURCE = "Demo grounding-compliance checklist"
SOURCE_OF_TRUTH = "Ingested source documents and cited page text"

_CITATION_RULE_ID = "source_citation_required"
_EVIDENCE_RULE_ID = "citation_matches_source"
_CLAIM_RULE_ID = "deliverable_matches_source"

__all__ = [
    "DEMO_COMPLIANCE_SOURCE",
    "SOURCE_OF_TRUTH",
    "_CITATION_RULE_ID",
    "_EVIDENCE_RULE_ID",
    "_CLAIM_RULE_ID",
    "SectionComplianceAssessment",
    "BatchComplianceVerdict",
]
