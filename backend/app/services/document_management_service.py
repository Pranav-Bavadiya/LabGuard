from __future__ import annotations

import io
import logging
import os
import time
from typing import Optional

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from ..repositories.document_repository import DocumentRepository
from ..storage.docx_parser import (
    DocumentParser,
    FileParseError,
    UnsupportedFileTypeError,
    CorruptedFileError,
    EmptyFileError,
    get_parser,
)

logger = logging.getLogger(__name__)


class DocumentManagementService:
    """Document upload, retrieval, and management service."""

    def __init__(self) -> None:
        self.doc_repo = DocumentRepository()
        self.parser = get_parser()

    @staticmethod
    def _get_gridfs_bucket() -> AsyncIOMotorGridFSBucket:
        from ..db.mongodb import get_database

        return AsyncIOMotorGridFSBucket(get_database(), bucket_name="documents")

    async def upload_document(
        self,
        filename: str,
        content_type: str,
        file_content: bytes,
        owner_id: Optional[str] = None,
    ) -> dict:
        """Upload and store a document.

        Supports: PDF, DOCX, DOC, TXT

        Args:
            filename: Original filename with extension
            content_type: MIME type of the file
            file_content: Raw file bytes
            owner_id: Optional ID of the document owner

        Returns:
            Document metadata dict with id, filename, content_type, size_bytes, file_id

        Raises:
            ValueError: If file cannot be parsed or is unsupported
        """
        if not file_content:
            logger.warning("upload_document: empty content | filename=%r owner_id=%s", filename, owner_id)
            raise ValueError("File content is empty")

        size_bytes = len(file_content)
        safe_filename = os.path.basename(filename)
        if safe_filename != filename:
            logger.warning("Filename contained path components; sanitised %r -> %r", filename, safe_filename)
        logger.debug(
            "upload_document | filename=%r content_type=%s size_bytes=%d owner_id=%s",
            safe_filename, content_type, size_bytes, owner_id,
        )
        _t0 = time.perf_counter()

        bucket = self._get_gridfs_bucket()
        try:
            file_id = await bucket.upload_from_stream(
                safe_filename,
                io.BytesIO(file_content),
                metadata={
                    "filename": safe_filename,
                    "content_type": content_type,
                    "owner_id": owner_id,
                },
            )
            logger.info(
                "Stored document %s in GridFS (file_id=%s) in %.0f ms",
                safe_filename, file_id, (time.perf_counter() - _t0) * 1000,
            )
        except Exception as e:
            logger.exception("Failed to store document bytes for %s", safe_filename)
            raise ValueError(f"Failed to store file: {str(e)}") from e

        # Save metadata to database
        doc_metadata = await self.doc_repo.create_document(
            filename=safe_filename,
            content_type=content_type,
            size_bytes=size_bytes,
            owner_id=owner_id,
            file_id=str(file_id),
            storage_path=None,
        )

        logger.info(
            "Document uploaded: %s (id=%s, size=%d bytes, file_id=%s)",
            safe_filename,
            doc_metadata["id"],
            size_bytes,
            file_id,
        )

        return doc_metadata

    async def get_document(self, document_id: str) -> Optional[dict]:
        """Get document metadata."""
        logger.debug("get_document | document_id=%s", document_id)
        return await self.doc_repo.get_document_by_id(document_id)

    async def get_document_content(self, document_id: str) -> Optional[str]:
        """Load a document from GridFS and extract text on demand."""
        metadata = await self.get_document(document_id)
        if not metadata:
            logger.warning("get_document_content: metadata not found | document_id=%s", document_id)
            return None

        file_bytes = await self.get_document_binary_content(document_id)
        if not file_bytes:
            logger.warning("get_document_content: no binary content | document_id=%s", document_id)
            return None

        try:
            _t0 = time.perf_counter()
            text = self.parser.parse(file_bytes, metadata.get("filename", "document"))
            logger.debug(
                "Parsed document | document_id=%s filename=%r bytes=%d chars=%d in %.0f ms",
                document_id, metadata.get("filename"), len(file_bytes), len(text or ""),
                (time.perf_counter() - _t0) * 1000,
            )
            return text
        except (
            UnsupportedFileTypeError,
            CorruptedFileError,
            EmptyFileError,
            FileParseError,
        ) as e:
            logger.error(
                "Failed to extract text for document %s (%s): %s",
                document_id, type(e).__name__, e,
            )
            raise

    async def get_document_binary_content(self, document_id: str) -> Optional[bytes]:
        """Get original document bytes from GridFS for download."""
        metadata = await self.get_document(document_id)
        if not metadata:
            logger.warning("get_document_binary_content: metadata not found | document_id=%s", document_id)
            return None

        file_id = metadata.get("file_id")
        if file_id:
            try:
                bucket = self._get_gridfs_bucket()
                grid_out = await bucket.open_download_stream(ObjectId(str(file_id)))
                data = await grid_out.read()
                logger.debug("Read from GridFS | document_id=%s file_id=%s bytes=%d", document_id, file_id, len(data))
                return data
            except Exception as e:
                logger.warning(
                    "Failed to read document %s from GridFS: %s", document_id, e,
                    exc_info=True,
                )

        storage_path = metadata.get("storage_path")
        if storage_path and os.path.exists(storage_path):
            logger.info("Falling back to local storage_path for document_id=%s path=%s", document_id, storage_path)
            with open(storage_path, "rb") as f:
                return f.read()

        logger.error("Document content unavailable in GridFS and on disk | document_id=%s", document_id)
        return None

    async def delete_document(self, document_id: str) -> bool:
        """Delete a document."""
        metadata = await self.get_document(document_id)
        if not metadata:
            logger.warning("delete_document: no metadata | document_id=%s", document_id)
        if metadata:
            file_id = metadata.get("file_id")
            if file_id:
                try:
                    bucket = self._get_gridfs_bucket()
                    await bucket.delete(ObjectId(str(file_id)))
                    logger.debug("Deleted GridFS file | document_id=%s file_id=%s", document_id, file_id)
                except Exception as e:
                    logger.warning(
                        "Failed to delete GridFS file for document %s: %s",
                        document_id,
                        e,
                    )

            storage_path = metadata.get("storage_path")
            if storage_path and os.path.exists(storage_path):
                os.remove(storage_path)
                logger.debug("Removed local file %s", storage_path)
        # Remove from database
        deleted = await self.doc_repo.delete_document(document_id)
        logger.info("Document deleted | document_id=%s deleted=%s", document_id, deleted)
        return deleted

    async def list_user_documents(self, owner_id: str) -> list[dict]:
        """List all documents uploaded by a user."""
        return await self.doc_repo.list_user_documents(owner_id)
