import os
import asyncio
import logging
from typing import Optional
import cloudinary
import cloudinary.uploader
import httpx
from app.core.config import settings

logger = logging.getLogger(__name__)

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

        except Exception:
            logger.error("Cloudinary upload failed. Falling back to local storage.")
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
        if not self._ensure_configured():
            return None
        if not os.path.exists(file_path):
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
            return {
                "secure_url": result.get("secure_url"),
                "public_id": result.get("public_id")
            }
        except Exception as exc:
            logger.error(
                "Cloudinary document upload failed.",
                extra={"stage": "upload_cloudinary", "exception_class": type(exc).__name__},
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
        except Exception:
            logger.error("Error deleting document from Cloudinary.")
            return False

    async def download_file(self, file_url: str, destination_path: str) -> bool:
        """
        Downloads a document from Cloudinary to a local path (for parsing / local caching).
        """
        try:
            os.makedirs(os.path.dirname(destination_path), exist_ok=True)
            async with httpx.AsyncClient(timeout=60.0) as client:
                resp = await client.get(file_url)
                if resp.status_code == 200:
                    with open(destination_path, "wb") as f:
                        f.write(resp.content)
                    logger.info("Downloaded document from Cloudinary.")
                    return True
                else:
                    logger.warning("Failed to download from Cloudinary (HTTP %s).", resp.status_code)
                    return False
        except Exception:
            logger.error("Error downloading document from Cloudinary.")
            return False

cloudinary_service = CloudinaryService()

