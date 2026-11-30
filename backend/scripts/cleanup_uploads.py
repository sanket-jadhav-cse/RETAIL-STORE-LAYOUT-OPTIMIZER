"""Review old upload remnants. Dry run by default; never removes referenced data."""

import argparse
import re
import shutil
import time
from uuid import UUID

from app.config import MaintenanceSession, settings
from app.models import Dataset
from app.storage import storage
from sqlalchemy import select


def candidates(directory, referenced, cutoff, active_pending=None):
    active_pending = active_pending or set()
    for item in directory.glob(".upload-*"):
        if item.is_dir() and not item.is_symlink() and item.stat().st_mtime < cutoff:
            yield item
    for item in (directory / "sources").glob("*"):
        if item.is_symlink() or not re.fullmatch(
            r"[0-9a-f]{64}\.(csv|xlsx)", item.name
        ):
            continue
        checksum = item.stem
        if checksum not in referenced and item.stat().st_mtime < cutoff:
            yield item
            basket = directory / f"{checksum}.json"
            if (
                basket.is_file()
                and not basket.is_symlink()
                and basket.stat().st_mtime < cutoff
            ):
                yield basket
    for item in (directory / "pending").glob("*"):
        if item.is_symlink() or not re.fullmatch(r"[0-9a-f]{64}\.(csv|xlsx|zip)", item.name):
            continue
        if item.stem not in active_pending and item.stat().st_mtime < cutoff:
            yield item


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Remove only reviewed, unreferenced remnants older than 24 hours",
    )
    args = parser.parse_args()
    with MaintenanceSession() as session:
        referenced = set(session.scalars(select(Dataset.checksum)))
        active_pending = set(session.scalars(
            select(Dataset.checksum).where(Dataset.processing_status == "Processing")
        ))
        object_references = set()
        for summary in session.scalars(select(Dataset.summary)):
            if summary:
                object_references.update(key for key in (
                    summary.get("upload", {}).get("source_key"), summary.get("basket_key")
                ) if key)
        for item in candidates(settings.data_dir, referenced, time.time() - 86400, active_pending):
            print(
                ("Removing " if args.apply else "Would remove ")
                + str(item.relative_to(settings.data_dir))
            )
            if args.apply:
                if item.is_dir():
                    shutil.rmtree(item)
                else:
                    item.unlink(missing_ok=True)
        private_storage = storage()
        key_pattern = re.compile(
            r"[0-9a-f-]{36}/[0-9a-f-]{36}/[0-9a-f-]{36}/(source\.(csv|xlsx|zip)|baskets\.json)"
        )
        for key, created in private_storage.list_objects():
            if key in object_references or created >= time.time() - 86400:
                continue
            if not key_pattern.fullmatch(key):
                continue
            parts = key.split("/")
            try:
                for part in parts[:3]:
                    UUID(part)
            except ValueError:
                continue
            print(("Removing " if args.apply else "Would remove ") + key)
            if args.apply:
                private_storage.delete(key)
