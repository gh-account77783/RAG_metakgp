"""Listing, adding and deleting documents. One set of rules for the API and the web page."""
from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Any

from .access import SHARED_OWNER, Access
from .errors import AuthorizationDeniedError, CollectionNotFoundError, DocumentNotFoundError, QueryCapacityError


def job_view(job: Any) -> dict[str, Any]:
    return {"job_id": job.job_id, "document_id": job.document_id,
            "operation": "delete" if job.operation == "delete_document" else "import",
            "status": job.status.value, "progress": job.progress, "error_code": job.error_code}


def document_view(document: Any, job: Any) -> dict[str, Any]:
    ready = document.active_version_id is not None
    failed = not ready and job is not None and job.status.value == "failed"
    return {"document_id": document.document_id, "collection_id": document.collection_id,
            "name": document.display_name, "media_type": document.media_type, "created_at": document.created_at,
            "version_id": document.active_version_id,
            "status": "ready" if ready else "failed" if failed else "processing",
            "error_code": job.error_code if failed else None}


class DocumentLibrary:
    def __init__(self, application: Any) -> None:
        self.application, self.metadata = application, application.metadata
        self._uploads = threading.BoundedSemaphore(1)  # Parsing is memory-hungry; one file at a time.

    @contextmanager
    def upload_slot(self):
        if not self._uploads.acquire(blocking=False):
            raise QueryCapacityError("Another upload is being read")
        try:
            yield
        finally:
            self._uploads.release()

    def find(self, document_id: str, access: Access):
        """A document outside the caller's collections looks exactly like a missing one."""
        document = self.metadata.document(document_id)
        if document is None or document.deleted_at is not None or not access.can_read(document.collection_id):
            raise DocumentNotFoundError("Document is unavailable")
        return document

    def view(self, document_id: str, access: Access) -> dict[str, Any]:
        document = self.find(document_id, access)
        return document_view(document, self.metadata.latest_jobs(document_id).get(document_id))

    def documents(self, access: Access, collection_id: str | None = None) -> list[dict[str, Any]]:
        latest = self.metadata.latest_jobs()
        return [document_view(item, latest.get(item.document_id)) for item in self.metadata.list_documents()
                if item.deleted_at is None and access.can_read(item.collection_id)
                and (collection_id is None or item.collection_id == collection_id)]

    def by_collection(self, access: Access) -> list[dict[str, Any]]:
        """Visible collections, the shared ones first, each with its documents."""
        shared = self.metadata.collection_ids(SHARED_OWNER)
        documents = self.documents(access)
        groups = [{"collection_id": item["collection_id"], "name": item["name"],
                   "shared": item["collection_id"] in shared,
                   "documents": [doc for doc in documents if doc["collection_id"] == item["collection_id"]]}
                  for item in self.metadata.visible_collections(access.readable)]
        return sorted(groups, key=lambda item: not item["shared"])

    def check_target(self, collection_id: str, access: Access) -> str:
        if not access.can_read(collection_id) or not self.metadata.collection_exists(collection_id):
            raise CollectionNotFoundError("Collection is unavailable")
        if not access.can_write(collection_id):
            raise AuthorizationDeniedError("This account cannot add documents")
        return collection_id

    def check_removable(self, document_id: str, access: Access) -> None:
        if not access.can_write(self.find(document_id, access).collection_id):
            raise AuthorizationDeniedError("This account cannot delete documents")

    def add(self, content: bytes, filename: str, collection_id: str) -> dict[str, Any]:
        submission = self.application.ingestion.prepare_upload(content, filename, collection_id=collection_id)
        document = self.metadata.document(submission.document.document_id) or submission.document
        return {"document": document_view(document, submission.job), "job": job_view(submission.job),
                "warnings": list(submission.warnings)}

    def remove(self, document_id: str) -> dict[str, Any]:
        return job_view(self.application.ingestion.prepare_delete(document_id).job)
