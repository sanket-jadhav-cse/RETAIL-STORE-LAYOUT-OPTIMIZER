"""Copy legacy local artifacts into private storage without changing dataset identities.

Dry run by default. Run only where the original DATA_DIR files still exist.
"""

import argparse
from uuid import UUID, uuid4

from sqlalchemy import select

from app.config import MaintenanceSession, settings
from app.models import Dataset
from app.storage import object_key, storage


def migrate(apply=False):
    destination = storage()
    with MaintenanceSession() as session:
        for dataset in session.scalars(select(Dataset).order_by(Dataset.imported_at)):
            summary = dict(dataset.summary or {})
            upload = dict(summary.get("upload") or {})
            owner = dataset.owner_id or UUID(int=0)
            changed = False
            basket = settings.data_dir / f"{dataset.checksum}.json"
            if not summary.get("basket_key"):
                if basket.is_file():
                    print(f"{dataset.dataset_id}: basket available")
                    if apply:
                        key = object_key(owner, dataset.dataset_id, uuid4(), "baskets", "json")
                        digest, _ = destination.put(key, basket)
                        summary.update(basket_key=key, basket_sha256=digest)
                        changed = True
                elif dataset.processing_status == "Ready":
                    print(f"{dataset.dataset_id}: MISSING basket; recover the original artifact before cutover")
            if upload and not upload.get("source_key"):
                extension = upload.get("format")
                if extension in {"csv", "xlsx", "zip"}:
                    source = settings.data_dir / "sources" / f"{dataset.checksum}.{extension}"
                    if source.is_file():
                        print(f"{dataset.dataset_id}: source available")
                        if apply:
                            key = object_key(owner, dataset.dataset_id, uuid4(), "source", extension)
                            digest, _ = destination.put(key, source)
                            if upload.get("source_sha256") and digest != upload["source_sha256"]:
                                raise ValueError(f"Source checksum mismatch for {dataset.dataset_id}")
                            upload.update(source_key=key, source_sha256=digest)
                            summary["upload"] = upload
                            changed = True
                    else:
                        print(f"{dataset.dataset_id}: MISSING legacy source")
            if changed:
                dataset.summary = summary
                session.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    migrate(parser.parse_args().apply)
