"""Create a synthetic local record, then verify it again after a service restart.

Run inside the API container. This script uses loopback HTTP and local storage;
it never authenticates to Azure. Evidence must stay private and out of Git.
"""
import argparse
import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import httpx


def ready(client: httpx.Client) -> None:
    for _ in range(60):
        try:
            if client.get("/ready").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise RuntimeError("Local API did not become ready")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["create", "verify"])
    parser.add_argument("--evidence", type=Path, required=True)
    args = parser.parse_args()
    token = os.environ.get("API_TOKEN", "")
    if len(token) < 32:
        parser.error("Configure API_TOKEN; never pass credentials as command arguments")
    with httpx.Client(base_url="http://127.0.0.1:8000",
                      headers={"Authorization": "Bearer " + token},
                      timeout=20, trust_env=False) as client:
        ready(client)
        if args.action == "create":
            if args.evidence.exists():
                parser.error("Refusing to overwrite existing pilot evidence")
            identifier = "PILOT-" + uuid.uuid4().hex
            student = client.post("/api/v1/students", json={
                "first_name": "Synthetic", "last_name": "Pilot validation",
                "student_number": identifier})
            student.raise_for_status()
            content = ("kind,identifier\nsynthetic-pilot," + identifier + "\n").encode()
            upload = client.post("/api/v1/documents", files={
                "file": ("pilot-validation.csv", content, "text/csv")},
                data={"source_system": "local_pilot", "source_identifier": identifier})
            upload.raise_for_status()
            linked = client.post("/api/v1/students/" + student.json()["id"] + "/documents",
                                 json={"document_id": upload.json()["document_id"]})
            linked.raise_for_status()
            proof = {"student_id": student.json()["id"], "student_number": identifier,
                     "document_id": upload.json()["document_id"],
                     "sha256": hashlib.sha256(content).hexdigest()}
            with args.evidence.open("x", encoding="utf-8") as output:
                json.dump(proof, output, indent=2)
            os.chmod(args.evidence, 0o600)
        else:
            proof = json.loads(args.evidence.read_text(encoding="utf-8"))
        student = client.get("/api/v1/students/" + proof["student_id"])
        student.raise_for_status()
        if student.json()["student_number"] != proof["student_number"]:
            raise RuntimeError("The stored student identifier changed")
        links = client.get("/api/v1/students/" + proof["student_id"] + "/documents")
        links.raise_for_status()
        if not any(item["document_id"] == proof["document_id"] for item in links.json()["items"]):
            raise RuntimeError("The student-to-document link was not retained")
        original = client.get("/api/v1/documents/" + proof["document_id"] + "/content")
        original.raise_for_status()
        if hashlib.sha256(original.content).hexdigest() != proof["sha256"]:
            raise RuntimeError("The stored original failed checksum verification")
        export = client.get("/api/v1/exports/students.csv")
        export.raise_for_status()
        if proof["student_id"] not in export.text:
            raise RuntimeError("The created student is missing from the bounded export")
        print(json.dumps({"status": "verified", "action": args.action,
                          "student_id": proof["student_id"], "document_sha256": proof["sha256"]}))


if __name__ == "__main__":
    main()
