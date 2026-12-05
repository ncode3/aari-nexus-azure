#!/bin/sh
set -eu
: "${AARI_RUNTIME_PASSWORD:?Separate runtime password required}"
# Migrate as the existing schema owner to preserve ownership on pilot upgrades.
alembic upgrade head
./scripts/create_readonly_user.sh
admin_url=$(printf '%s' "$DATABASE_ADMIN_URL" | sed 's|postgresql+psycopg://|postgresql://|')
psql -X -v ON_ERROR_STOP=1 "$admin_url" <<'SQL'
BEGIN;
SELECT pg_advisory_xact_lock(20261205, 3);
\getenv runtime_password AARI_RUNTIME_PASSWORD
SELECT NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'aari_runtime') AS new_role \gset
\if :new_role
CREATE ROLE aari_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD :'runtime_password';
COMMENT ON ROLE aari_runtime IS 'AARI pilot restricted API login';
\endif
DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT FROM pg_roles r WHERE r.rolname = 'aari_runtime'
        AND shobj_description(r.oid, 'pg_authid') = 'AARI pilot restricted API login'
        AND r.rolcanlogin AND NOT (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls)
        AND NOT EXISTS (SELECT FROM pg_auth_members m WHERE m.member = r.oid)
    ) THEN
        RAISE EXCEPTION 'Existing aari_runtime role has unexpected ownership, attributes or memberships';
    END IF;
END
$check$;
GRANT USAGE ON SCHEMA public TO aari_runtime;
GRANT SELECT ON people, students, cohorts, cohort_memberships, grants, documents, document_versions,
    document_chunks, document_links, report_packages, workflow_runs, ingestion_events,
    student_progress, cohort_metrics, financial_summary TO aari_runtime;
GRANT INSERT ON people, students, cohort_memberships, grants, documents, document_versions,
    document_chunks, document_links, report_packages, workflow_runs, ingestion_events, audit_events TO aari_runtime;
GRANT UPDATE (metadata, updated_at) ON documents TO aari_runtime;
GRANT UPDATE ON people, students, grants, workflow_runs TO aari_runtime;
-- SQLAlchemy uses RETURNING for server-generated audit fields.
GRANT SELECT (id, occurred_at) ON audit_events TO aari_runtime;
COMMIT;
SQL
