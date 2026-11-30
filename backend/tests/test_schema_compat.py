from app.schema_compat import check_schema
from fastapi.testclient import TestClient


class Result:
    def __init__(self, values):
        self.values = values

    def scalars(self):
        return self.values


class Connection:
    def __init__(self, columns):
        self.columns = columns

    def execute(self, statement):
        return Result(self.columns)


class Engine:
    def __init__(self, columns):
        self.connection = Connection(columns)

    def connect(self):
        return self

    def __enter__(self):
        return self.connection

    def __exit__(self, *args):
        return False


def test_schema_check_reports_missing_processing_columns():
    result = check_schema(Engine(["processing_status"]))
    assert result["compatible"] is False
    assert result["code"] == "DATABASE_SCHEMA_MISMATCH"
    assert result["missing_columns"] == [
        "processing_attempts",
        "processing_claim_token",
        "processing_error",
        "processing_lease_until",
        "processing_rows",
        "processing_stage",
    ]


def test_schema_check_accepts_processing_contract():
    result = check_schema(
        Engine(
            ["processing_status", "processing_stage", "processing_rows", "processing_error", "processing_claim_token", "processing_lease_until", "processing_attempts"]
        )
    )
    assert result["compatible"] is True


def test_incompatible_schema_starts_degraded_and_reports_health(monkeypatch):
    from app import main

    mismatch = check_schema(Engine(["processing_status", "processing_stage", "processing_rows", "processing_error"]))

    class RunnerStub:
        ready = False
        state = "stopped"
        thread = None

        def start(self):
            raise AssertionError("Scheduler must not start on an incompatible schema")

        def close(self):
            self.state = "stopped"

    class SessionStub:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement):
            return None

    runner = RunnerStub()
    monkeypatch.setattr(main, "runner", runner)
    monkeypatch.setattr(main, "engine", type("EngineStub", (), {"dispose": lambda self: None})())
    monkeypatch.setattr(main, "Session", SessionStub)
    monkeypatch.setattr(main, "check_schema", lambda engine: mismatch)
    monkeypatch.setattr(main, "schema_status", {"compatible": True, "code": "STARTING", "message": "Checking schema"})

    with TestClient(main.app) as client:
        assert runner.state == "schema_incompatible"
        health = client.get("/api/v1/health")
        assert health.status_code == 503
        assert health.json()["schema_code"] == "DATABASE_SCHEMA_MISMATCH"
        assert "processing_claim_token" in health.json()["schema_missing_columns"]
        response = client.get("/api/v1/datasets")
        assert response.status_code == 503
        assert response.json()["error_code"] == "DATABASE_SCHEMA_MISMATCH"
