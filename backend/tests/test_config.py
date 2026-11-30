import jwt
import pytest
from app.config import Settings, parse_cors_origins
from pydantic import ValidationError


def test_rejects_privileged_auth_api_keys(monkeypatch):
    for key in [
        "sb_secret_fixture",
        jwt.encode(
            {"role": "service_role"},
            "test-only-classification-key-long-enough",
            algorithm="HS256",
        ),
    ]:
        with pytest.raises(ValidationError, match="public|anon"):
            Settings(_env_file=None, supabase_publishable_key=key)
    anon = jwt.encode(
        {"role": "anon"}, "test-only-classification-key-long-enough", algorithm="HS256"
    )
    assert (
        Settings(_env_file=None, supabase_publishable_key=anon).supabase_publishable_key
        == anon
    )


def test_connection_pool_limits_are_bounded():
    for field, value in [
        ("database_pool_size", 1000),
        ("database_max_overflow", -1),
        ("database_statement_timeout_ms", 0),
        ("scheduler_reconnect_max_seconds", 0),
    ]:
        with pytest.raises(ValidationError):
            Settings(_env_file=None, **{field: value})


def test_cors_origins_ignore_deployment_whitespace_and_trailing_slashes():
    assert parse_cors_origins(
        " http://localhost:5173/ , https://dashboard.example.test "
    ) == ["http://localhost:5173", "https://dashboard.example.test"]
def test_transaction_pooler_rejected_for_scheduler():
    import pytest
    from sqlalchemy.engine import make_url
    from app.config import validate_scheduler_connection_mode

    session = make_url("postgresql+psycopg://user:pass@aws-1-region.pooler.supabase.com:5432/postgres")
    transaction = make_url("postgresql+psycopg://user:pass@aws-1-region.pooler.supabase.com:6543/postgres")
    validate_scheduler_connection_mode(session)
    with pytest.raises(ValueError, match="Session pooler"):
        validate_scheduler_connection_mode(transaction)
