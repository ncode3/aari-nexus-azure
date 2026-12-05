"""Preserve original/current report lineage and normalized records in PostgreSQL."""
from alembic import op

from app.models.entities import DocumentLinks, ReportPackages

revision = "0002_report_packages"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The foundation's initial migration uses live Base.metadata.create_all.
    # checkfirst supports both an existing 0001 database and a fresh installation.
    ReportPackages.__table__.create(bind=op.get_bind(), checkfirst=True)
    DocumentLinks.__table__.create(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    DocumentLinks.__table__.drop(bind=op.get_bind(), checkfirst=True)
    ReportPackages.__table__.drop(bind=op.get_bind(), checkfirst=True)
