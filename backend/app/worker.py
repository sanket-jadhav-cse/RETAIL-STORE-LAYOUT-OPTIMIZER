"""Single process scheduler, PostgreSQL advisory lock, bounded child process."""

import json
import logging
import multiprocessing
import os
import resource
import signal
import threading
import time
import traceback
from datetime import date
from uuid import UUID

from app.config import MaintenanceSession as Session
from app.config import engine, settings
from app.models import Adjacency, AssociationRule, Dataset, MiningRun, Product, now
from sqlalchemy import select, text, update
from sqlalchemy.exc import ProgrammingError, SQLAlchemyError

logger = logging.getLogger(__name__)


def _rss_mb():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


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
    return f"{type(exc).__name__} during {stage}: {message}"[:500]

LOCK_ID = 240410700193


def execute(run_id):
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OMP_NUM_THREADS"] = "1"
    # An address-space cap plus parent wall-clock watchdog bounds expensive mining.
    resource.setrlimit(resource.RLIMIT_AS, (settings.effective_mining_memory_mb * 1024**2,) * 2)
    run_job(run_id)


def execute_upload(dataset_id):
    os.environ["OPENBLAS_NUM_THREADS"] = "1"
    os.environ["OMP_NUM_THREADS"] = "1"
    resource.setrlimit(resource.RLIMIT_AS, (settings.effective_upload_memory_mb * 1024**2,) * 2)
    process_upload_job(dataset_id)


def process_upload_job(dataset_id):
    """Finish a persisted upload without holding the HTTP request open."""
    from app.uploads import parse_file

    with Session() as session:
        dataset = session.get(Dataset, UUID(dataset_id))
        if not dataset or dataset.processing_status != "Processing":
            return
        upload = dataset.summary.get("upload", {})
        source = settings.data_dir / "pending" / f"{dataset.checksum}.{upload.get('format', 'csv')}"
        output = source.with_suffix(".result.json")
        stage = "initializing"
        started = time.monotonic()
        try:
            if not source.is_file():
                raise FileNotFoundError(
                    "The uploaded source file is no longer available; upload the file again"
                )
            dataset.processing_stage = "Parsing"
            stage = "parsing"
            session.commit()
            logger.info("upload_processing_started", extra={"stage": stage, "dataset_id": str(dataset.dataset_id), "rows": 0, "source_bytes": source.stat().st_size})
            parsed = parse_file(source, upload.get("format", "csv"), upload.get("mapping", {}), output)
            stats = parsed["summary"]
            dataset.processing_stage = "Persisting"
            stage = "persisting"
            dataset.processing_rows = int(stats.get("original_records", 0))
            session.commit()
            sources = settings.data_dir / "sources"
            sources.mkdir(exist_ok=True, mode=0o700)
            basket_target = settings.data_dir / f"{dataset.checksum}.json"
            source_target = sources / f"{dataset.checksum}.{upload.get('format', 'csv')}"
            basket_source = output.with_suffix(".baskets")
            for original, target in ((basket_source, basket_target), (source, source_target)):
                os.chmod(original, 0o600)
                os.replace(original, target)
            products = parsed["products"]
            session.bulk_insert_mappings(
                Product,
                [
                    {"dataset_id": dataset.dataset_id, "product_code": code, "description": label}
                    for code, label in products.items()
                ],
            )
            dataset.basket_count = stats["basket_count"]
            dataset.summary = {**stats, "upload": upload}
            dataset.transaction_start = (
                date.fromisoformat(stats["transaction_start"])
                if stats.get("transaction_start")
                else None
            )
            dataset.transaction_end = (
                date.fromisoformat(stats["transaction_end"])
                if stats.get("transaction_end")
                else None
            )
            dataset.processing_status = "Ready"
            dataset.processing_stage = "Completed"
            dataset.processing_rows = int(stats.get("original_records", 0))
            dataset.processing_error = None
            session.commit()
            logger.info("upload_processing_completed", extra={"stage": "complete", "dataset_id": str(dataset.dataset_id), "rows": dataset.processing_rows, "baskets": dataset.basket_count, "peak_rss_mb": _rss_mb()})
            output.unlink(missing_ok=True)
        except Exception as exc:
            session.rollback()
            safe = safe_failure_reason(exc, stage)
            try:
                failed = session.get(Dataset, UUID(dataset_id))
                if failed:
                    failed.processing_status = "Failed"
                    failed.processing_stage = "Failed"
                    failed.processing_error = safe
                    session.commit()
            except Exception:
                session.rollback()
                logger.exception("upload_failure_state_persist_failed", extra={"stage": "failure_persistence", "dataset_id": dataset_id})
            logger.exception(
                "upload_processing_failed",
                extra={
                    "stage": stage,
                    "dataset_id": dataset_id,
                    "exception_type": type(exc).__name__,
                    "elapsed_seconds": round(time.monotonic() - started, 3),
                    "peak_rss_mb": _rss_mb(),
                    "source_exists": source.is_file(),
                    "output_exists": output.is_file(),
                    "traceback_text": traceback.format_exc(limit=12),
                },
            )
            output.unlink(missing_ok=True)
            source.unlink(missing_ok=True)


def run_job(run_id):
    from app.mining.pipeline import mine

    with Session() as session:
        run = session.get(MiningRun, UUID(run_id))
        dataset = session.get(Dataset, run.dataset_id)
        baskets = json.loads(
            (settings.data_dir / f"{dataset.checksum}.json").read_text()
        )
        result = mine(
            baskets,
            run.min_support,
            run.min_confidence,
            run.min_lift,
            run.max_itemset_size,
        )
        session.add_all(
            [AssociationRule(run_id=run.run_id, **r) for r in result["rules"]]
        )
        session.add_all(
            [
                Adjacency(run_id=run.run_id, dataset_id=run.dataset_id, **r)
                for r in result["adjacencies"]
            ]
        )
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
                .where(MiningRun.status.in_(["Queued", "Running"]))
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
                while (
                    child.is_alive()
                    and time.monotonic() < deadline
                    and not self.stop_event.wait(0.2)
                ):
                    if time.monotonic() >= next_heartbeat:
                        self.ensure_lock()
                        next_heartbeat = time.monotonic() + 2
                self.stop_child(child)
                with Session.begin() as session:
                    run = session.get(MiningRun, run_id)
                    if run.status != "Completed":
                        run.status = "Failed"
                        run.error = "Mining interrupted or resource limit exceeded. Increase support or reduce itemset size."
                        run.completed_at = now()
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
                dataset = session.scalar(
                    select(Dataset)
                    .where(Dataset.processing_status == "Processing")
                    .order_by(Dataset.imported_at)
                    .limit(1)
                )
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
        logger.info("upload_processing_claimed", extra={"stage": "claimed", "dataset_id": dataset_id, "rows": 0})
        child = multiprocessing.get_context("spawn").Process(
            target=execute_upload, args=(dataset_id,)
        )
        child.start()
        deadline = time.monotonic() + settings.upload_timeout_seconds
        next_heartbeat = time.monotonic() + 2
        try:
            while child.is_alive() and time.monotonic() < deadline and not self.stop_event.wait(0.2):
                if time.monotonic() >= next_heartbeat:
                    self.ensure_lock()
                    next_heartbeat = time.monotonic() + 2
            if child.is_alive():
                self.stop_child(child)
                with Session.begin() as session:
                    dataset = session.get(Dataset, UUID(dataset_id))
                    if dataset and dataset.processing_status == "Processing":
                        dataset.processing_status = "Failed"
                        dataset.processing_stage = "Failed"
                        dataset.processing_error = "Upload processing timed out or exceeded the configured resource limit; retry with a smaller file or lower-resource configuration"
            else:
                child.join()
                with Session.begin() as session:
                    dataset = session.get(Dataset, UUID(dataset_id))
                    if dataset and dataset.processing_status == "Processing":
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
                        logger.error(
                            "upload_worker_exited",
                            extra={"stage": "worker_exit", "dataset_id": dataset_id, "exit_code": exit_code, "peak_rss_mb": _rss_mb()},
                        )
        finally:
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
