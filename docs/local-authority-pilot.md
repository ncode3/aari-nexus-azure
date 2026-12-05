# AARI local authority pilot

This is pilot implementation, not proof of installation on the Windows PC,
real-data migration, staff cutover, a permanent AARI server or recovery.

## Protect existing storage first

Run from the platform checkout, not System32:

    .\scripts\inventory_aari_host.ps1

The report stays under private-evidence/ and is excluded from Git and image
builds. It queries services/listeners, WSL, Docker/Podman connections, stopped
containers, volume names, known Week 2 PDFs and backup candidates. It starts
nothing. Engine queries cover the selected connections only: an inaccessible
engine or an unexamined VM means storage is UNKNOWN. Inspect other contexts and
offline VM disks before concluding an earlier installation is absent.

Do not reset Podman, prune volumes, delete VHDX files or use compose down
--volumes. Reuse existing credentials with existing volumes. Do not generate new
passwords for a populated PostgreSQL volume. Keep the verified Nexus operator
SQLite file at its existing path; this code never opens or replaces it.

Store administrator credentials, API_TOKEN and disk recovery keys in an
AARI-controlled vault/escrow. A token or .env on one person's PC is not proof of
organizational custody. Keep loopback bindings during the pilot. The permanent
always-on server still needs staff identity/roles, TLS, host encryption and an
AARI-owned second recovery destination. None is provisioned by this branch.

## Start only selected, inventoried storage

Set AARI_POSTGRES_VOLUME and AARI_MINIO_VOLUME in the private .env to verified
existing volume names. compose.pilot-storage.yml marks both external: missing
volumes fail rather than being silently replaced. For a genuinely new host,
provision named storage deliberately only after the inventory gate passes.
The Windows helper reuses the pilot's saved owner credentials and generates a
separate database password in the private business-pilot directory. Include
runtime-password in AARI's credential recovery procedure. Manual Compose
deployments must set AARI_RUNTIME_PASSWORD to a separate random URL-safe
value before startup. The db-setup job migrates as the existing schema owner,
then grants explicitly listed operations to aari_runtime. The serving API
uses that restricted login and the MinIO application account. Startup of an
existing database preserves its table owners and existing data.

Use actual existing passwords; configure a random API_TOKEN of at least 32
characters. Never print or commit it.

    docker compose -f docker-compose.yml -f compose.pilot-storage.yml up -d --build --wait

All /api/v1 requests now require Authorization: Bearer <API_TOKEN>. Blank/short
tokens fail closed. The API adds business tables/migrations without touching
the Nexus SQLite memory. A successful /health response is not a read/write test.

## Stage and import Week 2

Use the already-authorized Azure identity to READ the seven originals. Install
the platform's legacy extra for the Azure SDK. Stage outside the checkout in
an access-controlled AARI folder; the destination must not exist:

    python scripts/migrate_week2_local.py download --account-url https://staarinexusdeveus001.blob.core.windows.net --container artifacts --staging C:\AARI-Private\week2-source
    python scripts/migrate_week2_local.py verify --staging C:\AARI-Private\week2-source

Each source read is pinned to its ETag. The manifest records ETag, source version
ID when available, byte count and a SHA-256 computed from the downloaded bytes.
PDFs must match their original recorded hash. Historical JSON metadata.sha256
is the PDF hash: it is NOT a checksum of JSON bytes. The downloader independently
hashes the JSON, and the verifier matches its internal source_sha256 to its PDF.

Import using the host Python environment configured with existing local database
and MinIO credentials. Import/verify do not construct any Azure credential:

    python scripts/migrate_week2_local.py import --staging C:\AARI-Private\week2-source --proof C:\AARI-Private\week2-proof.json

Before writes, all seven staging hashes and three JSON-to-PDF relationships must
pass. The importer stores/read-backs every original in MinIO and commits complete
normalized JSON and all packet references together in PostgreSQL. Replays retain
the same IDs. Changed existing sources are refused. Partial failures may leave
unreferenced MinIO objects: preserve and reconcile them, never delete originals.

The individual progress log has a superseded four-day version and a current
five-day version, joined by supersedes_id. The superseded PDF intentionally has
no normalized JSON. Never discard it or count both versions as current.

Authenticated local queries:

- GET /api/v1/reports?week_number=2: current reports.
- GET /api/v1/reports?week_number=2&status=all: all four source versions.
- GET /api/v1/reports/{id}: complete normalized record and original document ID.
- GET /api/v1/documents/{id}/content?version=1: original bytes, hash-checked first.

Acceptance requires seven verified file hashes, four report versions and three
normalized records. Neither filenames nor an HTTP success alone prove migration.

## Prove a new workflow and persistence without Azure

Build images and finish source staging before blocking runtime egress. The
offline override isolates container networking, not the Windows network.
Stop the stack without deleting volumes, then apply the override:

    docker compose -f docker-compose.yml -f compose.pilot-storage.yml down
    docker compose -f docker-compose.yml -f compose.pilot-storage.yml -f compose.pilot-offline.yml up -d --wait
    docker compose exec -T api python scripts/verify_local_pilot.py create --evidence /tmp/aari-pilot-proof.json
    docker compose restart postgres minio api
    docker compose exec -T api python scripts/verify_local_pilot.py verify --evidence /tmp/aari-pilot-proof.json

The selected external volumes are retained. The probe registers a clearly named
synthetic student, uploads an original file, links its exact version and
checksum to the student, and retrieves the SAME IDs/bytes after restart.
Copy its private evidence out before replacing/removing the API container.

Local operations include student registration/update, grant creation/status
changes with stale-status rejection, directory search, student CSV export and
student/grant document-version links. These operations never call SharePoint,
Graph or Azure. The pilot uses one operator token; per-staff access is a server
rollout gate. This is API implementation, not a deployed replacement staff UI.

## Reconcile every source and cut over daily operations

Copy source-reconciliation-template.csv into private evidence. Inventory Azure
SQL/Blob, SharePoint, Forms, Drive, Jotform and local files, including source IDs,
versions, attachments, permissions and inaccessible items. Blank counts mean
unknown, never zero. Record each local destination and compare counts/hashes.

The existing SharePoint-based Cohort Desk and Nexus operator are NOT silently
switched by this branch. Their actual interfaces and integrations need separate
acceptance against this local API. Online forms still require stable submission
IDs, durable retries, attachment capture, a failure queue and missed-submission
reconciliation. Those account-specific adapters and the Power Apps cutover are
not implemented by these pilot endpoints. Do not declare business-wide local
authority until every source and replacement workflow reconciles.

## Recovery remains a separate acceptance gate

Quiesce ALL writers before a coordinated PostgreSQL dump and both MinIO bucket
mirrors. Record table counts and every object hash in one recovery set, then
copy it to a second AARI-controlled location with credentials AARI holds.

The inherited backup script does not establish a coordinated snapshot on its
own. This branch makes the legacy restore refuse nonempty PostgreSQL/MinIO
targets and removes destructive --clean/--overwrite behavior. Restoration
requires AARI_RESTORE_TO_EMPTY=1 and a separately verified empty recovery host;
it must not target the only good database. Full backup-set integrity,
clean-machine restore, permission checks, matching counts and application
read/write proof remain required. Keep cloud copies through that acceptance.

## Evidence limits

The disposable GitHub workflow uses synthetic files only. It tests packet
tampering, seven-file transfer, replay identity, version provenance, authenticated
local writes/search/export/retrieval, blocked external networking and service
restart persistence. CI does not prove the PC, real Week 2 migration, permanent
server, account inventories, staff cutover or second-location recovery.

## MinIO distribution dependency

The inherited dl.min.io client download returned HTTP 410 during CI. Both upstream
community repositories are archived. These Dockerfiles rebuild the foundation's
same MinIO/mc releases from their verified immutable source commits and retain
the license files. This repairs the build dependency; it is not a maintenance or
security-support commitment. Review ongoing maintenance before permanent-server
acceptance. No existing object-storage files are converted by this change.
