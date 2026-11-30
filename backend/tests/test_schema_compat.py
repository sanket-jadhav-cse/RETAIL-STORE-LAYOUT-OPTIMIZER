from app.schema_compat import check_schema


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
