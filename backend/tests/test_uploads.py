import io
import json
from pathlib import Path
from uuid import uuid4

import pytest
from app import worker
from app.config import settings
from app.mining.preprocessing import preprocess
from app.uploads import column_mapping, parse_file, storage_identity, suggest_mapping

pytest_plugins = ["test_api_postgres"]

EXAMPLES = Path(__file__).resolve().parents[2] / "frontend/public/examples"
MAPPING = {
    "InvoiceNo": "TransactionID",
    "StockCode": "ProductID",
    "Quantity": "Quantity",
    "Description": "ProductName",
    "InvoiceDate": "TransactionDate",
}


def test_description_and_customer_not_required():
    import pandas as pd

    baskets, products, summary = preprocess(
        pd.DataFrame(
            {"InvoiceNo": ["1", "2"], "StockCode": ["A", "B"], "Quantity": [1, 1]}
        )
    )
    assert baskets == [["A"], ["B"]]
    assert products == {"A": "A", "B": "B"}
    assert summary["basket_count"] == 2


def test_ambiguous_mapping_is_never_guessed():
    assert suggest_mapping(["InvoiceNo", "TransactionID", "ProductID", "Quantity"])[
        "InvoiceNo"
    ] == "InvoiceNo"
    with pytest.raises(ValueError, match="only once"):
        column_mapping(
            ["InvoiceNo", "Quantity"],
            {
                "InvoiceNo": "InvoiceNo",
                "StockCode": "InvoiceNo",
                "Quantity": "Quantity",
            },
        )


def test_mapping_normalizes_headers_and_rejects_rule_exports(tmp_path):
    assert suggest_mapping([" invoice-no ", "stock_code", "ITEM-QUANTITY"])[
        "InvoiceNo"
    ] == " invoice-no "
    assert suggest_mapping([" invoice-no ", "stock_code", "ITEM-QUANTITY"])[
        "StockCode"
    ] == "stock_code"
    assert suggest_mapping([" invoice-no ", "stock_code", "ITEM-QUANTITY"])[
        "Quantity"
    ] == "ITEM-QUANTITY"
    source = tmp_path / "rules.csv"
    source.write_text(
        "rank,product_a,name_a,product_b,name_b,support,confidence_a_b,confidence_b_a,lift,rationale\n"
        "1,A,Apple,B,Bread,0.2,0.5,0.4,1.2,example\n"
    )
    with pytest.raises(ValueError, match="association-rule"):
        parse_file(source, "csv", {}, tmp_path / "output", preview=True)


def test_zip_named_csv_and_cp1252_csv(tmp_path):
    import zipfile

    archive = tmp_path / "online_retail2.csv"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
        output.writestr(
            "online_retail.csv",
            "InvoiceNo,StockCode,Description,Quantity\n1,A,Caf\u00e9,1\n2,B,Bread,1\n".encode(),
        )
    result = parse_file(archive, "csv", {}, tmp_path / "zip-output", preview=True)
    assert result["detected_format"] == "csv"
    processed = parse_file(archive, "csv", result["mapping"], tmp_path / "zip-processed")
    assert processed["summary"]["basket_count"] == 2
    cp = tmp_path / "legacy.csv"
    cp.write_bytes("InvoiceNo,StockCode,Description,Quantity\n1,A,Caf\xe9,1\n".encode("cp1252"))
    assert parse_file(cp, "csv", {}, tmp_path / "cp-output", preview=True)["sample"][0][2] == "Café"


@pytest.mark.parametrize("delimiter", [";", "\t"])
def test_delimited_bom_quoted_values_and_cross_chunk_baskets(tmp_path, monkeypatch, delimiter):
    source = tmp_path / "transactions.csv"
    source.write_text(
        "\ufeffInvoiceNo" + delimiter + "StockCode" + delimiter + "Quantity" + delimiter + "Description\n"
        + delimiter.join(["0001", "001", "1", f'"Apples{delimiter} red"']) + "\n"
        + delimiter.join(["0002", "C", "1", "Other"]) + "\n"
        + delimiter.join(["0001", "B", "1", "Bread"]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "upload_chunk_rows", 2)
    output = tmp_path / "result.json"
    preview = parse_file(source, "csv", {}, output, preview=True)
    assert preview["sample"][0][3] == f"Apples{delimiter} red"
    result = parse_file(source, "csv", preview["mapping"], output)
    assert result["summary"]["basket_count"] == 2
    assert json.loads(output.with_suffix(".baskets").read_text()) == [["001", "B"], ["C"]]


def test_batched_aggregation_preserves_duplicates_dates_and_complete_baskets(tmp_path, monkeypatch):
    source = tmp_path / "transactions.csv"
    source.write_text(
        "InvoiceNo,StockCode,Quantity,Description,InvoiceDate\n"
        "001,A,1,Apple,2010-12-01 08:26:00\n"
        "002,B,1,Bread,12/02/2010 09:30\n"
        "001,C,1,Cereal,2010-12-03\n"
        "001,A,1,Apple,2010-12-01 08:26:00\n"
        "002,B,1,Bread,12/02/2010 09:30\n"
        "002,D,1,Drink,2010-12-04\n"
    )
    monkeypatch.setattr(settings, "upload_chunk_rows", 2)
    output = tmp_path / "result.json"
    mapping = {name: name for name in ("InvoiceNo", "StockCode", "Quantity", "Description", "InvoiceDate")}
    result = parse_file(source, "csv", mapping, output)
    summary = result["summary"]
    assert summary["original_records"] == 6
    assert summary["cleaned_records"] == 4
    assert summary["excluded"]["exact_duplicates"] == 2
    assert summary["transaction_start"] == "2010-12-01"
    assert summary["transaction_end"] == "2010-12-04"
    assert json.loads(output.with_suffix(".baskets").read_text()) == [["A", "C"], ["B", "D"]]


def test_processing_rejects_rows_beyond_configured_limit(tmp_path, monkeypatch):
    source = tmp_path / "too-many.csv"
    source.write_text("InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n3,C,1\n")
    monkeypatch.setattr(settings, "upload_max_rows", 2)
    with pytest.raises(ValueError, match="2-row processing limit"):
        parse_file(source, "csv", {k: k for k in ("InvoiceNo", "StockCode", "Quantity")}, tmp_path / "result.json")


def test_xlsx_displayed_leading_zeros_are_preserved(tmp_path):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["InvoiceNo", "StockCode", "Quantity"])
    for invoice, code in ((1, 1), (2, 2)):
        sheet.append([invoice, code, 1])
        sheet.cell(sheet.max_row, 1).number_format = "0000"
        sheet.cell(sheet.max_row, 2).number_format = "000"
    source = tmp_path / "codes.xlsx"
    workbook.save(source)
    output = tmp_path / "result.json"
    result = parse_file(source, "xlsx", {k: k for k in ("InvoiceNo", "StockCode", "Quantity")}, output)
    assert set(result["products"]) == {"001", "002"}


def test_optional_prices_reject_invalid_values_but_allow_zero_and_blank(tmp_path):
    source = tmp_path / "prices.csv"
    source.write_text(
        "InvoiceNo,StockCode,Quantity,UnitPrice\n"
        "1,A,1,-1\n2,B,1,bad\n3,C,1,0\n4,D,1,\n"
    )
    output = tmp_path / "result.json"
    result = parse_file(source, "csv", {k: k for k in ("InvoiceNo", "StockCode", "Quantity", "UnitPrice")}, output)
    assert result["summary"]["excluded"]["invalid_price"] == 2
    assert result["summary"]["basket_count"] == 2
    assert set(result["products"]) == {"C", "D"}


def test_c_prefixed_transaction_policy_is_explicit(tmp_path):
    source = tmp_path / "alphanumeric.csv"
    source.write_text("InvoiceNo,StockCode,Quantity\nC100,A,1\nD200,B,1\n")
    output = tmp_path / "result.json"
    mapping = {k: k for k in ("InvoiceNo", "StockCode", "Quantity")}
    with pytest.raises(ValueError, match="two valid"):
        parse_file(source, "csv", mapping, output)
    result = parse_file(source, "csv", mapping, output, exclude_c_prefixed_transactions=False)
    assert result["summary"]["basket_count"] == 2
    assert result["summary"]["excluded"]["cancelled"] == 0


def test_default_upload_identity_preserves_existing_checksum_contract():
    import hashlib

    owner = uuid4()
    mapping = {"InvoiceNo": "OrderID", "StockCode": "SKU", "Quantity": "Qty"}
    digest = "a" * 64
    legacy = hashlib.sha256(
        f"{owner}:{digest}:{json.dumps(mapping, sort_keys=True)}".encode()
    ).hexdigest()
    assert storage_identity(owner, digest, mapping) == legacy
    assert storage_identity(owner, digest, mapping, False) != legacy


def test_upload_config_exposes_background_job_timeout(client):
    response = client.get("/api/v1/upload-config")
    assert response.status_code == 200
    assert response.json()["job_timeout_seconds"] == settings.upload_job_timeout_seconds


@pytest.mark.parametrize("format", ["csv", "xlsx"])
def test_real_upload_mine_export_isolation_persistence(client, store, format):
    source = (EXAMPLES / f"synthetic-retail.{format}").read_bytes()
    preview = client.post(
        "/api/v1/datasets/preview", params={"format": format}, content=source
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["mapping"] == MAPPING
    assert len(preview.json()["sample"]) <= 8
    params = {
        "format": format,
        "name": f"SYNTHETIC QA {format}",
        "description": "Deterministic test only",
        "mapping": json.dumps(MAPPING),
    }
    response = client.post("/api/v1/datasets", params=params, content=source)
    assert response.status_code == 202, response.text
    d = response.json()
    assert d["processing_status"] == "Processing"
    worker.process_upload_job(d["dataset_id"])
    d = client.get(f"/api/v1/datasets/{d['dataset_id']}/summary").json()
    assert d["processing_status"] == "Ready"
    dataset_id = d["dataset_id"]
    assert not d["is_shared"]
    assert d["basket_count"] == 100
    assert d["summary"]["original_records"] == 120
    assert d["summary"]["cleaned_records"] == 120
    assert d["summary"]["product_count"] == 3
    duplicate = client.post("/api/v1/datasets", params=params, content=source)
    assert duplicate.status_code == 202
    assert duplicate.json()["dataset_id"] == dataset_id
    second = {"Authorization": "Bearer second-account"}
    assert (
        client.get(f"/api/v1/datasets/{dataset_id}/summary", headers=second).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/datasets/{dataset_id}/source", headers=second).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/datasets/{dataset_id}", headers=second, json={"name": "Stolen"}
        ).status_code
        == 404
    )
    assert client.get(f"/api/v1/datasets/{dataset_id}/source").content == source
    second_copy = client.post(
        "/api/v1/datasets", params=params, content=source, headers=second
    )
    assert second_copy.status_code == 202
    assert second_copy.json()["dataset_id"] != dataset_id
    assert (
        client.get(
            f"/api/v1/datasets/{second_copy.json()['dataset_id']}/summary"
        ).status_code
        == 404
    )

    key = str(uuid4())
    body = {
        "dataset_id": dataset_id,
        "name": "SYNTHETIC exact metrics",
        "min_support": 0.1,
        "min_confidence": 0.4,
        "min_lift": 1,
        "max_itemset_size": 2,
    }
    run = client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": key})
    assert run.status_code == 202, run.text
    run_id = run.json()["run_id"]
    assert run.json()["status"] == "Queued"
    assert (
        client.post("/api/v1/runs", json=body, headers={"Idempotency-Key": key}).json()[
            "run_id"
        ]
        == run_id
    )
    assert (
        client.post(
            "/api/v1/runs",
            json={**body, "min_support": 0.2},
            headers={"Idempotency-Key": key},
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/api/v1/datasets/{dataset_id}", json={"processing_status": "Archived"}
        ).status_code
        == 409
    )
    worker.run_job(run_id)
    saved = client.get(f"/api/v1/runs/{run_id}").json()
    assert saved["status"] == "Completed"
    assert saved["execution"]["itemset_count"] == 4
    assert saved["execution"]["rule_count"] == 2
    assert saved["execution"]["adjacency_count"] == 1
    pair = client.get(f"/api/v1/runs/{run_id}/adjacencies").json()["items"][0]
    assert pair["support"] == pytest.approx(0.2)
    assert pair["confidence_a_b"] == pytest.approx(2 / 3)
    assert pair["confidence_b_a"] == pytest.approx(0.5)
    assert pair["lift"] == pytest.approx(5 / 3)
    assert client.get(f"/api/v1/runs/{run_id}/rules").json()["total"] == 2
    csv = client.get(f"/api/v1/runs/{run_id}/report.csv")
    assert "Apples" in csv.text and "Bread" in csv.text
    for path in ["", "/rules", "/adjacencies", "/report", "/report.csv"]:
        assert (
            client.get(f"/api/v1/runs/{run_id}{path}", headers=second).status_code
            == 404
        )
    assert (
        client.patch(
            f"/api/v1/datasets/{dataset_id}", json={"name": "Renamed synthetic"}
        ).status_code
        == 200
    )
    assert (
        client.patch(
            f"/api/v1/datasets/{dataset_id}", json={"processing_status": "Archived"}
        ).status_code
        == 200
    )
    assert client.post("/api/v1/runs", json=body).status_code == 409
    assert (
        client.get(f"/api/v1/runs/{run_id}/report").json()["recommendations"]["total"]
        == 1
    )


@pytest.mark.parametrize(
    "text,message",
    [
        ("", "empty"),
        ("InvoiceNo,StockCode,Quantity\n", "no transaction"),
        ("InvoiceNo,StockCode,StockCode\n1,A,1\n", "Duplicate"),
        ("InvoiceNo,StockCode,Quantity\n1,A,1,extra\n", "different number"),
    ],
)
def test_invalid_csv_bounded_validation(tmp_path, text, message):
    source = tmp_path / "bad.csv"
    source.write_text(text)
    with pytest.raises(ValueError, match=message):
        parse_file(source, "csv", {}, tmp_path / "output", preview=True)


def test_formula_corrupt_and_empty_cleaned(client, tmp_path):
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    sheet.append(["InvoiceNo", "StockCode", "Quantity"])
    sheet.append(["1", "A", "=1+1"])
    stream = io.BytesIO()
    book.save(stream)
    assert (
        client.post(
            "/api/v1/datasets/preview",
            params={"format": "xlsx"},
            content=stream.getvalue(),
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/datasets/preview", params={"format": "xlsx"}, content=b"broken"
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/datasets/preview", params={"format": "exe"}, content=b"not data"
        ).status_code
        == 422
    )
    source = b"InvoiceNo,StockCode,Quantity\nC1,A,1\n2,B,-1\n"
    response = client.post(
        "/api/v1/datasets",
        params={
            "format": "csv",
            "name": "Invalid cleaned data",
            "mapping": json.dumps(
                {
                    "InvoiceNo": "InvoiceNo",
                    "StockCode": "StockCode",
                    "Quantity": "Quantity",
                }
            ),
        },
        content=source,
    )
    assert response.status_code == 202
    worker.process_upload_job(response.json()["dataset_id"])
    failed = client.get(
        f"/api/v1/datasets/{response.json()['dataset_id']}/summary"
    )
    assert failed.status_code == 200
    assert failed.json()["processing_status"] == "Failed"
    assert "two valid" in failed.json()["processing_error"]
    assert not list(settings.data_dir.glob(".upload-*"))


def test_failed_upload_can_be_reuploaded_without_duplicate_dataset(client, monkeypatch):
    source = b"InvoiceNo,StockCode,Quantity\n1,A,1\n2,B,1\n"
    params = {
        "format": "csv",
        "name": "Retryable upload",
        "mapping": json.dumps({k: k for k in ("InvoiceNo", "StockCode", "Quantity")}),
    }
    first = client.post("/api/v1/datasets", params=params, content=source)
    assert first.status_code == 202
    dataset_id = first.json()["dataset_id"]
    original = __import__("app.uploads", fromlist=["parse_file"]).parse_file

    def empty_exception(*args, **kwargs):
        raise RuntimeError()

    monkeypatch.setattr("app.uploads.parse_file", empty_exception)
    worker.process_upload_job(dataset_id)
    failed = client.get(f"/api/v1/datasets/{dataset_id}/summary").json()
    assert failed["processing_status"] == "Failed"
    assert "RuntimeError during parsing" in failed["processing_error"]
    monkeypatch.setattr("app.uploads.parse_file", original)
    retried = client.post("/api/v1/datasets", params=params, content=source)
    assert retried.status_code == 202
    assert retried.json()["dataset_id"] == dataset_id
    assert retried.json()["processing_status"] == "Processing"
    assert retried.json()["processing_error"] is None
    worker.process_upload_job(dataset_id)
    assert client.get(f"/api/v1/datasets/{dataset_id}/summary").json()["processing_status"] == "Ready"


def test_upload_size_and_actual_workbook_expansion(client, monkeypatch):
    import zipfile

    monkeypatch.setattr(settings, "upload_max_bytes", 12)
    assert (
        client.post(
            "/api/v1/datasets/preview",
            params={"format": "csv"},
            content=b"A,B,C\n" + b"x" * 20,
        ).status_code
        == 413
    )
    monkeypatch.setattr(settings, "upload_max_bytes", 50 * 1024**2)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        output.writestr("xl/worksheets/sheet1.xml", b"0" * (121 * 1024**2))
    response = client.post(
        "/api/v1/datasets/preview",
        params={"format": "xlsx"},
        content=archive.getvalue(),
    )
    assert response.status_code == 422
    assert "expands" in response.json()["detail"]


def test_private_source_cleanup_retains_referenced_and_recent_files(tmp_path):
    import os

    from scripts.cleanup_uploads import candidates

    sources = tmp_path / "sources"
    sources.mkdir()
    referenced = "a" * 64
    orphan = "b" * 64
    for name in [referenced, orphan]:
        source = sources / f"{name}.csv"
        source.write_text("test")
        os.utime(source, (1, 1))
    recent = sources / ("c" * 64 + ".csv")
    recent.write_text("new")
    assert list(candidates(tmp_path, {referenced}, 1000)) == [sources / f"{orphan}.csv"]
    pending = tmp_path / "pending"
    pending.mkdir()
    old_pending = pending / f"{orphan}.zip"
    active_pending = pending / f"{referenced}.csv"
    old_pending.write_bytes(b"test")
    active_pending.write_bytes(b"test")
    os.utime(old_pending, (1, 1))
    os.utime(active_pending, (1, 1))
    assert set(candidates(tmp_path, {referenced}, 1000, {referenced})) == {
        sources / f"{orphan}.csv", old_pending
    }


def test_slow_upload_transfer_is_bounded_and_safe(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from app.main import receive_upload
    from fastapi import HTTPException

    async def stream():
        yield b"A,B,C\n"
        await asyncio.sleep(0.1)
        yield b"late"

    monkeypatch.setattr(settings, "upload_timeout_seconds", 0.01)
    with pytest.raises(HTTPException) as failure:
        asyncio.run(
            receive_upload(SimpleNamespace(stream=stream), tmp_path / "partial")
        )
    assert failure.value.status_code == 408


def test_workbook_uses_safe_xml_parser():
    from openpyxl.xml.functions import DEFUSEDXML

    assert DEFUSEDXML is True


def test_shared_dataset_cannot_be_renamed_archived_or_downloaded_as_private(
    client, store
):
    from app.models import Dataset

    with store.begin() as session:
        dataset = Dataset(
            name="Protected shared source",
            source="Shared fixture",
            version="v1",
            checksum=uuid4().hex,
            is_shared=True,
            basket_count=2,
            summary={},
        )
        session.add(dataset)
        session.flush()
        identifier = dataset.dataset_id
    assert (
        client.patch(
            f"/api/v1/datasets/{identifier}", json={"name": "Changed"}
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"/api/v1/datasets/{identifier}", json={"processing_status": "Archived"}
        ).status_code
        == 403
    )
    assert client.get(f"/api/v1/datasets/{identifier}/source").status_code == 403
    assert (
        client.get(f"/api/v1/datasets/{identifier}/summary").json()["name"]
        == "Protected shared source"
    )
