"""Read Azure originals once; import verified bytes into AARI-owned storage.

No Azure upload/delete operation is used. Importing an existing staging directory
does not instantiate an Azure credential or contact Azure.
"""
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.models.entities import Documents, DocumentVersions, ReportPackages, WorkflowRuns
from app.services.audit import record_audit
from app.services.object_store import ObjectStore

SCHOLARS = "student-progress/david_mykel_taylor_scholars/2026/week-02/"
DATA_CENTER = "student-progress/summer-2026-data-center/2026/week-02/"


@dataclass(frozen=True)
class ReportSource:
    logical_key: str
    raw_key: str
    normalized_key: str | None
    version: int = 1
    status: str = "current"


SOURCES = (
    ReportSource("scholars/week-02/cohort", "raw/20_internal/" + SCHOLARS + "cohort-progress-report.pdf",
                 "processed/" + SCHOLARS + "cohort-progress-report.json"),
    ReportSource("scholars/week-02/individual",
                 "raw/20_internal/" + SCHOLARS + "source-versions/rasheed-jeheeb-progress-log-superseded-4-days.pdf",
                 None, 1, "superseded"),
    ReportSource("scholars/week-02/individual",
                 "raw/20_internal/" + SCHOLARS + "individual/rasheed-jeheeb-progress-log.pdf",
                 "processed/" + SCHOLARS + "individual/rasheed-jeheeb-progress-log.json", 2),
    ReportSource("data-center/week-02/report", "raw/20_internal/" + DATA_CENTER + "progress-report-2.pdf",
                 "processed/" + DATA_CENTER + "progress-report-2.json"),
)
KEYS = tuple(key for source in SOURCES for key in (source.raw_key, source.normalized_key) if key)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def validate_account_url(account_url: str) -> str:
    url = urlsplit(account_url)
    if (url.scheme != "https" or not url.hostname or
        not url.hostname.endswith(".blob.core.windows.net") or
        url.username or url.password or url.port or url.query or url.fragment or
        url.path not in ("", "/")):
        raise ValueError("Supply an HTTPS Azure Blob account URL without a SAS, credentials, or path")
    return account_url.rstrip("/")


def stage_week2(container, destination: Path, account_url: str) -> dict:
    """Download exactly seven source objects, pinning each read to its source ETag."""
    from azure.core import MatchConditions

    account_url = validate_account_url(account_url)
    destination = destination.resolve()
    destination.mkdir(parents=True, exist_ok=False)
    entries = []
    for key in KEYS:
        blob = container.get_blob_client(key)
        properties = blob.get_blob_properties()
        relative = Path(*key.split("/"))
        path = destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        # If a source changes during the read, fail rather than claim a coherent copy.
        stream = blob.download_blob(etag=properties.etag,
                                    match_condition=MatchConditions.IfNotModified,
                                    validate_content=True)
        with path.open("xb") as output:
            for chunk in stream.chunks():
                digest.update(chunk)
                output.write(chunk)
        source_hash = digest.hexdigest()
        if path.stat().st_size != properties.size:
            raise ValueError("Downloaded size differs from the source blob: " + key)
        if sha256(path.read_bytes()) != source_hash:
            raise ValueError("Downloaded file failed read-back verification: " + key)
        # Historical JSON sha256 metadata points to its source PDF, not the JSON bytes.
        metadata = dict(properties.metadata or {})
        if key.endswith(".pdf") and metadata.get("sha256") != source_hash:
            raise ValueError("PDF does not match its recorded source checksum: " + key)
        entries.append({
            "key": key, "relative_path": key, "sha256": source_hash,
            "size": path.stat().st_size, "etag": properties.etag,
            "version_id": getattr(properties, "version_id", None),
            "source_pdf_sha256": metadata.get("sha256"),
        })
    manifest = {"schema_version": 1, "account_url": account_url,
                "container": container.container_name,
                "captured_at": datetime.now(UTC).isoformat(), "files": entries}
    with (destination / "manifest.json").open("x", encoding="utf-8") as output:
        json.dump(manifest, output, indent=2)
    return manifest


def verify_staging(directory: Path) -> tuple[dict, dict[str, bytes]]:
    directory = directory.resolve()
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise ValueError("Unsupported staging manifest")
    validate_account_url(manifest["account_url"])
    entries = manifest.get("files", [])
    if len(entries) != 7 or {item["key"] for item in entries} != set(KEYS):
        raise ValueError("Manifest must reconcile all four Week 2 PDFs and three JSON originals")
    contents = {}
    for item in entries:
        key = item["key"]
        if item.get("relative_path") != key:
            raise ValueError("Unexpected staging path")
        path = directory.joinpath(*key.split("/")).resolve()
        if not path.is_relative_to(directory):
            raise ValueError("Staging file escapes the recovery directory")
        content = path.read_bytes()
        if len(content) != item["size"] or sha256(content) != item["sha256"]:
            raise ValueError("Staged source checksum mismatch: " + key)
        if key.endswith(".pdf") and not content.startswith(b"%PDF-"):
            raise ValueError("PDF signature missing: " + key)
        contents[key] = content
    for source in SOURCES:
        if source.normalized_key:
            normalized = json.loads(contents[source.normalized_key])
            if (not isinstance(normalized, dict) or
                normalized.get("source_sha256") != sha256(contents[source.raw_key])):
                raise ValueError("Normalized report does not reference the matching PDF")
    return manifest, contents


def import_week2(directory: Path, db: Session, store: ObjectStore,
                 settings: Settings) -> dict:
    """One PostgreSQL transaction; retain any uncommitted objects for reconciliation."""
    manifest, contents = verify_staging(directory)
    entries = {item["key"]: item for item in manifest["files"]}
    base_id = manifest["account_url"] + "/" + manifest["container"] + "/"
    proof = []
    documents = {}
    # Serialize replays of this fixed packet, without creating a second database.
    db.execute(text("SELECT pg_advisory_xact_lock(20261205, 2)"))
    run = WorkflowRuns(workflow_type="week2_local_migration", status="running",
                       import_batch_id=str(uuid.uuid4()), started_at=datetime.now(UTC),
                       records_discovered=7, metadata_json={"source": base_id})
    db.add(run)
    db.flush()
    try:
        for key in KEYS:
            content = contents[key]
            checksum = sha256(content)
            document = db.scalar(select(Documents).where(Documents.sha256 == checksum))
            if document:
                if document.deleted_at or document.classification == "public":
                    raise ValueError("Existing document requires an explicit privacy/retention review")
                bucket, object_key = document.minio_bucket, document.minio_object_key
                stored = store.get(bucket, object_key)
            else:
                bucket = settings.minio_documents_bucket
                object_key = "migration/azure/" + checksum + "/" + key
                mime = "application/pdf" if key.endswith(".pdf") else "application/json"
                if not store.exists(bucket, object_key):
                    store.put(bucket, object_key, content, mime)
                stored = store.get(bucket, object_key)
                document = Documents(
                    original_filename=key.rsplit("/", 1)[-1], content_type=mime,
                    sha256=checksum, file_size=len(content), minio_bucket=bucket,
                    minio_object_key=object_key, source_system="azure_blob",
                    source_url=base_id + key, classification="internal",
                    processing_status="stored", current_version=1,
                    retention_category="program_record",
                    metadata_json={"source_key": key, "source_etag": entries[key]["etag"],
                                   "source_version_id": entries[key].get("version_id"),
                                   "public_access": False, "index_allowed": False},
                )
                db.add(document)
                db.flush()
                db.add(DocumentVersions(document_id=document.id, version_number=1,
                                        sha256=checksum, file_size=len(content),
                                        minio_object_key=object_key,
                                        metadata_json={"source_identifier": base_id + key}))
            if len(stored) != len(content) or sha256(stored) != checksum:
                raise ValueError("Local MinIO read-back checksum mismatch: " + key)
            documents[key] = document
            proof.append({"source_key": key, "source_sha256": entries[key]["sha256"],
                          "local_sha256": sha256(stored), "document_id": str(document.id),
                          "object_key": object_key, "etag": entries[key]["etag"],
                          "source_version_id": entries[key].get("version_id")})
        report_ids = []
        previous_individual = None
        for source in SOURCES:
            raw = documents[source.raw_key]
            normalized = documents.get(source.normalized_key)
            source_id = base_id + source.raw_key
            item = db.scalar(select(ReportPackages).where(
                ReportPackages.source_identifier == source_id))
            normalized_data = json.loads(contents[source.normalized_key]) if source.normalized_key else None
            if item:
                if (item.source_document_id != raw.id or
                    item.normalized_document_id != (normalized.id if normalized else None) or
                    item.normalized_data != normalized_data or item.status != source.status or
                    item.version_number != source.version or item.logical_key != source.logical_key or
                    item.week_number != 2 or
                    item.supersedes_id != (previous_individual.id if source.version == 2 and previous_individual else None)):
                    raise ValueError("Previously imported source changed; reconcile before replacing it")
            else:
                item = ReportPackages(
                    logical_key=source.logical_key, week_number=2, version_number=source.version,
                    status=source.status, source_identifier=source_id, source_document_id=raw.id,
                    normalized_document_id=normalized.id if normalized else None,
                    normalized_data=normalized_data,
                    supersedes_id=previous_individual.id if source.version == 2 and previous_individual else None)
                db.add(item)
                db.flush()
            if source.status == "superseded":
                previous_individual = item
            report_ids.append(str(item.id))
        run.status = "completed"
        run.records_processed = 7
        run.completed_at = datetime.now(UTC)
        record_audit(db, actor="aari-migration", action="week2.reconcile",
                     entity_type="workflow_run", entity_id=run.id,
                     metadata={"verified_files": 7, "report_versions": 4,
                               "normalized_records": 3})
        db.commit()
    except Exception:
        db.rollback()
        # Do not delete original/staged/cloud files or objects after a partial attempt.
        raise
    return {"status": "verified", "files": proof, "verified_files": 7,
            "report_versions": 4, "normalized_records": 3,
            "report_ids": report_ids, "workflow_run_id": str(run.id)}
