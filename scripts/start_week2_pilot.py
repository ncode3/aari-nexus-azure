"""Provision an isolated Docker Desktop pilot and verify a real Week 2 packet after restart."""
import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

PROJECT = "aari-week2-pilot"
VOLUMES = {"AARI_POSTGRES_VOLUME": "aari_week2_pilot_pg", "AARI_MINIO_VOLUME": "aari_week2_pilot_objects"}
SECRETS = ("POSTGRES_ADMIN_PASSWORD", "POSTGRES_APP_PASSWORD", "POSTGRES_READONLY_PASSWORD",
           "MINIO_ROOT_PASSWORD", "MINIO_APP_PASSWORD", "API_TOKEN")
LABEL = "org.aari.week2.installation"


def execute(args, *, capture=False, **kwargs):
    return subprocess.run(args, check=True, text=True, encoding="utf-8", errors="replace",
                          stdout=subprocess.PIPE if capture else None, **kwargs).stdout


def install_config(path, volumes, containers):
    if path.exists():
        config = json.loads(path.read_text(encoding="ascii"))
        if any(not config.get(k) for k in (*SECRETS, "installation")):
            raise ValueError("Incomplete pilot credentials. Recover the saved configuration.")
        return config
    if set(VOLUMES.values()).intersection(volumes) or containers:
        raise ValueError("Pilot storage or containers already exist without their saved credentials.")
    config = {k: secrets.token_hex(16) for k in SECRETS}
    config["installation"] = secrets.token_hex(16)
    with path.open("x", encoding="ascii") as f:
        json.dump(config, f)
    return config


def build_context(repo, home):
    # A ZIP created by Git can honor the Windows checkout newline settings.
    # Use a fresh build directory to avoid reusing an earlier CRLF image context.
    base = execute(["git", "-C", str(repo), "rev-parse", "HEAD"], capture=True).strip()
    dest = home / ("platform-lf-" + base[:12])
    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            archive = Path(tmp) / "source.zip"
            execute(["git", "-C", str(repo), "-c", "core.autocrlf=false", "-c", "core.eol=lf", "archive", "--format=zip", "-o", str(archive), base])
            extracted = Path(tmp) / "source"
            with zipfile.ZipFile(archive) as z:
                z.extractall(extracted)
            for script in extracted.rglob("*.sh"):
                raw = script.read_bytes()
                if b"\r\n" in raw:
                    script.write_bytes(raw.replace(b"\r\n", b"\n"))
            extracted.rename(dest)
    return dest


READBACK = """
import hashlib, json, os, sys
import httpx
from scripts.verify_local_pilot import ready
proof = json.load(sys.stdin)
with httpx.Client(base_url="http://127.0.0.1:8000", timeout=30, trust_env=False,
                  headers={"Authorization":"Bearer " + os.environ["API_TOKEN"]}) as client:
    ready(client)
    def get(route):
        result = client.get("/api/v1/" + route)
        result.raise_for_status()
        return result
    source = {}
    for f in proof["files"]:
        content = get("documents/" + f["document_id"] + "/content?version=1").content
        if hashlib.sha256(content).hexdigest() != f["source_sha256"]:
            raise RuntimeError("Document checksum changed after restart")
        source[f["document_id"]] = content
    records = [get("reports/" + i).json() for i in proof["report_ids"]]
    normalized = 0
    for row in records:
        if row["week_number"] != 2 or row["source_document_id"] not in source:
            raise RuntimeError("PostgreSQL source link mismatch")
        if row["normalized_document_id"]:
            if row["record"] != json.loads(source[row["normalized_document_id"]]):
                raise RuntimeError("PostgreSQL normalized record mismatch")
            normalized += 1
    if (len(source), len(records), normalized) != (7, 4, 3):
        raise RuntimeError("Week 2 counts differed after restart")
print(json.dumps({"status":"verified_after_restart", "verified_files":7,
                  "report_versions":4,"normalized_records":3}))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--staging", type=Path, required=True)
    args = parser.parse_args()
    stage = args.staging.resolve(strict=True)
    repo = Path(__file__).resolve().parents[1]
    print("Verifying staged originals...", flush=True)
    execute([sys.executable, str(repo / "scripts/migrate_week2_local.py"), "verify", "--staging", str(stage)])
    # Use an explicit local named pipe, independent of active remote contexts.
    for pipe in ("dockerDesktopLinuxEngine", "docker_engine"):
        docker = ["docker", "--host", "npipe:////./pipe/" + pipe]
        try:
            if execute(docker + ["info", "--format", "{{.OSType}}"], capture=True,
                       stderr=subprocess.DEVNULL).strip() == "linux":
                break
        except subprocess.CalledProcessError:
            continue
    else:
        raise RuntimeError("Start Docker Desktop with its Linux engine and retry.")
    home = Path(os.environ["LOCALAPPDATA"]) / "AARI/Nexus/business-pilot"
    home.mkdir(parents=True, exist_ok=True)
    volumes = execute(docker + ["volume", "ls", "-q"], capture=True).splitlines()
    containers = execute(docker + ["ps", "-aq", "--filter", f"label=com.docker.compose.project={PROJECT}"], capture=True).strip()
    cfg = install_config(home / "credentials.json", volumes, containers)
    storage_ready = home / "volumes-initialized"
    if storage_ready.exists() and not set(VOLUMES.values()).issubset(volumes):
        raise RuntimeError("A previously initialized pilot volume is missing from this engine. Recover it before continuing.")
    for volume in VOLUMES.values():
        if volume not in volumes:
            execute(docker + ["volume", "create", "--label", LABEL + "=" + cfg["installation"], volume])
        metadata = json.loads(execute(docker + ["volume", "inspect", volume], capture=True))[0]
        if (metadata.get("Labels") or {}).get(LABEL) != cfg["installation"]:
            raise RuntimeError("Existing volume belongs to a different installation: " + volume)
    if not storage_ready.exists():
        storage_ready.touch(exist_ok=True)
    context = build_context(repo, home)
    compose = docker + ["compose", "-p", PROJECT, "-f", "docker-compose.yml",
                        "-f", "compose.pilot-storage.yml", "-f", "compose.pilot-offline.yml"]
    env = {k:v for k,v in os.environ.items() if not k.startswith(("POSTGRES_", "MINIO_", "API_", "COMPOSE_"))}
    env.update({k:cfg[k] for k in SECRETS})
    # Existing installs retain all database-owner and object-store credentials.
    runtime_key = home / "runtime-password"
    try:
        with runtime_key.open("x", encoding="ascii") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    runtime_secret = runtime_key.read_text(encoding="ascii").strip()
    if len(runtime_secret) != 64 or any(c not in "0123456789abcdef" for c in runtime_secret):
        raise ValueError("Recover the pilot runtime password before starting services")
    env["AARI_RUNTIME_PASSWORD"] = runtime_secret
    env.update(VOLUMES)

    def call(*args, **kwargs):
        return execute(compose + list(args), cwd=context, env=env, **kwargs)

    print("Building the images and starting local services. The first build may take several minutes.", flush=True)
    call("build", "api", "minio", "minio-init")
    call("up", "-d", "--wait", "postgres")
    # PostgreSQL skips initdb on existing storage, including after a partial first boot.
    # The repository bootstrap only creates missing roles/extension and reapplies grants.
    bootstrap = (context / "docker/postgres/init/001-users.sh").read_bytes()
    subprocess.run(compose + ["exec", "-T", "postgres", "bash", "-s"], input=bootstrap,
                   check=True, cwd=context, env=env)
    try:
        call("up", "-d", "--wait", "postgres", "minio", "minio-init", "api")
    except subprocess.CalledProcessError:
        tail = call("logs", "--no-color", "--no-log-prefix", "--tail", "40", "api", capture=True)
        for value in (runtime_secret, *(cfg[key] for key in SECRETS)):
            tail = tail.replace(value, "[redacted]")
        print("API startup log:", tail, sep="\n", file=sys.stderr)
        raise
    print("Importing from the read-only staging folder...", flush=True)
    result = call("run", "--rm", "--no-deps", "-T", "--volume", str(stage) + ":/week2:ro",
                  "--entrypoint", "python", "api", "scripts/migrate_week2_local.py",
                  "import", "--staging", "/week2", capture=True)
    proof = json.loads(result)
    if proof["status"] != "verified" or [proof[k] for k in ("verified_files", "report_versions", "normalized_records")] != [7,4,3]:
        raise RuntimeError("Import returned unexpected counts")
    evidence = home / ("week2-" + proof["workflow_run_id"] + ".json")
    evidence.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print("Restarting the pilot and checking all seven originals and PostgreSQL records...", flush=True)
    call("restart", "postgres", "minio", "api")
    summary = json.loads(call("exec", "-T", "api", "python", "-c", READBACK, input=result, capture=True))
    proof["after_restart"] = summary
    proof["verified_at"] = datetime.now(timezone.utc).isoformat()
    evidence.write_text(json.dumps(proof, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print("Private evidence:", evidence)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        print("A pilot command failed. See the error above; retry with the same command after fixing it.", file=sys.stderr)
        sys.exit(error.returncode or 1)
