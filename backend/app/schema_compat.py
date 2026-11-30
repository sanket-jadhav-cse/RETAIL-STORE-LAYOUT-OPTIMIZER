"""Read-only runtime schema compatibility checks for safe deployments."""

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

EXPECTED_REVISION = "008"
REQUIRED_DATASET_COLUMNS = {
    "processing_status",
    "processing_stage",
    "processing_rows",
    "processing_error",
    "processing_claim_token",
    "processing_lease_until",
    "processing_attempts",
}


def check_schema(engine):
    """Check the runtime-visible contract without requiring migration privileges."""
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    """SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'retail' AND table_name = 'datasets'"""
                )
            ).scalars()
            columns = set(rows)
        missing = sorted(REQUIRED_DATASET_COLUMNS - columns)
        if missing:
            return {
                "compatible": False,
                "code": "DATABASE_SCHEMA_MISMATCH",
                "expected_revision": EXPECTED_REVISION,
                "missing_columns": missing,
                "message": "Database schema is behind the deployed application; apply pending Alembic migrations.",
            }
        return {
            "compatible": True,
            "code": "OK",
            "expected_revision": EXPECTED_REVISION,
            "missing_columns": [],
            "message": "Database schema is compatible.",
        }
    except SQLAlchemyError:
        return {
            "compatible": False,
            "code": "DATABASE_SCHEMA_UNAVAILABLE",
            "expected_revision": EXPECTED_REVISION,
            "missing_columns": [],
            "message": "Database schema compatibility could not be checked.",
        }
