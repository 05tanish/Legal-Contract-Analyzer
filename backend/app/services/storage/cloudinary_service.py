import os
import asyncio
import contextvars
import logging
import re
from typing import Optional
import cloudinary
import cloudinary.uploader
import httpx
from app.core.config import settings

logger = logging.getLogger(__name__)

_last_upload_error: contextvars.ContextVar[Optional[dict]] = contextvars.ContextVar(
    "cloudinary_last_upload_error", default=None
)

_SECRET_PATTERN = re.compile(
    r"(?i)(api[_-]?key|api[_-]?secret|signature|token|authorization|password)\s*[=:]\s*[^\s&,\";]+"
)
_URL_PATTERN = re.compile(r"https?://\S+")
_HTTP_CODE_PATTERN = re.compile(r"\bError\s+(\d{3})\b")


def _sanitize_cloudinary_error(exc: Exception) -> dict:
    """Extract safe diagnostic metadata without exposing secrets, tokens, or URLs."""
    raw_msg = str(exc) or ""
    status_code = getattr(exc, "http_code", None)
    if not isinstance(status_code, int):
        match = _HTTP_CODE_PATTERN.search(raw_msg)
        status_code = int(match.group(1)) if match else None
    scrubbed = _URL_PATTERN.sub("[redacted-url]", raw_msg)
    scrubbed = _SECRET_PATTERN.sub(r"\1=[redacted]", scrubbed)
    scrubbed = " ".join(scrubbed.split())[:220]
    info = {
        "exception_class": type(exc).__name__,
        "safe_error_message": scrubbed or f"Cloudinary request failed ({type(exc).__name__})",
    }
    if status_code is not None:
        info["status_code"] = status_code
    return info

class CloudinaryService:
    def __init__(self):
        self._is_initialized = False

    def _ensure_configured(self) -> bool:
        """Initializes Cloudinary credentials from app settings."""
        if not self._is_initialized:
            if (
                settings.CLOUDINARY_CLOUD_NAME and
                settings.CLOUDINARY_API_KEY and
                settings.CLOUDINARY_API_SECRET
            ):
                cloudinary.config(
                    cloud_name=settings.CLOUDINARY_CLOUD_NAME,
                    api_key=settings.CLOUDINARY_API_KEY,
                    api_secret=settings.CLOUDINARY_API_SECRET,
                    secure=True
                )
                self._is_initialized = True
                logger.info(f"Cloudinary initialized for cloud: {settings.CLOUDINARY_CLOUD_NAME}")
            else:
                logger.debug("Cloudinary credentials not fully configured.")
        return self._is_initialized

    def is_configured(self) -> bool:
        """Returns True if Cloudinary credentials are provided and valid."""
        return self._ensure_configured()

    @staticmethod
    def reset_last_upload_error() -> None:
        _last_upload_error.set(None)

    @staticmethod
    def get_last_upload_error() -> Optional[dict]:
        return _last_upload_error.get()

    async def upload_file(
        self,
        file_path: str,
        public_id: Optional[str] = None,
        folder: str = "contracts"
    ) -> Optional[str]:
        """
        Uploads a PDF or legal document to Cloudinary.
        Runs asynchronously in thread pool so it does not block the FastAPI event loop.
        Returns the secure HTTPS URL on success, or None on failure.
        """
        if not self._ensure_configured():
            logger.warning("Cloudinary is not configured. Skipping cloud upload.")
            return None

        if not os.path.exists(file_path):
            logger.error("Cannot upload to Cloudinary: source file is missing.")
            return None

        try:
            # Cloudinary raw upload preserves exact PDF format and checksum
            upload_kwargs = {
                "folder": folder,
                "resource_type": "raw",
                "use_filename": True,
                "unique_filename": True,
            }
            if public_id:
                upload_kwargs["public_id"] = public_id

            logger.info("Uploading document to Cloudinary.")
            
            # Execute synchronous SDK call in thread
            result = await asyncio.to_thread(
                cloudinary.uploader.upload,
                file_path,
                **upload_kwargs
            )

            secure_url = result.get("secure_url")
            logger.info("Document uploaded to Cloudinary successfully.")
            return secure_url

        except Exception as exc:
            err_info = _sanitize_cloudinary_error(exc)
            _last_upload_error.set(err_info)
            logger.error(
                "Cloudinary upload failed. Falling back to local storage.",
                extra={"stage": "upload_cloudinary", **err_info},
            )
            return None

    async def upload_document(
        self,
        file_path: str,
        public_id: Optional[str] = None,
        folder: str = "contracts"
    ) -> Optional[dict]:
        """
        Uploads document and returns dict containing both 'secure_url' and 'public_id'.
        """
        _last_upload_error.set(None)
        if not self._ensure_configured():
            return None
        if not os.path.exists(file_path):
            _last_upload_error.set({
                "exception_class": "FileNotFoundError",
                "safe_error_message": "Source file is missing before Cloudinary upload.",
            })
            return None
        try:
            upload_kwargs = {
                "folder": folder,
                "resource_type": "raw",
                "use_filename": True,
                "unique_filename": True,
            }
            if public_id:
                upload_kwargs["public_id"] = public_id

            result = await asyncio.to_thread(
                cloudinary.uploader.upload,
                file_path,
                **upload_kwargs
            )
            secure_url = result.get("secure_url")
            if not secure_url:
                _last_upload_error.set({
                    "exception_class": "ValueError",
                    "safe_error_message": "Cloudinary response omitted secure_url.",
                })
                logger.error(
                    "Cloudinary document upload returned no secure_url.",
                    extra={"stage": "upload_cloudinary", "exception_class": "ValueError"},
                )
                return None
            return {
                "secure_url": secure_url,
                "public_id": result.get("public_id")
            }
        except Exception as exc:
            err_info = _sanitize_cloudinary_error(exc)
            _last_upload_error.set(err_info)
            logger.error(
                "Cloudinary document upload failed.",
                extra={"stage": "upload_cloudinary", **err_info},
            )
            return None

    async def delete_file(self, public_id: str, resource_type: str = "raw") -> bool:
        """
        Deletes a document from Cloudinary by its public_id.
        Runs asynchronously in a thread pool. Idempotent: returns True if deleted or already not found.
        """
        if not self._ensure_configured():
            logger.warning("Cloudinary not configured. Skipping remote deletion.")
            return True

        try:
            logger.info("Deleting document asset from Cloudinary.")
            result = await asyncio.to_thread(
                cloudinary.uploader.destroy,
                public_id,
                resource_type=resource_type,
                invalidate=True
            )
            status = result.get("result")
            if status in ("ok", "not found"):
                logger.info("Cloudinary delete completed: %s", status)
                return True
            else:
                logger.warning("Cloudinary destroy returned unexpected status: %s", status)
                return False
        except Exception as exc:
            logger.error(
                "Error deleting document from Cloudinary.",
                extra={"stage": "delete_cloudinary", **_sanitize_cloudinary_error(exc)},
            )
            return False

    async def download_file(self, file_url: str, destination_path: str) -> bool:
        """
        Downloads a document from Cloudinary to a local path (for parsing / local caching).
        """
        try:
            os.makedirs(os.path.dirname(destination_path), exist_ok=True)
            async with httpx.AsyncClient(timeout=60.0) as client:
                async with client.stream("GET", file_url) as resp:
                    if resp.status_code == 200:
                        with open(destination_path, "wb") as f:
                            async for chunk in resp.aiter_bytes(chunk_size=1024 * 1024):
                                f.write(chunk)
                        logger.info("Downloaded document from Cloudinary.")
                        return True
                    else:
                        logger.warning("Failed to download from Cloudinary (HTTP %s).", resp.status_code)
                        return False
        except Exception as exc:
            logger.error(
                "Error downloading document from Cloudinary.",
                extra={"stage": "download_cloudinary", **_sanitize_cloudinary_error(exc)},
            )
            return False

cloudinary_service = CloudinaryService()

