import fitz  # PyMuPDF
from typing import List, Dict, Any
import hashlib
import os
import re
import logging
from app.core.config import settings
from app.core.observability import profile_stage

logger = logging.getLogger(__name__)

_HEADING_RE = re.compile(
    r"^(?:section|article|clause|schedule|exhibit|annex)\s+[\divxlcdm]+(?:\.\d+)*\b|^\d+(?:\.\d+){0,2}\s+[A-Z]",
    re.IGNORECASE,
)


def _extract_headings(text: str) -> List[str]:
    headings: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or len(line) > 120:
            continue
        if line.startswith("#"):
            headings.append(line.lstrip("# ").strip())
        elif _HEADING_RE.match(line):
            headings.append(line)
    return headings


def _extract_raw_pages(doc: fitz.Document, total_pages: int) -> List[Dict[str, Any]]:
    pages_data: List[Dict[str, Any]] = []
    for page_idx in range(total_pages):
        page = doc.load_page(page_idx)
        text = page.get_text("text").strip()
        pages_data.append({
            "page_number": page_idx + 1,
            "content": text,
            "headings": _extract_headings(text),
            "token_estimate": len(text.split()),
        })
    return pages_data


class DocumentParser:
    @staticmethod
    def calculate_file_hash(file_path: str) -> str:
        """Computes SHA-256 hash of a contract file to avoid duplicate indexing."""
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            while chunk := f.read(8192):
                sha256.update(chunk)
        return sha256.hexdigest()

    @staticmethod
    def parse_pdf(file_path: str, correlation_id: str = "unknown", *, compute_hash: bool = True) -> Dict[str, Any]:
        """
        Extracts page-bounded text and section headings from a PDF document.
        Uses fast low-memory PyMuPDF extraction by default; set PDF_PARSER_MODE=layout
        to opt into pymupdf4llm markdown/layout analysis.
        """
        if not os.path.exists(file_path):
            raise FileNotFoundError(f"Contract file not found at: {file_path}")

        with profile_stage("pdf_open", correlation_id):
            doc = fitz.open(file_path)
        total_pages = len(doc)
        pages_data: List[Dict[str, Any]] = []
        mode = (settings.PDF_PARSER_MODE or "fast").lower().strip()

        try:
            if mode == "layout":
                try:
                    # Lazy import prevents loading pymupdf4llm/onnxruntime RAM in default fast mode.
                    import pymupdf4llm

                    with profile_stage("pdf_layout_text_extraction", correlation_id, item_count=total_pages):
                        md_pages = pymupdf4llm.to_markdown(file_path, page_chunks=True)

                    for item in md_pages:
                        page_num = item.get("metadata", {}).get("page", 1)
                        text = item.get("text", "").strip()
                        pages_data.append({
                            "page_number": page_num,
                            "content": text,
                            "headings": _extract_headings(text),
                            "token_estimate": len(text.split()),
                        })

                    if not any(p.get("content") for p in pages_data) and total_pages > 0:
                        with profile_stage("pdf_raw_text_extraction", correlation_id, item_count=total_pages):
                            pages_data = _extract_raw_pages(doc, total_pages)
                except Exception as e:
                    logger.warning(f"pymupdf4llm fallback triggered due to: {e}")
                    with profile_stage("pdf_raw_text_extraction", correlation_id, item_count=total_pages):
                        pages_data = _extract_raw_pages(doc, total_pages)
            else:
                with profile_stage("pdf_raw_text_extraction", correlation_id, item_count=total_pages):
                    pages_data = _extract_raw_pages(doc, total_pages)
        finally:
            doc.close()

        file_size = os.path.getsize(file_path)
        file_hash = ""
        if compute_hash:
            with profile_stage("pdf_file_hash", correlation_id):
                file_hash = DocumentParser.calculate_file_hash(file_path)

        return {
            "file_hash": file_hash,
            "file_size_bytes": file_size,
            "total_pages": total_pages,
            "pages": pages_data
        }

