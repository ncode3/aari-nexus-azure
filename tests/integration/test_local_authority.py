"""Runs only on an explicitly disposable PostgreSQL/MinIO CI stack."""
import hashlib
import json
import os
import socket
import uuid

import httpx
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.entities import ReportPackages
from app.services.object_store import MinioObjectStore
from app.services.week2_migration import SOURCES, import_week2, sha256

pytestmark = pytest.mark.skipif(os.getenv("RUN_INTEGRATION") != "1",
                               reason="requires disposable Compose services")


@pytest.fixture
def client():
    with httpx.Client(base_url=os.environ["API_INTERNAL_URL"], timeout=20, trust_env=False,
                      headers={"Authorization": "Bearer " + os.environ["API_TOKEN"]}) as connection:
        yield connection


def test_runtime_has_no_external_network_route():
    if os.getenv("AARI_OFFLINE_TEST") != "1":
        pytest.skip("offline network override not selected")
    with pytest.raises(OSError):
        with socket.create_connection(("1.1.1.1", 443), timeout=2):
            pass


def test_authentication_blocks_reads_and_writes(client):
    with httpx.Client(base_url=os.environ["API_INTERNAL_URL"], timeout=10, trust_env=False) as guest:
        assert guest.get("/health").status_code == 200
        assert guest.get("/api/v1/students").status_code == 401
        assert guest.post("/api/v1/students", json={}).status_code == 401
    assert client.get("/api/v1/students", headers={"Origin": "https://unrelated.invalid"}).status_code == 403


def test_registration_edit_search_export_grant_and_original_file_work_offline(client):
    marker = "PILOT-" + uuid.uuid4().hex
    created = client.post("/api/v1/students", json={
        "first_name": "Synthetic", "last_name": marker, "student_number": marker})
    assert created.status_code == 201, created.text
    student_id = created.json()["id"]
    updated = client.patch("/api/v1/students/" + student_id, json={"placement_status": "training"})
    assert updated.status_code == 200, updated.text
    search = client.get("/api/v1/directory/search", params={"q": marker})
    assert search.status_code == 200
    assert any(item["id"] == student_id for item in search.json()["students"])
    assert marker in client.get("/api/v1/exports/students.csv").text
    grant = client.post("/api/v1/grants", json={"name": marker, "status": "proposed"})
    assert grant.status_code == 201, grant.text
    grant_id = grant.json()["id"]
    assert client.patch("/api/v1/grants/" + grant_id, json={
        "expected_status": "proposed", "status": "submitted"}).status_code == 200
    assert client.patch("/api/v1/grants/" + grant_id, json={
        "expected_status": "proposed", "status": "awarded"}).status_code == 409
    data = ("type,id\nsynthetic," + marker + "\n").encode()
    uploaded = client.post("/api/v1/documents", files={"file": ("synthetic.csv", data, "text/csv")},
                           data={"source_system": "pilot-test", "source_identifier": marker})
    assert uploaded.status_code == 201, uploaded.text
    original = client.get("/api/v1/documents/" + uploaded.json()["document_id"] + "/content")
    assert original.status_code == 200
    assert original.content == data
    linked = client.post("/api/v1/students/" + student_id + "/documents",
                         json={"document_id": uploaded.json()["document_id"]})
    assert linked.status_code == 200, linked.text
    links = client.get("/api/v1/students/" + student_id + "/documents").json()["items"]
    assert links[0]["sha256"] == hashlib.sha256(data).hexdigest()


def test_week2_packet_import_replay_versions_and_all_seven_readbacks(tmp_path, client):
    root = tmp_path / "packet"
    root.mkdir()
    entries = []
    content = {}
    for index, source in enumerate(SOURCES):
        raw = f"%PDF-1.4\nSynthetic migration fixture {index}\n%%EOF".encode()
        content[source.raw_key] = raw
        if source.normalized_key:
            content[source.normalized_key] = json.dumps({
                "source_sha256": sha256(raw), "synthetic_fixture": True,
                "weekly_records": [{"fixture": index, "days": 5}]
            }).encode()
    for key, value in content.items():
        path = root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        entries.append({"key": key, "relative_path": key, "sha256": sha256(value),
                        "size": len(value), "etag": '"synthetic-ci-etag"'})
    manifest = {"schema_version": 1, "account_url": "https://syntheticci.blob.core.windows.net",
                "container": "artifacts", "files": entries}
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    store = MinioObjectStore()
    runtime_engine = create_engine(os.environ["RUNTIME_TEST_DATABASE_URL"])
    with Session(runtime_engine) as session:
        first = import_week2(root, session, store, get_settings())
        count = session.scalar(select(func.count()).select_from(ReportPackages))
        replay = import_week2(root, session, store, get_settings())
        assert session.scalar(select(func.count()).select_from(ReportPackages)) == count
    runtime_engine.dispose()
    assert first["verified_files"] == 7
    assert first["report_ids"] == replay["report_ids"]
    for file in first["files"]:
        original = client.get("/api/v1/documents/" + file["document_id"] + "/content")
        assert original.status_code == 200, original.text
        assert hashlib.sha256(original.content).hexdigest() == file["source_sha256"]
    versions = client.get("/api/v1/reports", params={"status": "all", "week_number": 2}).json()["items"]
    current = [item for item in versions if item["logical_key"] == "scholars/week-02/individual" and item["status"] == "current"]
    old = [item for item in versions if item["logical_key"] == "scholars/week-02/individual" and item["status"] == "superseded"]
    assert len(current) == len(old) == 1
    assert current[0]["version"] == 2
    assert current[0]["supersedes_id"] == old[0]["id"]
    record = client.get("/api/v1/reports/" + current[0]["id"]).json()
    assert record["record"]["weekly_records"][0]["days"] == 5
    assert client.get("/api/v1/reports/" + old[0]["id"]).json()["record"] is None


def test_conflicting_student_email_is_not_silently_overwritten(client):
    suffix = uuid.uuid4().hex
    email = "synthetic-" + suffix + "@example.invalid"
    one = client.post("/api/v1/students", json={
        "first_name": "Synthetic", "last_name": "Email owner", "primary_email": email})
    two = client.post("/api/v1/students", json={
        "first_name": "Synthetic", "last_name": "Other email"})
    assert one.status_code == two.status_code == 201
    denied = client.patch("/api/v1/students/" + two.json()["id"], json={"primary_email": email})
    assert denied.status_code == 409
    assert client.get("/api/v1/students/" + one.json()["id"]).status_code == 200


def test_restore_guard_refuses_the_populated_test_database():
    import subprocess
    import sys

    environment = {**os.environ, "AARI_RESTORE_TO_EMPTY": "1"}
    result = subprocess.run([sys.executable, "scripts/assert_empty_restore.py"],
                            env=environment, capture_output=True, text=True)
    assert result.returncode != 0
    assert "PostgreSQL target is not empty" in result.stderr


def test_directory_search_treats_punctuation_as_literal(client):
    marker = uuid.uuid4().hex
    names = [f"O'Brien_{marker}%A", f"O'BrienX{marker}ZA"]
    for name in names:
        result = client.post("/api/v1/students", json={"first_name": "Synthetic", "last_name": name})
        assert result.status_code == 201
    result = client.get("/api/v1/directory/search", params={"q": names[0]})
    assert result.status_code == 200
    assert [row["last_name"] for row in result.json()["students"]] == [names[0]]
