"""One-off backfill: original_sha256 for pre-dedup docs.

Usage (inside the backend container, which already carries the env):

    python3 -m app.sha256_backfill [--prune-missing]

Walks image docs missing ``original_sha256``, streams each object from
MinIO, and stores its SHA-256. Objects gone from MinIO cannot be hashed:
by default they are left unhashed (and reported), since a later
re-upload cannot match them to anything. Pass ``--prune-missing`` to
delete those dead docs instead (they 404 everywhere; nothing references
their bytes).

Identical bytes under two docs are converged, not duplicated: the first
doc keeps the hash and absorbs the other's engagement (canonical voter
set, summed views); the duplicate doc is deleted along with its
unreferenced MinIO objects (and S3 copies when reachable). Safe to
re-run; already hashed docs are checked for duplicates too. Prints a
summary and exits nonzero on errors.
"""

import hashlib
import os
import sys

from app.main import _display_views, _voter_ids


def _doc_variant(doc):
    variant = doc.get("variant")
    return variant if isinstance(variant, str) and variant else None


def _merge_into_keeper(db, keeper_name, dup, minio_client, minio_bucket,
                       s3_client, s3_bucket, stats):
    """Fold a duplicate doc's engagement into the keeper and delete the
    duplicate's doc + unreferenced bytes. Best-effort per step; errors
    are logged and counted, never raised."""
    keeper = db.images.find_one({"name": keeper_name})
    if keeper is None:
        return False

    def _as_list(value):
        return value if isinstance(value, list) else []

    voters = _voter_ids(_as_list(keeper.get("liked_by")) + _as_list(dup.get("liked_by")))
    views = _display_views({"views": keeper.get("views")}) + _display_views({"views": dup.get("views")})
    try:
        db.images.update_one(
            {"name": keeper_name},
            {"$set": {"liked_by": voters, "likes": len(voters), "views": max(views, 0)}},
        )
    except Exception as e:
        print(f"ERROR: could not merge engagement into {keeper_name!r}: {e}")
        stats["errors"] += 1
        return False
    for obj_name in [dup.get("name"), _doc_variant(dup)]:
        if not obj_name:
            continue
        try:
            minio_client.remove_object(minio_bucket, obj_name)
        except Exception as e:
            print(f"WARNING: minio delete failed for {obj_name!r}: {e}")
        if s3_client is not None and s3_bucket:
            try:
                s3_client.delete_object(Bucket=s3_bucket, Key=obj_name)
            except Exception as e:
                print(f"WARNING: s3 delete failed for {obj_name!r}: {e}")
    try:
        db.images.delete_one({"name": dup.get("name")})
    except Exception as e:
        print(f"ERROR: could not delete duplicate doc {dup.get('name')!r}: {e}")
        stats["errors"] += 1
        return False
    return True


def backfill_missing_hashes(db, minio_client, minio_bucket: str,
                            s3_client=None, s3_bucket=None,
                            prune_missing: bool = False) -> dict:
    """Hash every hashless doc; converge byte-identical duplicates.

    Tracks digests seen this run so reverse-order runs (no unique index
    yet) converge too, instead of merely erroring on the second $set.
    With prune_missing=True, hashless docs whose objects are gone are
    deleted instead of skipped (they 404 everywhere and can never match
    a re-upload). Returns run stats; never raises.
    """
    stats = {
        "scanned": 0,
        "hashed": 0,
        "already": 0,
        "missing_objects": 0,
        "merged": 0,
        "pruned": 0,
        "errors": 0,
    }
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception as e:
        print(f"ERROR: cannot list images: {e}")
        stats["errors"] += 1
        return stats
    seen = {}
    for d in docs:
        name = d.get("name")
        if not isinstance(name, str) or not name:
            continue
        stats["scanned"] += 1
        if d.get("original_sha256"):
            # Already hashed — but a duplicate hash is still a duplicate:
            # keep the first doc as keeper and converge the rest, so a
            # later _ensure_upload_index stops failing on duplicate keys.
            keeper = seen.get(d["original_sha256"])
            if keeper is not None and keeper != name:
                if _merge_into_keeper(db, keeper, d, minio_client, minio_bucket, s3_client, s3_bucket, stats):
                    stats["merged"] += 1
                continue
            seen.setdefault(d["original_sha256"], name)
            stats["already"] += 1
            continue
        try:
            obj = minio_client.get_object(minio_bucket, name)
            try:
                digest = hashlib.sha256(obj.read()).hexdigest()
            finally:
                try:
                    obj.close()
                    obj.release_conn()
                except Exception:
                    pass
        except Exception:
            if prune_missing:
                try:
                    db.images.delete_one({"name": name})
                    stats["pruned"] += 1
                    print(f"WARNING: pruned dead doc without object: {name!r}")
                except Exception as e:
                    print(f"ERROR: could not prune dead doc {name!r}: {e}")
                    stats["errors"] += 1
            else:
                print(f"WARNING: object missing for {name!r}; leaving unhashed")
                print("  (re-run with --prune-missing to delete such dead docs)")
                stats["missing_objects"] += 1
            continue
        keeper = seen.get(digest)
        if keeper is not None and keeper != name:
            if _merge_into_keeper(db, keeper, d, minio_client, minio_bucket,
                                  s3_client, s3_bucket, stats):
                stats["merged"] += 1
            continue
        seen.setdefault(digest, name)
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
    s3_client = None
    if os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY"):
        try:
            import boto3

            s3_client = boto3.client(
                "s3",
                aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
                region_name=os.getenv("AWS_REGION", "us-west-2"),
            )
            s3_client.list_buckets()
        except Exception as e:
            print(f"WARNING: S3 unreachable, skipping S3 cleanup: {e}")
            s3_client = None
    return db, minio_client, s3_client


def main(argv=None) -> int:
    prune = "--prune-missing" in (argv if argv is not None else sys.argv[1:])
    if prune:
        print("prune mode: hashless docs without objects will be deleted")
    try:
        db, minio_client, s3_client = build_clients()
    except Exception as e:
        print(f"ERROR: services unreachable, aborting backfill: {e}")
        return 2
    stats = backfill_missing_hashes(
        db, minio_client, os.getenv("MINIO_BUCKET", "newbucket"),
        s3_client, os.getenv("AWS_S3_BUCKET", "minioands3"),
        prune_missing=prune,
    )
    print(f"sha256 backfill done: {stats}")
    return 0 if stats["errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
