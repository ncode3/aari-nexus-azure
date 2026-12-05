#!/bin/sh
set -eu

BACKUP_DIR=${1:?usage: scripts/restore.sh BACKUP_DIRECTORY}
: "${DATABASE_ADMIN_URL:?DATABASE_ADMIN_URL is required}"
: "${MINIO_ENDPOINT:?MINIO_ENDPOINT is required}"
: "${MINIO_ROOT_USER:?MINIO_ROOT_USER is required}"
: "${MINIO_ROOT_PASSWORD:?MINIO_ROOT_PASSWORD is required}"

test -f "$BACKUP_DIR/postgresql.dump"
python "$(dirname "$0")/assert_empty_restore.py"
PG_URL=$(printf '%s' "$DATABASE_ADMIN_URL" | sed 's|postgresql+psycopg://|postgresql://|')
case "$MINIO_ENDPOINT" in
  http://*|https://*) MINIO_URL=$MINIO_ENDPOINT ;;
  *) MINIO_URL="http://$MINIO_ENDPOINT" ;;
esac
pg_restore --single-transaction --exit-on-error --no-owner --role="${POSTGRES_APP_USER:-aari_app}" --dbname="$PG_URL" "$BACKUP_DIR/postgresql.dump"
mc alias set aari-restore "$MINIO_URL" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null
mc mb --ignore-existing aari-restore/aari-documents
mc mb --ignore-existing aari-restore/aari-rejected
test ! -d "$BACKUP_DIR/minio/aari-documents" || \
  mc mirror "$BACKUP_DIR/minio/aari-documents" aari-restore/aari-documents
test ! -d "$BACKUP_DIR/minio/aari-rejected" || \
  mc mirror "$BACKUP_DIR/minio/aari-rejected" aari-restore/aari-rejected
