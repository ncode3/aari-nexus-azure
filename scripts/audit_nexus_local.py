"""Read-only inventory of the documented Windows Nexus installation. Python 3.11+."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

SCHOLARS = "david_mykel_taylor_scholars/2026/week-02/"
DATA_CENTER = "summer-2026-data-center/2026/week-02/"
ROUTES = [
    ("cohort-progress-report.pdf", SCHOLARS + "cohort-progress-report", True),
    ("rasheed-jeheeb-progress-log (1).pdf", SCHOLARS + "individual/rasheed-jeheeb-progress-log", True),
    ("rasheed-jeheeb-progress-log.pdf", SCHOLARS + "source-versions/rasheed-jeheeb-progress-log-superseded-4-days", False),
    ("Progress Report 2.pdf", DATA_CENTER + "progress-report-2", True),
]
PROJECT = "aari-data-platform"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sqlite_inventory(path):
    if not path.is_file():
        return {"path": str(path), "status": "missing at this path"}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = db.execute("SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'")
        counts = {}
        for (name,) in tables:
            ident = '"' + name.replace('"', '""') + '"'
            counts[name] = db.execute("SELECT count(*) FROM " + ident).fetchone()[0]
        return {"path": str(path), "table_rows": counts, "quick_check": db.execute("PRAGMA quick_check").fetchone()[0]}


def inspect_mirror(mirror, wanted):
    matches = {}
    for bucket in ("aari-documents", "aari-rejected"):
        directory = mirror / bucket
        if not directory.is_dir():
            continue
        found = {}
        for key, expected in wanted.items():
            path = directory / key
            if not path.is_file():
                continue
            try:
                content_hash = sha256(path)
                source_hash = content_hash
                if key.endswith(".json"):
                    if path.stat().st_size > 8 * 1024 * 1024:
                        raise ValueError("oversized JSON")
                    source_hash = json.loads(path.read_bytes())["source_sha256"]
                found[key] = {"object_sha256": content_hash, "source_matches_download":
                              source_hash == expected if expected else None}
            except (OSError, ValueError, TypeError, KeyError):
                found[key] = {"status": "unverified"}
        matches[bucket] = {"week2_objects": found, "expected_keys_absent": sorted(set(wanted) - set(found))}
    return matches


def backup_inventory(root, repo, wanted):
    roots = [root, repo / "backups", repo / "data"]
    latest = {}
    errors = []
    for base in roots:
        if not base.is_dir():
            continue
        for directory, _, names in os.walk(base, onerror=lambda e: errors.append(str(e.filename))):
            for name in names:
                path = Path(directory) / name
                try:
                    if name == "postgresql.dump":
                        kind = "business"
                        mirror = path.parent / "minio"
                        with path.open("rb") as f:
                            details = {"custom_dump_header": f.read(5) == b"PGDMP",
                                       "bucket_directories": [n for n in ("aari-documents", "aari-rejected") if (mirror / n).is_dir()]}
                    elif name.lower().endswith(".zip"):
                        with zipfile.ZipFile(path) as z:
                            members = z.namelist()
                            if "manifest.json" not in members or not any(n.split("/")[-1] == "nexus_memory.sqlite3" for n in members):
                                continue
                        kind, details = "memory", {"recognized_archive": True}
                    else:
                        continue
                    ts = path.stat().st_mtime
                    if kind not in latest or ts > latest[kind][0]:
                        latest[kind] = ts, {"path": str(path), "modified_utc": datetime.fromtimestamp(ts, timezone.utc).isoformat(), **details}
                except (OSError, zipfile.BadZipFile):
                    errors.append(str(path))
    if "business" in latest:
        entry = latest["business"][1]
        entry["mirror_inventory"] = inspect_mirror(Path(entry["path"]).parent / "minio", wanted)
    return {"searched": [str(r) for r in roots], "latest_candidates_by_file_mtime": {k: v[1] for k, v in latest.items()}, "unreadable": errors}


def run(args, stdin=None):
    result = subprocess.run(args, input=stdin, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=90, check=False)
    if result.returncode:
        raise RuntimeError("Command failed (exit %s)" % result.returncode)
    return result.stdout.strip()


def local_engine(name):
    if not shutil.which(name):
        raise RuntimeError("CLI unavailable")
    if name == "docker":
        # Explicit Windows named pipe cannot select a remote Docker context.
        pipes = ("dockerDesktopLinuxEngine", "docker_engine")
        for pipe in pipes:
            cmd = [name, "--host", "npipe:////./pipe/" + pipe]
            try:
                run(cmd + ["version", "--format", "{{.Server.Version}}"])
                return cmd
            except RuntimeError:
                continue
        raise RuntimeError("No responding local Docker Desktop pipe")
    connections = json.loads(run([name, "system", "connection", "list", "--format", "json"]))
    for item in connections:
        if item.get("Default") and urlparse(item.get("URI", "")).hostname in {"127.0.0.1", "::1", "localhost"}:
            return [name, "--connection", item["Name"]]
    raise RuntimeError("No default loopback Podman machine")


SQL = r"""
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '15s';
SELECT format('SELECT json_build_object(''table'', %L, ''rows'', count(*)) FROM %I.%I',
              schemaname || '.' || tablename, schemaname, tablename)
FROM pg_catalog.pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema')
AND schemaname NOT LIKE 'pg_toast%' AND schemaname NOT LIKE 'pg_temp%'
ORDER BY schemaname, tablename
\gexec
ROLLBACK;
"""
PG_COMMAND = 'exec psql -X -qAt -v ON_ERROR_STOP=1 -h /var/run/postgresql -U "$POSTGRES_USER" -d aari'

# Runs inside the existing API container using its installed MinIO client.
MINIO_PROBE = """
import hashlib, json, os, sys
from minio import Minio
wanted = json.load(sys.stdin)
client = Minio("minio:9000", access_key=os.environ["MINIO_ACCESS_KEY"],
               secret_key=os.environ["MINIO_SECRET_KEY"], secure=False)
out = {}
for setting, fallback in (("MINIO_DOCUMENTS_BUCKET","aari-documents"),("MINIO_REJECTED_BUCKET","aari-rejected")):
    bucket = os.getenv(setting, fallback)
    seen = {}
    count = 0
    try:
        for item in client.list_objects(bucket, recursive=True):
            count += 1
            key = item.object_name
            if key not in wanted: continue
            obj = client.get_object(bucket,key)
            try:
                if key.endswith(".json"):
                    raw = obj.read(8*1024*1024 + 1)
                    if len(raw) > 8*1024*1024: raise ValueError("oversized JSON")
                    digest = hashlib.sha256(raw).hexdigest()
                    source = json.loads(raw).get("source_sha256")
                else:
                    h = hashlib.sha256()
                    for chunk in obj.stream(65536): h.update(chunk)
                    digest = source = h.hexdigest()
                seen[key] = {"object_sha256":digest, "source_matches_download":
                             source == wanted[key] if wanted[key] else None}
            finally:
                obj.close()
                obj.release_conn()
        out[bucket] = {"object_count":count,"week2_objects":seen,
                       "expected_keys_absent":sorted(set(wanted) - set(seen))}
    except Exception as exc:
        out[bucket] = {"status":"inventory incomplete","error_type":type(exc).__name__,
                       "objects_seen":count,"week2_objects":seen}
print(json.dumps(out))
"""


def checked(fn, *args):
    try:
        return fn(*args)
    except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        return {"status": "unverified", "reason": str(exc) if isinstance(exc, (OSError, RuntimeError, sqlite3.Error)) else type(exc).__name__}


def container_inventory(engine_name, wanted):
    cmd = local_engine(engine_name)
    label = "label=com.docker.compose.project=" + PROJECT
    ids = run(cmd + ["ps", "-aq", "--filter", label]).split()
    volumes = run(cmd + ["volume", "ls", "-q", "--filter", label]).splitlines()
    out = {"project": PROJECT, "volumes": volumes, "containers": [], "postgres": "no running project postgres found",
           "minio": "no running project API client found"}
    for cid in ids:
        info = json.loads(run(cmd + ["inspect", cid]))[0]
        service = (info["Config"].get("Labels") or {}).get("com.docker.compose.service")
        if service not in {"postgres", "minio", "api"}:
            continue
        running = info["State"]["Running"]
        out["containers"].append({"service": service, "running": running, "data_mounts": [
            {"volume": m.get("Name"), "engine_path": m.get("Source"), "destination": m["Destination"]}
            for m in info.get("Mounts", []) if m["Destination"] in {"/data", "/var/lib/postgresql/data"}]})
        if running and service == "postgres":
            def counts():
                rows = run(cmd + ["exec", "-i", cid, "sh", "-c", PG_COMMAND], SQL)
                return {"database": "aari", "table_counts": [json.loads(line) for line in rows.splitlines()]}
            out["postgres"] = checked(counts)
        if running and service == "api":
            def inventory():
                raw = run(cmd + ["exec", "-i", cid, "python", "-B", "-c", MINIO_PROBE], json.dumps(wanted))
                return json.loads(raw)
            out["minio"] = checked(inventory)
    return out


def main():
    home = Path.home()
    root = Path(os.environ.get("LOCALAPPDATA", home / "AppData/Local")) / "AARI/Nexus"
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-root", type=Path, default=root)
    p.add_argument("--repo", type=Path, default=home / "Projects/aari-nexus-azure")
    p.add_argument("--downloads", type=Path, default=home / "Downloads")
    p.add_argument("--sqlite", type=Path, help="Override the documented SQLite path")
    args = p.parse_args()
    wanted, files = {}, {}
    for filename, suffix, normalized in ROUTES:
        path = args.downloads / filename
        digest = checked(sha256, path) if path.is_file() else None
        files[filename] = digest if digest is not None else "missing at this path"
        source = digest if isinstance(digest, str) else None
        wanted["raw/20_internal/student-progress/" + suffix + ".pdf"] = source
        if normalized:
            wanted["processed/student-progress/" + suffix + ".json"] = source
    database = args.sqlite or args.state_root / "state/nexus_memory.sqlite3"
    report = {"sqlite": checked(sqlite_inventory, database), "downloads_sha256": files,
              "backups": checked(backup_inventory, args.state_root, args.repo, wanted)}
    for engine in ("docker", "podman"):
        report[engine] = checked(container_inventory, engine, wanted)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
