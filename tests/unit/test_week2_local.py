"""Packet-integrity failures must be detected before any database/object writes."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.week2_migration import KEYS, SOURCES, sha256, stage_week2, verify_staging


def packet(directory: Path) -> dict:
    directory.mkdir()
    content = {}
    for index, source in enumerate(SOURCES):
        raw = f"%PDF-1.4\nsynthetic source {index}\n%%EOF".encode()
        content[source.raw_key] = raw
        if source.normalized_key:
            content[source.normalized_key] = json.dumps(
                {"source_sha256": sha256(raw), "synthetic": True, "report_index": index}
            ).encode()
    entries = []
    for key, value in content.items():
        path = directory / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        entries.append({"key": key, "relative_path": key, "sha256": sha256(value),
                        "size": len(value), "etag": '"synthetic-source-etag"', "version_id": None})
    manifest = {"schema_version": 1, "account_url": "https://synthetic.blob.core.windows.net",
                "container": "artifacts", "files": entries}
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return manifest


def test_packet_checks_all_seven_independent_byte_hashes(tmp_path):
    packet(tmp_path / "packet")
    manifest, content = verify_staging(tmp_path / "packet")
    assert len(content) == 7
    assert len(manifest["files"]) == 7
    assert sum(source.status == "superseded" for source in SOURCES) == 1


def test_tampered_pdf_is_rejected_before_database_use(tmp_path):
    from app.core.config import Settings
    from app.services.week2_migration import import_week2

    root = tmp_path / "packet"
    packet(root)
    (root / SOURCES[0].raw_key).write_bytes(b"%PDF-corrupted")
    database, store = MagicMock(), MagicMock()
    with pytest.raises(ValueError, match="checksum"):
        import_week2(root, database, store, Settings(_env_file=None))
    database.execute.assert_not_called()
    store.put.assert_not_called()


def test_normalized_json_cannot_be_associated_with_wrong_pdf(tmp_path):
    root = tmp_path / "packet"
    manifest = packet(root)
    key = SOURCES[0].normalized_key
    replacement = json.dumps({"source_sha256": "0" * 64}).encode()
    (root / key).write_bytes(replacement)
    entry = next(item for item in manifest["files"] if item["key"] == key)
    entry.update(sha256=sha256(replacement), size=len(replacement))
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="matching PDF"):
        verify_staging(root)


def test_missing_original_and_path_replacement_are_rejected(tmp_path):
    root = tmp_path / "packet"
    manifest = packet(root)
    manifest["files"][0]["relative_path"] = "../unrelated"
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="path"):
        verify_staging(root)
    manifest["files"].pop()
    (root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="four Week 2"):
        verify_staging(root)


def test_azure_json_metadata_is_not_mistaken_for_json_file_checksum(tmp_path):
    root = tmp_path / "original"
    packet(root)
    _, content = verify_staging(root)
    container = MagicMock(container_name="artifacts")
    objects = {}
    for source in SOURCES:
        for key in (source.raw_key, source.normalized_key):
            if not key:
                continue
            blob = MagicMock()
            blob.get_blob_properties.return_value = SimpleNamespace(
                etag='"fixed-etag"', version_id="source-version", size=len(content[key]),
                metadata={"sha256": sha256(content[source.raw_key])})
            blob.download_blob.return_value.chunks.return_value = [content[key]]
            objects[key] = blob
    container.get_blob_client.side_effect = objects.__getitem__
    staged = stage_week2(container, tmp_path / "download",
                         "https://synthetic.blob.core.windows.net")
    assert len(staged["files"]) == len(KEYS) == 7
    verify_staging(tmp_path / "download")
    for blob in objects.values():
        assert blob.download_blob.call_args.kwargs["etag"] == '"fixed-etag"'
        assert blob.download_blob.call_args.kwargs["validate_content"] is True
        blob.upload_blob.assert_not_called()
        blob.delete_blob.assert_not_called()
