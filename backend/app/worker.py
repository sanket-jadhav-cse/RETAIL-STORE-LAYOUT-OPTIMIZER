"""Single process scheduler, PostgreSQL advisory lock, bounded child process."""

import json
import logging
import multiprocessing
import os
import resource
import signal
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from app.config import MaintenanceSession as Session
from app.config import engine, settings
from app.logging_setup import configure_service_logging
from app.models import Adjacency, AssociationRule, Dataset, MiningRun, Product, now
from app.storage import StorageError, object_key, sha256_file, storage
from sqlalchemy import select, text, update
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

logger = logging.getLogger(__name__)
configure_service_logging()


def _rss_mb():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def _current_rss_mb(pid):
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as stream:
            for line in stream:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError):
        return 0.0
    return 0.0


def _service_memory_mb():
    for path in ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory/memory.usage_in_bytes"):
        try:
            return int(Path(path).read_text()) / 1024**2
        except (OSError, ValueError):
            continue
    return None


def _memory_violation(child, worker_limit):
    worker_rss = _current_rss_mb(child.pid)
    service_rss = _service_memory_mb() if settings.service_memory_mb else None
    if worker_rss > worker_limit:
        return f"Worker RSS exceeded {worker_limit} MiB"
    if service_rss is not None and service_rss > settings.service_memory_mb:
        return f"Service memory exceeded {settings.service_memory_mb} MiB"
    return None


def safe_failure_reason(exc, stage="processing"):
    """Create a short, useful client-safe reason even for empty exceptions."""
    message = str(exc).strip()
    if not message:
        message = f"{type(exc).__name__} did not provide an error message"
    # Database and filesystem exception text can contain SQL, local paths, or
    # deployment details. Keep the persisted reason actionable but non-sensitive.
    message = message.replace(str(settings.data_dir), "<temporary upload storage>")
    if isinstance(exc, (ProgrammingError, SQLAlchemyError)):
        message = "Database persistence failed; verify the schema and retry the upload"
    elif isinstance(exc, MemoryError):
        message = "Worker exceeded its memory limit; use a smaller dataset or increase the instance memory"
    elif isinstance(exc, OSError) and not isinstance(exc, StorageError):
        message = "A local file operation failed; retry the upload"
    return f"{type(exc).__name__} during {stage}: {message}"[:500]

LOCK_ID = 240410700193


def execute(run_id):
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OMP_NUM_THREADS"] = "1"
    # scipy reserves far more virtual address space than resident memory.
    # The parent enforces worker RSS and combined cgroup memory instead.
    run_job(run_id)


def execute_upload(dataset_id, claim_token=None):
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OMP_NUM_THREADS"] = "1"
    resource.setrlimit(resource.RLIMIT_AS, (settings.effective_upload_memory_mb * 1024**2,) * 2)
    process_upload_job(dataset_id, claim_token)


def process_upload_job(dataset_id, claim_token=None):
    """Finish a persisted upload without holding the HTTP request open."""
    from app.uploads import parse_file

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".worker-", dir=settings.data_dir) as directory, Session() as session:
        dataset = session.get(Dataset, UUID(dataset_id))
        token = UUID(str(claim_token)) if claim_token else None
        if not dataset or dataset.processing_status != "Processing" or dataset.processing_claim_token != token:
            return
        def publish(current_stage, rows=None):
            values = {"processing_stage": current_stage, "processing_lease_until": now() + timedelta(seconds=20)}
            if rows is not None:
                values["processing_rows"] = rows
            condition = Dataset.processing_claim_token == token if token else Dataset.processing_claim_token.is_(None)
            changed = session.execute(
                update(Dataset).where(Dataset.dataset_id == dataset.dataset_id, condition, Dataset.processing_status == "Processing").values(**values)
            ).rowcount
            if changed != 1:
                session.rollback()
                raise RuntimeError("Upload claim was replaced after scheduler interruption")
            session.commit()
        upload = dataset.summary.get("upload", {})
        source = Path(directory) / f"source.{upload.get('format', 'csv')}"
        output = Path(directory) / "result.json"
        stage = "initializing"
        started = time.monotonic()
        legacy = None
        try:
            publish("Initializing")
            if upload.get("source_key"):
                digest, source_bytes = storage().get(upload["source_key"], source, upload.get("source_sha256"))
            else:
                # Existing jobs queued before durable storage was introduced.
                legacy = settings.data_dir / "pending" / f"{dataset.checksum}.{upload.get('format', 'csv')}"
                if not legacy.is_file():
                    raise StorageError("Legacy temporary source was lost; upload this dataset again")
                import shutil
                shutil.copyfile(legacy, source)
                digest, source_bytes = sha256_file(source)
                if digest != upload.get("source_sha256"):
                    raise StorageError("Legacy source checksum does not match; upload again")
            logger.info("upload_source_retrieved", extra={"dataset_id": dataset_id, "bytes": source_bytes})
            stage = "parsing"
            publish("Parsing")
            def progress(rows, current_stage):
                nonlocal stage
                stage = current_stage.lower()
                publish(current_stage, rows)
            parsed = parse_file(
                source, upload.get("format", "csv"), upload.get("mapping", {}), output,
                progress=progress,
                exclude_c_prefixed_transactions=upload.get("exclude_c_prefixed_transactions", True),
            )
            stats = parsed["summary"]
            stage = "persisting"
            publish("Persisting", int(stats.get("original_records", 0)))
            basket_source = output.with_suffix(".baskets")
            basket_key = object_key(dataset.owner_id, dataset.dataset_id, uuid4(), "baskets", "json")
            basket_hash, basket_bytes = storage().put(basket_key, basket_source)
            logger.info("upload_baskets_stored", extra={"dataset_id": dataset_id, "bytes": basket_bytes})
            products = parsed["products"]
            product_items = list(products.items())
            for offset in range(0, len(product_items), 1000):
                batch = product_items[offset:offset + 1000]
                session.bulk_insert_mappings(Product, [
                    {"dataset_id": dataset.dataset_id, "product_code": code, "description": label}
                    for code, label in batch
                ])
            current_token = session.scalar(
                select(Dataset.processing_claim_token)
                .where(Dataset.dataset_id == dataset.dataset_id)
                .with_for_update()
            )
            if current_token != token:
                raise RuntimeError("Upload claim was replaced before persistence completed")
            dataset.basket_count = stats["basket_count"]
            dataset.summary = {**stats, "upload": upload, "basket_key": basket_key, "basket_sha256": basket_hash}
            dataset.transaction_start = date.fromisoformat(stats["transaction_start"]) if stats.get("transaction_start") else None
            dataset.transaction_end = date.fromisoformat(stats["transaction_end"]) if stats.get("transaction_end") else None
            dataset.processing_status = "Ready"
            dataset.processing_stage = "Completed"
            dataset.processing_rows = int(stats.get("original_records", 0))
            dataset.processing_error = None
            dataset.processing_claim_token = None
            dataset.processing_lease_until = None
            session.commit()
            if legacy is not None:
                try:
                    legacy.unlink(missing_ok=True)
                except OSError:
                    logger.warning("legacy_pending_cleanup_failed", extra={"dataset_id": dataset_id})
            logger.info("upload_processing_completed", extra={"dataset_id": dataset_id, "rows": dataset.processing_rows, "baskets": dataset.basket_count, "elapsed_seconds": round(time.monotonic() - started, 3), "peak_rss_mb": _rss_mb()})
        except Exception as exc:
            session.rollback()
            safe = safe_failure_reason(exc, stage)
            try:
                failed = session.get(Dataset, UUID(dataset_id), with_for_update=True, populate_existing=True)
                if failed and failed.processing_status == "Processing" and failed.processing_claim_token == token:
                    if isinstance(exc, StorageError) and "checksum" not in str(exc):
                        retry_upload = dict((failed.summary or {}).get("upload") or {})
                        attempts = int(retry_upload.get("retry_count", 0)) + 1
                        if attempts < 3:
                            retry_upload["retry_count"] = attempts
                            retry_upload["retry_after"] = (now() + timedelta(seconds=5 * 3 ** (attempts - 1))).isoformat()
                            failed.summary = {**(failed.summary or {}), "upload": retry_upload}
                            failed.processing_stage = "Queued"
                            failed.processing_error = None
                            logger.warning("upload_storage_retry_scheduled", extra={"dataset_id": dataset_id, "attempt": attempts})
                        else:
                            failed.processing_status = "Failed"
                            failed.processing_stage = "Failed"
                            failed.processing_error = safe
                    else:
                        failed.processing_status = "Failed"
                        failed.processing_stage = "Failed"
                        failed.processing_error = safe
                    failed.processing_claim_token = None
                    failed.processing_lease_until = None
                    session.commit()
            except Exception:
                session.rollback()
                logger.exception("upload_failure_state_persist_failed", extra={"dataset_id": dataset_id})
            logger.exception("upload_processing_failed", extra={"stage": stage, "dataset_id": dataset_id, "exception_type": type(exc).__name__, "elapsed_seconds": round(time.monotonic() - started, 3), "peak_rss_mb": _rss_mb()})


def run_job(run_id):
    from app.mining.pipeline import mine

    run_uuid = UUID(str(run_id))
    with Session() as session:
        run = session.get(MiningRun, run_uuid)
        if not run or run.status not in {"Queued", "Running"}:
            return
        dataset = session.get(Dataset, run.dataset_id)
        if dataset.processing_status != "Ready":
            raise ValueError("Dataset is not ready for mining")
        basket_key = (dataset.summary or {}).get("basket_key")
        basket_hash = (dataset.summary or {}).get("basket_sha256")
        checksum = dataset.checksum
        dataset_id = run.dataset_id
        thresholds = (run.min_support, run.min_confidence, run.min_lift, run.max_itemset_size)
    if basket_key:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".mining-", dir=settings.data_dir) as directory:
            path = Path(directory) / "baskets.json"
            storage().get(basket_key, path, basket_hash)
            with path.open(encoding="utf-8") as stream:
                baskets = json.load(stream)
    else:
        with (settings.data_dir / f"{checksum}.json").open(encoding="utf-8") as stream:
            baskets = json.load(stream)
    result = mine(baskets, *thresholds)
    with Session() as session:
        run = session.get(MiningRun, run_uuid, with_for_update=True)
        if not run or run.status not in {"Queued", "Running"}:
            return
        for offset in range(0, len(result["rules"]), 1000):
            session.bulk_insert_mappings(AssociationRule, [
                {"run_id": run_uuid, **rule} for rule in result["rules"][offset:offset + 1000]
            ])
        for offset in range(0, len(result["adjacencies"]), 1000):
            session.bulk_insert_mappings(Adjacency, [
                {"run_id": run_uuid, "dataset_id": dataset_id, **pair}
                for pair in result["adjacencies"][offset:offset + 1000]
            ])
        run.itemsets = result["itemsets"]
        run.execution = dict(
            started_at=run.execution.get("started_at"),
            itemset_count=len(result["itemsets"]),
            rule_count=len(result["rules"]),
            adjacency_count=len(result["adjacencies"]),
            elapsed_seconds=result["elapsed_seconds"],
            peak_rss_mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
            algorithm="mlxtend FP-Growth",
            denominator=len(baskets),
        )
        run.status = "Completed"
        run.completed_at = now()
        session.commit()


class Runner:
    def __init__(self):
        self.stop_event = threading.Event()
        self.connection = None
        self.thread = None
        self.ready = False
        self.state = "stopped"

    def start(self):
        if self.ready or (self.thread and self.thread.is_alive()):
            raise RuntimeError("Mining scheduler already running")
        self.stop_event.clear()
        self.state = "starting"
        try:
            self.acquire_lock()
            self.ready = True
            self.state = "ready"
            self.thread = threading.Thread(target=self.loop, daemon=True)
            self.thread.start()
        except RuntimeError as exc:
            if str(exc) != "Only one application worker is supported":
                self.close()
                raise
            self.release_connection()
            self.ready = False
            self.state = "waiting"
            logger.warning(
                "scheduler_lock_contended; API will remain available while ownership is retried",
                extra={"stage": "scheduler_lock", "state": self.state},
            )
            self.thread = threading.Thread(target=self.wait_for_lock, daemon=True)
            self.thread.start()
        except BaseException:
            self.close()
            raise

    def wait_for_lock(self):
        delay = 1
        while not self.stop_event.wait(delay):
            try:
                self.acquire_lock()
                if self.stop_event.is_set():
                    self.release_connection()
                    return
                self.ready = True
                self.state = "ready"
                logger.info("scheduler_lock_acquired_after_retry", extra={"stage": "scheduler_lock", "state": self.state})
                self.loop()
                return
            except Exception:
                self.release_connection()
                self.ready = False
                self.state = "waiting"
                logger.info(
                    "scheduler_lock_retry_scheduled",
                    extra={"stage": "scheduler_lock", "state": self.state, "retry_delay_seconds": delay},
                )
                delay = min(delay * 2, settings.scheduler_reconnect_max_seconds)

    def acquire_lock(self):
        self.connection = engine.connect()
        acquired = self.connection.scalar(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": LOCK_ID}
        )
        logger.info("scheduler_lock_attempt acquired=%s", bool(acquired), extra={"stage": "scheduler_lock", "lock_id": LOCK_ID, "acquired": bool(acquired)})
        if not acquired:
            raise RuntimeError("Only one application worker is supported")
        # Only the exclusive scheduler may recover interrupted work. Never
        # reset another live scheduler's jobs while waiting to reacquire.
        with Session.begin() as session:
            session.execute(
                update(MiningRun)
                .where(MiningRun.status == "Running")
                .values(
                    status="Failed",
                    error="Interrupted by application restart or connection loss; submit a new run.",
                    completed_at=now(),
                )
            )

    def reconnect(self):
        self.ready = False
        self.state = "waiting"
        self.release_connection()
        delay = 1
        while not self.stop_event.wait(delay):
            try:
                self.acquire_lock()
                if self.stop_event.is_set():
                    self.release_connection()
                    return
                self.ready = True
                self.state = "ready"
                return
            except Exception:
                self.release_connection()
                self.state = "waiting"
                delay = min(delay * 2, settings.scheduler_reconnect_max_seconds)

    def ensure_lock(self):
        # A reconnected session must not silently continue without its lock.
        held = self.connection.scalar(
            text("""SELECT EXISTS (SELECT 1 FROM pg_locks
            WHERE locktype='advisory' AND pid=pg_backend_pid() AND granted
            AND classid::bigint=:high AND objid::bigint=:low)"""),
            {"high": LOCK_ID >> 32, "low": LOCK_ID & 0xFFFFFFFF},
        )
        if not held:
            raise RuntimeError("Mining scheduler lock lost")

    @staticmethod
    def stop_child(child):
        if child.is_alive():
            child.terminate()
            child.join(timeout=3)
        if child.is_alive():
            child.kill()
            child.join(timeout=3)
        else:
            child.join()
        if child.is_alive():
            raise RuntimeError("Mining process did not stop")

    def loop(self):
        while not self.stop_event.wait(0.5):
            child = None
            failed = False
            try:
                self.ensure_lock()
                if self.process_next_upload():
                    continue
                with Session.begin() as session:
                    run = session.scalar(
                        select(MiningRun)
                        .where(MiningRun.status == "Queued")
                        .order_by(MiningRun.created_at)
                        .limit(1)
                    )
                    if not run:
                        continue
                    run.status = "Running"
                    run.execution = {"started_at": now().isoformat()}
                    run_id = run.run_id
                child = multiprocessing.get_context("spawn").Process(
                    target=execute, args=(str(run_id),)
                )
                child.start()
                deadline = time.monotonic() + settings.mining_timeout_seconds
                next_heartbeat = time.monotonic() + 2
                memory_reason = None
                peak_worker_rss = 0.0
                peak_service_mb = 0.0
                while (
                    child.is_alive()
                    and time.monotonic() < deadline
                    and not self.stop_event.wait(0.2)
                ):
                    peak_worker_rss = max(peak_worker_rss, _current_rss_mb(child.pid))
                    peak_service_mb = max(peak_service_mb, _service_memory_mb() or 0.0)
                    memory_reason = _memory_violation(child, settings.effective_mining_memory_mb)
                    if memory_reason:
                        break
                    if time.monotonic() >= next_heartbeat:
                        self.ensure_lock()
                        next_heartbeat = time.monotonic() + 2
                self.stop_child(child)
                logger.info("mining_process_finished", extra={"run_id": str(run_id), "exit_code": child.exitcode, "peak_worker_rss_mb": round(peak_worker_rss, 1), "peak_service_mb": round(peak_service_mb, 1), "memory_reason": memory_reason})
                with Session.begin() as session:
                    run = session.get(MiningRun, run_id)
                    if run.status != "Completed":
                        run.status = "Failed"
                        run.error = (f"{memory_reason}; increase support or reduce itemset size" if memory_reason else "Mining interrupted, timed out, or exceeded a resource limit; inspect the server logs and retry with higher support or a smaller itemset size")
                        run.completed_at = now()
                        run.execution = {**(run.execution or {}), "peak_worker_rss_mb": round(peak_worker_rss, 1), "peak_service_mb": round(peak_service_mb, 1), "exit_code": child.exitcode}
            except Exception:
                logger.exception("scheduler_iteration_failed", extra={"stage": "scheduler", "peak_rss_mb": _rss_mb()})
                self.ready = False
                self.state = "waiting"
                failed = True
            finally:
                if child is not None:
                    if child.pid is not None:
                        self.stop_child(child)
                    if not child.is_alive():
                        child.close()
            if failed:
                self.reconnect()

    def process_next_upload(self):
        try:
            with Session.begin() as session:
                candidates = session.scalars(
                    select(Dataset)
                    .where(
                        Dataset.processing_status == "Processing",
                        (Dataset.processing_lease_until.is_(None) | (Dataset.processing_lease_until < now())),
                    )
                    .order_by(Dataset.imported_at)
                    .limit(100)
                    .with_for_update(skip_locked=True)
                ).all()
                dataset = next((item for item in candidates if not (
                    (item.summary or {}).get("upload", {}).get("retry_after")
                    and datetime.fromisoformat(item.summary["upload"]["retry_after"]) > now()
                )), None)
                if dataset:
                    if dataset.processing_attempts >= 3:
                        dataset.processing_status = "Failed"
                        dataset.processing_stage = "Failed"
                        dataset.processing_error = "Upload was interrupted repeatedly; re-upload the source or contact support"
                        return True
                    token = uuid4()
                    dataset.processing_claim_token = token
                    dataset.processing_lease_until = now() + timedelta(seconds=20)
                    dataset.processing_attempts += 1
                    dataset.processing_stage = "Initializing"
        except ProgrammingError as exc:
            if "column datasets." in str(exc).lower():
                self.ready = False
                self.state = "schema_incompatible"
                self.stop_event.set()
                logger.error("scheduler_stopped_for_schema_mismatch", extra={"stage": "schema", "state": self.state})
                self.release_connection()
                return True
            raise
        if not dataset:
            return False
        dataset_id = str(dataset.dataset_id)
        logger.info("upload_processing_claimed", extra={"stage": "claimed", "dataset_id": dataset_id, "attempt": dataset.processing_attempts})
        child = multiprocessing.get_context("spawn").Process(
            target=execute_upload, args=(dataset_id, str(token))
        )
        child.start()
        started = time.monotonic()
        deadline = started + settings.upload_job_timeout_seconds
        stall_deadline = started + settings.upload_stall_timeout_seconds
        next_heartbeat = started + 2
        last_progress = ("Initializing", 0)
        memory_reason = None
        peak_worker_rss = 0.0
        peak_service_mb = 0.0
        timed_out = False
        timeout_reason = None
        try:
            while child.is_alive() and not self.stop_event.wait(0.2):
                current = time.monotonic()
                if current >= deadline:
                    break
                peak_worker_rss = max(peak_worker_rss, _current_rss_mb(child.pid))
                peak_service_mb = max(peak_service_mb, _service_memory_mb() or 0.0)
                memory_reason = _memory_violation(child, settings.effective_upload_memory_mb)
                if memory_reason:
                    break
                if current >= next_heartbeat or current >= stall_deadline:
                    self.ensure_lock()
                    with Session.begin() as session:
                        progress = session.execute(
                            update(Dataset)
                            .where(Dataset.dataset_id == UUID(dataset_id), Dataset.processing_claim_token == token, Dataset.processing_status == "Processing")
                            .values(processing_lease_until=now() + timedelta(seconds=20))
                            .returning(Dataset.processing_stage, Dataset.processing_rows)
                        ).first()
                    if progress is None:
                        raise RuntimeError("Upload claim was replaced during processing")
                    observed = (progress.processing_stage, progress.processing_rows)
                    if observed != last_progress:
                        last_progress = observed
                        stall_deadline = time.monotonic() + settings.upload_stall_timeout_seconds
                    next_heartbeat = time.monotonic() + 2
                    if time.monotonic() >= stall_deadline:
                        break
            timed_out = child.is_alive() and not self.stop_event.is_set() and not memory_reason
            if timed_out:
                timeout_reason = "total" if time.monotonic() >= deadline else "stalled"
            if child.is_alive():
                self.stop_child(child)
                with Session.begin() as session:
                    dataset = session.get(Dataset, UUID(dataset_id))
                    if dataset and dataset.processing_status == "Processing" and dataset.processing_claim_token == token:
                        if self.stop_event.is_set():
                            dataset.processing_stage = "Queued"
                            dataset.processing_error = None
                        else:
                            dataset.processing_status = "Failed"
                            dataset.processing_stage = "Failed"
                            dataset.processing_error = (
                                f"{memory_reason}; retry with a smaller file" if memory_reason
                                else f"Upload processing exceeded the {settings.upload_job_timeout_seconds}-second total job limit; check the processing logs" if timeout_reason == "total"
                                else f"Upload processing made no progress for {settings.upload_stall_timeout_seconds} seconds at {last_progress[1]} rows; retry or inspect the processing logs"
                            )
                        dataset.processing_claim_token = None
                        dataset.processing_lease_until = None
            else:
                child.join()
                with Session.begin() as session:
                    dataset = session.get(Dataset, UUID(dataset_id))
                    if dataset and dataset.processing_status == "Processing" and dataset.processing_claim_token == token:
                        dataset.processing_status = "Failed"
                        dataset.processing_stage = "Failed"
                        exit_code = child.exitcode
                        if exit_code is None:
                            detail = "without an exit code"
                        elif exit_code < 0:
                            detail = f"after signal {signal.Signals(-exit_code).name}"
                        else:
                            detail = f"with exit code {exit_code}"
                        dataset.processing_error = (
                            f"Upload worker exited before completing the dataset {detail}; "
                            "check the server processing logs and retry"
                        )[:500]
                        dataset.processing_claim_token = None
                        dataset.processing_lease_until = None
                        logger.error(
                            "upload_worker_exited",
                            extra={"stage": "worker_exit", "dataset_id": dataset_id, "exit_code": exit_code, "peak_rss_mb": _rss_mb()},
                        )
        finally:
            logger.info("upload_process_finished", extra={"dataset_id": dataset_id, "exit_code": child.exitcode, "peak_worker_rss_mb": round(peak_worker_rss, 1), "peak_service_mb": round(peak_service_mb, 1), "memory_reason": memory_reason, "timed_out": timed_out, "timeout_reason": timeout_reason, "rows": last_progress[1]})
            if child.is_alive():
                self.stop_child(child)
            child.close()
        return True

    def close(self):
        self.ready = False
        self.state = "stopping"
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=35)
        self.release_connection()
        self.state = "stopped"

    def release_connection(self):
        connection = self.connection
        if connection and not connection.closed:
            try:
                if self.thread and self.thread.is_alive():
                    connection.invalidate()
                elif not connection.invalidated:
                    # The scheduler lock is transaction-scoped; rollback releases it.
                    if hasattr(connection, "rollback"):
                        connection.rollback()
                    else:
                        connection.invalidate()
            except SQLAlchemyError:
                connection.invalidate()
            finally:
                connection.close()
