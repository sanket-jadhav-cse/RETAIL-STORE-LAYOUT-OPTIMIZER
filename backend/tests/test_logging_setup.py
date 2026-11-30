import json
import logging

from app.logging_setup import ServiceJsonFormatter, configure_service_logging


def test_service_logs_are_structured_and_do_not_serialize_secrets():
    configure_service_logging()
    record = logging.makeLogRecord({
        "name": "app.worker", "levelno": logging.INFO, "levelname": "INFO",
        "msg": "upload_processing_completed", "args": (),
        "dataset_id": "fixture-id", "rows": 100,
        "authorization": "Bearer private-token", "password": "private-password",
    })
    result = json.loads(ServiceJsonFormatter().format(record))
    assert result["event"] == "upload_processing_completed"
    assert result["rows"] == 100
    assert "private-token" not in json.dumps(result)
    assert "private-password" not in json.dumps(result)
