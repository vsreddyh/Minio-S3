"""One-off backfill: original_sha256 for pre-dedup docs.

Usage (inside the backend container, which already carries the env):

    python3 -m app.sha256_backfill

Walks image docs missing ``original_sha256``, streams each object from
MinIO, and stores its SHA-256. Objects gone from MinIO are left unhashed
(they simply won't dedup until re-uploaded). Prints a summary and exits
nonzero on errors. Safe to re-run: docs that already have a hash are
skipped. Idempotent and read-only except for the $set.
"""

import hashlib
import os
import sys


def backfill_missing_hashes(db, minio_client, bucket: str) -> dict:
    """Hash every imageless-hash doc. Returns run stats; never raises."""
    stats = {"scanned": 0, "hashed": 0, "already": 0, "missing_objects": 0, "errors": 0}
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception as e:
        print(f"ERROR: cannot list images: {e}")
        stats["errors"] += 1
        return stats
    for d in docs:
        name = d.get("name")
        if not isinstance(name, str) or not name:
            continue
        stats["scanned"] += 1
        if d.get("original_sha256"):
            stats["already"] += 1
            continue
        try:
            obj = minio_client.get_object(bucket, name)
            try:
                digest = hashlib.sha256(obj.read()).hexdigest()
            finally:
                try:
                    obj.close()
                    obj.release_conn()
                except Exception:
                    pass
        except Exception:
            print(f"WARNING: object missing for {name!r}; leaving unhashed")
            stats["missing_objects"] += 1
            continue
        try:
            db.images.update_one(
                {"name": name}, {"$set": {"original_sha256": digest}}
            )
            stats["hashed"] += 1
        except Exception as e:
            print(f"ERROR: could not store hash for {name!r}: {e}")
            stats["errors"] += 1
    return stats


def build_clients():
    from pymongo import MongoClient
    from minio import Minio

    mongo_uri = os.getenv("MONGO_URI", "mongodb://admin:password123@localhost:27017")
    db_name = os.getenv("MONGO_DB", "minios3_db")
    mongo = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
    mongo.server_info()
    db = mongo[db_name]
    minio_client = Minio(
        os.getenv("MINIO_ENDPOINT", "localhost:9000"),
        access_key=os.getenv("MINIO_ACCESS_KEY", "minioadmin"),
        secret_key=os.getenv("MINIO_SECRET_KEY", "minioadmin"),
        secure=False,
    )
    minio_client.list_buckets()
    return db, minio_client


def main() -> int:
    try:
        db, minio_client = build_clients()
    except Exception as e:
        print(f"ERROR: services unreachable, aborting: {e}")
        return 2
    stats = backfill_missing_hashes(
        db, minio_client, os.getenv("MINIO_BUCKET", "newbucket")
    )
    print(f"sha256 backfill done: {stats}")
    return 0 if stats["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
