"""Popularity-driven storage tiering (issue #11).

Replaces the blind nightly mirror-all: on a schedule (00:00 via cron, see
``cronjob.sh``) every image is scored from engagement and placed:

    score = (likes * W_L + views * W_V) * 0.5 ** (age_days / halflife)

Recency comes from ``last_viewed_at`` (falling back to ``createdAt``).
Placement uses hysteresis so scores hovering near a boundary don't flap:

    score >= PROMOTE            -> hot (ensure S3 copy, serve S3-first)
    score <  DEMOTE             -> cold, dropping the S3 copy — but only
                                   when a MinIO copy exists (an S3-only
                                   last copy below promote stays s3)
    else, S3 copy exists        -> s3 (keep copy, serve MinIO-first)
    else                        -> cold

The ``hot`` rule keys off score even when only the S3 copy survives: a
high-score S3-only object is still served S3-first. ``s3`` therefore
always means "S3 copy exists, score below promote", with or without a
MinIO copy alongside.

MinIO is never deleted from by the worker: it stays the source of truth, so
nothing the worker places ends up in neither store (out-of-band deletes
can still strand an object — those are reported, not hidden). Redis
``signedurl:<name>`` entries are invalidated whenever placement or the
tier serving preference changes, since the preferred store moved.
"""

import os
from datetime import datetime, timezone

from .variants import variant_name

# Tunables (also documented in .env.example, forwarded in docker-compose.yml).
TIER_W_LIKES = "TIER_W_LIKES"
TIER_W_VIEWS = "TIER_W_VIEWS"
TIER_HALFLIFE_DAYS = "TIER_HALFLIFE_DAYS"
TIER_PROMOTE = "TIER_PROMOTE"
TIER_DEMOTE = "TIER_DEMOTE"

DEFAULTS = {
    TIER_W_LIKES: 3.0,
    TIER_W_VIEWS: 1.0,
    TIER_HALFLIFE_DAYS: 7.0,
    TIER_PROMOTE: 10.0,
    TIER_DEMOTE: 2.0,
}

TIERS = ("hot", "s3", "cold")


def _float_env(name: str, default: float, minimum: float = 0.0) -> float:
    """Bare-float env with a safe fallback (never crash the worker)."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        value = None
    if value is None or value < minimum:
        print(f"WARNING: invalid {name}={raw!r}; using default {default}")
        return default
    return value


def load_config() -> dict:
    """Read tunables from the environment."""
    return {name: _float_env(name, default) for name, default in DEFAULTS.items()}


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compute_score(
    likes,
    views,
    last_viewed_at,
    created_at,
    now: datetime,
    w_likes: float,
    w_views: float,
    halflife_days: float,
) -> float:
    """Engagement score with exponential time decay.

    Corrupt inputs degrade to 0.0 rather than raising: the worker must
    keep moving over a dirty collection.
    """
    try:
        base = _clean_count(likes) * w_likes + _clean_count(views) * w_views
        ref = _as_datetime(last_viewed_at) or _as_datetime(created_at) or now
        age_days = max(0.0, (now - ref).total_seconds() / 86400.0)
        factor = 0.5 ** (age_days / halflife_days) if halflife_days > 0 else 1.0
        return round(base * factor, 3)
    except Exception:
        return 0.0


def _clean_count(value) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(int(value), 0)


def decide_tier(score: float, has_s3: bool, promote: float, demote: float) -> str:
    """Hysteresis placement: promote at >= promote, demote below demote,
    otherwise keep the current placement (s3 mirror vs cold MinIO-only)."""
    if score >= promote:
        return "hot"
    if score < demote:
        return "cold"
    return "s3" if has_s3 else "cold"


_MISSING_CODES = {"NoSuchKey", "NoSuchBucket", "NoSuchObject", "NotFound", "404"}


def _is_missing_storage_error(e: Exception) -> bool:
    """True only for provable absence (S3Error code / boto error response).

    Anything else (timeouts, refused connections, denied) is *unknown*,
    never absence: placement must not move on it.
    """
    if getattr(e, "code", None) in _MISSING_CODES:
        return True
    response = getattr(e, "response", None)
    if isinstance(response, dict):
        err = response.get("Error", {})
        if isinstance(err, dict) and err.get("Code") in _MISSING_CODES:
            return True
    return False


def _check_minio(minio_client, bucket: str, name: str):
    """True/False/None = present / provably absent / unknown (outage)."""
    try:
        minio_client.stat_object(bucket, name)
        return True
    except Exception as e:
        return False if _is_missing_storage_error(e) else None


def _check_s3(s3_client, bucket: str, name: str):
    """True/False/None = present / provably absent / unknown (outage)."""
    try:
        s3_client.head_object(Bucket=bucket, Key=name)
        return True
    except Exception as e:
        return False if _is_missing_storage_error(e) else None


def _doc_variant(doc: dict) -> str | None:
    variant = doc.get("variant")
    return variant if isinstance(variant, str) and variant else None


def _copy_one_to_s3(minio_client, minio_bucket, s3_client, s3_bucket, name: str) -> None:
    # Content-Type comes from stat_object: real get_object returns a raw
    # HTTP response with no .content_type attribute (only getheader), so
    # reading the type off the object would silently drop it and S3 would
    # serve binary/octet-stream.
    try:
        stat = minio_client.stat_object(minio_bucket, name)
        content_type = getattr(stat, "content_type", None)
    except Exception:
        content_type = None
    obj = minio_client.get_object(minio_bucket, name)
    try:
        data = obj.read()
    finally:
        try:
            obj.close()
            obj.release_conn()
        except Exception:
            pass
    if not content_type:
        getheader = getattr(obj, "getheader", None)
        if callable(getheader):
            try:
                content_type = getheader("Content-Type")
            except Exception:
                content_type = None
    kwargs = {"Bucket": s3_bucket, "Key": name, "Body": data}
    if content_type:
        kwargs["ContentType"] = content_type
    s3_client.put_object(**kwargs)


def _delete_from_s3(s3_client, s3_bucket, name: str) -> None:
    s3_client.delete_object(Bucket=s3_bucket, Key=name)
    variant = variant_name(name)
    try:
        s3_client.delete_object(Bucket=s3_bucket, Key=variant)
    except Exception as e:
        print(f"WARNING: variant delete failed for {variant!r}: {e}")


def _invalidate(redis_client, name: str) -> None:
    if redis_client is None:
        return
    try:
        redis_client.delete(f"signedurl:{name}")
        # Variant URLs are cached under a derived key; dropping a
        # non-existent key is a no-op.
        redis_client.delete(f"signedurl:{variant_name(name)}:webp")
    except Exception as e:
        print(f"WARNING: redis invalidate failed for {name!r}: {e}")


def run_once(db, minio_client, s3_client, redis_client, cfg: dict,
             minio_bucket: str, s3_bucket: str) -> dict:
    """Score every image and converge placement. Returns run stats.

    Never raises on a per-doc failure: the error is logged and counted,
    so one bad object can't abort the nightly run.
    """
    stats = {"scanned": 0, "promoted": 0, "demoted": 0, "s3_only": 0, "errors": 0, "skipped": 0}
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception as e:
        print(f"ERROR: tiering run aborted, cannot list images: {e}")
        return stats
    now = _now()
    for d in docs:
        name = d.get("name")
        if not isinstance(name, str) or not name:
            print(f"WARNING: tiering skipping doc with unusable name: {name!r}")
            stats["errors"] += 1
            continue
        stats["scanned"] += 1
        try:
            score = compute_score(
                d.get("likes"),
                d.get("views"),
                d.get("last_viewed_at"),
                d.get("createdAt"),
                now,
                cfg[TIER_W_LIKES],
                cfg[TIER_W_VIEWS],
                cfg[TIER_HALFLIFE_DAYS],
            )
            # A None client means the store couldn't be checked at all
            # (unreachable at startup / creds missing): unknown, never
            # absent. Any unknown skips placement below.
            # A None client means "couldn't check", except S3 without
            # configured creds: S3 was never usable, so it cannot hold a
            # copy of ours — treat as absent. (MinIO has no unconfigured
            # state; a None MinIO client is always an outage.)
            s3_configured = bool(
                os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY")
            )
            has_minio = (
                _check_minio(minio_client, minio_bucket, name)
                if minio_client is not None
                else None
            )
            has_s3 = (
                _check_s3(s3_client, s3_bucket, name)
                if s3_client is not None
                else (None if s3_configured else False)
            )
            prev_tier = d.get("tier")
            if has_minio is None or has_s3 is None:
                # Outage, not absence: never move placement or report loss
                # on a blip. Score is still stored; tier is kept as-is.
                print(f"WARNING: {name!r} stores unreachable; skipping placement")
                stats["skipped"] += 1
                _store(db, name, score, None, prev_tier)
                continue
            if not has_minio and not has_s3:
                print(f"ERROR: {name!r} exists in neither store; leaving tier as-is")
                stats["errors"] += 1
                _store(db, name, score, None, prev_tier)
                # Placement changed out from under a possibly cached URL:
                # drop it so the next listing resolves null, not stale.
                _invalidate(redis_client, name)
                continue
            if not has_minio:
                # S3-only survivor (MinIO copy lost): tier by score as usual
                # (hot stays S3-first, which is also the only way to serve
                # it); never purge the last copy.
                print(f"WARNING: {name!r} missing from MinIO; tiering as s3-only")
                stats["s3_only"] += 1
                tier = "hot" if score >= cfg[TIER_PROMOTE] else "s3"
                _store(db, name, score, tier)
                if prev_tier != tier:
                    _invalidate(redis_client, name)
                continue
            tier = decide_tier(
                score, has_s3, cfg[TIER_PROMOTE], cfg[TIER_DEMOTE]
            )
            moved = False
            if tier == "hot":
                if s3_client is None:
                    # S3 not configured: nothing to copy to and nothing to
                    # delete. Keep the tier, record the score; placement
                    # converges once S3 is configured. Not an error.
                    _store(db, name, score, None, prev_tier)
                    continue
                if not has_s3:
                    _copy_one_to_s3(minio_client, minio_bucket, s3_client, s3_bucket, name)
                    moved = True
                    stats["promoted"] += 1
                # Variant rides along: doc metadata if present, else the
                # derived sibling name. A past blip may have copied the
                # original without its variant — retry independently.
                variant = _doc_variant(d) or variant_name(name)
                if _check_minio(minio_client, minio_bucket, variant) is True:
                    if _check_s3(s3_client, s3_bucket, variant) is False:
                        _copy_one_to_s3(minio_client, minio_bucket, s3_client, s3_bucket, variant)
                        moved = True
            elif tier == "cold" and has_s3:
                _delete_from_s3(s3_client, s3_bucket, name)
                stats["demoted"] += 1
                moved = True
            _store(db, name, score, tier)
            if moved or tier != prev_tier:
                # Placement or serving preference changed: drop the cached
                # URL, which may point at the previously preferred store.
                _invalidate(redis_client, name)
        except Exception as e:
            print(f"ERROR: tiering failed for {name!r}: {e}")
            stats["errors"] += 1
    return stats


def _store(db, name: str, score: float, tier, fallback=None) -> None:
    """Persist score + tier. When the worker couldn't converge placement
    (e.g. S3 unreachable), keep the pre-existing valid tier instead of
    recording a tier the stores don't reflect; default to cold."""
    if tier not in TIERS:
        tier = fallback if fallback in TIERS else "cold"
    try:
        db.images.update_one(
            {"name": name}, {"$set": {"score": score, "tier": tier}}
        )
    except Exception as e:
        print(f"WARNING: could not store tier for {name!r}: {e}")


def _redis_url() -> str:
    """REDIS_URL, else the legacy mc-job vars, else the API default."""
    if os.getenv("REDIS_URL"):
        return os.environ["REDIS_URL"]
    if (
        os.getenv("REDIS_HOST")
        or os.getenv("REDIS_PORT")
        or os.getenv("REDIS_PASSWORD")
    ):
        host = os.getenv("REDIS_HOST", "127.0.0.1")
        port = os.getenv("REDIS_PORT", "6379")
        password = os.getenv("REDIS_PASSWORD", "")
        if password:
            return f"redis://:{password}@{host}:{port}/0"
        return f"redis://{host}:{port}/0"
    return "redis://:redispassword123@localhost:6379/0"


def _aws_region() -> str:
    return (
        os.getenv("AWS_REGION")
        or os.getenv("AWS_DEFAULT_REGION")
        or "us-west-2"
    )


def build_clients():
    """Construct service clients from the environment (same vars as the API)."""
    from pymongo import MongoClient
    from pymongo.errors import ServerSelectionTimeoutError
    from minio import Minio
    import boto3
    import redis

    mongo_uri = os.getenv("MONGO_URI", "mongodb://admin:password123@localhost:27017")
    db_name = os.getenv("MONGO_DB", "minios3_db")
    try:
        mongo = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
        mongo.server_info()
        db = mongo[db_name]
    except (ServerSelectionTimeoutError, Exception) as e:
        print(f"ERROR: MongoDB unreachable ({e}); aborting tiering run")
        raise SystemExit(2)

    try:
        minio_client = Minio(
            os.getenv("MINIO_ENDPOINT", "localhost:9000"),
            access_key=os.getenv("MINIO_ACCESS_KEY", "minioadmin"),
            secret_key=os.getenv("MINIO_SECRET_KEY", "minioadmin"),
            secure=False,
        )
        minio_client.list_buckets()
    except Exception as e:
        print(f"WARNING: MinIO unreachable ({e}); run continues, promotes skipped")
        minio_client = None

    if os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY"):
        try:
            s3_client = boto3.client(
                "s3",
                aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID"),
                aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
                region_name=_aws_region(),
            )
            s3_client.list_buckets()
        except Exception as e:
            print(f"WARNING: S3 unreachable ({e}); run continues, S3 writes skipped")
            s3_client = None
    else:
        print("WARNING: AWS credentials missing; S3 placement skipped")
        s3_client = None

    try:
        redis_client = redis.from_url(_redis_url(), decode_responses=True)
        redis_client.ping()
    except Exception as e:
        print(f"WARNING: Redis unreachable ({e}); URL invalidation skipped")
        redis_client = None

    return db, minio_client, s3_client, redis_client


def main() -> int:
    cfg = load_config()
    print(f"tiering config: {cfg}")
    db, minio_client, s3_client, redis_client = build_clients()
    stats = run_once(
        db,
        minio_client,
        s3_client,
        redis_client,
        cfg,
        os.getenv("MINIO_BUCKET", "newbucket"),
        os.getenv("AWS_S3_BUCKET", "minioands3"),
    )
    print(f"tiering done: {stats}")
    return 0 if stats["errors"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
