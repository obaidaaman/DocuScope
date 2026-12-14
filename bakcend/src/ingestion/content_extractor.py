import base64
import io
from typing import Dict, Any, List, Optional, Tuple
import pypdf
import pypdfium2 as pdfium
from PIL import Image, ImageStat

# Decorative logo / icon thresholds (at ~144 DPI render scale)
_MIN_IMG_WIDTH_PX = 140
_MIN_IMG_HEIGHT_PX = 100
_MIN_IMG_AREA_PX = 20_000
_MIN_PAGE_AREA_RATIO = 0.025
_MAX_ASPECT_RATIO = 6.5
_MIN_GRAYSCALE_STDDEV = 5.0
_MAX_VISION_DIM_PX = 1600


def _is_meaningful_visual(pil_img: Image.Image, page_area_px: Optional[float] = None) -> bool:
    """Returns True for charts/diagrams/figures; False for small logos, icons, banners, or blank boxes."""
    w, h = pil_img.size
    if w < _MIN_IMG_WIDTH_PX or h < _MIN_IMG_HEIGHT_PX:
        return False
    if (w * h) < _MIN_IMG_AREA_PX:
        return False
    if page_area_px and page_area_px > 0 and ((w * h) / page_area_px) < _MIN_PAGE_AREA_RATIO:
        return False
    aspect = max(w / h, h / w)
    if aspect > _MAX_ASPECT_RATIO:
        return False
    gray_std = ImageStat.Stat(pil_img.convert("L")).stddev[0]
    if gray_std < _MIN_GRAYSCALE_STDDEV:
        return False
    return True


def _encode_jpeg_b64(pil_img: Image.Image) -> str:
    rgb = pil_img.convert("RGB")
    w, h = rgb.size
    if max(w, h) > _MAX_VISION_DIM_PX:
        scale = _MAX_VISION_DIM_PX / float(max(w, h))
        rgb = rgb.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _coords_to_pixel_bbox(
    coords: Any,
    img_w: int,
    img_h: int,
    pdf_pt_w: float,
    pdf_pt_h: float,
) -> Optional[Tuple[int, int, int, int]]:
    """Maps Unstructured element coordinates onto the rendered page pixel grid."""
    if not isinstance(coords, dict):
        return None

    points = coords.get("points")
    if isinstance(points, (list, tuple)) and len(points) >= 2:
        xs = [float(pt[0]) for pt in points if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        ys = [float(pt[1]) for pt in points if isinstance(pt, (list, tuple)) and len(pt) >= 2]
        if not xs or not ys:
            return None
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)

        layout_w = coords.get("layout_width")
        layout_h = coords.get("layout_height")
        if isinstance(layout_w, (int, float)) and isinstance(layout_h, (int, float)) and layout_w > 0 and layout_h > 0:
            sx, sy = img_w / float(layout_w), img_h / float(layout_h)
        elif x1 <= 1.05 and y1 <= 1.05:
            sx, sy = float(img_w), float(img_h)
        elif pdf_pt_w > 0 and pdf_pt_h > 0:
            sx, sy = img_w / pdf_pt_w, img_h / pdf_pt_h
        else:
            sx, sy = 1.0, 1.0
    elif all(k in coords for k in ("x", "y", "width", "height")):
        x0 = float(coords["x"])
        y0 = float(coords["y"])
        x1 = x0 + float(coords["width"])
        y1 = y0 + float(coords["height"])
        layout_w = coords.get("layout_width") or pdf_pt_w
        layout_h = coords.get("layout_height") or pdf_pt_h
        sx = (img_w / float(layout_w)) if layout_w else 1.0
        sy = (img_h / float(layout_h)) if layout_h else 1.0
    else:
        return None

    px0 = max(0, min(img_w, int(round(x0 * sx))))
    py0 = max(0, min(img_h, int(round(y0 * sy))))
    px1 = max(0, min(img_w, int(round(x1 * sx))))
    py1 = max(0, min(img_h, int(round(y1 * sy))))
    if px1 <= px0 or py1 <= py0:
        return None
    return (px0, py0, px1, py1)


def extract_page_visuals(
    file_path: str,
    page_number: int,
    image_regions: List[Dict[str, Any]],
) -> List[str]:
    """
    Extracts base64 JPEGs for charts/figures on `page_number` (1-based),
    filtering out small decorative logos, icons, thin banners, and blank boxes.
    """
    images_b64: List[str] = []
    page_idx = page_number - 1
    if page_idx < 0 or not file_path:
        return images_b64

    page_area_px: Optional[float] = None

    # 1. Crop Unstructured-detected Image / Figure regions (captures both raster & vector charts)
    if image_regions:
        try:
            pdf_doc = pdfium.PdfDocument(file_path)
            if page_idx < len(pdf_doc):
                pdf_page = pdf_doc[page_idx]
                pt_w, pt_h = pdf_page.get_size()
                rendered = pdf_page.render(scale=2.0).to_pil()
                img_w, img_h = rendered.size
                page_area_px = float(img_w * img_h)

                for reg in image_regions:
                    bbox = _coords_to_pixel_bbox(reg.get("coordinates"), img_w, img_h, pt_w, pt_h)
                    if not bbox:
                        continue
                    crop = rendered.crop(bbox)
                    if _is_meaningful_visual(crop, page_area_px=page_area_px):
                        images_b64.append(_encode_jpeg_b64(crop))
        except Exception as e:
            print(f"[WARN] PDFium region crop failed on page {page_number}: {e}")

    # 2. Fallback: check embedded raster images on the page if no region crops were produced
    if not images_b64:
        try:
            reader = pypdf.PdfReader(file_path)
            if page_idx < len(reader.pages):
                for img_file in reader.pages[page_idx].images:
                    try:
                        pil_img = Image.open(io.BytesIO(img_file.data))
                        pil_img.load()
                        if _is_meaningful_visual(pil_img, page_area_px=page_area_px):
                            images_b64.append(_encode_jpeg_b64(pil_img))
                    except Exception:
                        continue
        except Exception as e:
            print(f"[WARN] pypdf image scan failed on page {page_number}: {e}")

    return images_b64


def extract_chunk_details(page_bucket: Dict[str, Any], file_path: Optional[str] = None) -> Dict[str, Any]:
    """
    Formats a single page's partitioned content:
    - `text`: clean non-table page text
    - `tables`: list of HTML tables (`<table><tr><td>...`), `[]` if none
    - `images`: list of filtered non-logo base64 images for Vision AI, `[]` if none
    - `page_number`: exact 1-based page number
    """
    page_number = int(page_bucket.get("page_number", 1))
    text = "\n\n".join(page_bucket.get("text_parts") or []).strip()
    tables: List[str] = list(page_bucket.get("tables") or [])
    image_regions: List[Dict[str, Any]] = list(page_bucket.get("image_regions") or [])

    images = extract_page_visuals(file_path, page_number, image_regions) if file_path else []

    types = set()
    if text:
        types.add("text")
    if tables:
        types.add("table")
    if images:
        types.add("image")

    return {
        "text": text,
        "tables": tables,
        "images": images,
        "page_number": page_number,
        "pages_spanned": [page_number],
        "types": sorted(types) if types else ["text"],
    }
