"""Fail before restoration if either destination contains business data."""
import os

from minio import Minio
from sqlalchemy import create_engine, text

if os.environ.get("AARI_RESTORE_TO_EMPTY") != "1":
    raise SystemExit("Restore requires AARI_RESTORE_TO_EMPTY=1 and a separately verified recovery target")

url = os.environ["DATABASE_ADMIN_URL"]
if url.startswith("postgresql://"):
    url = url.replace("postgresql://", "postgresql+psycopg://", 1)
engine = create_engine(url)
with engine.connect() as connection:
    objects = connection.scalar(text("""
        SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
          AND c.relkind IN ('r','p','v','m','S','f')
    """))
    if objects:
        raise SystemExit("Refusing restore: PostgreSQL target is not empty")
engine.dispose()

endpoint = os.environ["MINIO_ENDPOINT"]
secure = endpoint.startswith("https://")
endpoint = endpoint.removeprefix("https://").removeprefix("http://")
client = Minio(endpoint, access_key=os.environ["MINIO_ROOT_USER"],
               secret_key=os.environ["MINIO_ROOT_PASSWORD"], secure=secure)
for bucket in (os.environ.get("MINIO_DOCUMENTS_BUCKET", "aari-documents"),
               os.environ.get("MINIO_REJECTED_BUCKET", "aari-rejected")):
    if client.bucket_exists(bucket) and next(client.list_objects(bucket, recursive=True), None):
        raise SystemExit("Refusing restore: MinIO target bucket is not empty")
print("Recovery destinations are empty; no restore has been performed")
