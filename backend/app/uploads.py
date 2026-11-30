"""Bounded private upload parsing; parser runs in a time/memory limited child.

Only generated storage IDs are used on disk. The original source remains private
in the configured storage backend; DATA_DIR holds replayable scratch files.
"""

import codecs
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

from app.config import settings
from app.logging_setup import configure_service_logging
from fastapi import HTTPException

CANONICAL = [
    "InvoiceNo",
    "StockCode",
    "Quantity",
    "Description",
    "InvoiceDate",
    "UnitPrice",
    "Country",
]
ALIASES = {
    "InvoiceNo": {
        "invoiceno",
        "invoice",
        "invoicenumber",
        "transactionid",
        "orderid",
        "basketid",
    },
    "StockCode": {"stockcode", "sku", "productid", "itemcode", "productcode"},
    "Quantity": {"quantity", "qty", "units", "itemquantity"},
    "Description": {"description", "productname", "itemname", "productdescription"},
    "InvoiceDate": {"invoicedate", "transactiondate", "orderdate", "date"},
    "UnitPrice": {"unitprice", "price", "itemprice"},
    "Country": {"country", "countryname"},
}
UPLOAD_SLOT = threading.BoundedSemaphore(1)
MAX_COLUMNS = 40
MAX_CELL = 8192
logger = logging.getLogger(__name__)
configure_service_logging()


def normalize(value):
    return "".join(c for c in str(value).lstrip("\ufeff").strip().casefold() if c not in " _-")


def suggest_mapping(headers):
    result = {}
    for target, aliases in ALIASES.items():
        exact = [h for h in headers if normalize(h) == normalize(target)]
        matches = exact or [h for h in headers if normalize(h) in aliases]
        if len(matches) == 1:
            result[target] = matches[0]
    return result


ASSOCIATION_COLUMNS = {
    "rank", "producta", "namea", "productb", "nameb", "support",
    "confidenceab", "confidenceba", "lift", "rationale",
}


def association_rule_schema(headers):
    normalized = {normalize(h) for h in headers}
    if {"InvoiceNo", "StockCode", "Quantity"}.issubset(suggest_mapping(headers)):
        return False
    metrics = normalized & {"support", "confidence", "confidenceab", "confidenceba", "lift"}
    return len(metrics) >= 2 and (
        {"producta", "productb"}.issubset(normalized)
        or {"antecedent", "consequent"}.issubset(normalized)
        or {"rank", "support", "lift"}.issubset(normalized)
    )


def _csv_encoding(path, member=None):
    archive = zipfile.ZipFile(path) if member else None
    raw = archive.open(member) if archive else path.open("rb")
    try:
        prefix = raw.read(4)
    finally:
        raw.close()
        if archive:
            archive.close()
    if prefix.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    def valid(encoding):
        archive = zipfile.ZipFile(path) if member else None
        stream = archive.open(member) if archive else path.open("rb")
        decoder = codecs.getincrementaldecoder(encoding)(errors="strict")
        try:
            while chunk := stream.read(1024 * 1024):
                decoder.decode(chunk, final=False)
            decoder.decode(b"", final=True)
            return True
        except UnicodeDecodeError:
            return False
        finally:
            stream.close()
            if archive:
                archive.close()
    if valid("utf-8"):
        return "utf-8"
    if valid("cp1252"):
        return "cp1252"
    raise ValueError("The CSV is not valid UTF-8 or Windows-1252 text")


def detect_file(path):
    """Return (csv|xlsx, optional zip member), based on bytes and safe container inspection."""
    with path.open("rb") as raw:
        signature = raw.read(4)
    if signature[:2] == b"PK":
        try:
            with zipfile.ZipFile(path) as archive:
                entries = archive.infolist()
                if len(entries) > 1000 or any(e.flag_bits & 1 for e in entries):
                    raise ValueError("Encrypted or oversized ZIP archives are unsupported")
                expanded = sum(e.file_size for e in entries)
                if expanded > 120 * 1024**2:
                    raise ValueError("The archive expands beyond the 120 MiB parsing limit")
                for entry in entries:
                    normalized_name = entry.filename.replace("\\", "/")
                    path_parts = PurePosixPath(normalized_name).parts
                    if (
                        normalized_name.startswith("/")
                        or ".." in path_parts
                        or (entry.external_attr >> 16) & 0o170000 == 0o120000
                    ):
                        raise ValueError("ZIP contains an unsafe path")
                if archive.testzip():
                    raise ValueError("The ZIP archive is corrupted")
                names = {e.filename.replace("\\", "/") for e in entries}
                if "[Content_Types].xml" in names and "xl/workbook.xml" in names:
                    return "xlsx", None
                csvs = [e for e in entries if Path(e.filename).suffix.casefold() == ".csv"]
                if len(csvs) != 1 or any(Path(e.filename).suffix.casefold() in {".zip", ".xlsx"} for e in entries):
                    raise ValueError("ZIP must contain exactly one non-nested CSV file")
                return "csv", csvs[0].filename
        except zipfile.BadZipFile:
            raise ValueError("The file has a ZIP signature but is not a valid archive") from None
    if signature.startswith(b"\xd0\xcf\x11\xe0"):
        raise ValueError("Legacy .xls workbooks are unsupported; export as XLSX")
    return "csv", None


def column_mapping(headers, mapping):
    if not isinstance(mapping, dict) or set(mapping) - set(CANONICAL):
        raise ValueError("Map only supported canonical columns")
    mapping = {k: v for k, v in mapping.items() if v}
    if any(not isinstance(v, str) or v not in headers for v in mapping.values()):
        raise ValueError("A mapped column is unavailable in this file")
    if len(set(mapping.values())) != len(mapping):
        raise ValueError("Each source column can be mapped only once")
    if any(k not in mapping for k in CANONICAL[:3]):
        raise ValueError("Map InvoiceNo, StockCode and Quantity before processing")
    return mapping


def file_rows(path, extension, detected_file=None, encoding=None):
    detected, member = detected_file or detect_file(path)
    if detected == "csv":
        archive = zipfile.ZipFile(path) if member else None
        binary = archive.open(member) if archive else path.open("rb")
        stream = io.TextIOWrapper(binary, encoding=encoding or _csv_encoding(path, member), newline="")
        try:
            sample = stream.read(65536)
            if not sample.strip() or "\x00" in sample:
                raise ValueError("Use a non-empty UTF-8 CSV file")
            stream.seek(0)
            try:
                dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            except csv.Error:
                dialect = csv.excel
            csv.field_size_limit(MAX_CELL)
            yield from csv.reader(stream, dialect=dialect, strict=True)
        finally:
            stream.close()
            if archive:
                archive.close()
    else:
        import defusedxml  # noqa: F401  # Enables openpyxl's safe XML parser.

        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 1000 or sum(e.file_size for e in entries) > 120 * 1024**2:
                raise ValueError("Workbook expands beyond the 120 MiB parsing limit")
            if any("vbaProject" in e.filename or e.flag_bits & 1 for e in entries):
                raise ValueError("Macro-enabled or encrypted workbooks are unsupported")
        from openpyxl import load_workbook

        workbook = load_workbook(
            path, read_only=True, data_only=False, keep_links=False
        )
        try:
            if len(workbook.sheetnames) != 1:
                raise ValueError("Use a workbook with one transaction worksheet")
            sheet = workbook.active
            if (sheet.max_column or 0) > MAX_COLUMNS or (
                sheet.max_row or 0
            ) > settings.upload_max_rows + 1:
                raise ValueError("Workbook exceeds the row or column limit")
            for row in sheet.iter_rows():
                if any(c.data_type == "f" for c in row):
                    raise ValueError(
                        "Formula cells are unsupported; export values before uploading"
                    )
                yield [
                    str(c.value).zfill(len(c.number_format))
                    if c.value is not None
                    and c.data_type == "n"
                    and isinstance(c.value, int)
                    and re.fullmatch(r"0+", c.number_format or "")
                    else c.value
                    for c in row
                ]
        finally:
            workbook.close()


def _parse_date(value):
    if not value:
        return None
    from datetime import datetime

    value = str(value).strip()
    try:
        return datetime.fromisoformat(value).date()
    except ValueError:
        try:
            return datetime.strptime(value, "%m/%d/%Y %H:%M").date()
        except ValueError:
            return None


def _stream_process(rows, headers, mapping, output, source_hash=None, progress=None, exclude_c_prefixed_transactions=True):
    """Aggregate line items on disk, retaining only products and final baskets."""
    from app.identifiers import identifier

    started = time.perf_counter()
    indexes = {field: headers.index(column) for field, column in mapping.items()}
    work = output.with_suffix(".work.sqlite")
    excluded = {
        "missing_invoice": 0,
        "missing_product": 0,
        "cancelled": 0,
        "invalid_quantity": 0,
        "invalid_price": 0,
        "exact_duplicates": 0,
    }
    original = 0
    earliest_date = None
    latest_date = None
    try:
        with sqlite3.connect(work) as db:
            # This database is scratch: a failed worker replays the durable
            # source from the beginning. Avoid fsync on every 5,000-row batch.
            db.execute("PRAGMA synchronous=OFF")
            db.execute(
                "CREATE TABLE lines (line_key TEXT PRIMARY KEY, invoice TEXT NOT NULL, product TEXT NOT NULL, description TEXT NOT NULL)"
            )
            pending = []

            def flush_lines():
                if pending:
                    before = db.total_changes
                    db.executemany(
                        "INSERT OR IGNORE INTO lines(line_key, invoice, product, description) VALUES (?, ?, ?, ?)",
                        pending,
                    )
                    excluded["exact_duplicates"] += len(pending) - (db.total_changes - before)
                    pending.clear()
                db.commit()

            for row in rows:
                if not any(v is not None and str(v).strip() for v in row):
                    continue
                if len(row) != len(headers):
                    raise ValueError("A row has a different number of columns than the header")
                if any(len(str(v)) > MAX_CELL for v in row if v is not None):
                    raise ValueError("A cell exceeds the 8192-character limit")
                original += 1
                if original > settings.upload_max_rows:
                    raise ValueError(f"File exceeds the {settings.upload_max_rows:,}-row processing limit")
                invoice = identifier(row[indexes["InvoiceNo"]])
                product = identifier(row[indexes["StockCode"]])
                quantity_raw = row[indexes["Quantity"]]
                try:
                    quantity = float(str(quantity_raw).strip())
                except (TypeError, ValueError):
                    quantity = math.nan
                if not invoice:
                    excluded["missing_invoice"] += 1
                    continue
                if not product:
                    excluded["missing_product"] += 1
                    continue
                if exclude_c_prefixed_transactions and invoice.startswith("C"):
                    excluded["cancelled"] += 1
                    continue
                if not math.isfinite(quantity) or quantity <= 0:
                    excluded["invalid_quantity"] += 1
                    continue
                if "UnitPrice" in indexes:
                    raw_price = row[indexes["UnitPrice"]]
                    if raw_price is not None and str(raw_price).strip():
                        try:
                            price = float(str(raw_price).strip())
                        except (TypeError, ValueError):
                            price = math.nan
                        if not math.isfinite(price) or price < 0:
                            excluded["invalid_price"] += 1
                            continue
                description = ""
                if "Description" in indexes and row[indexes["Description"]] is not None:
                    description = str(row[indexes["Description"]]).strip()
                line_key = hashlib.sha256(
                    json.dumps(row, default=str, ensure_ascii=False).encode("utf-8")
                ).hexdigest()
                pending.append((line_key, invoice, product, description))
                if "InvoiceDate" in indexes:
                    parsed_date = _parse_date(row[indexes["InvoiceDate"]])
                    if parsed_date:
                        earliest_date = min(earliest_date, parsed_date) if earliest_date else parsed_date
                        latest_date = max(latest_date, parsed_date) if latest_date else parsed_date
                if original % settings.upload_chunk_rows == 0:
                    flush_lines()
                    if progress:
                        progress(original, "Cleaning")
                    logger.info(
                        "upload_chunk_processed",
                        extra={"stage": "preprocess", "rows": original, "elapsed_seconds": round(time.perf_counter() - started, 3)},
                    )
            flush_lines()
            if progress:
                progress(original, "Aggregating")
            cleaned = db.execute("SELECT COUNT(*) FROM lines").fetchone()[0]
            basket_count = db.execute("SELECT COUNT(DISTINCT invoice) FROM lines").fetchone()[0]
            product_count = db.execute("SELECT COUNT(DISTINCT product) FROM lines").fetchone()[0]
            if basket_count < 2:
                raise ValueError("At least two valid transaction baskets are required")
            if product_count > 10000 or basket_count > 100000:
                raise ValueError("Use at most 100,000 baskets and 10,000 products per upload")
            products = {}
            for product, description, count in db.execute(
                "SELECT product, description, COUNT(*) FROM lines WHERE description <> '' GROUP BY product, description ORDER BY product, COUNT(*) DESC, description"
            ):
                products.setdefault(product, description)
            for (product,) in db.execute("SELECT DISTINCT product FROM lines"):
                products.setdefault(product, product)
            with output.with_suffix(".baskets").open("w", encoding="utf-8") as baskets_file:
                baskets_file.write("[")
                first_basket = True
                current_invoice = None
                basket = []
                for invoice, product in db.execute(
                    "SELECT invoice, product FROM lines GROUP BY invoice, product ORDER BY invoice, product"
                ):
                    if current_invoice is not None and invoice != current_invoice:
                        if not first_basket:
                            baskets_file.write(",")
                        json.dump(basket, baskets_file)
                        first_basket = False
                        basket = []
                    current_invoice = invoice
                    basket.append(product)
                if basket:
                    if not first_basket:
                        baskets_file.write(",")
                    json.dump(basket, baskets_file)
                baskets_file.write("]")
            summary = {
                "original_records": original,
                "cleaned_records": cleaned,
                "valid_records": cleaned,
                "rejected_records": original - cleaned,
                "missing_value_count": excluded["missing_invoice"] + excluded["missing_product"],
                "excluded": excluded,
                "basket_count": basket_count,
                "product_count": product_count,
                "repeated_product_lines": cleaned - db.execute("SELECT COUNT(*) FROM (SELECT invoice, product FROM lines GROUP BY invoice, product)").fetchone()[0],
                "policy": "Streaming line-item aggregation; positive quantities and nonnegative optional prices retained; exact duplicate lines excluded. " + ("C-prefixed transaction IDs excluded as cancellations." if exclude_c_prefixed_transactions else "C-prefixed transaction IDs retained."),
            }
            if earliest_date:
                summary["transaction_start"] = earliest_date.isoformat()
                summary["transaction_end"] = latest_date.isoformat()
            else:
                summary["transaction_start"] = None
                summary["transaction_end"] = None
            logger.info("upload_baskets_completed", extra={"stage": "basket_generation", "rows": cleaned, "baskets": basket_count})
            return products, summary
    finally:
        rows.close()
        work.unlink(missing_ok=True)


def parse_file(path, extension, mapping, output, preview=False, progress=None, exclude_c_prefixed_transactions=True):
    detected_file = detect_file(path)
    detected_format, member = detected_file
    encoding = _csv_encoding(path, member) if detected_format == "csv" else None
    rows = file_rows(path, extension, detected_file, encoding)
    try:
        first = next(rows, None)
        if not first:
            raise ValueError("The file is empty")
        headers = [str(c).strip() if c is not None else "" for c in first]
        if (
            not headers
            or len(headers) > MAX_COLUMNS
            or any(not h or len(h) > 200 for h in headers)
        ):
            raise ValueError(
                "Use 1–40 named columns, with headers up to 200 characters"
            )
        normalized = [normalize(h) for h in headers]
        if len(normalized) != len(set(normalized)):
            raise ValueError("Duplicate column headers are ambiguous; rename them")
        if association_rule_schema(headers):
            raise ValueError(
                "This file contains association-rule results rather than raw retail transactions. "
                "Please upload a transaction dataset containing InvoiceNo, StockCode, and Quantity."
            )
        records = []
        row_count = 0
        limit = settings.upload_max_rows
        for row in rows:
            if not any(v is not None and str(v).strip() for v in row):
                continue
            if len(row) != len(headers):
                raise ValueError(
                    "A row has a different number of columns than the header"
                )
            if any(len(str(v)) > MAX_CELL for v in row if v is not None):
                raise ValueError("A cell exceeds the 8192-character limit")
            row_count += 1
            if row_count > limit:
                raise ValueError(f"File exceeds the {limit:,}-row processing limit")
            if len(records) < 8:
                records.append(row)
            if len(records) == 8:
                break
        if not records:
            raise ValueError("The file contains headers but no transaction rows")
        if preview:
            result = dict(
                columns=headers,
                sample=[
                    [str(v) if v is not None else "" for v in r] for r in records[:8]
                ],
                mapping=suggest_mapping(headers),
                sample_limit=8,
                detected_format=detected_format,
            )
        else:
            mapping = column_mapping(headers, mapping)
            process_rows = file_rows(path, extension, detected_file, encoding)
            next(process_rows, None)
            products, summary = _stream_process(
                process_rows, headers, mapping, output, progress=progress,
                exclude_c_prefixed_transactions=exclude_c_prefixed_transactions,
            )
            if any(len(code) > 200 or len(label) > 1000 for code, label in products.items()):
                raise ValueError("Product identifiers must fit 200 characters and descriptions 1000 characters")
            result = dict(products=products, summary=summary)
            result["detected_format"] = detected_format
        output.write_text(json.dumps(result, default=str))
        return result
    finally:
        rows.close()


def parse_isolated(path, extension, mapping, output, preview=False):
    command = [
        sys.executable,
        "-m",
        "app.uploads",
        str(path),
        extension,
        json.dumps(mapping),
        str(output),
        "preview" if preview else "process",
    ]
    try:
        result = subprocess.run(
            command,
            timeout=settings.upload_timeout_seconds,
            capture_output=True,
            env={**os.environ, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            422, "File processing timed out; split the file into smaller datasets"
        ) from None
    if result.returncode or not output.is_file():
        raise HTTPException(422, "File exceeded parsing resources or could not be read")
    data = json.loads(output.read_text())
    if "error" in data:
        raise HTTPException(422, data["error"])
    return data


def storage_identity(owner, source_hash, mapping, exclude_c_prefixed_transactions=True):
    identity = f"{owner}:{source_hash}:{json.dumps(mapping, sort_keys=True)}"
    if not exclude_c_prefixed_transactions:
        identity += ":retain-c-prefix"
    return hashlib.sha256(
        identity.encode()
    ).hexdigest()


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (settings.effective_upload_memory_mb * 1024**2,) * 2)
    source, extension, raw_mapping, target, mode = sys.argv[1:]
    try:
        parse_file(
            Path(source),
            extension,
            json.loads(raw_mapping),
            Path(target),
            mode == "preview",
        )
    except (ValueError, UnicodeError, csv.Error, zipfile.BadZipFile, KeyError, OSError):
        # Only our own validation messages may cross the process boundary.
        exc = sys.exception()
        safe = (
            str(exc)
            if type(exc) is ValueError
            else "Unable to parse file; use a valid UTF-8 CSV or unencrypted XLSX"
        )
        Path(target).write_text(json.dumps({"error": safe[:300]}))
