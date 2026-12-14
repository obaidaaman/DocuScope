import os
from dotenv import load_dotenv
from openai import AsyncOpenAI
from langchain_openai import ChatOpenAI

from .pydantic_models import (
    ImageFactsOutput,
    DocHeaderProfile,
    PageClaimsOutput,
    BucketJudgeOutput,
    OrganizedDeliverableOutput,
    BatchComplianceVerdict,
    RulebookBundleOutput,
)

load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
EMBEDDING_MODEL = os.getenv("OPENAI_EMBEDDING_MODEL", "text-embedding-3-small")
EXTRACTOR_MODEL = os.getenv("OPENAI_EXTRACTOR_MODEL", "gpt-4o-mini")
JUDGE_MODEL = os.getenv("OPENAI_JUDGE_MODEL", "gpt-6-sol")
DELIVERABLE_MODEL = os.getenv("OPENAI_DELIVERABLE_MODEL") or EXTRACTOR_MODEL

# Shared AsyncOpenAI client (embeddings)
openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)

# Step 1: Vision & Searchable Table Summary LLM
vision_llm = ChatOpenAI(model=OPENAI_MODEL, temperature=0)
structured_vision_llm = vision_llm.with_structured_output(ImageFactsOutput)

# Step 2: Atomic Claim Extraction LLMs
extractor_llm = ChatOpenAI(model=EXTRACTOR_MODEL, temperature=0)
profile_llm = extractor_llm.with_structured_output(DocHeaderProfile, include_raw=True)
page_claims_llm = extractor_llm.with_structured_output(PageClaimsOutput, include_raw=True)

# Step 4: Topic Bucket Judge LLM
judge_llm = ChatOpenAI(
    model=JUDGE_MODEL,
    reasoning_effort="medium",
    use_responses_api=True,
)
structured_judge = judge_llm.with_structured_output(BucketJudgeOutput, include_raw=True)

# Step 6: Final Deliverable Organizer LLM
deliverable_llm = ChatOpenAI(model=DELIVERABLE_MODEL, temperature=0)
deliverable_organizer_llm = deliverable_llm.with_structured_output(OrganizedDeliverableOutput)

# Source-of-Truth Compliance Judge LLM
compliance_llm = ChatOpenAI(model=OPENAI_MODEL, temperature=0)
compliance_judge = compliance_llm.with_structured_output(BatchComplianceVerdict)

# Rulebook / Source-of-Truth Inversion Judge LLM (gpt-6-sol)
rulebook_judge = judge_llm.with_structured_output(RulebookBundleOutput, include_raw=True)
