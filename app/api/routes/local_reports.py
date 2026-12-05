"""Read imported report records and their original bytes from AARI's storage."""
import hashlib
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.entities import Documents, DocumentVersions, ReportPackages
from app.services.object_store import MinioObjectStore

router = APIRouter(tags=["local reports"])


@router.get("/reports")
def reports(status: Literal["current", "superseded", "all"] = "current",
            week_number: int = Query(default=2, ge=1, le=53),
            limit: int = Query(default=100, ge=1, le=200),
            offset: int = Query(default=0, ge=0), db: Session = Depends(get_db)) -> dict:
    statement = select(ReportPackages).where(ReportPackages.week_number == week_number)
    if status != "all":
        statement = statement.where(ReportPackages.status == status)
    items = db.scalars(statement.order_by(ReportPackages.logical_key, ReportPackages.version_number)
                       .offset(offset).limit(limit))
    return {"items": [{"id": r.id, "logical_key": r.logical_key, "status": r.status,
                      "version": r.version_number, "source_document_id": r.source_document_id,
                      "normalized_document_id": r.normalized_document_id,
                      "supersedes_id": r.supersedes_id} for r in items],
            "offset": offset, "limit": limit}


@router.get("/reports/{report_id}")
def report(report_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    item = db.get(ReportPackages, report_id)
    if not item:
        raise HTTPException(404, "Report not found")
    source = db.get(Documents, item.source_document_id)
    normalized = db.get(Documents, item.normalized_document_id) if item.normalized_document_id else None
    return {"id": item.id, "logical_key": item.logical_key, "week_number": item.week_number,
            "status": item.status, "version": item.version_number,
            "supersedes_id": item.supersedes_id, "source_document_id": source.id,
            "source_sha256": source.sha256,
            "download_url": f"/api/v1/documents/{source.id}/content",
            "normalized_document_id": normalized.id if normalized else None,
            "normalized_sha256": normalized.sha256 if normalized else None,
            "record": item.normalized_data}


@router.get("/documents/{document_id}/content")
def download_document(document_id: uuid.UUID, version: int | None = Query(default=None, ge=1),
                      db: Session = Depends(get_db)) -> Response:
    document = db.get(Documents, document_id)
    if not document or document.deleted_at:
        raise HTTPException(404, "Document not found")
    selected = db.scalar(select(DocumentVersions).where(
        DocumentVersions.document_id == document.id,
        DocumentVersions.version_number == (version or document.current_version)))
    if not selected:
        raise HTTPException(404, "Document version not found")
    store = MinioObjectStore()
    content = store.get(document.minio_bucket, selected.minio_object_key)
    if len(content) != selected.file_size or hashlib.sha256(content).hexdigest() != selected.sha256:
        raise HTTPException(503, "Stored document failed integrity verification")
    return Response(content, media_type=document.content_type,
                    headers={"Content-Disposition": "attachment",
                             "X-Content-SHA256": selected.sha256, "Cache-Control": "no-store",
                             "X-Content-Type-Options": "nosniff"})
