"""Boot the verified Week 2 recovery set in isolated, temporary Docker volumes."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
import uuid

# Supports direct execution or git show piped into the pilot's Python.
sys.path.insert(0, str(Path.cwd() / "scripts"))
from start_week2_pilot import READBACK


def validate_archive(path):
    required = {"var/lib/postgresql/data/PG_VERSION", "var/lib/postgresql/data/global/pg_control",
                "data/.minio.sys/format.json"}
    seen = set()
    with tarfile.open(path, "r:") as archive:
        for entry in archive:
            name = PurePosixPath(entry.name)
            if (name.is_absolute() or ".." in name.parts or not (entry.isfile() or entry.isdir())
                    or not any(name.is_relative_to(prefix) for prefix in ("var/lib/postgresql/data", "data"))):
                raise ValueError("Unexpected archive member; stopped before extraction")
            if entry.isfile():
                seen.add(str(name))
                if str(name) == "var/lib/postgresql/data/PG_VERSION" and archive.extractfile(entry).read().strip() != b"16":
                    raise ValueError("Expected PostgreSQL 16")
    if required - seen:
        raise ValueError("Required database or MinIO recovery files missing")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("drill", type=Path)
    root = p.parse_args().drill.resolve(strict=True)
    archive = root / "volumes/pilot-volumes.tar"
    validate_archive(archive)
    config = root / "config"
    cfg = json.loads((config / "credentials.json").read_text())
    proofs = [json.loads(f.read_text()) for f in config.glob("week2-*.json")]
    verified = [v for v in proofs if v.get("after_restart", {}).get("status") == "verified_after_restart"]
    if not verified:
        raise ValueError("No restored post-restart evidence")
    proof = max(verified, key=lambda v: v["verified_at"])
    run = "aari-recovery-" + uuid.uuid4().hex
    docker = ["docker", "--host", "npipe:////./pipe/dockerDesktopLinuxEngine"]

    def cmd(*args, **kw):
        return subprocess.run(docker + list(args), check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", **kw).stdout.strip()

    if cmd("info", "--format", "{{.OSType}}") != "linux":
        raise RuntimeError("Expected the Docker Desktop Linux engine")
    images = {k: cmd("inspect", "--format", "{{.Image}}", "aari-week2-pilot-" + k + "-1")
              for k in ("postgres", "minio", "api")}
    network = cmd("network", "create", "--internal", run)
    vols, containers = [], []
    try:
        for suffix in ("pg", "objects"):
            vol = run + "-" + suffix
            cmd("volume", "create", "--label", "org.aari.recovery=" + run, vol)
            meta = json.loads(cmd("volume", "inspect", vol))[0]
            if (meta.get("Labels") or {}).get("org.aari.recovery") != run:
                raise ValueError("Unexpected volume owner")
            vols.append(vol)
        cmd("run", "--rm", "--network", "none", "-v", vols[0] + ":/var/lib/postgresql/data",
            "-v", vols[1] + ":/data", "--mount", "type=bind,src=" + str(archive) + ",dst=/backup.tar,readonly",
            "--entrypoint", "tar", images["postgres"], "-xpf", "/backup.tar", "-C", "/")

        def start(service, options, env, entrypoint, args):
            name = run + "-" + service
            flags = [flag for key in env for flag in ("-e", key)]
            cid = cmd("run", "-d", "--name", name, "--network", network,
                      "--network-alias", service, *options, *flags, "--entrypoint", entrypoint,
                      images[service], *args, env={**os.environ, **env})
            containers.append(cid)
            return cid

        # Execute postgres directly as the image user; there is no initdb fallback.
        start("postgres", ["--user", "postgres", "-v", vols[0] + ":/var/lib/postgresql/data"],
              {}, "postgres", ["-D", "/var/lib/postgresql/data"])
        start("minio", ["-v", vols[1] + ":/data"], {"MINIO_ROOT_USER":"aari_minio_admin",
              "MINIO_ROOT_PASSWORD":cfg["MINIO_ROOT_PASSWORD"]}, "minio", ["server", "/data"])
        api = start("api", [], {"API_TOKEN":cfg["API_TOKEN"], "MINIO_ENDPOINT":"minio:9000",
                    "MINIO_ACCESS_KEY":"aari_app", "MINIO_SECRET_KEY":cfg["MINIO_APP_PASSWORD"],
                    "DATABASE_URL":"postgresql+psycopg://aari_app:" + cfg["POSTGRES_APP_PASSWORD"] + "@postgres/aari"},
                    "uvicorn", ["app.main:app","--host","127.0.0.1","--port","8000"])
        cmd("exec", api, "python", "-c", """import httpx,time
for attempt in range(90):
    try:
        if httpx.get('http://minio:9000/minio/health/ready', timeout=2, trust_env=False).is_success: break
    except httpx.HTTPError: pass
    time.sleep(1)
else: raise RuntimeError('Restored MinIO did not become ready')""")
        summary = json.loads(cmd("exec", "-i", api, "python", "-c", READBACK,
                                 input=json.dumps(proof), timeout=240))
        summary.update(status="recovery_drill_passed", source_workflow=proof["workflow_run_id"])
        (root / (run + ".json")).write_text(json.dumps(summary, indent=2))
        print(json.dumps(summary, indent=2))
    finally:
        # Remove only resources created for this drill, including restored private data.
        for cid in reversed(containers):
            cmd("rm", "-f", cid)
        for volume in vols:
            cmd("volume", "rm", volume)
        cmd("network", "rm", network)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as err:
        print("Recovery command failed:", err.stderr.strip(), file=sys.stderr)
        sys.exit(1)
