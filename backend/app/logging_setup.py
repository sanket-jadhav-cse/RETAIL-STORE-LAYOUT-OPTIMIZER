"""Bounded JSON service logs without request bodies, tokens, or SQL parameters."""

import json
import logging
from datetime import UTC, datetime

FIELDS = {
    "stage", "dataset_id", "run_id", "rows", "baskets", "bytes",
    "source_bytes", "elapsed_seconds", "peak_rss_mb", "peak_worker_rss_mb",
    "peak_service_mb", "exit_code", "memory_reason", "attempt", "state",
    "lock_id", "acquired", "retry_delay_seconds", "exception_type",
    "schema_code", "expected_revision", "missing_columns", "timed_out", "timeout_reason",
}


class ServiceJsonFormatter(logging.Formatter):
    def format(self, record):
        fields = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        fields.update({name: getattr(record, name) for name in FIELDS if hasattr(record, name)})
        if record.exc_info:
            fields["exception_type"] = record.exc_info[0].__name__
        return json.dumps(fields, default=str, separators=(",", ":"))


def configure_service_logging():
    logger = logging.getLogger("app")
    if any(getattr(handler, "retail_json", False) for handler in logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(ServiceJsonFormatter())
    handler.retail_json = True
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
