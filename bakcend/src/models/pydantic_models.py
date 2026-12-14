from typing import List, Optional, Literal, Dict, Any, TypedDict
from pydantic import BaseModel, Field



class Login(BaseModel):
    email: str
    password: str


class Register(BaseModel):
    email: str
    password: str
    first_name: str
    last_name: str
    phone: Optional[str] = None
    org_id: Optional[int] = None
    org_name: Optional[str] = None


class UserResponse(BaseModel):
    id: int
    email: str
    first_name: str
    last_name: str
    phone: Optional[str] = None
    org_id: Optional[int] = None



class CreateProjectRequest(BaseModel):
    name: str
    org_id: Optional[int] = None


class ImageFactsOutput(BaseModel):
    facts: List[str] = Field(
        default_factory=list,
        description=(
            "Standalone factual statements extracted from charts, diagrams, figures, "
            "scanned tables, or signature blocks. Empty list if images are purely decorative logos/icons."
        ),
    )



class DocHeaderProfile(BaseModel):
    doc_type: str = Field(
        description="Document role or type, e.g. Master Services Agreement, Statement of Work, Change Order, Invoice, Policy"
    )
    execution_status: str = Field(
        description="Signed/approved/active vs draft/unsigned/proposed, including signer names and titles if shown"
    )
    parties_summary: str = Field(
        description="Explicit party/organization names and roles, e.g. 'Client: Apex Corp; Vendor: NovaTech LLC'"
    )
    governance_summary: str = Field(
        description="Precedence/hierarchy rules, conditions required to amend or override another document, and parent references"
    )


class PageClaimItem(BaseModel):
    section_title: str = Field(
        description="Short clause or topic label, e.g. 'Payment Terms', 'Senior Engineer Hourly Rate', 'Cloud Spend Cap'"
    )
    claim: str = Field(
        description=(
            "Single standalone, self-contained atomic fact. Replace ALL vague words and pronouns "
            "('it', 'they', 'their', 'this Agreement', 'the Vendor', 'the Client') with explicit entity "
            "and document names, and keep any condition, exception, or scope attached."
        )
    )
    exact_quote: str = Field(
        description=(
            "Exact verbatim quote copied word-for-word from CURRENT PAGE content: "
            "exact substring for TEXT, exact row cell values for TABLE, or exact fact line for IMAGE. "
            "Never paraphrase and never use '...'."
        )
    )
    source_type: Literal["TEXT", "TABLE", "IMAGE"] = Field(
        default="TEXT",
        description="Which section of the current page this claim was extracted from: TEXT, TABLE, or IMAGE"
    )


class PageClaimsOutput(BaseModel):
    claims: List[PageClaimItem] = Field(default_factory=list)


class SectionClaim(BaseModel):
    claim_id: Optional[int] = None
    doc_id: Optional[int] = None
    filename: Optional[str] = None
    chunk_index: int
    page_number: int = 1
    section_title: str
    claim: str
    exact_quote: str = ""
    source_type: Literal["TEXT", "TABLE", "IMAGE"] = "TEXT"
    status: str = "PENDING"


class DocumentExtraction(BaseModel):
    doc_id: int
    filename: str
    doc_type: str
    execution_status: str
    governance_summary: Optional[str] = None
    claims: List[SectionClaim]


# ============================================================================
# STEP 3 & 4: TOPIC CLUSTERING & AI JUDGE MODELS
# ============================================================================

class Passage(BaseModel):
    doc_id: int
    filename: Optional[str] = None
    doc_type: Optional[str] = None
    execution_status: Optional[str] = None
    chunk_index: int
    page_number: int
    extracted_claim: Optional[str] = None
    text: str


class TopicCluster(BaseModel):
    dabba_id: int
    topic_hint: Optional[str] = None
    governance_context: Optional[str] = None
    document_ids: List[int]
    claims: List[SectionClaim] = Field(default_factory=list)
    passages: List[Passage] = Field(default_factory=list)
    total_chunks: int = 0


class ClusterMatch(BaseModel):
    doc_id: int
    chunk_index: int


class AlignedTopic(BaseModel):
    topic_name: str
    matched_chunks: List[ClusterMatch]


class AlignedTopicList(BaseModel):
    topics: List[AlignedTopic]


class EvidenceItem(BaseModel):
    claim_id: Optional[int] = Field(default=None, description="Database ID of the extracted claim")
    doc_id: int = Field(description="Document ID from which quote is cited")
    filename: Optional[str] = Field(default=None, description="Source PDF filename")
    page_number: int = Field(description="Page number where the text appears")
    exact_quote: str = Field(description="Exact verbatim quote from the text as grounding proof")


class ConflictOption(BaseModel):
    option_id: str = Field(description="Stable option identifier within this conflict card, e.g. 'opt_1'")
    option_label: str = Field(description="Standalone statement of this competing answer/value")
    claim_ids: List[int] = Field(default_factory=list, description="All claim IDs supporting this same option")
    citations: List[EvidenceItem] = Field(default_factory=list, description="Combined citations from all documents agreeing on this option")


class JudgeApprovedGroup(BaseModel):
    topic_name: str = Field(description="Concise title for the agreed fact or extra non-clashing detail")
    statement: str = Field(description="Clean, standalone factual statement summarizing the agreed or non-clashing fact")
    claim_ids: List[int] = Field(description="IDs of all claims in this bucket supporting this agreed or extra non-clashing fact")


class JudgeConflictOption(BaseModel):
    option_label: str = Field(
        description="Clear, standalone statement of this distinct competing value/position, e.g. 'Senior Engineer hourly rate is $175/hr'"
    )
    claim_ids: List[int] = Field(
        description="IDs of ALL claims across documents that give this SAME answer/value (merged into one option)"
    )


class JudgeConflictItem(BaseModel):
    topic_name: str = Field(
        description="Specific title for this single conflicting item/attribute, e.g. 'Senior Engineer Hourly Rate'"
    )
    severity: Literal["HIGH", "MEDIUM", "LOW"] = Field(
        description="HIGH for direct financial/rate/deadline/legal contradictions, MEDIUM for moderate variance, LOW for minor variance"
    )
    explanation: str = Field(
        description="Clear explanation comparing all competing options on this specific item"
    )
    options: List[JudgeConflictOption] = Field(
        description="2 or more distinct competing options for this single item, merging documents that give the same answer"
    )


class BucketJudgeOutput(BaseModel):
    approved_groups: List[JudgeApprovedGroup] = Field(
        default_factory=list,
        description="Extra non-clashing details and multi-document agreements to auto-approve"
    )
    conflicts: List[JudgeConflictItem] = Field(
        default_factory=list,
        description="Distinct conflicts found in this bucket (1 conflict per specific item/attribute, never pairwise splits)"
    )


class JudgeVerdict(BaseModel):
    topic_name: str = Field(description="Concise topic title, e.g., 'Vendor Payment Terms', 'Senior Engineer Hourly Rate'")
    status: Literal["CONFLICT", "AGREEMENT"] = Field(description="CONFLICT if documents disagree, AGREEMENT if consistent or non-clashing")
    severity: Literal["HIGH", "MEDIUM", "LOW", "NONE"] = Field(
        description="HIGH for direct legal/financial contradictions, MEDIUM for minor variance, NONE for agreements"
    )
    explanation: str = Field(description="Clear explanation detailing how documents disagree or the unified agreed statement")
    claim_ids: List[int] = Field(default_factory=list, description="All claim IDs covered by this verdict")
    options: List[ConflictOption] = Field(default_factory=list, description="Merged competing options when status is CONFLICT")
    evidence: List[EvidenceItem] = Field(default_factory=list, description="List of verbatim evidence quotes with document ID, filename, and page number")


class ClusterVerdictList(BaseModel):
    verdicts: List[JudgeVerdict] = Field(
        description="All distinct conflict or agreement verdicts found within this topic cluster"
    )


# ============================================================================
# RECONCILIATION STATE, REQUESTS, RESOLUTIONS & COMPLIANCE MODELS
# ============================================================================

class ReconciliationState(TypedDict):
    thread_id: Optional[str]
    doc_ids: List[int]
    doc_paths: Optional[List[Dict[str, Any]]]
    similarity_threshold: float
    max_pairs: int
    doc_extractions: Optional[List[Dict[str, Any]]]
    clusters: List[Dict[str, Any]]
    verdicts: List[Dict[str, Any]]
    review_items: Optional[List[Dict[str, Any]]]
    error: Optional[str]


class ReconciliationRequest(BaseModel):
    doc_ids: List[int] = Field(..., min_length=2, description="At least 2 document IDs to reconcile")
    similarity_threshold: float = Field(default=0.65, ge=0.2, le=1.0, description="Minimum cosine similarity for cross-document claim matching")
    max_pairs: int = Field(default=300, ge=10, le=2000, description="Maximum matching pairs to retrieve")
    thread_id: Optional[str] = Field(default=None, description="Optional thread/run ID. Generated if omitted.")


class ReconciliationResponse(BaseModel):
    thread_id: str
    total_dabbe: int
    conflicts_count: int
    agreements_count: int
    verdicts: List[JudgeVerdict]
    dabbe_preview: Optional[List[Dict[str, Any]]] = None


class ResolutionAction(BaseModel):
    review_item_id: int
    action: Literal["APPROVE_DOC", "APPROVE_AS_IS", "CUSTOM_RESOLUTION", "REJECT"]
    chosen_doc_id: Optional[int] = None
    chosen_option_id: Optional[str] = None
    custom_text: Optional[str] = None


class ResolveReviewItemsRequest(BaseModel):
    thread_id: str
    resolutions: List[ResolutionAction]


class ComplianceCheckRequest(BaseModel):
    source_truth_doc_id: int = Field(..., gt=0)
    project_id: int = Field(..., gt=0)


class SectionComplianceAssessment(BaseModel):
    section_index: int = Field(description="Index of the deliverable section being assessed")
    status: Literal["COMPLIANT", "NON_COMPLIANT", "INSUFFICIENT_EVIDENCE"] = Field(
        description="Whether the deliverable section matches the authoritative source"
    )
    explanation: str = Field(description="Concise comparison of the deliverable and source")
    unsupported_claims: List[str] = Field(
        description="Material claims unsupported by or contradicted by the selected source"
    )
    evidence: List[EvidenceItem] = Field(
        default_factory=list,
        description="Verbatim evidence from the source-of-truth document supporting this assessment"
    )


class BatchComplianceVerdict(BaseModel):
    results: List[SectionComplianceAssessment]


# ============================================================================
# STEP 6: FINAL DELIVERABLE ORGANIZATION MODELS
# ============================================================================

class OrganizedFactItem(BaseModel):
    fact_ids: List[int] = Field(
        description="1-based FACT #<id> integer(s) from the input represented by this organized statement"
    )
    text: str = Field(
        description=(
            "Clean, professional statement of the approved fact preserving all exact numbers, rates, "
            "dates, conditions, and party names (do NOT include trailing [Doc, Page] brackets; "
            "exact [Document Name, Page X] citations are appended deterministically)"
        )
    )


class OrganizedDeliverableSection(BaseModel):
    section_title: str = Field(
        description="Logical thematic section heading, e.g. '1. Governance & Precedence', '2. Payment & Invoicing Terms', '3. Labor Rates & Caps'"
    )
    items: List[OrganizedFactItem] = Field(
        default_factory=list,
        description="Ordered list of approved facts belonging to this section"
    )


class OrganizedDeliverableOutput(BaseModel):
    document_title: str = Field(
        description="Professional title for the final reconciled deliverable"
    )
    executive_summary: str = Field(
        description="Concise 2-3 sentence factual summary of the reconciled scope and governing terms"
    )
    sections: List[OrganizedDeliverableSection] = Field(
        default_factory=list,
        description="Thematic sections organizing every approved fact cleanly"
    )


# ============================================================================
# STEP 7: RULEBOOK / SOURCE-OF-TRUTH INVERSION DETECTION MODELS
# ============================================================================

class RulebookContradictionFinding(BaseModel):
    verdict: Literal["ENTAILMENT", "CONTRADICTION", "NEUTRAL"] = Field(
        description=(
            "ENTAILMENT if deliverable facts comply with the rulebook rules; "
            "CONTRADICTION if any deliverable fact violates or contradicts a rulebook rule; "
            "NEUTRAL if the rulebook does not govern or prohibit this specific fact."
        )
    )
    confidence: float = Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description="Confidence score between 0.0 and 1.0 for this classification",
    )
    severity: Literal["HIGH", "MEDIUM", "LOW"] = Field(
        default="MEDIUM",
        description="HIGH for direct financial, legal, or security limit violations; MEDIUM or LOW for minor policy deviations",
    )
    violating_fact_ids: List[int] = Field(
        default_factory=list,
        description="Exact integer FACT #<id> number(s) from DELIVERABLE FACTS that violate the rulebook (required when verdict='CONTRADICTION')",
    )
    violated_rule_ids: List[int] = Field(
        default_factory=list,
        description="Exact integer RULE #<id> number(s) from RULEBOOK RULES that are contradicted (required when verdict='CONTRADICTION')",
    )
    explanation: str = Field(
        default="",
        description="Clear, concise explanation of how the deliverable fact violates the cited rulebook rule",
    )
    suggested_compliant_clause: str = Field(
        default="",
        description=(
            "Drop-in replacement statement for the violating deliverable fact(s) that makes it compliant "
            "with the cited rulebook rule (preserve party names and context; do NOT include trailing [Doc, Page] brackets)"
        ),
    )


class RulebookBundleOutput(BaseModel):
    findings: List[RulebookContradictionFinding] = Field(
        default_factory=list,
        description="Inversion assessment findings comparing the deliverable facts in this bundle against the rulebook rules",
    )
