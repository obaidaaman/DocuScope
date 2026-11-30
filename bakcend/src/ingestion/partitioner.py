import html
import os
from typing import List, Any, Dict
import certifi
import pypdf
from dotenv import load_dotenv

if not os.getenv("SSL_CERT_FILE"):
    try:
        os.environ["SSL_CERT_FILE"] = certifi.where()
    except Exception:
        pass

from unstructured_transform_client import TransformClient
from unstructured_transform_client._generated import rest

load_dotenv()

UNSTRUCTURED_API_KEY = os.getenv("UNSTRUCTURED_API_KEY")
UNSTRUCTURED_API_URL = os.getenv("UNSTRUCTURED_API_URL")

_IMAGE_ELEMENT_TYPES = {"Image", "Figure", "Picture", "Graphic"}


def _fallback_text_to_html_table(raw_table_text: str) -> str:
    """Fallback only if cloud API omits text_as_html for a Table element."""
    rows = [line.strip() for line in (raw_table_text or "").splitlines() if line.strip()]
    if not rows:
        return "<table></table>"
    html_rows = []
    for row in rows:
        cells = [c.strip() for c in (row.split("\t") if "\t" in row else [row])]
        tds = "".join(f"<td>{html.escape(cell)}</td>" for cell in cells)
        html_rows.append(f"<tr>{tds}</tr>")
    return f"<table>{''.join(html_rows)}</table>"


def partition_pdf_by_page(file_path: str) -> List[Dict[str, Any]]:
    """
    Page-by-Page Ingestion Partitioner:
    1. Calls Unstructured Transform Serverless API with `include=['table_html', 'coordinates']`.
    2. Groups elements strictly by 1-based PDF page number (1 record per page).
    3. Keeps tables in HTML format (`<table><tr><td>...`) separate from plain text.
    4. Captures image/figure bounding coordinates per page for Vision AI extraction.
    """
    if not UNSTRUCTURED_API_KEY:
        raise ValueError("UNSTRUCTURED_API_KEY is required for serverless PDF partitioning.")

    client_kwargs: Dict[str, Any] = {"api_key": UNSTRUCTURED_API_KEY}
    if UNSTRUCTURED_API_URL:
        clean_url = UNSTRUCTURED_API_URL.rstrip("/")
        if clean_url.endswith("/api/v2"):
            clean_url = clean_url[:-7]
        client_kwargs["server_url"] = clean_url

    client = TransformClient(**client_kwargs)

    verify_ssl = os.getenv("UNSTRUCTURED_VERIFY_SSL", "true").lower() not in ("false", "0", "no")
    if hasattr(client, "_api_client") and hasattr(client._api_client, "configuration"):
        if not verify_ssl:
            client._api_client.configuration.verify_ssl = False
            client._api_client.rest_client = rest.RESTClientObject(client._api_client.configuration)
        elif not client._api_client.configuration.ssl_ca_cert:
            client._api_client.configuration.ssl_ca_cert = certifi.where()
            client._api_client.rest_client = rest.RESTClientObject(client._api_client.configuration)

    try:
        total_pages = len(pypdf.PdfReader(file_path).pages)
    except Exception:
        total_pages = 0

    print(f"[SERVERLESS UNSTRUCTURED] Uploading {os.path.basename(file_path)} to Unstructured Cloud...")

    with open(file_path, "rb") as f:
        response = client.parse.run(
            input=f,
            output="elements",
            include=["table_html", "coordinates"],
        )

    raw_elements = response.elements if hasattr(response, "elements") else (
        response if isinstance(response, list) else []
    )

    if not raw_elements and total_pages == 0:
        raise ValueError("No elements returned from Unstructured Serverless API.")

    pages_map: Dict[int, Dict[str, Any]] = {
        p: {
            "page_number": p,
            "text_parts": [],
            "tables": [],
            "image_regions": [],
            "types": set(),
        }
        for p in range(1, total_pages + 1)
    }

    for el in raw_elements:
        if hasattr(el, "to_dict"):
            d = el.to_dict()
        elif hasattr(el, "__dict__"):
            d = el.__dict__
        elif isinstance(el, dict):
            d = el
        else:
            continue

        raw_meta = d.get("metadata") or {}
        if not isinstance(raw_meta, dict):
            raw_meta = getattr(raw_meta, "to_dict", lambda: {})()

        page_num = raw_meta.get("page_number")
        if not isinstance(page_num, int) or page_num < 1:
            page_num = 1

        bucket = pages_map.setdefault(page_num, {
            "page_number": page_num,
            "text_parts": [],
            "tables": [],
            "image_regions": [],
            "types": set(),
        })

        el_type = d.get("type") or "NarrativeText"
        el_text = (d.get("text") or "").strip()

        if el_type == "Table":
            table_html = (raw_meta.get("text_as_html") or "").strip()
            if not table_html and el_text:
                table_html = _fallback_text_to_html_table(el_text)
            if table_html:
                bucket["tables"].append(table_html)
                bucket["types"].add("table")
        elif el_type in _IMAGE_ELEMENT_TYPES:
            bucket["image_regions"].append({
                "coordinates": raw_meta.get("coordinates"),
                "caption": el_text,
            })
            bucket["types"].add("image")
        else:
            if el_text:
                bucket["text_parts"].append(el_text)
                bucket["types"].add("text")

    ordered_pages = [pages_map[p] for p in sorted(pages_map.keys())]
    print(f"✅ Page partitioning complete: {len(ordered_pages)} page(s) extracted from {os.path.basename(file_path)}.")
    return ordered_pages


# Backwards-compatible alias
partition_and_chunk_pdf = partition_pdf_by_page
