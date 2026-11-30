import os
from typing import List
from langchain_openai import ChatOpenAI
from langchain_core.messages import HumanMessage
from dotenv import load_dotenv

from ..models.pydantic_models import ImageFactsOutput

load_dotenv()

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
vision_llm = ChatOpenAI(model=OPENAI_MODEL, temperature=0)

structured_vision_llm = vision_llm.with_structured_output(ImageFactsOutput)


async def extract_image_facts(
    images: List[str],
    page_text: str = "",
    page_number: int = 1,
) -> List[str]:
    """
    Uses Vision AI to convert non-decorative page visuals (charts, graphs, diagrams,
    scanned tables, signature blocks) into standalone factual claims.
    Returns `[]` if there are no images or if visuals are purely decorative.
    """
    if not images:
        return []

    context_snippet = (page_text or "").strip()[:600]
    prompt = f"""Analyze the visual figure(s) from Page {page_number} of this document and convert any substantive information into clear, standalone factual statements.

SURROUNDING PAGE TEXT CONTEXT (for resolving titles/entities only):
{context_snippet if context_snippet else "(No surrounding text on this page)"}

RULES:
1. IGNORE DECORATIVE GRAPHICS: If an image is only a company logo, brand mark, icon, decorative header/banner, seal, or stock illustration with no factual data, emit NO facts for it (return an empty list `[]`).
2. EXTRACT CONCRETE FACTS: For charts, graphs, diagrams, workflows, timelines, scanned tables, or signature/stamp blocks, extract every key number, rate, percentage, date, axis value, trend, entity name, and approval detail.
3. SELF-CONTAINED CLAIMS: Every fact must make complete sense on its own without vague words like "this chart", "it", or "they". Name the exact metric, entity, and value."""

    message_content = [{"type": "text", "text": prompt}]
    for image_b64 in images:
        message_content.append({
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
        })

    try:
        res: ImageFactsOutput = await structured_vision_llm.ainvoke([HumanMessage(content=message_content)])
        return [f.strip() for f in (res.facts if res else []) if f and f.strip()]
    except Exception as e:
        print(f"[WARN] Vision image fact extraction failed on page {page_number}: {e}")
        return []


async def generate_ai_summary_if_needed(
    text: str,
    tables: List[str],
    image_facts: List[str],
    page_number: int = 1,
) -> str:
    """
    Builds a dense searchable representation for embeddings and full-text search:
    - Plain text only: returns text directly (zero extra LLM cost).
    - Text + image facts (no tables): combines text and extracted image facts directly (zero extra LLM cost).
    - Contains HTML tables: summarizes text + HTML tables + image facts so every cell is searchable.
    """
    clean_text = (text or "").strip()

    if not tables and not image_facts:
        return clean_text if clean_text else f"[Page {page_number}]"

    if not tables and image_facts:
        facts_block = "IMAGE & CHART FACTS:\n" + "\n".join(f"- {fact}" for fact in image_facts)
        return f"{clean_text}\n\n{facts_block}".strip() if clean_text else facts_block

    prompt = f"""You are creating a searchable description for document content retrieval on Page {page_number}.

TEXT CONTENT:
{clean_text if clean_text else "(None)"}

HTML TABLES:
"""
    for i, table in enumerate(tables, 1):
        prompt += f"Table {i}:\n{table}\n\n"

    if image_facts:
        prompt += "IMAGE & CHART FACTS:\n" + "\n".join(f"- {f}" for f in image_facts) + "\n\n"

    prompt += """YOUR TASK:
Generate a comprehensive, searchable description that covers:
1. Every key fact, role, rate, payment term, date, quantity, total, and data point from the text, HTML tables, and image facts.
2. Main topics and parties involved.
Make it detailed and searchable — prioritize findability over brevity.

SEARCHABLE DESCRIPTION:"""

    try:
        response = await vision_llm.ainvoke([HumanMessage(content=prompt)])
        summary = (response.content or "").strip()
        return summary if summary else (clean_text or f"[Page {page_number} with {len(tables)} table(s)]")
    except Exception as e:
        print(f"[WARN] AI summary generation failed on page {page_number}: {e}. Falling back to combined text.")
        parts = [p for p in [clean_text, "\n".join(tables), "\n".join(image_facts)] if p]
        return "\n\n".join(parts) or f"[Page {page_number}]"
