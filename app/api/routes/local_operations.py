"""Local business mutations. SharePoint is not consulted by these operations."""
import csv
import io
import uuid
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.entities import (
    CohortMemberships, Cohorts, DocumentLinks, Documents, DocumentVersions, Grants, People, Students,
)
from app.services.audit import record_audit

router = APIRouter(tags=["local operations"])


class StudentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    primary_email: str | None = Field(default=None, max_length=320)
    student_number: str | None = Field(default=None, min_length=1, max_length=100)
    cohort_id: uuid.UUID | None = None


class StudentUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)
    preferred_name: str | None = Field(default=None, max_length=100)
    primary_email: str | None = Field(default=None, max_length=320)
    placement_status: str | None = Field(default=None, max_length=60)


class GrantCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=250)
    external_identifier: str | None = Field(default=None, max_length=150)
    award_amount: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)
    restricted: bool = False
    status: Literal["proposed", "submitted", "awarded", "active", "closed", "declined"] = "proposed"


class GrantUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["proposed", "submitted", "awarded", "active", "closed", "declined"]
    expected_status: str = Field(min_length=1, max_length=50)


def _commit(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A record with that identifier already exists") from exc


def student_record(student: Students, person: People) -> dict:
    return {
        "id": student.id, "person_id": person.id, "student_number": student.student_number,
        "first_name": person.first_name, "last_name": person.last_name,
        "preferred_name": person.preferred_name, "primary_email": person.primary_email,
        "placement_status": student.placement_status,
    }


@router.post("/students", status_code=201)
def register_student(payload: StudentCreate, request: Request, db: Session = Depends(get_db)) -> dict:
    if payload.cohort_id:
        cohort = db.get(Cohorts, payload.cohort_id)
        if not cohort or cohort.deleted_at:
            raise HTTPException(404, "Cohort not found")
    try:
        person = People(first_name=payload.first_name, last_name=payload.last_name,
                        primary_email=payload.primary_email, external_identifiers={})
        db.add(person)
        db.flush()
        student = Students(person_id=person.id, student_number=payload.student_number)
        db.add(student)
        db.flush()
        if payload.cohort_id:
            db.add(CohortMemberships(student_id=student.id, cohort_id=payload.cohort_id))
        record_audit(db, actor="local-operator", action="student.register",
                     entity_type="student", entity_id=student.id,
                     request_id=request.state.request_id)
        _commit(db)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A record with that identifier already exists") from exc
    return student_record(student, person)


@router.patch("/students/{student_id}")
def update_student(student_id: uuid.UUID, payload: StudentUpdate, request: Request,
                   db: Session = Depends(get_db)) -> dict:
    student = db.scalar(select(Students).where(
        Students.id == student_id, Students.deleted_at.is_(None)).with_for_update())
    person = db.get(People, student.person_id) if student else None
    if not student or not person or person.deleted_at:
        raise HTTPException(404, "Student not found")
    changes = payload.model_dump(exclude_unset=True)
    if any(changes.get(key, "present") is None for key in ("first_name", "last_name")):
        raise HTTPException(422, "A student's first and last names cannot be null")
    for key, value in changes.items():
        setattr(student if key == "placement_status" else person, key, value)
    try:
        record_audit(db, actor="local-operator", action="student.update", entity_type="student",
                     entity_id=student.id, request_id=request.state.request_id,
                     metadata={"changed_fields": sorted(changes)})
        _commit(db)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "A record with that identifier already exists") from exc
    return student_record(student, person)


@router.post("/grants", status_code=201)
def create_grant(payload: GrantCreate, request: Request, db: Session = Depends(get_db)) -> dict:
    item = Grants(**payload.model_dump())
    db.add(item)
    try:
        db.flush()
        record_audit(db, actor="local-operator", action="grant.create", entity_type="grant",
                     entity_id=item.id, request_id=request.state.request_id)
        _commit(db)
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Grant identifier already exists") from exc
    return {"id": item.id, "name": item.name, "status": item.status}


@router.patch("/grants/{grant_id}")
def update_grant(grant_id: uuid.UUID, payload: GrantUpdate, request: Request,
                 db: Session = Depends(get_db)) -> dict:
    item = db.scalar(select(Grants).where(
        Grants.id == grant_id, Grants.deleted_at.is_(None)).with_for_update())
    if not item:
        raise HTTPException(404, "Grant not found")
    if item.status != payload.expected_status:
        raise HTTPException(409, "Grant status changed; reload before updating")
    before = item.status
    item.status = payload.status
    record_audit(db, actor="local-operator", action="grant.status", entity_type="grant",
                 entity_id=item.id, request_id=request.state.request_id,
                 before={"status": before}, after={"status": item.status})
    _commit(db)
    return {"id": item.id, "name": item.name, "status": item.status}


@router.get("/directory/search")
def search_records(q: str = Query(min_length=2, max_length=100),
                   limit: int = Query(default=50, ge=1, le=200),
                   db: Session = Depends(get_db)) -> dict:
    pattern = "%" + q.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"
    students = db.execute(select(Students, People).join(
        People, Students.person_id == People.id).where(
        Students.deleted_at.is_(None), People.deleted_at.is_(None),
        or_(People.first_name.ilike(pattern, escape="\\"),
            People.last_name.ilike(pattern, escape="\\"),
            People.primary_email.ilike(pattern, escape="\\"),
            Students.student_number.ilike(pattern, escape="\\"))).order_by(Students.id).limit(limit))
    grants = db.scalars(select(Grants).where(
        Grants.deleted_at.is_(None), Grants.name.ilike(pattern, escape="\\")
    ).order_by(Grants.id).limit(limit))
    return {"students": [student_record(s, p) for s, p in students],
            "grants": [{"id": g.id, "name": g.name, "status": g.status} for g in grants]}


def _cell(value: object) -> str:
    # CSV exports must not execute spreadsheet formulas from a submitted name.
    text = "" if value is None else str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else text


@router.get("/exports/students.csv")
def export_students(limit: int = Query(default=10000, ge=1, le=10000),
                    offset: int = Query(default=0, ge=0),
                    db: Session = Depends(get_db)) -> Response:
    rows = db.execute(select(Students, People).join(
        People, Students.person_id == People.id).where(
        Students.deleted_at.is_(None), People.deleted_at.is_(None)
    ).order_by(Students.id).offset(offset).limit(limit))
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["id", "student_number", "first_name", "last_name", "email", "placement_status"])
    for student, person in rows:
        writer.writerow([_cell(value) for value in (
            student.id, student.student_number, person.first_name,
            person.last_name, person.primary_email, student.placement_status)])
    return Response(stream.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="students.csv"',
                             "Cache-Control": "no-store"})


class AttachmentLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: uuid.UUID
    version_number: int = Field(default=1, ge=1)


def _attachment_owner(db: Session, owner_type: str, owner_id: uuid.UUID):
    item = db.get(Students if owner_type == "student" else Grants, owner_id)
    if not item or item.deleted_at:
        raise HTTPException(404, "Record not found")
    return item


def _attach(db: Session, owner_type: str, owner_id: uuid.UUID, payload: AttachmentLink) -> dict:
    _attachment_owner(db, owner_type, owner_id)
    document = db.get(Documents, payload.document_id)
    version = db.scalar(select(DocumentVersions).where(
        DocumentVersions.document_id == payload.document_id,
        DocumentVersions.version_number == payload.version_number))
    if not document or document.deleted_at or not version:
        raise HTTPException(404, "Document version not found")
    owner_field = DocumentLinks.student_id if owner_type == "student" else DocumentLinks.grant_id
    item = db.scalar(select(DocumentLinks).where(
        owner_field == owner_id, DocumentLinks.document_version_id == version.id))
    if not item:
        item = DocumentLinks(document_id=document.id, document_version_id=version.id,
                             **{owner_type + "_id": owner_id})
        db.add(item)
        try:
            db.flush()
            record_audit(db, actor="local-operator", action="document.link",
                         entity_type=owner_type, entity_id=owner_id,
                         metadata={"document_id": str(document.id), "version": payload.version_number})
            _commit(db)
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "Attachment link changed; reload before retrying") from exc
    return {"link_id": item.id, "document_id": document.id,
            "version_id": version.id, "version": version.version_number, "sha256": version.sha256}


def _attachments(db: Session, owner_type: str, owner_id: uuid.UUID) -> dict:
    _attachment_owner(db, owner_type, owner_id)
    owner_field = DocumentLinks.student_id if owner_type == "student" else DocumentLinks.grant_id
    rows = db.execute(select(DocumentLinks, DocumentVersions).join(
        DocumentVersions, DocumentLinks.document_version_id == DocumentVersions.id
    ).where(owner_field == owner_id))
    return {"items": [{"link_id": link.id, "document_id": link.document_id,
                       "version_id": version.id, "version": version.version_number,
                       "sha256": version.sha256,
                       "download_url": f"/api/v1/documents/{link.document_id}/content?version={version.version_number}"}
                      for link, version in rows]}


@router.post("/students/{student_id}/documents")
def attach_student_document(student_id: uuid.UUID, payload: AttachmentLink,
                            db: Session = Depends(get_db)) -> dict:
    return _attach(db, "student", student_id, payload)


@router.get("/students/{student_id}/documents")
def student_documents(student_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    return _attachments(db, "student", student_id)


@router.post("/grants/{grant_id}/documents")
def attach_grant_document(grant_id: uuid.UUID, payload: AttachmentLink,
                         db: Session = Depends(get_db)) -> dict:
    return _attach(db, "grant", grant_id, payload)


@router.get("/grants/{grant_id}/documents")
def grant_documents(grant_id: uuid.UUID, db: Session = Depends(get_db)) -> dict:
    return _attachments(db, "grant", grant_id)
