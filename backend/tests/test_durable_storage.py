import json
import subprocess
import sys
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from app import storage as storage_module
from app import worker
from app.config import settings
from app.models import Dataset
from app.storage import LocalStorage, StorageError, object_key

pytest_plugins = ["test_api_postgres"]


def test_local_storage_is_atomic_and_integrity_checked(tmp_path):
    store = LocalStorage(tmp_path / "objects")
    source = tmp_path / "input.csv"
    source.write_bytes(b"InvoiceNo,StockCode,Quantity\n001,A,1\n")
    key = object_key(uuid4(), uuid4(), uuid4(), "source", "csv")
    digest, size = store.put(key, source)
    assert size == source.stat().st_size
    target = tmp_path / "retrieved.csv"
    store.get(key, target, digest)
    assert target.read_bytes() == source.read_bytes()
    source.write_bytes(b"changed")
    with pytest.raises(StorageError, match="checksum"):
        store.get(key, tmp_path / "bad.csv", "0" * 64)
    assert not (tmp_path / "bad.csv").exists()
    with pytest.raises(StorageError, match="Invalid"):
        store.get("../other/file.csv", target)


def test_upload_module_does_not_import_ml_stack():
    code = "import app.uploads, app.identifiers, sys; print(','.join(x for x in ('mlxtend','sklearn','scipy') if x in sys.modules))"
    result = subprocess.check_output([sys.executable, "-c", code], text=True)
    assert result.strip() == ""


def test_supabase_private_streaming_protocol(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "supabase_url", "https://unit-project.supabase.co")
    monkeypatch.setattr(settings, "supabase_storage_service_key", "server-only-test-key")
    key = object_key(uuid4(), uuid4(), uuid4(), "source", "csv")
    payload = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    source = tmp_path / "source.csv"
    source.write_bytes(payload)
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        assert request.headers["authorization"] == "Bearer server-only-test-key"
        assert request.headers["apikey"] == "server-only-test-key"
        assert request.url.path.endswith("/retail-private/" + key)
        if request.method == "POST":
            assert request.content == payload
            return httpx.Response(200, json={"Key": key})
        if request.method == "GET":
            return httpx.Response(200, content=payload)
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    monkeypatch.setattr(storage_module.httpx, "Client", lambda *args, **kwargs: real_client(*args, transport=transport, **kwargs))
    store = storage_module.SupabaseStorage()
    digest, size = store.put(key, source)
    assert size == len(payload)
    target = tmp_path / "download.csv"
    assert store.get(key, target, digest) == (digest, size)
    store.delete(key)
    assert [method for method, _ in seen] == ["POST", "GET", "DELETE"]


def test_queued_upload_survives_scratch_directory_restart(client, store, monkeypatch, tmp_path):
    stable = tmp_path / "stable-storage"
    monkeypatch.setattr(settings, "storage_dir", stable)
    source = b"InvoiceNo,StockCode,Quantity\n001,A,1\n002,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={"format": "csv", "name": "Restart fixture", "mapping": json.dumps({
            "InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"
        })},
        content=source,
    )
    assert response.status_code == 202, response.text
    dataset_id = response.json()["dataset_id"]
    upload = response.json()["summary"]["upload"]
    assert upload["source_key"]
    scratch_after_restart = tmp_path / "new-scratch"
    monkeypatch.setattr(settings, "data_dir", scratch_after_restart)
    assert client.get(f"/api/v1/datasets/{dataset_id}/source").content == source
    worker.process_upload_job(dataset_id)
    result = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert result["processing_status"] == "Ready"
    assert result["summary"]["basket_key"]
    assert client.get(f"/api/v1/datasets/{dataset_id}/source").content == source


def test_corrupt_queued_source_has_actionable_failure(client, store, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_dir", tmp_path / "stable")
    source = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={"format": "csv", "name": "Corruption fixture", "mapping": json.dumps({
            "InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"
        })},
        content=source,
    )
    assert response.status_code == 202, response.text
    dataset_id = response.json()["dataset_id"]
    key = response.json()["summary"]["upload"]["source_key"]
    path = Path(settings.storage_dir).joinpath(*key.split("/"))
    path.write_bytes(b"corrupted")
    worker.process_upload_job(dataset_id)
    result = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert result["processing_status"] == "Failed"
    assert "checksum" in result["processing_error"]


def test_storage_interruption_retries_then_fails(client, monkeypatch):
    source = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={"format": "csv", "name": "Interruption fixture", "mapping": json.dumps({
            "InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"
        })}, content=source,
    )
    assert response.status_code == 202
    dataset_id = response.json()["dataset_id"]

    class Offline:
        def get(self, *args, **kwargs):
            raise StorageError("Private source storage is unavailable")

    monkeypatch.setattr(worker, "storage", lambda: Offline())
    for attempt in (1, 2):
        worker.process_upload_job(dataset_id)
        result = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
        assert result["processing_status"] == "Processing"
        assert result["processing_stage"] == "Queued"
        assert result["summary"]["upload"]["retry_count"] == attempt
    worker.process_upload_job(dataset_id)
    result = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert result["processing_status"] == "Failed"
    assert result["processing_error"]


def _sleeping_upload_job(dataset_id, claim_token):
    import time

    time.sleep(30)


def test_background_job_timeout_is_separate_from_request_timeout(client, monkeypatch):
    import time

    source = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={"format": "csv", "name": "Slow worker fixture", "mapping": json.dumps({
            "InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"
        })},
        content=source,
    )
    assert response.status_code == 202
    monkeypatch.setattr(worker, "execute_upload", _sleeping_upload_job)
    monkeypatch.setattr(settings, "upload_timeout_seconds", 0.01)
    monkeypatch.setattr(settings, "upload_job_timeout_seconds", 1)
    monkeypatch.setattr(settings, "upload_stall_timeout_seconds", 30)
    started = time.monotonic()
    assert worker.Runner().process_next_upload()
    assert time.monotonic() - started >= 0.8
    result = client.get(f"/api/v1/datasets/{response.json()['dataset_id']}/summary").json()
    assert result["processing_status"] == "Failed"
    assert "total job limit" in result["processing_error"]


def test_stale_worker_cannot_process_reclaimed_job(client, store):
    source = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={"format": "csv", "name": "Claim fixture", "mapping": json.dumps({
            "InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"
        })}, content=source,
    )
    assert response.status_code == 202
    dataset_id = response.json()["dataset_id"]
    live_claim = uuid4()
    with store.begin() as session:
        session.get(Dataset, UUID(dataset_id)).processing_claim_token = live_claim
    worker.process_upload_job(dataset_id, uuid4())
    waiting = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert waiting["processing_status"] == "Processing"
    assert waiting["processing_stage"] == "Queued"
    worker.process_upload_job(dataset_id, live_claim)
    assert client.get(f"/api/v1/datasets/{dataset_id}/summary").json()["processing_status"] == "Ready"


def test_c_prefix_policy_flows_from_api_to_worker(client):
    source = b"InvoiceNo,StockCode,Quantity\nC100,A,1\nD200,B,1\n"
    response = client.post(
        "/api/v1/datasets",
        params={
            "format": "csv", "name": "Alphanumeric fixture",
            "mapping": json.dumps({"InvoiceNo": "InvoiceNo", "StockCode": "StockCode", "Quantity": "Quantity"}),
            "exclude_c_prefixed_transactions": False,
        }, content=source,
    )
    assert response.status_code == 202
    dataset_id = response.json()["dataset_id"]
    worker.process_upload_job(dataset_id)
    result = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert result["processing_status"] == "Ready"
    assert result["basket_count"] == 2
    assert result["summary"]["upload"]["exclude_c_prefixed_transactions"] is False
