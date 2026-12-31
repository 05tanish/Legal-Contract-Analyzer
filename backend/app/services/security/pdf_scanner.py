"""Defense-in-depth PDF malware and active-content scanner.

Combines two layers:
1. Structural / active-content inspection (zero external daemon):
   - Validates PDF header and guards against encrypted PDFs, embedded files,
     excessive page counts, and xref object bombs.
   - Decodes hex-obfuscated PDF name tokens (e.g. ``/J#61vaScript``) and blocks
     dangerous action/payload directives (``/JavaScript``, ``/JS``, ``/Launch``,
     ``/EmbeddedFile``, ``/RichMedia``, ``/XFA``, ``/SubmitForm``, ``/ImportData``,
     and active ``/OpenAction`` / ``/AA`` triggers).
   - Inspects compressed object streams via PyMuPDF ``xref_object()`` when valid.
   - Detects the standard EICAR antivirus test signature.
2. Optional ClamAV (``clamd``) ``zINSTREAM`` streaming antivirus scan over TCP
   or Unix domain socket without invoking a shell or external binary.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import re
import struct
from typing import Literal, Optional

from app.core.config import settings
from app.core.observability import profile_stage

logger = logging.getLogger("pdf_security")

ScanStatus = Literal["clean", "degraded", "blocked", "error", "skipped"]

_SCAN_CHUNK_BYTES = 1024 * 1024  # 1 MiB raw structural read window
_SCAN_OVERLAP_BYTES = 4096
_CLAMD_CHUNK_BYTES = 64 * 1024   # 64 KiB streaming AV chunks
_CLAMD_MAX_RESPONSE_BYTES = 4096

_PDF_NAME_TOKEN_RE = re.compile(rb"/[A-Za-z0-9#_.+\-]{1,128}")
_HEX_ESCAPE_RE = re.compile(rb"#([0-9A-Fa-f]{2})")

_BLOCKED_DIRECTIVES = frozenset({
    "JavaScript",
    "JS",
    "Launch",
    "EmbeddedFile",
    "EmbeddedFiles",
    "RichMedia",
    "XFA",
    "SubmitForm",
    "ImportData",
})

_ACTIVE_TRIGGER_TARGETS = frozenset({
    "JS",
    "JavaScript",
    "Launch",
    "URI",
    "SubmitForm",
    "ImportData",
    "GoToR",
    "GoToE",
})

# Standard EICAR antivirus test signature assembled dynamically to avoid local AV false flags.
_EICAR_SIGNATURE = (
    b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$"
    + b"EICAR-STANDARD-ANTIVIRUS-"
    + b"TEST-FILE!$H+H*"
)


@dataclass(frozen=True)
class PDFScanResult:
    status: ScanStatus
    provider: str
    reason: Optional[str] = None
    signature: Optional[str] = None
    public_message: str = "Document passed security checks."


def _is_production_runtime() -> bool:
    return settings.ENVIRONMENT.lower() == "production" or bool(os.environ.get("RENDER"))


def _clamav_configured() -> bool:
    return bool((settings.CLAMAV_SOCKET_PATH or "").strip() or (settings.CLAMAV_HOST or "").strip())


def _fail_closed_enabled() -> bool:
    return bool(settings.PDF_MALWARE_FAIL_CLOSED) or (_is_production_runtime() and _clamav_configured())


def pdf_scanner_diagnostics() -> dict:
    """Safe health-check diagnostics without exposing scanner host/port/socket paths."""
    return {
        "enabled": bool(settings.PDF_MALWARE_SCAN_ENABLED),
        "structural_checks": bool(settings.PDF_MALWARE_SCAN_ENABLED),
        "clamav_configured": _clamav_configured(),
        "fail_closed": _fail_closed_enabled(),
        "max_pages": int(settings.PDF_MAX_PAGES),
        "max_xref_objects": int(settings.PDF_MAX_XREF_OBJECTS),
        "require_valid_structure": bool(settings.PDF_REQUIRE_VALID_STRUCTURE),
    }


def _decode_pdf_name(raw_name: bytes) -> str:
    """Decode PDF ``#XX`` hex escapes inside a case-sensitive ``/Name`` token."""
    body = raw_name[1:]
    if b"#" in body:
        body = _HEX_ESCAPE_RE.sub(lambda m: bytes([int(m.group(1), 16)]), body)
    return body.decode("latin-1", errors="ignore")


def _inspect_pdf_bytes_buffer(data: bytes) -> Optional[tuple[str, str]]:
    """Inspect a byte buffer for EICAR and dangerous PDF name directives."""
    if _EICAR_SIGNATURE in data:
        return ("eicar_test_signature", "EICAR-Test-Signature")

    tokens = [(m.start(), _decode_pdf_name(m.group(0))) for m in _PDF_NAME_TOKEN_RE.finditer(data)]
    for idx, (pos, name) in enumerate(tokens):
        if name in _BLOCKED_DIRECTIVES:
            return (f"blocked_pdf_directive:{name}", f"/{name}")
        if name in ("OpenAction", "AA"):
            # Allow benign navigation OpenAction (e.g. [3 0 R /Fit]); block active triggers.
            for next_pos, next_name in tokens[idx + 1: idx + 12]:
                if next_pos - pos > 256:
                    break
                if next_name in _ACTIVE_TRIGGER_TARGETS:
                    return (f"active_pdf_trigger:{name}:{next_name}", f"/{name}->/{next_name}")
    return None


def _inspect_pdf_with_pymupdf(file_path: str) -> Optional[tuple[str, str]]:
    """Inspect PDF structure, encryption, bombs, embedded files, and xref objects."""
    import fitz

    try:
        doc = fitz.open(file_path)
    except Exception:
        if settings.PDF_REQUIRE_VALID_STRUCTURE:
            return ("invalid_pdf_structure", "invalid_structure")
        return None

    try:
        if doc.is_encrypted or getattr(doc, "needs_pass", False):
            return ("encrypted_pdf", "encrypted")
        if doc.page_count > max(1, int(settings.PDF_MAX_PAGES)):
            return ("max_pages_exceeded", f"pages>{int(settings.PDF_MAX_PAGES)}")
        if doc.embfile_count() > 0:
            return ("embedded_file", "embfile")
        xref_count = doc.xref_length()
        if xref_count > max(10, int(settings.PDF_MAX_XREF_OBJECTS)):
            return ("max_xref_objects_exceeded", f"xrefs>{int(settings.PDF_MAX_XREF_OBJECTS)}")

        for xref in range(1, xref_count):
            try:
                obj_text = doc.xref_object(xref, compressed=False)
            except Exception:
                continue
            if not obj_text:
                continue
            hit = _inspect_pdf_bytes_buffer(obj_text.encode("latin-1", errors="ignore"))
            if hit:
                return hit
    finally:
        doc.close()
    return None


def scan_pdf_structural(file_path: str) -> PDFScanResult:
    """Synchronous structural/active-content scan (run off event loop via to_thread)."""
    if not os.path.isfile(file_path):
        return PDFScanResult(
            status="error",
            provider="structural",
            reason="source_file_missing",
            public_message="Uploaded file could not be verified.",
        )

    header_checked = False
    tail = b""
    with open(file_path, "rb") as handle:
        while True:
            chunk = handle.read(_SCAN_CHUNK_BYTES)
            if not chunk:
                break
            window = tail + chunk
            if not header_checked:
                header_checked = True
                if b"%PDF-" not in window[:1024]:
                    return PDFScanResult(
                        status="blocked",
                        provider="structural",
                        reason="invalid_pdf_header",
                        public_message="Upload rejected: file does not contain a valid PDF header.",
                    )
            hit = _inspect_pdf_bytes_buffer(window)
            if hit:
                reason, sig = hit
                return PDFScanResult(
                    status="blocked",
                    provider="structural",
                    reason=reason,
                    signature=sig,
                    public_message=_public_message_for_reason(reason),
                )
            tail = window[-_SCAN_OVERLAP_BYTES:]

    if not header_checked:
        return PDFScanResult(
            status="blocked",
            provider="structural",
            reason="empty_file",
            public_message="Upload rejected: file is empty.",
        )

    pymupdf_hit = _inspect_pdf_with_pymupdf(file_path)
    if pymupdf_hit:
        reason, sig = pymupdf_hit
        return PDFScanResult(
            status="blocked",
            provider="structural",
            reason=reason,
            signature=sig,
            public_message=_public_message_for_reason(reason),
        )

    return PDFScanResult(status="clean", provider="structural")


def _public_message_for_reason(reason: str) -> str:
    if reason == "encrypted_pdf":
        return "Upload rejected: encrypted or password-protected PDFs cannot be scanned or processed."
    if reason == "max_pages_exceeded":
        return f"Upload rejected: PDF exceeds the maximum allowed page count ({int(settings.PDF_MAX_PAGES)})."
    if reason == "max_xref_objects_exceeded":
        return "Upload rejected: PDF exceeds structural complexity safety limits."
    if reason == "invalid_pdf_structure":
        return "Upload rejected: PDF structure is invalid or corrupted."
    return "Upload rejected by security scan: unsafe active content or malware was detected."


def _sanitize_clamav_signature(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:/\- ]", "", raw).strip()
    return cleaned[:120] or "malware_signature"


async def scan_with_clamav(file_path: str) -> PDFScanResult:
    """Stream a file to ``clamd`` via the ``zINSTREAM`` protocol (no shell calls)."""
    socket_path = (settings.CLAMAV_SOCKET_PATH or "").strip()
    host = (settings.CLAMAV_HOST or "").strip()
    port = int(settings.CLAMAV_PORT or 3310)
    timeout = max(1.0, float(settings.CLAMAV_TIMEOUT_SECONDS))

    if not socket_path and not host:
        return PDFScanResult(status="skipped", provider="clamav", reason="clamav_not_configured")

    writer: Optional[asyncio.StreamWriter] = None
    try:
        async with asyncio.timeout(timeout):
            if socket_path:
                reader, writer = await asyncio.open_unix_connection(socket_path)
            else:
                reader, writer = await asyncio.open_connection(host, port)

            writer.write(b"zINSTREAM\x00")
            await writer.drain()

            with open(file_path, "rb") as handle:
                while chunk := handle.read(_CLAMD_CHUNK_BYTES):
                    writer.write(struct.pack("!I", len(chunk)))
                    writer.write(chunk)
                    await writer.drain()
            writer.write(struct.pack("!I", 0))
            await writer.drain()

            raw_response = await reader.read(_CLAMD_MAX_RESPONSE_BYTES)
    except Exception as exc:
        return PDFScanResult(
            status="error",
            provider="clamav",
            reason=f"clamav_unavailable:{type(exc).__name__}",
            public_message="Upload security scanner is temporarily unavailable. Please try again later.",
        )
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    response = raw_response.rstrip(b"\x00\r\n ").decode("utf-8", errors="ignore").strip()
    if response.endswith("OK"):
        return PDFScanResult(status="clean", provider="clamav")
    if "FOUND" in response:
        sig_part = response.rsplit("FOUND", 1)[0]
        if ":" in sig_part:
            sig_part = sig_part.split(":", 1)[1]
        return PDFScanResult(
            status="blocked",
            provider="clamav",
            reason="clamav_malware_detected",
            signature=_sanitize_clamav_signature(sig_part),
            public_message="Upload rejected by security scan: malware signature detected.",
        )
    return PDFScanResult(
        status="error",
        provider="clamav",
        reason="clamav_unexpected_response",
        public_message="Upload security scanner returned an invalid response. Please try again later.",
    )


async def scan_pdf_structural_async(
    file_path: str,
    *,
    request_id: str = "unknown",
    contract_id: Optional[str] = None,
) -> PDFScanResult:
    """Async structural scan wrapper for worker pre-parse defense-in-depth."""
    if not settings.PDF_MALWARE_SCAN_ENABLED:
        return PDFScanResult(status="skipped", provider="structural", reason="scan_disabled")
    fields = {"provider": "structural"}
    if contract_id:
        fields["contract_id"] = contract_id
    with profile_stage("pdf_structural_scan", request_id, **fields) as stage_state:
        result = await asyncio.to_thread(scan_pdf_structural, file_path)
        stage_state["outcome"] = result.status
        if result.reason:
            stage_state["safe_error_message"] = result.reason
    return result


async def scan_pdf_file(
    file_path: str,
    *,
    request_id: str = "unknown",
    file_hash: Optional[str] = None,
) -> PDFScanResult:
    """Run full configured PDF malware scan: structural checks + optional ClamAV."""
    if not settings.PDF_MALWARE_SCAN_ENABLED:
        return PDFScanResult(status="skipped", provider="disabled", reason="scan_disabled")

    provider_label = "clamav+structural" if _clamav_configured() else "structural"
    with profile_stage("pdf_malware_scan", request_id, provider=provider_label) as stage_state:
        structural = await asyncio.to_thread(scan_pdf_structural, file_path)
        if structural.status in ("blocked", "error"):
            stage_state["outcome"] = structural.status
            stage_state["error_class"] = structural.reason or "SecurityScanBlocked"
            logger.warning(
                "pdf_upload_rejected_by_security_scan",
                extra={
                    "request_id": request_id,
                    "stage": "pdf_malware_scan",
                    "provider": "structural",
                    "outcome": structural.status,
                    "error_class": structural.reason,
                    "safe_error_message": f"sha256={file_hash[:16] if file_hash else 'unknown'} sig={structural.signature or 'none'}",
                },
            )
            return structural

        if not _clamav_configured():
            stage_state["outcome"] = "ok"
            return structural

        av = await scan_with_clamav(file_path)
        if av.status == "blocked":
            stage_state["outcome"] = "blocked"
            stage_state["error_class"] = av.reason
            logger.warning(
                "pdf_upload_rejected_by_antivirus",
                extra={
                    "request_id": request_id,
                    "stage": "pdf_malware_scan",
                    "provider": "clamav",
                    "outcome": "blocked",
                    "error_class": av.reason,
                    "safe_error_message": f"sha256={file_hash[:16] if file_hash else 'unknown'} sig={av.signature or 'unknown'}",
                },
            )
            return av

        if av.status == "error":
            if _fail_closed_enabled():
                stage_state["outcome"] = "error"
                stage_state["error_class"] = av.reason
                logger.error(
                    "pdf_antivirus_unavailable_fail_closed",
                    extra={
                        "request_id": request_id,
                        "stage": "pdf_malware_scan",
                        "provider": "clamav",
                        "outcome": "error",
                        "error_class": av.reason,
                    },
                )
                return av
            stage_state["outcome"] = "degraded"
            stage_state["error_class"] = av.reason
            logger.warning(
                "pdf_antivirus_unavailable_fail_open",
                extra={
                    "request_id": request_id,
                    "stage": "pdf_malware_scan",
                    "provider": "clamav",
                    "outcome": "degraded",
                    "error_class": av.reason,
                },
            )
            return PDFScanResult(
                status="degraded",
                provider="clamav+structural",
                reason=av.reason,
            )

        stage_state["outcome"] = "ok"
        return PDFScanResult(status="clean", provider="clamav+structural")
