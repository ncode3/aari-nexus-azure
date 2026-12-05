"""Read-only assertions executed inside the disposable stack's serving API container."""
import os

from sqlalchemy import text

from app.db.session import engine

for name in ("DATABASE_ADMIN_URL", "MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD", "READONLY_DATABASE_URL"):
    if name in os.environ:
        raise RuntimeError(f"Unexpected runtime credential: {name}")

with engine.connect() as db:
    expected = {
        "SELECT current_user = 'aari_runtime'": True,
        "SELECT has_schema_privilege(current_user, 'public', 'CREATE')": False,
        "SELECT has_database_privilege(current_user, current_database(), 'CREATE')": False,
        "SELECT rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication "
        "FROM pg_roles WHERE rolname = current_user": False,
        "SELECT EXISTS (SELECT FROM pg_class WHERE relowner = current_user::regrole "
        "AND relnamespace = 'public'::regnamespace)": False,
        "SELECT has_table_privilege(current_user, 'students', 'SELECT')": True,
        "SELECT has_table_privilege(current_user, 'students', 'UPDATE')": True,
        "SELECT has_table_privilege(current_user, 'students', 'DELETE')": False,
        "SELECT has_table_privilege(current_user, 'students', 'TRUNCATE')": False,
        "SELECT has_table_privilege(current_user, 'audit_events', 'UPDATE')": False,
        "SELECT has_table_privilege(current_user, 'alembic_version', 'UPDATE')": False,
    }
    for query, value in expected.items():
        if db.scalar(text(query)) != value:
            raise RuntimeError(f"Runtime privilege check failed: {query}")
print("Verified the serving API credentials and effective database privileges.")
