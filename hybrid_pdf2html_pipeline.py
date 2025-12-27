import base64
import io
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, List, Dict, Literal, Tuple

from bs4 import BeautifulSoup  # type: ignore
from PIL import Image

# Optional dependency: docling
# We keep imports optional so llm-only workflows can run without installing docling.
try:
    from docling.document_converter import DocumentConverter, PdfFormatOption, ImageFormatOption  # type: ignore
    from docling.datamodel.base_models import InputFormat  # type: ignore
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode  # type: ignore
    from docling_core.types.doc import TableItem, ImageRefMode, PictureItem  # type: ignore
except Exception:  # pragma: no cover
    DocumentConverter = None  # type: ignore
    PdfFormatOption = None  # type: ignore
    ImageFormatOption = None  # type: ignore
    InputFormat = None  # type: ignore
    PdfPipelineOptions = None  # type: ignore
    TableFormerMode = None  # type: ignore
    TableItem = None  # type: ignore
    ImageRefMode = None  # type: ignore
    PictureItem = None  # type: ignore


ROOT_DIR = Path(__file__).resolve().parent
PDF_INPUT_DIR = ROOT_DIR / "PDF V1(input)"
PDF2HTML_DIR = ROOT_DIR / "pdf2htmlEX"
HYBRID_OUT_DIR = ROOT_DIR / "pdf2htmlEX_hybrid"
LLM_HYBRID_OUT_DIR = ROOT_DIR / "pdf2htmlEX_llm_hybrid"


def load_dotenv(dotenv_path: Path) -> None:
    """Minimal .env loader (KEY=VALUE), without external dependencies."""
    if not dotenv_path.exists():
        return
    try:
        for raw_line in dotenv_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not key:
                continue
            os.environ.setdefault(key, value)
    except Exception as e:
        print(f"[env]   ! Failed to load .env: {e}")


# Load local .env early (so API keys/config are available)
load_dotenv(ROOT_DIR / ".env")

# Back-compat: user may store the key under open_ai_key
if os.environ.get("OPENAI_API_KEY") in (None, "") and os.environ.get("open_ai_key") not in (None, ""):
    os.environ["OPENAI_API_KEY"] = os.environ["open_ai_key"]

# Global converter to avoid reloading models for each image
_docling_converter = None

ExtractorType = Literal["docling", "llm", "none"]


def _env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name)
    if raw is None:
        return default
    raw_l = raw.strip().lower()
    if raw_l in {"1", "true", "yes", "y", "on"}:
        return True
    if raw_l in {"0", "false", "no", "n", "off"}:
        return False
    return default


_CSS_DATA_IMAGE_URL_RE = re.compile(r"url\(\s*(['\"])?data:image/[^\)]*\1\s*\)", re.IGNORECASE)


def strip_images_and_css_data_images(
    soup: BeautifulSoup,
    *,
    strip_images: bool,
    strip_css_data_images: bool,
) -> Tuple[int, int]:
    """Remove <img> tags and/or embedded data:image URLs from CSS.

    Useful when comparing against ground-truth HTML that is text-only.
    """
    removed_imgs = 0
    patched_styles = 0

    if strip_images:
        for img in list(soup.find_all("img")):
            img.decompose()
            removed_imgs += 1

    if strip_css_data_images:
        for style_tag in soup.find_all("style"):
            css = style_tag.string
            if css is None:
                css = style_tag.get_text() or ""
            if not css:
                continue
            new_css = _CSS_DATA_IMAGE_URL_RE.sub("none", css)
            if new_css != css:
                style_tag.clear()
                style_tag.append(new_css)
                patched_styles += 1

    return removed_imgs, patched_styles

def get_docling_converter():
    """Get or create the global Docling converter (loads models once)."""
    if DocumentConverter is None or PdfPipelineOptions is None or PdfFormatOption is None or InputFormat is None:
        raise RuntimeError(
            "Docling is not installed or could not be imported. "
            "Install docling/docling-core to use extractor='docling', or run with --extractor llm." 
        )
    global _docling_converter
    if _docling_converter is None:
        print("[docling] Initializing converter (loading models once)...")
        
        # Configure pipeline for better table detection
        pipeline_options = PdfPipelineOptions()
        # Docling APIs vary across versions; set options only when available.
        if hasattr(pipeline_options, "do_ocr"):
            setattr(pipeline_options, "do_ocr", True)
        if hasattr(pipeline_options, "do_table_structure"):
            setattr(pipeline_options, "do_table_structure", True)
        if hasattr(pipeline_options, "images_scale"):
            setattr(pipeline_options, "images_scale", 4.0)  # Upscale for better OCR on small images
        if hasattr(pipeline_options, "table_structure_options"):
            tso = getattr(pipeline_options, "table_structure_options")
            if tso is not None and hasattr(tso, "mode"):
                tso.mode = TableFormerMode.ACCURATE
            if tso is not None and hasattr(tso, "do_cell_matching"):
                tso.do_cell_matching = True
        
        # NOTE:
        # - PdfFormatOption accepts PdfPipelineOptions (has do_ocr/do_table_structure/etc).
        # - ImageFormatOption expects PipelineOptions (base class) and will error if we
        #   pass PdfPipelineOptions.
        # For image inputs we therefore convert the image to a temporary one-page PDF
        # and run the PDF pipeline.
        _docling_converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options),
                InputFormat.IMAGE: ImageFormatOption(),
            }
        )
    return _docling_converter


def sanitize_html_fragment(fragment_html: str) -> str:
    """Sanitize an HTML fragment returned by an external model.

    Keeps table/text structure but removes active/unsafe content.
    """
    soup = BeautifulSoup(fragment_html or "", "html.parser")

    # If a full document is returned, extract the body contents.
    body = soup.find("body")
    if body is not None:
        soup = BeautifulSoup("".join(str(x) for x in list(body.contents)), "html.parser")

    disallowed_tags = {
        "script",
        "style",
        "iframe",
        "object",
        "embed",
        "link",
        "meta",
        "base",
        "svg",
        "math",
        "form",
        "input",
        "button",
        "textarea",
        "select",
    }

    for tag in list(soup.find_all(True)):
        if tag.name and tag.name.lower() in disallowed_tags:
            tag.decompose()
            continue

        # Remove event handlers and risky attributes.
        allowed_attrs: Dict[str, str] = {}
        for attr, value in list(tag.attrs.items()):
            attr_l = attr.lower()
            if attr_l.startswith("on"):
                continue
            if attr_l in {"style", "srcset"}:
                continue
            # Keep only safe/structural attributes for tables.
            if tag.name in {"td", "th"} and attr_l in {"colspan", "rowspan"}:
                allowed_attrs[attr] = value
            elif tag.name == "table" and attr_l in {"border", "cellpadding", "cellspacing"}:
                allowed_attrs[attr] = value
            elif tag.name in {"a"} and attr_l in {"href"}:
                # Avoid javascript: URLs
                if isinstance(value, str) and value.strip().lower().startswith("javascript:"):
                    continue
                allowed_attrs[attr] = value

        tag.attrs = allowed_attrs

    return "".join(str(x) for x in list(soup.contents)).strip()


def llm_image_to_html_fragment(
    image_bytes: bytes,
    mime_type: str = "image/png",
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    extra_headers_json: Optional[str] = None,
    timeout_s: Optional[int] = None,
) -> str:
    """Call an OpenAI-compatible multimodal LLM endpoint to convert an image to HTML.

    Configuration is via env vars by default:
      - OPENAI_API_KEY (or LLM_API_KEY) — optional for local/Ollama
      - OPENAI_BASE_URL (or LLM_BASE_URL), default https://api.openai.com
      - LLM_MODEL, default gpt-4o-mini (or llava:7b for Ollama)
      - LLM_HEADERS_JSON (optional), JSON object merged into request headers
      
    For Ollama (local):
      - LLM_BASE_URL=http://localhost:11434
      - LLM_MODEL=llava:7b (or llava:13b, llava-phi3, etc.)
      - OPENAI_API_KEY=dummy (Ollama doesn't require auth)
    """
    resolved_base_url = (base_url or _env("OPENAI_BASE_URL") or _env("LLM_BASE_URL") or "https://api.openai.com").rstrip("/")
    resolved_model = model or _env("LLM_MODEL") or "gpt-4o-mini"
    
    # Timeout: local models need more time for first inference (model load)
    if timeout_s is None:
        timeout_env = _env("LLM_TIMEOUT")
        timeout_s = int(timeout_env) if timeout_env and timeout_env.isdigit() else 180
    
    # Ollama and other local endpoints often don't require API keys
    resolved_api_key = (
        api_key
        or _env("OPENAI_API_KEY")
        or _env("LLM_API_KEY")
        or _env("open_ai_key")
        or _env("OPEN_AI_KEY")
    )
    
    is_local = "localhost" in resolved_base_url or "127.0.0.1" in resolved_base_url
    if not resolved_api_key:
        if is_local:
            resolved_api_key = "dummy"  # Local endpoints often don't check auth
        else:
            print("[llm]   ✗ Missing API key (set OPENAI_API_KEY or LLM_API_KEY)")
            return ""

    data_url = f"data:{mime_type};base64," + base64.b64encode(image_bytes).decode("ascii")

    system_prompt = (
        "You are an HTML generator. Convert document images to clean HTML tables or text. "
        "CRITICAL RULES:\n"
        "1. Return ONLY raw HTML - no explanations, no markdown, no code fences\n"
        "2. For tables: use <table><tr><th>/<td> with proper rowspan/colspan attributes\n"
        "3. For text: use <p> tags only\n"
        "4. Never include: scripts, styles, images, or any wrapper text\n"
        "5. Start directly with <table> or <p> - nothing before it"
    )
    user_prompt = "Convert this image to HTML. Output raw HTML only, no markdown:"

    payload = {
        "model": resolved_model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ],
    }

    url = f"{resolved_base_url}/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {resolved_api_key}",
    }
    headers_json = extra_headers_json or _env("LLM_HEADERS_JSON")
    if headers_json:
        try:
            extra = json.loads(headers_json)
            if isinstance(extra, dict):
                headers.update({str(k): str(v) for k, v in extra.items()})
        except Exception as e:
            print(f"[llm]   ! Ignoring invalid LLM_HEADERS_JSON: {e}")

    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)
        content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content"))
        if not isinstance(content, str):
            return ""
        return content
    except urllib.error.HTTPError as e:
        try:
            err = e.read().decode("utf-8", errors="replace")
        except Exception:
            err = str(e)
        print(f"[llm]   ✗ HTTP error: {e.code} {e.reason}: {err[:300]}")
        return ""
    except Exception as e:
        print(f"[llm]   ✗ Error calling LLM: {e}")
        return ""


def run_pdf2htmlex(pdf_path: Path, html_out_path: Path) -> None:
    """Run pdf2htmlEX for a single PDF.

    Assumes `pdf2htmlEX` is installed and available on PATH.
    """
    html_out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "pdf2htmlEX",
        "--embed", "cfijo",  # embed css, fonts, images, js, outline
        "--dest-dir", str(html_out_path.parent),
        "--output", html_out_path.name,
        str(pdf_path),
    ]
    subprocess.run(cmd, check=True)


def extract_tables_from_pdf(pdf_path: Path) -> List[str]:
    """Extract tables directly from PDF using Docling.
    
    This is the proper hybrid approach - use Docling for table extraction
    from native PDFs, not from rasterized images.
    """
    try:
        print(f"[docling] Extracting tables from {pdf_path.name}")
        
        # Initialize docling converter
        converter = DocumentConverter()
        
        # Process the PDF directly
        result = converter.convert(str(pdf_path))
        
        # Debug: Count all items found
        all_items = []
        for item, _ in result.document.iterate_items():
            all_items.append(type(item).__name__)
        
        print(f"[docling] Found {len(all_items)} total items: {dict((x, all_items.count(x)) for x in set(all_items))}")
        
        # Extract all tables as HTML
        tables_html = []
        for item, _ in result.document.iterate_items():
            if isinstance(item, TableItem):
                print(f"[docling] Processing TableItem...")
                try:
                    # FIX: Pass doc parameter to avoid deprecation warning
                    table_html = item.export_to_html(doc=result.document)
                    tables_html.append(table_html)
                    # Show preview of table
                    preview = table_html[:200].replace('\n', ' ')
                    print(f"[docling]   → Extracted table: {preview}...")
                except Exception as export_err:
                    print(f"[docling]   → Failed to export table: {export_err}")
        
        print(f"[docling] Successfully extracted {len(tables_html)} tables from {pdf_path.name}")
        return tables_html
    
    except Exception as e:
        print(f"[docling] ERROR: Failed to extract tables from {pdf_path.name}: {e}")
        import traceback
        traceback.print_exc()
        return []


def extract_tables_from_image(image_bytes: bytes, pdf_name: str = "unknown") -> str:
    """Extract table from image using Docling.
    
    This processes the actual table images from pdf2htmlEX output.
    """
    try:
        # Save image bytes to temporary file for Docling
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp_png:
            tmp_png.write(image_bytes)
            tmp_png_path = tmp_png.name

        # Convert the PNG to a one-page PDF so we can use PdfPipelineOptions
        # (OCR + TableFormer) reliably.
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp_pdf:
            tmp_pdf_path = tmp_pdf.name
        
        try:
            print(f"[docling] Processing table image ({len(image_bytes)} bytes)")
            
            # Use global converter (models already loaded)
            converter = get_docling_converter()

            # Upscale small images before embedding into the PDF to help OCR/TSR.
            try:
                img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
                scale = 4
                if img.width > 0 and img.height > 0:
                    upscaled = img.resize((img.width * scale, img.height * scale), resample=Image.LANCZOS)
                else:
                    upscaled = img
                upscaled.save(tmp_pdf_path, "PDF")
            except Exception as img_err:
                print(f"[docling]   ! Could not raster->PDF (will try direct image): {img_err}")
                tmp_pdf_path = tmp_png_path

            # Process via PDF pipeline (or fallback to direct image if conversion failed)
            result = converter.convert(tmp_pdf_path)
            
            # Debug: see what was found
            item_types = [type(item).__name__ for item, _ in result.document.iterate_items()]
            print(f"[docling]   → Items found in image: {item_types}")
            
            # Extract tables from the image
            tables_found = []
            for item, _ in result.document.iterate_items():
                if isinstance(item, TableItem):
                    print(f"[docling]   → Found table in image!")
                    # Try standard HTML export
                    table_html = item.export_to_html(doc=result.document)
                    
                    # Fallback to dataframe if HTML is empty
                    if not table_html or not table_html.strip():
                        print("[docling]   ! HTML export empty, trying dataframe export...")
                        try:
                            # Pass doc=result.document to avoid deprecation warning and ensure correct export
                            df = item.export_to_dataframe(doc=result.document)
                            if not df.empty:
                                # Basic HTML table
                                table_html = df.to_html(index=False, border=1)
                                print(f"[docling]   ✓ Generated HTML from dataframe (len={len(table_html)})")
                                print(f"[docling]   DataFrame preview:\n{df.head()}")
                            else:
                                print("[docling]   ✗ DataFrame is empty")
                        except Exception as df_err:
                            print(f"[docling]   ✗ Dataframe export failed: {df_err}")
                    
                    if table_html and table_html.strip():
                        tables_found.append(table_html)
            
            if tables_found:
                print(f"[docling]   ✓ Extracted {len(tables_found)} table(s) from image. First table HTML len: {len(tables_found[0])}")
                return tables_found[0]  # Return first table
            else:
                print(f"[docling]   ✗ No tables detected in image")
                return ""
                
        finally:
            # Clean up temp file
            import os
            try:
                os.unlink(tmp_png_path)
            except:
                pass
            try:
                if tmp_pdf_path != tmp_png_path:
                    os.unlink(tmp_pdf_path)
            except:
                pass
                
    except Exception as e:
        print(f"[docling]   ✗ Error processing image: {e}")
        return ""


def extract_html_from_image_via_llm(image_bytes: bytes, mime_type: str = "image/png") -> str:
    """Convert image bytes to an HTML fragment via multimodal LLM."""
    print(f"[llm] Processing image ({len(image_bytes)} bytes)")
    fragment = llm_image_to_html_fragment(image_bytes, mime_type=mime_type)
    if not fragment or not fragment.strip():
        print("[llm]   ✗ Empty response")
        return ""

    # Strip markdown code fences and explanatory text that LLMs often add
    fragment = fragment.strip()
    
    # Remove markdown code blocks
    import re
    if "```" in fragment:
        # Extract content between ```html and ``` or just ```
        match = re.search(r'```(?:html)?\s*\n?(.*?)\n?```', fragment, re.DOTALL)
        if match:
            fragment = match.group(1).strip()
    
    # Remove common LLM preambles
    lines = fragment.split('\n')
    clean_lines = []
    started = False
    for line in lines:
        line_lower = line.lower().strip()
        # Skip explanatory lines
        if not started and any(x in line_lower for x in ['here is', 'here\'s', 'below is', 'the image', 'appears to be', 'representation']):
            continue
        # Start when we hit actual HTML
        if not started and (line.strip().startswith('<') or '<table' in line or '<p' in line or '<div' in line):
            started = True
        if started:
            clean_lines.append(line)
    
    fragment = '\n'.join(clean_lines).strip()

    safe = sanitize_html_fragment(fragment)
    if not safe:
        print("[llm]   ✗ Response did not contain safe HTML")
        return ""

    # If heuristic expects a table, prefer only table fragments.
    # (We keep it permissive for now: table OR text is allowed.)
    print(f"[llm]   ✓ Got HTML fragment (len={len(safe)})")
    return safe


def is_likely_table_img(img_tag, *, min_image_bytes: int = 500) -> bool:
    """Heuristic to identify images that are likely tables.

    This is intentionally cheap (no base64 decode). Use a second-stage filter
    (e.g., pixel area) after decoding.
    """
    src = img_tag.get("src") or ""
    if src.startswith("data:image/"):
        try:
            _, b64 = src.split(",", 1)
            approx_bytes = len(b64) * 3 // 4
        except ValueError:
            approx_bytes = 0
        if approx_bytes < max(0, int(min_image_bytes)):
            # print(f"[debug] Skipping small image: {approx_bytes} bytes")
            return False
        return True
    return False


def patch_html_with_tables_from_images(
    html_path: Path,
    out_path: Path,
    extractor: ExtractorType = "docling",
    max_images: Optional[int] = None,
    min_image_bytes: int = 500,
    min_image_area_px: int = 0,
    strip_images: bool = False,
    strip_css_data_images: bool = False,
) -> None:
    """Extract table images from pdf2htmlEX HTML and replace with Docling-extracted tables.
    
    This is the hybrid approach: pdf2htmlEX provides layout, Docling extracts tables from images.
    """
    html_text = html_path.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(html_text, "html.parser")

    # Fast path: if we are not extracting anything, and only want to normalize output,
    # skip decoding/iterating images entirely.
    if extractor == "none" and (strip_images or strip_css_data_images):
        removed_imgs, patched_styles = strip_images_and_css_data_images(
            soup,
            strip_images=strip_images,
            strip_css_data_images=strip_css_data_images,
        )
        if strip_images:
            print(f"[hybrid] Stripped {removed_imgs} <img> tags")
        if strip_css_data_images:
            print(f"[hybrid] Patched {patched_styles} <style> blocks (data:image -> none)")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(str(soup), encoding="utf-8")
        print(f"[hybrid] Patched {html_path.name} -> {out_path.name} (replaced=0 images)")
        return

    # Debug: Count images
    all_imgs = soup.find_all("img")
    likely_table_imgs = [img for img in all_imgs if is_likely_table_img(img, min_image_bytes=min_image_bytes)]
    print(f"[hybrid] Found {len(all_imgs)} total images, {len(likely_table_imgs)} likely tables")

    # Replace images with extracted HTML (in order)
    replaced_count = 0
    likely_imgs_iter = [
        img for img in soup.find_all("img") if is_likely_table_img(img, min_image_bytes=min_image_bytes)
    ]

    total = len(likely_imgs_iter)
    for i, img in enumerate(likely_imgs_iter):
        if max_images is not None and i >= max_images:
            print(f"[hybrid] Reached max_images={max_images}, stopping")
            break

        print(f"[hybrid] Processing likely-table image {i + 1}/{total}")

        # Extract image bytes from base64
        src = img.get("src", "")
        if not src.startswith("data:image/"):
            continue

        try:
            # Parse data URI: data:image/png;base64,<data>
            header, b64_data = src.split(",", 1)
            image_bytes = base64.b64decode(b64_data)

            # Second-stage filter: pixel area (avoid sending tiny icons/logos to extractor)
            if min_image_area_px and min_image_area_px > 0:
                try:
                    with Image.open(io.BytesIO(image_bytes)) as im:
                        area = int(im.width) * int(im.height)
                    if area < int(min_image_area_px):
                        print(f"[hybrid]   → Skipping small-area image (area={area} < {min_image_area_px})")
                        continue
                except Exception as e:
                    # If we can't decode, keep behavior permissive and try extraction.
                    print(f"[hybrid]   ! Could not read image size for area filter: {e}")

            if extractor == "none":
                table_html = ""
            elif extractor == "llm":
                mime = "image/png"
                try:
                    if header.startswith("data:"):
                        mime = header.split(";", 1)[0].split(":", 1)[1]
                except Exception:
                    pass
                table_html = extract_html_from_image_via_llm(image_bytes, mime_type=mime)
            else:
                # extractor == "docling"
                table_html = extract_tables_from_image(image_bytes, html_path.stem)

            if table_html and len(table_html.strip()) > 0:
                fragment_soup = BeautifulSoup(table_html, "html.parser")
                wrapper = soup.new_tag("div")
                for node in list(fragment_soup.contents):
                    wrapper.append(node)
                img.replace_with(wrapper)
                print(f"[hybrid]   ✓ Replaced image with extracted HTML (len={len(table_html)})")
                replaced_count += 1
            else:
                print(f"[hybrid]   → Keeping original image (no table found or empty HTML)")

        except KeyboardInterrupt:
            print("[hybrid]   ! Interrupted during extraction; writing partial output")
            break
        except Exception as e:
            print(f"[hybrid]   ✗ Failed to process image: {e}")

    # Optional: normalize output to text-only HTML for comparisons
    if strip_images or strip_css_data_images:
        removed_imgs, patched_styles = strip_images_and_css_data_images(
            soup,
            strip_images=strip_images,
            strip_css_data_images=strip_css_data_images,
        )
        if strip_images:
            print(f"[hybrid] Stripped {removed_imgs} <img> tags")
        if strip_css_data_images:
            print(f"[hybrid] Patched {patched_styles} <style> blocks (data:image -> none)")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(str(soup), encoding="utf-8")

    print(f"[hybrid] Patched {html_path.name} -> {out_path.name} (replaced={replaced_count} images)")


def patch_html_with_pdf_tables(html_path: Path, out_path: Path, tables_html: List[str]) -> None:
    """Replace table images in HTML with pre-extracted table HTML from PDF.
    
    This is the proper hybrid approach:
    - pdf2htmlEX provides layout (text, positioning)
    - Docling provides semantic tables extracted from PDF
    - We replace large images (likely tables) with the extracted table HTML
    """
    html_text = html_path.read_text(encoding="utf-8", errors="ignore")
    soup = BeautifulSoup(html_text, "html.parser")

    # Find all likely table images
    all_imgs = soup.find_all("img")
    likely_table_imgs = [img for img in all_imgs if is_likely_table_img(img)]
    print(f"[hybrid] Found {len(all_imgs)} total images, {len(likely_table_imgs)} likely tables")
    print(f"[hybrid] Have {len(tables_html)} extracted tables to insert")

    # Replace images with tables (in order)
    replaced = 0
    for i, img in enumerate(likely_table_imgs):
        if i < len(tables_html):
            table_html = tables_html[i]
            try:
                # Create styled table element
                table_soup = BeautifulSoup(table_html, "html.parser")
                
                # Add styling to the table
                table_tag = table_soup.find("table")
                if table_tag:
                    table_tag["style"] = "border-collapse: collapse; margin: 10px 0;"
                    # Style cells
                    for cell in table_tag.find_all(["td", "th"]):
                        existing_style = cell.get("style", "")
                        cell["style"] = existing_style + "; border: 1px solid #ccc; padding: 4px 8px;"
                
                img.replace_with(table_soup)
                replaced += 1
                print(f"[hybrid]   ✓ Replaced image {i+1} with table {i+1}")
            except Exception as e:
                print(f"[hybrid]   ✗ Failed to replace image {i+1}: {e}")
        else:
            print(f"[hybrid]   → Image {i+1} has no corresponding table, keeping as image")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(str(soup), encoding="utf-8")
    print(f"[hybrid] Saved {out_path.name} (replaced {replaced}/{len(likely_table_imgs)} images)")


def process_single_pdf(pdf_path: Path) -> None:
    """Convert one PDF using hybrid approach: pdf2htmlEX for layout + Docling for table images."""
    html_basename = pdf_path.with_suffix(".html").name
    html_path = PDF2HTML_DIR / html_basename

    # Step 1: Convert PDF to HTML using pdf2htmlEX (preserves layout with images)
    if not html_path.exists():
        print(f"[pdf2htmlEX] Converting {pdf_path.name} -> {html_path.name}")
        run_pdf2htmlex(pdf_path, html_path)
    else:
        print(f"[pdf2htmlEX] Reusing existing {html_path.name}")

    # Step 2: Find table images in HTML and apply extractor
    extractor: ExtractorType = _env("EXTRACTOR", "llm")  # docling|llm|none
    
    # Output folder selection
    out_dir_env = _env("OUT_DIR")
    if out_dir_env:
        out_dir = Path(out_dir_env)
        if not out_dir.is_absolute():
            out_dir = ROOT_DIR / out_dir
    else:
        out_dir = LLM_HYBRID_OUT_DIR if extractor == "llm" else HYBRID_OUT_DIR

    hybrid_path = out_dir / html_basename
    max_images_env = _env("MAX_IMAGES")
    max_images = int(max_images_env) if max_images_env and max_images_env.isdigit() else None

    min_image_bytes_env = _env("MIN_IMAGE_BYTES")
    min_image_bytes = int(min_image_bytes_env) if min_image_bytes_env and min_image_bytes_env.isdigit() else 500

    min_image_area_env = _env("MIN_IMAGE_AREA_PX")
    min_image_area_px = int(min_image_area_env) if min_image_area_env and min_image_area_env.isdigit() else 0

    strip_images = _env_bool("STRIP_IMAGES", False)
    strip_css_data_images = _env_bool("STRIP_CSS_DATA_IMAGES", False)

    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[hybrid] Extracting tables from images in {html_path.name} (extractor={extractor}, out_dir={out_dir.name})")
    patch_html_with_tables_from_images(
        html_path,
        hybrid_path,
        extractor=extractor,
        max_images=max_images,
        min_image_bytes=min_image_bytes,
        min_image_area_px=min_image_area_px,
        strip_images=strip_images,
        strip_css_data_images=strip_css_data_images,
    )


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Hybrid PDF->HTML: pdf2htmlEX + replace table-images with extracted HTML")
    parser.add_argument("--extractor", choices=["docling", "llm", "none"], default=_env("EXTRACTOR", "llm"), help="Extraction backend")
    parser.add_argument("--max-images", type=int, default=None, help="Max images to process per HTML file")
    parser.add_argument("--min-image-bytes", type=int, default=int(_env("MIN_IMAGE_BYTES", "500") or 500), help="Skip images with estimated base64 payload smaller than this")
    parser.add_argument("--min-image-area-px", type=int, default=int(_env("MIN_IMAGE_AREA_PX", "0") or 0), help="Skip images with width*height smaller than this")
    parser.add_argument("--strip-images", action="store_true", default=_env_bool("STRIP_IMAGES", False), help="Remove all <img> tags from output HTML")
    parser.add_argument("--strip-css-data-images", action="store_true", default=_env_bool("STRIP_CSS_DATA_IMAGES", False), help="Replace CSS url(data:image/...) with 'none' in <style> tags")
    parser.add_argument("--only", type=str, default=None, help="Process only one PDF (e.g. Test2 or Test2.pdf)")
    parser.add_argument("--out-dir", type=str, default=_env("OUT_DIR"), help="Output directory for patched HTML (relative to repo root unless absolute)")
    args = parser.parse_args()

    if not PDF_INPUT_DIR.exists():
        raise SystemExit(f"Input PDF directory does not exist: {PDF_INPUT_DIR}")

    pdf_files = sorted(PDF_INPUT_DIR.glob("*.pdf"))
    if not pdf_files:
        print(f"No PDFs found in {PDF_INPUT_DIR}")
        return

    if args.only:
        only = args.only.strip()
        if not only.lower().endswith(".pdf"):
            only += ".pdf"
        pdf_files = [p for p in pdf_files if p.name == only]
        if not pdf_files:
            print(f"No matching PDF for --only {args.only} in {PDF_INPUT_DIR}")
            return

    HYBRID_OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Store CLI args for use in process_single_pdf without changing its signature too much.
    os.environ["EXTRACTOR"] = str(args.extractor)
    if args.max_images is not None:
        os.environ["MAX_IMAGES"] = str(args.max_images)
    os.environ["MIN_IMAGE_BYTES"] = str(args.min_image_bytes)
    os.environ["MIN_IMAGE_AREA_PX"] = str(args.min_image_area_px)
    os.environ["STRIP_IMAGES"] = "1" if args.strip_images else "0"
    os.environ["STRIP_CSS_DATA_IMAGES"] = "1" if args.strip_css_data_images else "0"
    if args.out_dir:
        os.environ["OUT_DIR"] = str(args.out_dir)

    for pdf in pdf_files:
        try:
            process_single_pdf(pdf)
        except Exception as e:
            print(f"Error processing {pdf.name}: {e}")


if __name__ == "__main__":
    main()
