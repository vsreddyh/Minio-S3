from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from typing import List
from datetime import datetime, timedelta
import asyncio
import hashlib
import ipaddress
import os
import time
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError, ServerSelectionTimeoutError
from minio import Minio
from minio.error import S3Error
from fastapi import UploadFile, File, Form, status
from fastapi.responses import JSONResponse, StreamingResponse
from uuid import uuid4
import io
import boto3
from botocore.exceptions import ClientError
import redis

from .schemas import Image, ImageOut, LikeResponse, ViewResponse
from .tiering import _aws_region, _redis_url
from . import variants
from . import auth
from .schemas import RegisterIn, LoginIn, TokenOut


MONGO_URI = os.getenv("MONGO_URI", "mongodb://admin:password123@localhost:27017")
DB_NAME = os.getenv("MONGO_DB", "minios3_db")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "newbucket")
# Browser-reachable MinIO endpoint used ONLY for signing presigned URLs.
# The service endpoint above is compose-internal (minio:9000) and does not
# resolve in browsers, so signing with it yields broken images everywhere
# (gallery, lightbox, <picture> sources). Point this at a URL the browser
# can reach (default localhost:9000 for local dev; a tunnel host or domain
# with MINIO_PUBLIC_SECURE=true in deployed setups).
MINIO_PUBLIC_ENDPOINT = os.getenv("MINIO_PUBLIC_ENDPOINT", "localhost:9000")
# NOTE: TLS is resolved per call by _public_secure() (explicit
# MINIO_PUBLIC_SECURE wins, else inferred from an https:// endpoint),
# so there is deliberately no import-time MINIO_PUBLIC_SECURE constant.


def _public_endpoint() -> str:
    """Effective public endpoint (host:port, no scheme)."""
    raw = os.getenv("MINIO_PUBLIC_ENDPOINT", "localhost:9000") or ""
    raw = raw.strip()
    if "://" in raw:
        raw = raw.split("://", 1)[1].strip()
    return raw or "localhost:9000"


def _public_scheme() -> str:
    """Scheme hint from a full-URL MINIO_PUBLIC_ENDPOINT, else ''."""
    raw = (os.getenv("MINIO_PUBLIC_ENDPOINT", "") or "").strip().lower()
    if raw.startswith("https://"):
        return "https"
    if raw.startswith("http://"):
        return "http"
    return ""


def _public_secure() -> bool:
    """TLS for presigned URLs: explicit MINIO_PUBLIC_SECURE wins, else
    infer from an https:// endpoint (unset + plain host means http)."""
    raw = os.getenv("MINIO_PUBLIC_SECURE")
    if raw is not None:
        return raw.strip().lower() == "true"
    return _public_scheme() == "https"


def _split_url(url: str):
    """(scheme, host, port) with scheme/port defaults filled in."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    return scheme, host, port


def _is_stale_cached_url(url: str) -> bool:
    """True for MinIO URLs that no longer match the current public endpoint.

    Compares scheme + host + port, so port-only rotations and http/https
    flips re-sign instead of serving unreachable or mixed-content URLs.
    S3 presigned URLs (amazonaws hosts) are never judged here.
    """
    try:
        scheme, host, port = _split_url(url)
    except Exception:
        return False
    if not host or _is_s3_host(host):
        return False
    try:
        exp_scheme = "https" if _public_secure() else "http"
        from urllib.parse import urlparse

        exp = urlparse("//" + _public_endpoint())
        exp_host = (exp.hostname or "").lower()
        exp_port = exp.port or (443 if exp_scheme == "https" else 80)
    except Exception:
        return False
    if not exp_host:
        return False
    return (scheme, host, port) != (exp_scheme, exp_host, exp_port)


def _is_s3_host(host: str) -> bool:
    return host == "s3.amazonaws.com" or host.endswith(
        (".amazonaws.com", ".amazonaws.com.cn")
    )

# AWS S3 Configuration (fallback)
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")
AWS_REGION = _aws_region()
AWS_S3_BUCKET = os.getenv("AWS_S3_BUCKET", "minioands3")
# Redis configuration (explicit URL else legacy host/port/password vars)
REDIS_URL = _redis_url()
# print(f"AWS S3 Config: {AWS_ACCESS_KEY_ID}, {AWS_REGION}, {AWS_S3_BUCKET}")

# Likes rate limit: max state-changing like/unlike actions per caller per window.
def _int_env(name: str, default: int, minimum: int = 1) -> int:
    """Bare-int env with a safe fallback: empty/missing/typo'd values warn
    and use the default instead of crashing the import (and the boot).
    Values below `minimum` (e.g. 0/negative limit or window, which would
    brick or silently disable limiting) also warn and fall back."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        value = None
    if value is None or value < minimum:
        print(f"WARNING: invalid {name}={raw!r}; using default {default}")
        return default
    return value


LIKE_RATE_LIMIT = _int_env("LIKE_RATE_LIMIT", 30)
LIKE_RATE_WINDOW_S = _int_env("LIKE_RATE_WINDOW_S", 60)
# In-memory fallback when Redis is unavailable (per-process only).
_like_rate_buckets: dict = {}

# View-beacon cooldown: repeat views from the same caller for the same
# image inside the window don't increment (refresh-spam guard).
VIEW_COOLDOWN_S = _int_env("VIEW_COOLDOWN_S", 300)
# In-memory fallback when Redis is unavailable: (name, caller) -> timestamp.
_view_cooldown: dict = {}

# CIDRs of reverse proxies whose X-Forwarded-For may be trusted (comma
# separated, e.g. "10.0.0.0/8, 172.16.0.0/12"). Empty by default: XFF is
# ignored and the direct peer IP identifies the caller. Only set this when
# the backend is actually behind those proxies, otherwise anyone can mint
# identities via a spoofed header.
def _parse_trusted_proxy_cidrs(raw: str | None = None) -> list:
    parsed = os.getenv("TRUSTED_PROXY_CIDRS", "") if raw is None else raw
    nets = []
    for part in parsed.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            # Loud skip: a silent drop would collapse a proxied deployment
            # to one shared identity with no hint why.
            print(f"WARNING: ignoring invalid TRUSTED_PROXY_CIDRS entry: {part!r}")
    return nets


_TRUSTED_PROXY_NETS = _parse_trusted_proxy_cidrs()

app = FastAPI(title="minios3 Backend - FastAPI")

# Add CORS middleware to allow frontend requests
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",  # Vite default port
        "http://127.0.0.1:5173",  # Alternative localhost
        "http://localhost:3000",  # React dev server alternative
        "http://127.0.0.1:3000",
        "*",  # Allow all origins
    ],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["*"],
)

# We'll store the client on app.state


@app.on_event("startup")
def startup_db_client():
    try:
        client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=2000)
        # force a server selection to fail fast if not available
        client.server_info()
        app.state.mongo_client = client
        app.state.db = client[DB_NAME]
    except ServerSelectionTimeoutError:
        # If Mongo isn't available, mark as None. No in-memory fallback.
        app.state.mongo_client = None
        app.state.db = None
    # initialize MinIO client
    try:
        mc = Minio(
            MINIO_ENDPOINT,
            access_key=MINIO_ACCESS_KEY,
            secret_key=MINIO_SECRET_KEY,
            secure=False,
        )
        # test connection by listing buckets (will raise on failure)
        mc.list_buckets()
        app.state.minio_client = mc
    except Exception:
        app.state.minio_client = None
    # Presign-only client for browser-reachable URLs. No connection test:
    # presigning is offline HMAC, and the public hostname may not resolve
    # from inside the container. Region is pinned so no metadata lookup
    # is attempted.
    raw_public = os.getenv("MINIO_PUBLIC_ENDPOINT", "") or ""
    if "://" in raw_public:
        print(
            "WARNING: MINIO_PUBLIC_ENDPOINT should be host:port without a "
            f"scheme; using {_public_endpoint()!r}"
            + (
                " with https (set MINIO_PUBLIC_SECURE=true explicitly)"
                if _public_scheme() == "https"
                else ""
            )
        )
    try:
        app.state.minio_presign_client = Minio(
            _public_endpoint(),
            access_key=MINIO_ACCESS_KEY,
            secret_key=MINIO_SECRET_KEY,
            secure=_public_secure(),
            region=os.getenv("MINIO_REGION", "us-east-1"),
        )
    except Exception as e:
        print(f"WARNING: bad MINIO_PUBLIC_ENDPOINT ({e}); signing with service endpoint")
        app.state.minio_presign_client = None

    # initialize AWS S3 client (fallback)
    try:
        if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
            s3_client = boto3.client(
                "s3",
                aws_access_key_id=AWS_ACCESS_KEY_ID,
                aws_secret_access_key=AWS_SECRET_ACCESS_KEY,
                region_name=AWS_REGION,
            )
            # test connection by listing buckets
            s3_client.list_buckets()
            app.state.s3_client = s3_client
        else:
            app.state.s3_client = None
    except Exception:
        app.state.s3_client = None

    # initialize Redis client (cache)
    try:
        r = redis.from_url(REDIS_URL, decode_responses=True)
        # ping to ensure connection
        r.ping()
        app.state.redis = r
    except Exception:
        app.state.redis = None

    _ensure_likes_fields()
    _ensure_views_fields()
    _ensure_tiering_fields()
    _ensure_variant_fields()
    _ensure_upload_index(getattr(app.state, "db", None))
    auth.ensure_user_index(getattr(app.state, "db", None))


def _ensure_upload_index(db) -> bool:
    """Unique sparse index on original_sha256 for upload dedup.

    Sparse: legacy docs without the field don't collide with each other.
    Attempted on every upload (idempotent no-op once present) rather than
    cached: a dropped index or a new DB handle is picked up immediately
    instead of silently disabling dedup. Uploads proceed regardless of
    the outcome — frictionless ingestion wins over a temporarily open
    race window (leftovers converge via python3 -m app.sha256_backfill).
    """
    if db is None:
        return False
    try:
        db.images.create_index("original_sha256", unique=True, sparse=True)
    except Exception as e:
        print(
            f"WARNING: could not create images.original_sha256 index ({e}); "
            "uploads continue without dedup protection until it exists"
        )
        return False
    return True


def _ensure_variant_fields() -> None:
    """Persisted defaults for docs predating variants (#13).

    variant must be a non-empty string or None; byte counts must be
    non-negative ints; bytes_saved must equal original - variant (or 0
    without a variant). Best-effort; never breaks startup.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception:
        return
    for d in docs:
        variant = d.get("variant")
        clean_variant = variant if isinstance(variant, str) and variant else None
        clean = {"variant": clean_variant}
        for field in ("variant_bytes", "original_bytes"):
            value = d.get(field)
            clean[field] = (
                value
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else 0
            )
        if clean_variant is None:
            clean["bytes_saved"] = 0
        else:
            saved = d.get("bytes_saved")
            clean["bytes_saved"] = (
                saved
                if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 0
                else max(clean["original_bytes"] - clean["variant_bytes"], 0)
            )
        if any(d.get(k) != v for k, v in clean.items()):
            try:
                db.images.update_one({"name": d["name"]}, {"$set": clean})
            except Exception:
                pass


def _ensure_tiering_fields() -> None:
    """Persisted defaults for docs predating the tiering worker (#11).

    tier not in (hot/s3/cold) -> cold; score missing/wrong-typed/negative
    -> 0.0. Best-effort; never breaks startup. The worker recomputes real
    values on its next run.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception:
        return
    for d in docs:
        tier = d.get("tier")
        score = d.get("score")
        clean_tier = tier if tier in ("hot", "s3", "cold") else "cold"
        clean_score = (
            score
            if isinstance(score, (int, float))
            and not isinstance(score, bool)
            and score >= 0
            else 0.0
        )
        if tier != clean_tier or score != clean_score:
            try:
                db.images.update_one(
                    {"name": d["name"]},
                    {"$set": {"tier": clean_tier, "score": float(clean_score)}},
                )
            except Exception:
                pass


def _ensure_views_fields() -> None:
    """Persisted reconcile for docs predating (or corrupted since) views.

    Rewrites docs whose `views` is missing, wrong-typed, or negative, and
    drops non-datetime `last_viewed_at`, so stored docs match the API and
    direct-Mongo consumers (#11). Best-effort; never breaks startup.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception:
        return
    for d in docs:
        views = d.get("views")
        last_viewed = d.get("last_viewed_at")
        clean_views = (
            views
            if isinstance(views, int) and not isinstance(views, bool) and views >= 0
            else 0
        )
        clean_viewed = last_viewed if last_viewed is None or isinstance(
            last_viewed, datetime
        ) else None
        if views != clean_views or last_viewed != clean_viewed:
            try:
                db.images.update_one(
                    {"name": d["name"]},
                    {"$set": {"views": clean_views, "last_viewed_at": clean_viewed}},
                )
            except Exception:
                pass


def _ensure_likes_fields() -> None:
    """Persisted reconcile for docs predating (or corrupted since) likes.

    Rewrites every doc whose `likes`/`liked_by` is missing, wrong-typed,
    negative, divergent, or holding duplicates/junk, so stored docs match
    what the API returns and what direct-Mongo consumers (#11) read. Runs
    at startup; failures are swallowed so a half-reachable Mongo never
    breaks boot. Small one-time pass over the image collection.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception:
        return
    for d in docs:
        voters = _voter_ids(d.get("liked_by"))
        likes = d.get("likes")
        # bool is an int subclass; True/False are not valid counts.
        if (
            isinstance(likes, bool)
            or not isinstance(likes, int)
            or likes != len(voters)
            or d.get("liked_by") != voters
        ):
            try:
                db.images.update_one(
                    {"name": d["name"]},
                    {"$set": {"likes": len(voters), "liked_by": voters}},
                )
            except Exception:
                pass


@app.on_event("shutdown")
def shutdown_db_client():
    client = getattr(app.state, "mongo_client", None)
    if client:
        client.close()


def _voter_ids(value) -> list:
    """Canonical voter list: deduped strings, order-preserving.

    `liked_by` is conceptually a set but stored as a list; legacy or
    hand-edited docs may hold duplicates or junk. Every count in the API
    derives from this, so duplicates can never inflate the signal and
    junk entries can never 500 a membership test.
    """
    if not isinstance(value, list):
        return []
    voters = []
    for v in value:
        # Strip padding: " a" must not count as distinct from "a", and a
        # padded entry could otherwise never match a real caller id.
        s = v.strip() if isinstance(v, str) else ""
        if s and s not in voters:
            voters.append(s)
    return voters


def _caller_identity(request: Request) -> str:
    """Pre-auth per-caller id.

    Default: the direct peer IP. X-Forwarded-For is honored only when the
    peer itself is a configured trusted proxy (TRUSTED_PROXY_CIDRS), and
    then the rightmost untrusted entry wins: appending proxies put the
    real client IP just left of the proxy chain, so a spoofed leftmost
    entry can never be selected. Proxies must append (the default), not
    blindly pass client headers through. Behind NAT (or the "anonymous"
    fallback) several humans can share one id. This identity now feeds
    the anonymous view cooldown only; likes are per signed-in user (#14),
    so proxy tuning here must not be read as like-identity tuning.
    """
    client = getattr(request, "client", None) if request else None
    peer = getattr(client, "host", None) or "anonymous"
    if peer == "anonymous":
        return peer
    try:
        peer_trusted = any(
            ipaddress.ip_address(peer) in net for net in _TRUSTED_PROXY_NETS
        )
    except ValueError:
        return peer
    if not peer_trusted:
        return peer
    forwarded = request.headers.get("x-forwarded-for") if request else None
    if forwarded:
        chain = [p.strip() for p in forwarded.split(",") if p.strip()]
        for raw in reversed(chain):
            try:
                ip = ipaddress.ip_address(raw)
            except ValueError:
                continue
            if not any(ip in net for net in _TRUSTED_PROXY_NETS):
                return str(ip)
    return peer


def _display_likes(doc: dict) -> int:
    """Likes count safe to return: never 500s, never negative.

    Derived from the canonical voter list, so GET returns exactly what
    the like/unlike endpoints return after their reconcile — including
    for corrupt shapes (non-list `liked_by` reads as 0 on both paths).
    GET stays side-effect-free; persistence of the heal happens at
    startup and on write paths.
    """
    return len(_voter_ids(doc.get("liked_by")))


def _display_views(doc: dict) -> int:
    """Views count safe to return and resolve: never 500s, never negative."""
    views = doc.get("views")
    if isinstance(views, bool) or not isinstance(views, int) or views < 0:
        return 0
    return views


def _check_view_cooldown(name: str, caller: str) -> bool:
    """True when this view may be counted (first hit in the window).

    Redis SET NX with expiry is the real gate; the in-memory map is a
    best-effort fallback (swept when it grows). Never raises: on any
    error the view counts (fail-open keeps the beacon honest about
    real displays rather than dropping them).
    """
    key = f"views:cooldown:{name}:{caller}"
    r = getattr(app.state, "redis", None)
    if r is not None:
        try:
            return bool(r.set(key, 1, ex=VIEW_COOLDOWN_S, nx=True))
        except Exception:
            pass
    now = time.monotonic()
    if len(_view_cooldown) > 1000:
        cutoff = now - VIEW_COOLDOWN_S
        for other in list(_view_cooldown):
            if _view_cooldown[other] <= cutoff:
                del _view_cooldown[other]
    # Missing entry must count: a 0.0 default would suppress every first
    # view until uptime exceeds the window (monotonic() starts near 0).
    last = _view_cooldown.get((name, caller))
    if last is None or now - last >= VIEW_COOLDOWN_S:
        _view_cooldown[(name, caller)] = now
        return True
    return False


def _check_like_rate_limit(caller: str) -> None:
    """Cap state-changing like/unlike actions per caller. Raises 429 when exceeded.

    One shared bucket for like+unlike (callers pass the bare identity).
    Redis is the real limiter; the in-memory map is best-effort fallback
    only (per-process, so the effective limit multiplies by worker count
    while Redis is down).
    """
    r = getattr(app.state, "redis", None)
    if r is not None:
        try:
            key = f"likes:ratelimit:{caller}"
            # SET NX with expiry first so the window key always carries a
            # TTL; a pre-existing key without one is repaired below. Either
            # way the key can never get stuck expiring never -> no caller
            # can be 429'd forever by a torn write.
            r.set(key, 0, ex=LIKE_RATE_WINDOW_S, nx=True)
            count = r.incr(key)
            if r.ttl(key) == -1:
                r.expire(key, LIKE_RATE_WINDOW_S)
            if count > LIKE_RATE_LIMIT:
                raise HTTPException(
                    status_code=429, detail="Rate limit exceeded, try again later"
                )
            return
        except HTTPException:
            raise
        except Exception:
            pass  # fall through to in-memory bucket
    now = time.monotonic()
    cutoff = now - LIKE_RATE_WINDOW_S
    # Opportunistic sweep so caller keys cannot accumulate while Redis is
    # down: drop every bucket whose whole window has expired.
    for other in list(_like_rate_buckets):
        if other == caller:
            continue
        live = [t for t in _like_rate_buckets[other] if t > cutoff]
        if live:
            _like_rate_buckets[other] = live
        else:
            del _like_rate_buckets[other]
    bucket = _like_rate_buckets.get(caller)
    if bucket is None:
        bucket = []
        _like_rate_buckets[caller] = bucket
    # Timestamps are append-ordered, so expired entries are a prefix.
    bucket[:] = [t for t in bucket if t > cutoff]
    if len(bucket) >= LIKE_RATE_LIMIT:
        raise HTTPException(
            status_code=429, detail="Rate limit exceeded, try again later"
        )
    bucket.append(now)


@app.get("/")
def read_root():
    return {"message": "Hello from backend"}


@app.get("/health")
def health_check():
    """Health check endpoint that returns the status of all services."""
    health_status = {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "services": {
            "mongodb": {"status": "unknown", "details": None},
            "minio": {"status": "unknown", "details": None},
            "aws_s3": {"status": "unknown", "details": None},
            "redis": {"status": "unknown", "details": None},
        },
    }

    # Check MongoDB
    try:
        if app.state.db is not None:
            # Try a simple operation to verify connection
            app.state.db.command("ping")
            health_status["services"]["mongodb"]["status"] = "healthy"
            health_status["services"]["mongodb"]["details"] = f"Connected to {DB_NAME}"
        else:
            health_status["services"]["mongodb"]["status"] = "unavailable"
            health_status["services"]["mongodb"][
                "details"
            ] = "MongoDB client not initialized"
    except Exception as e:
        health_status["services"]["mongodb"]["status"] = "error"
        health_status["services"]["mongodb"]["details"] = str(e)

    # Check MinIO
    try:
        minio_client = getattr(app.state, "minio_client", None)
        if minio_client is not None:
            # Try to list buckets to verify connection
            minio_client.list_buckets()
            health_status["services"]["minio"]["status"] = "healthy"
            health_status["services"]["minio"][
                "details"
            ] = f"Connected to {MINIO_ENDPOINT}"
        else:
            health_status["services"]["minio"]["status"] = "unavailable"
            health_status["services"]["minio"][
                "details"
            ] = "MinIO client not initialized"
    except Exception as e:
        health_status["services"]["minio"]["status"] = "error"
        health_status["services"]["minio"]["details"] = str(e)

    # Check AWS S3
    try:
        s3_client = getattr(app.state, "s3_client", None)
        if s3_client is not None:
            # Try to list buckets to verify connection
            s3_client.list_buckets()
            health_status["services"]["aws_s3"]["status"] = "healthy"
            health_status["services"]["aws_s3"][
                "details"
            ] = f"Connected to S3 in {AWS_REGION}"
        else:
            health_status["services"]["aws_s3"]["status"] = "unavailable"
            health_status["services"]["aws_s3"][
                "details"
            ] = "AWS S3 client not initialized (credentials may be missing)"
    except Exception as e:
        health_status["services"]["aws_s3"]["status"] = "error"
        health_status["services"]["aws_s3"]["details"] = str(e)

    # Check Redis
    try:
        r = getattr(app.state, "redis", None)
        if r is not None:
            r.ping()
            health_status["services"]["redis"]["status"] = "healthy"
            health_status["services"]["redis"]["details"] = f"Connected to {REDIS_URL}"
        else:
            health_status["services"]["redis"]["status"] = "unavailable"
            health_status["services"]["redis"][
                "details"
            ] = "Redis client not initialized"
    except Exception as e:
        health_status["services"]["redis"]["status"] = "error"
        health_status["services"]["redis"]["details"] = str(e)

    # Determine overall health status
    service_statuses = [
        service["status"] for service in health_status["services"].values()
    ]

    if "error" in service_statuses:
        health_status["status"] = "degraded"
    elif all(status in ["healthy", "unavailable"] for status in service_statuses):
        # At least MongoDB should be healthy for basic functionality
        if health_status["services"]["mongodb"]["status"] == "healthy":
            health_status["status"] = "healthy"
        else:
            health_status["status"] = "degraded"
    else:
        health_status["status"] = "degraded"

    # Return appropriate HTTP status code
    if health_status["status"] == "healthy":
        return health_status
    else:
        raise HTTPException(status_code=503, detail=health_status)


@app.get("/images", response_model=List[ImageOut])
def list_images():
    """Return all image metadata from MongoDB.

    Returns 503 if the database isn't available.
    """
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")

    try:
        docs = list(app.state.db.images.find({}, {"_id": 0}))
    except Exception as e:
        # Half-reachable Mongo (configured but timing out): 503 like a
        # missing DB, never a 500 — the frontend keys off 503.
        print(f"image listing read failed: {e}")
        raise HTTPException(status_code=503, detail="Database not available")

    def cache_key(name: str) -> str:
        return f"signedurl:{name}"

    def signed_url_for(obj_name: str, prefer_s3: bool, cache_suffix: str = ""):
        """Tier-aware presigned URL with Redis cache. Never raises: None on
        any failure (missing object, unreachable store, cache error)."""
        r = getattr(app.state, "redis", None)
        minio_client = getattr(app.state, "minio_client", None)
        # Sign with the browser-reachable endpoint; the service client only
        # probes existence. Falls back to the service client if the
        # presign client failed to construct.
        presign_client = getattr(app.state, "minio_presign_client", None) or minio_client
        s3_client = getattr(app.state, "s3_client", None)
        url = None
        try:
            key = cache_key(obj_name) + cache_suffix
        except Exception:
            return None
        # try cache first
        if r is not None:
            try:
                url = r.get(key)
            except Exception:
                url = None
        if url and _is_stale_cached_url(url):
            # Retire URLs signed for the outdated service host (pre
            # browser-reachable signing); S3 and current-host URLs pass
            # through untouched.
            url = None
        if url:
            return url
        # compute signed URL (tier-aware order; fall back to the other store)
        try:
            object_exists_in_minio = False
            if minio_client:
                try:
                    minio_client.stat_object(MINIO_BUCKET, obj_name)
                    object_exists_in_minio = True
                except Exception:
                    # Missing object OR unreachable MinIO: either way MinIO
                    # can't serve it, so fall through to the S3 check.
                    object_exists_in_minio = False

            object_exists_in_s3 = False
            if s3_client:
                try:
                    s3_client.head_object(Bucket=AWS_S3_BUCKET, Key=obj_name)
                    object_exists_in_s3 = True
                except Exception:
                    object_exists_in_s3 = False

            signer = presign_client or minio_client
            if prefer_s3:
                if s3_client and object_exists_in_s3:
                    url = s3_client.generate_presigned_url(
                        "get_object",
                        Params={
                            "Bucket": AWS_S3_BUCKET,
                            "Key": f"{obj_name}",
                        },
                        ExpiresIn=3600,
                    )
                elif minio_client and object_exists_in_minio and signer:
                    url = signer.presigned_get_object(
                        MINIO_BUCKET, obj_name, expires=timedelta(hours=1)
                    )
            else:
                if minio_client and object_exists_in_minio and signer:
                    url = signer.presigned_get_object(
                        MINIO_BUCKET, obj_name, expires=timedelta(hours=1)
                    )
                elif s3_client and object_exists_in_s3:
                    url = s3_client.generate_presigned_url(
                        "get_object",
                        Params={
                            "Bucket": AWS_S3_BUCKET,
                            "Key": f"{obj_name}",
                        },
                        ExpiresIn=3600,
                    )
                else:
                    url = None
        except Exception as e:
            print(f"Error generating signed URL: {e}")
            url = None
        # cache the result with TTL slightly less than signed URL expiry (e.g., 55 minutes)
        if r is not None and url:
            try:
                r.setex(key, 55 * 60, url)
            except Exception:
                pass
        return url

    kept = []
    for d in docs:
        # A doc without a usable name or timestamp can neither be addressed
        # nor pass response validation: drop it (loudly) instead of letting
        # one bad doc 500 the whole listing. Valid ISO strings are left
        # untouched for response_model to parse.
        name = d.get("name")
        if not isinstance(name, str) or not name:
            print(f"skipping image doc with unusable name: {name!r}")
            continue
        created = d.get("createdAt")
        if isinstance(created, str):
            try:
                datetime.fromisoformat(created)
            except ValueError:
                print(f"skipping image doc with bad createdAt: {name!r}")
                continue
        elif not isinstance(created, datetime):
            print(f"skipping image doc with bad createdAt: {name!r}")
            continue
        # Displayed engagement matches the write paths even for legacy or
        # hand-corrupted docs; never fails the listing. Tier/score are the
        # worker's placement signal (#11): default cold/0.0 until it runs.
        d["likes"] = _display_likes(d)
        d["views"] = _display_views(d)
        viewed = d.get("last_viewed_at")
        d["last_viewed_at"] = (
            viewed if viewed is None or isinstance(viewed, datetime) else None
        )
        tier = d.get("tier")
        d["tier"] = tier if tier in ("hot", "s3", "cold") else "cold"
        score = d.get("score")
        d["score"] = (
            score
            if isinstance(score, (int, float))
            and not isinstance(score, bool)
            and score >= 0
            else 0.0
        )
        variant = d.get("variant")
        if not isinstance(variant, str) or not variant:
            variant = None
        d["variant"] = variant
        for field in ("variant_bytes", "original_bytes"):
            value = d.get(field)
            d[field] = (
                value
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0
                else 0
            )
        # A saving without a variant is a false dashboard number: the
        # startup heal persists 0, and the listing must show the same.
        saved = d.get("bytes_saved")
        d["bytes_saved"] = 0 if variant is None else (
            saved
            if isinstance(saved, int) and not isinstance(saved, bool) and saved >= 0
            else max(d["original_bytes"] - d["variant_bytes"], 0)
        )
        # Tier-aware resolution: hot images are S3-first (MinIO fallback);
        # everything else stays MinIO-first (S3 fallback). The variant
        # follows the same preference; its URL feeds <picture> sources.
        prefer_s3 = d["tier"] == "hot"
        d["object_url"] = signed_url_for(name, prefer_s3)
        d["variant_url"] = (
            signed_url_for(variant, prefer_s3, ":webp") if variant else None
        )
        kept.append(d)

    print(kept)
    return kept


@app.get("/images/file/{name}")
def get_image_file(name: str, request: Request = None, format: str = "auto"):
    """Return the image bytes by object name: MinIO first, S3 fallback.

    Variant negotiation: with the default `format=auto`, a stored WebP
    variant is served when the client advertises `image/webp` in Accept
    (browsers do for `<img>`); `format=original` forces the uploaded bytes
    (full-res / download). Verdicts derive from the original only — a
    variant probe can trigger fallback, never the final status. 404 only
    when every checked store provably lacks the original (an unconfigured
    S3 counts as lacking it — nothing of ours could be there). 503 when a needed store can't be verified
    (never connected or errored opaquely). 500 when a MinIO mid-request
    failure can't be compensated by S3; 503 when no storage backend is
    available at all.
    """
    if format not in ("auto", "original"):
        raise HTTPException(status_code=400, detail="format must be auto or original")

    minio_client = getattr(app.state, "minio_client", None)
    s3_client = getattr(app.state, "s3_client", None)
    if minio_client is None and s3_client is None:
        raise HTTPException(status_code=503, detail="Storage not available")

    # S3 without creds was never usable, so it cannot hide a copy of ours.
    s3_configured = bool(
        os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY")
    )
    # Provenance is tracked for the ORIGINAL only: the variant is an
    # optimization, so its probe state must never decide the original's
    # 404/500/503 — it only gates fallback to the next target.
    orig_minio_missing = False
    orig_s3_missing = False
    orig_minio_unknown = minio_client is None
    orig_s3_unknown = s3_client is None and s3_configured
    minio_error = None
    serve_name = name
    if format == "auto":
        try:
            db = getattr(app.state, "db", None)
            doc = db.images.find_one({"name": name}, {"_id": 0}) if db is not None else None
        except Exception:
            doc = None
        stored_variant = doc.get("variant") if isinstance(doc, dict) else None
        try:
            accept = (request.headers.get("accept", "") if request else "") or ""
        except Exception:
            accept = ""
        if stored_variant and "image/webp" in accept.lower():
            serve_name = stored_variant
    for target in dict.fromkeys([serve_name, name]):
        # A missing variant falls back to the original: the variant is an
        # optimization, so its absence must never 404 a present original.
        # Only the original's probe updates the verdict flags.
        track = target == name
        if minio_client is not None:
            try:
                stat = minio_client.stat_object(MINIO_BUCKET, target)
                obj = minio_client.get_object(MINIO_BUCKET, target)

                def minio_stream():
                    try:
                        for chunk in obj.stream(32 * 1024):
                            yield chunk
                    finally:
                        obj.close()
                        obj.release_conn()

                media_type = getattr(stat, "content_type", None) or "application/octet-stream"
                headers = {"Content-Disposition": f'inline; filename="{name}"'}
                if format == "auto":
                    # Same URL varies by Accept: tell shared caches apart.
                    headers["Vary"] = "Accept"
                return StreamingResponse(minio_stream(), media_type=media_type, headers=headers)
            except S3Error as e:
                if _s3_error_code(e) in _MISSING_S3_CODES:
                    if track:
                        orig_minio_missing = True
                else:
                    # MinIO-side failure (denied, broken bucket, ...): S3 may
                    # still serve, but MinIO state is now unknown, not missing.
                    print(f"MinIO file read failed for {target!r}: {e}")
                    if track:
                        orig_minio_unknown = True
                        minio_error = e
            except Exception as e:
                print(f"MinIO file read failed for {target!r}: {e}")
                if track:
                    orig_minio_unknown = True
                    minio_error = minio_error or e

        if s3_client is not None:
            try:
                obj = s3_client.get_object(Bucket=AWS_S3_BUCKET, Key=target)
                body = obj["Body"]

                def s3_stream():
                    try:
                        for chunk in body.iter_chunks(chunk_size=32 * 1024):
                            yield chunk
                    finally:
                        try:
                            body.close()
                        except Exception:
                            pass

                media_type = obj.get("ContentType") or "application/octet-stream"
                headers = {"Content-Disposition": f'inline; filename="{name}"'}
                if format == "auto":
                    headers["Vary"] = "Accept"
                return StreamingResponse(s3_stream(), media_type=media_type, headers=headers)
            except HTTPException:
                raise
            except Exception as e:
                if _is_s3_not_found(e):
                    if track:
                        orig_s3_missing = True
                else:
                    print(f"S3 file read failed for {target!r}: {e}")
                    if track:
                        orig_s3_unknown = True

    s3_absent = orig_s3_missing or (s3_client is None and not s3_configured)
    if orig_minio_missing and s3_absent:
        raise HTTPException(status_code=404, detail="Image not found")
    if minio_error is not None:
        raise HTTPException(status_code=500, detail=f"MinIO error: {minio_error}")
    if orig_minio_unknown or orig_s3_unknown:
        raise HTTPException(status_code=503, detail="Storage not available")
    raise HTTPException(status_code=404, detail="Image not found")


_MISSING_S3_CODES = ("NoSuchKey", "NoSuchBucket", "NoSuchObject", "NotFound", "404")


def _s3_error_code(e: Exception):
    """Extract the S3 error code from minio/boto/botocore error shapes."""
    code = getattr(e, "code", None)
    if code is not None:
        return code
    response = getattr(e, "response", None) or {}
    err = response.get("Error", {}) if isinstance(response, dict) else {}
    return err.get("Code")


def _is_s3_not_found(e: Exception) -> bool:
    """Best-effort missing-object detection across boto/botocore error shapes."""
    return _s3_error_code(e) in _MISSING_S3_CODES


def _s3_forget_best_effort(key, context):
    """Best-effort S3 removal for upload-path cleanup. Never raises.

    Verified (head/delete/head): a stale variant left in S3 would be
    served S3-first for hot docs forever, since tiering only copies a
    variant whose S3 key is absent. Failures warn; the upload itself
    still succeeds.
    """
    s3_client = getattr(app.state, "s3_client", None)
    if s3_client is None or not AWS_S3_BUCKET or not key:
        return
    try:
        try:
            s3_client.head_object(Bucket=AWS_S3_BUCKET, Key=key)
        except Exception as e:
            if _s3_error_code(e) in _MISSING_S3_CODES:
                return
            print(f"WARNING: cannot verify S3 object {key!r} for {context}: {e}")
            return
        try:
            s3_client.delete_object(Bucket=AWS_S3_BUCKET, Key=key)
        except Exception as e:
            print(f"WARNING: S3 cleanup failed for {key!r} during {context}: {e}")
            return
        try:
            s3_client.head_object(Bucket=AWS_S3_BUCKET, Key=key)
        except Exception as e:
            if _s3_error_code(e) in _MISSING_S3_CODES:
                return
            print(f"WARNING: S3 cleanup unverified for {key!r} during {context}: {e}")
            return
        print(f"WARNING: S3 cleanup did not take effect for {key!r} during {context}")
    except Exception as e:
        print(f"WARNING: S3 cleanup failed for {key!r} during {context}: {e}")


def _s3_refresh_variant_best_effort(key, body, context):
    """Refresh a surviving S3 variant with freshly written bytes. Never raises.

    Same-name variant rewrites leave the S3 copy stale; tiering will not
    recopy a present key, so hot docs would serve it S3-first forever.
    Refresh inline when a copy exists (no-op when absent — tiering copies
    on promotion); if the refresh fails, drop the key so tiering recopies
    fresh bytes later instead of serving stale ones.
    """
    s3_client = getattr(app.state, "s3_client", None)
    if s3_client is None or not AWS_S3_BUCKET or not key or not body:
        return
    try:
        s3_client.head_object(Bucket=AWS_S3_BUCKET, Key=key)
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return
        print(f"WARNING: cannot verify S3 variant {key!r} for {context}: {e}")
        return
    try:
        s3_client.put_object(
            Bucket=AWS_S3_BUCKET, Key=key, Body=body, ContentType="image/webp"
        )
    except Exception as e:
        print(f"WARNING: S3 variant refresh failed for {key!r} during {context}: {e}")
        _s3_forget_best_effort(key, context)


def _minio_forget_verified(minio_client, bucket, key, context, attempts=3):
    """Verified MinIO removal with retries. Never raises.

    Returns True only on confirmed absence. A lost upload race leaves
    uuid-named objects no doc references (the backfill only converges
    referenced docs), so an unverified orphan leaks permanently — retry
    transient blips and report loudly instead of warning once.
    """
    for attempt in range(max(int(attempts), 1)):
        try:
            minio_client.remove_object(bucket, key)
        except Exception as e:
            print(f"WARNING: orphan cleanup failed for {key!r} during {context} "
                  f"(attempt {attempt + 1}): {e}")
            continue
        try:
            minio_client.stat_object(bucket, key)
        except Exception as e:
            if _s3_error_code(e) in _MISSING_S3_CODES:
                return True
            print(f"WARNING: orphan cleanup unverified for {key!r} during {context} "
                  f"(attempt {attempt + 1}): {e}")
            continue
        print(f"WARNING: orphan cleanup did not take effect for {key!r} during {context} "
              f"(attempt {attempt + 1})")
    return False


@app.post("/images/upload", response_model=dict)
async def upload_image(file: UploadFile = File(...), createdAt: str = Form(None)):
    """Upload a file to MinIO and persist metadata to MongoDB.

    - If MinIO and MongoDB are available, the file is stored in MinIO and the metadata saved to MongoDB.
    - If MinIO isn't available, returns 503. If Mongo isn't available, metadata is stored in memory.
    """
    """Upload a file to MinIO and store metadata in MongoDB.

    Preconditions:
    - MinIO client must be available (storage)
    - MongoDB must be available (metadata)

    Returns stored metadata including object URL.
    """
    minio_client = getattr(app.state, "minio_client", None)
    if minio_client is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Storage not available"},
        )
    if app.state.db is None:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Database not available"},
        )

    # Retry the dedup index until it sticks: without it same-bytes races
    # could double-store (uploads stay open regardless — worst case is
    # a wasted copy, never a failed upload).
    _ensure_upload_index(app.state.db)

    # create bucket if not exists
    try:
        found = minio_client.bucket_exists(MINIO_BUCKET)
        if not found:
            minio_client.make_bucket(MINIO_BUCKET)
    except S3Error as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": f"MinIO error: {e}"},
        )

    # read bytes and check for a byte-identical upload first.
    body = await file.read()
    digest = hashlib.sha256(body).hexdigest()
    try:
        existing = app.state.db.images.find_one({"original_sha256": digest})
    except Exception as e:
        print(f"image lookup failed: {e}")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Database not available"},
        )
    heal = False
    heal_variant = False
    if existing is not None:
        try:
            minio_client.stat_object(MINIO_BUCKET, existing["name"])
            claimed = existing.get("variant")
            if isinstance(claimed, str) and claimed:
                try:
                    minio_client.stat_object(MINIO_BUCKET, claimed)
                except S3Error as se:
                    if _s3_error_code(se) in _MISSING_S3_CODES:
                        heal_variant = True
                except Exception:
                    pass
            if not heal_variant:
                if not (isinstance(existing.get("variant"), str) and existing.get("variant")):
                    # Variant-less doc: a fresh transcode may now yield a
                    # variant (quality change, Pillow upgrade). Regenerate
                    # in place so the doc does not stay variant-less
                    # forever; engagement history untouched.
                    try:
                        fresh = await asyncio.to_thread(variants.make_webp_variant, body)
                    except Exception as e:
                        print(f"WARNING: variant regen transcode failed for {existing['name']!r}: {e}")
                        fresh = None
                    fresh_info = variants.select_variant(existing["name"], body, fresh)
                    if fresh_info["variant"]:
                        try:
                            minio_client.put_object(
                                MINIO_BUCKET,
                                fresh_info["variant"],
                                data=io.BytesIO(fresh),
                                length=len(fresh),
                                content_type="image/webp",
                            )
                        except Exception as e:
                            print(f"WARNING: variant regen upload failed for {existing['name']!r}: {e}")
                        else:
                            _s3_refresh_variant_best_effort(
                                fresh_info["variant"], fresh,
                                f"regen for {existing['name']!r}")
                            try:
                                app.state.db.images.update_one(
                                    {"name": existing["name"]},
                                    {"$set": {
                                        "variant": fresh_info["variant"],
                                        "variant_bytes": fresh_info["variant_bytes"],
                                        "original_bytes": fresh_info["original_bytes"],
                                        "bytes_saved": fresh_info["bytes_saved"],
                                    }},
                                )
                            except Exception as e:
                                print(f"WARNING: variant regen metadata update failed for {existing['name']!r}: {e}")
                                try:
                                    minio_client.remove_object(MINIO_BUCKET, fresh_info["variant"])
                                except Exception:
                                    pass
                created = existing.get("createdAt")
                return {
                    "name": existing["name"],
                    "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
                }
            print(f"variant missing for re-uploaded bytes; healing {claimed!r} in place")
            obj_name = existing["name"]
        except S3Error as e:
            if _s3_error_code(e) not in _MISSING_S3_CODES:
                # Unverifiable, not missing: hand back the canonical doc;
                # the next upload retries the heal.
                print(f"WARNING: cannot verify canonical object for re-upload: {e}")
                created = existing.get("createdAt")
                return {
                    "name": existing["name"],
                    "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
                }
            print(f"canonical object for re-uploaded bytes is gone; healing {existing['name']!r} in place")
            obj_name = existing["name"]
            heal = True
        except Exception as e:
            print(f"WARNING: cannot verify canonical object for re-upload: {e}")
            created = existing.get("createdAt")
            return {
                "name": existing["name"],
                "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
            }
    else:
        # pick a safe object name for a genuinely new upload
        ext = ""
        if "." in file.filename:
            ext = file.filename.split(".")[-1]
        obj_name = f"{uuid4().hex}.{ext}" if ext else uuid4().hex
    # (Re)store the original bytes, unless we are only healing a missing
    # variant over an already-verified original (re-putting identical bytes
    # would be a wasted large write).
    if heal or existing is None:
        try:
            minio_client.put_object(MINIO_BUCKET, obj_name, data=io.BytesIO(body), length=len(body), content_type=file.content_type)
        except S3Error as e:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"detail": f"MinIO upload failed: {e}"},
            )

    # Transcode alongside the original (never fails the upload: junk in,
    # no variant out). Runs in a thread so Pillow (method=6, slowest/best)
    # doesn't block the event loop for other requests. The variant rides
    # the same tiering flow to S3 and is served to browsers advertising
    # image/webp.
    variant = await asyncio.to_thread(variants.make_webp_variant, body)
    variant_info = variants.select_variant(obj_name, body, variant)
    if variant_info["variant"]:
        try:
            minio_client.put_object(
                MINIO_BUCKET,
                variant_info["variant"],
                data=io.BytesIO(variant),
                length=len(variant),
                content_type="image/webp",
            )
        except Exception as e:
            # Original is already stored: degrade to no-variant rather
            # than 500ing the upload with an orphaned object.
            print(f"WARNING: variant upload failed for {obj_name!r}: {e}")
            variant_info = variants.select_variant(obj_name, body, None)

    created_dt = datetime.utcnow()

    if heal or heal_variant:
        # Re-upload of identical bytes whose stored bytes went missing:
        # bytes are restored under the same names; engagement history
        # untouched. Covers a missing original, a missing variant, or both.
        old_variant = existing.get("variant")
        if not (isinstance(old_variant, str) and old_variant):
            old_variant = None
        if old_variant and old_variant != variant_info["variant"]:
            # Stale variant file (transcode now yields nothing): remove it so
            # it cannot linger unreferenced while the doc points elsewhere.
            # The variant rides tiering to S3, so the S3 copy must go too —
            # otherwise it lingers with no referencing doc forever.
            try:
                minio_client.remove_object(MINIO_BUCKET, old_variant)
            except Exception as e:
                print(f"WARNING: stale variant cleanup failed for {old_variant!r}: {e}")
            _s3_forget_best_effort(old_variant, f"heal of {obj_name!r}")
        elif variant_info["variant"]:
            # Same variant name with freshly written bytes: refresh a
            # surviving S3 copy so hot docs do not serve stale bytes
            # S3-first until the next tiering run (no-op when S3 holds no
            # copy — tiering copies on promotion).
            _s3_refresh_variant_best_effort(
                variant_info["variant"], variant, f"heal of {obj_name!r}"
            )
        try:
            app.state.db.images.update_one(
                {"name": obj_name},
                {
                    "$set": {
                        "variant": variant_info["variant"],
                        "variant_bytes": variant_info["variant_bytes"],
                        "original_bytes": variant_info["original_bytes"],
                        "bytes_saved": variant_info["bytes_saved"],
                    }
                },
            )
        except Exception as e:
            print(f"WARNING: heal metadata update failed for {obj_name!r}: {e}")
        created = existing.get("createdAt")
        return {
            "name": obj_name,
            "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
        }

    # persist metadata in MongoDB and return result
    doc = {
        "name": obj_name,
        "createdAt": created_dt,
        "original_sha256": digest,
        "likes": 0,
        "liked_by": [],
        "views": 0,
        "last_viewed_at": None,
        "tier": "cold",
        "score": 0.0,
        "variant": variant_info["variant"],
        "variant_bytes": variant_info["variant_bytes"],
        "original_bytes": variant_info["original_bytes"],
        "bytes_saved": variant_info["bytes_saved"],
    }
    try:
        app.state.db.images.insert_one(doc)
    except DuplicateKeyError:
        # Lost a same-bytes race with a concurrent upload: delete what this
        # request just stored (original + variant are orphans now) and
        # return the winner instead of a second copy. S3 needs no cleanup:
        # tiering only copies referenced docs, so these uuid names never
        # reached S3. MinIO deletes are retried and verified — an
        # unverified orphan is unreferenced forever (the backfill only
        # converges referenced docs), so a persistent failure is an ERROR.
        for orphan in [obj_name] + (
            [variant_info["variant"]] if variant_info["variant"] else []
        ):
            if not _minio_forget_verified(
                minio_client, MINIO_BUCKET, orphan, f"race loser {digest[:12]}..."
            ):
                print(f"ERROR: orphan {orphan!r} may still exist after race loss; "
                      f"no doc references it and no worker revisits it")
        try:
            existing = app.state.db.images.find_one({"original_sha256": digest})
        except Exception as e:
            print(f"image lookup failed for duplicate upload: {e}")
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={"detail": "Database not available"},
            )
        if existing is not None:
            created = existing.get("createdAt")
            return {
                "name": existing["name"],
                "createdAt": created.isoformat() if hasattr(created, "isoformat") else created,
            }
        print(f"WARNING: duplicate winner vanished for hash {digest[:12]}...")
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "Database not available"},
        )
    return {"name": obj_name, "createdAt": created_dt.isoformat()}


@app.post("/images/{name}/view", response_model=ViewResponse, status_code=202)
def record_view(name: str, request: Request):
    """Fire-and-forget view beacon for known images: always 202, never 5xx.
    Counting is best-effort and must never break the gallery client;
    unknown image names are a client bug and return 404. Repeat views
    from the same caller inside VIEW_COOLDOWN_S return the current count
    unincremented.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return ViewResponse(name=name, views=0)
    try:
        doc = db.images.find_one({"name": name}, {"_id": 0})
    except Exception as e:
        # Fire-and-forget: a half-reachable Mongo must not 500 the beacon.
        print(f"view read failed for {name!r}: {e}")
        return ViewResponse(name=name, views=0)
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    caller = _caller_identity(request)
    if not _check_view_cooldown(name, caller):
        return ViewResponse(name=name, views=_display_views(doc))
    counted = False
    try:
        db.images.update_one(
            {"name": name},
            {"$inc": {"views": 1}, "$set": {"last_viewed_at": datetime.utcnow()}},
        )
        counted = True
    except Exception:
        # Possibly wrong-typed views (hand edit) that $inc can't apply to:
        # normalize once, then retry the count.
        try:
            db.images.update_one({"name": name}, {"$set": {"views": 0}})
            db.images.update_one(
                {"name": name},
                {"$inc": {"views": 1}, "$set": {"last_viewed_at": datetime.utcnow()}},
            )
            counted = True
        except Exception as e:
            print(f"view count write failed for {name!r}: {e}")
            return ViewResponse(name=name, views=_display_views(doc))
    try:
        updated = db.images.find_one({"name": name}, {"_id": 0})
    except Exception as e:
        # Counted but can't re-read: report the increment off the
        # pre-write snapshot rather than 500ing.
        print(f"view re-read failed for {name!r}: {e}")
        return ViewResponse(name=name, views=_display_views(doc) + (1 if counted else 0))
    if updated is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return ViewResponse(name=name, views=_display_views(updated))


def _read_doc_or_503(name: str):
    """find_one that maps driver errors to 503 (half-reachable Mongo).

    Like/register/login/listings all report DB trouble as 503, never 5xx;
    callers keep the 404-on-missing check themselves.
    """
    try:
        return app.state.db.images.find_one({"name": name}, {"_id": 0})
    except Exception as e:
        print(f"image read failed for {name!r}: {e}")
        raise HTTPException(status_code=503, detail="Database not available")


def _apply_like_update(name: str, caller: str, like: bool) -> None:
    """Conditional like/unlike write, tolerating hand-corrupted docs.

    The atomic filter ($ne / membership) makes repeat calls idempotent.
    If the stored doc has a wrong-typed `likes`/`liked_by` that $inc /
    $addToSet / $pull cannot apply to, normalize the doc once and retry.
    """
    if like:
        filt: dict = {"name": name, "liked_by": {"$ne": caller}}
        update: dict = {
            "$addToSet": {"liked_by": caller},
            "$inc": {"likes": 1},
        }
    else:
        filt = {"name": name, "liked_by": caller}
        update = {"$pull": {"liked_by": caller}, "$inc": {"likes": -1}}
    try:
        app.state.db.images.update_one(filt, update)
        return
    except Exception:
        pass
    doc = _read_doc_or_503(name)
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    voters = _voter_ids(doc.get("liked_by"))
    try:
        app.state.db.images.update_one(
            {"name": name}, {"$set": {"likes": len(voters), "liked_by": voters}}
        )
        app.state.db.images.update_one(filt, update)
    except Exception as e:
        # Reads work but writes don't (half-reachable Mongo): 503 like
        # every other DB failure on this API, never 5xx.
        print(f"like write failed for {name!r}: {e}")
        raise HTTPException(status_code=503, detail="Database not available")


def _like_status(name: str, caller: str) -> LikeResponse:
    doc = _read_doc_or_503(name)
    if doc is None:
        # Deleted between the existence check and this read.
        raise HTTPException(status_code=404, detail="Image not found")
    voters = _voter_ids(doc.get("liked_by"))
    true_count = len(voters)
    likes_raw = doc.get("likes")
    try:
        stored = None if isinstance(likes_raw, bool) else int(likes_raw or 0)
    except (TypeError, ValueError):
        stored = None
    # Heal on value divergence OR unclean storage: a coincidentally equal
    # wrong-typed value ("1", 1.0) would otherwise survive every no-op path
    # and keep tripping direct-Mongo readers until a restart.
    likes_clean = isinstance(likes_raw, int) and not isinstance(likes_raw, bool)
    if (
        not likes_clean
        or stored != true_count
        or doc.get("liked_by") != voters
    ):
        # Heal count-vs-set divergence (legacy edits, torn writes, dupes,
        # or a wrong-typed value that would otherwise 500 on int()/$inc):
        # the canonical voter list is the source of truth, so every
        # like/unlike call converges the stored doc instead of drifting.
        try:
            app.state.db.images.update_one(
                {"name": name},
                {"$set": {"likes": true_count, "liked_by": voters}},
            )
        except Exception:
            pass
    return LikeResponse(name=name, likes=true_count, liked=caller in voters)


@app.post("/images/{name}/like", response_model=LikeResponse)
def like_image(name: str, request: Request):
    """Idempotently like an image as the signed-in user. Double-like doesn't double-count."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    caller = auth.require_user(request)
    doc = _read_doc_or_503(name)
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    if caller in _voter_ids(doc.get("liked_by")):
        return _like_status(name, caller)  # no-op: consumes no quota
    _check_like_rate_limit(f"user:{caller}")
    # Atomic: only increment when this caller hasn't liked yet. Also backfills
    # pre-likes docs (missing liked_by/likes) via $addToSet/$inc.
    _apply_like_update(name, caller, like=True)
    return _like_status(name, caller)


@app.post("/images/{name}/unlike", response_model=LikeResponse)
def unlike_image(name: str, request: Request):
    """Idempotently remove the signed-in user's like. Unliking twice stays at one decrement."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    caller = auth.require_user(request)
    doc = _read_doc_or_503(name)
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    if caller not in _voter_ids(doc.get("liked_by")):
        # Absent (or corrupt, which _like_status heals) membership: nothing
        # to remove and no quota consumed.
        return _like_status(name, caller)
    _check_like_rate_limit(f"user:{caller}")
    _apply_like_update(name, caller, like=False)
    return _like_status(name, caller)


@app.post("/auth/register", response_model=TokenOut, status_code=201)
def register_user(body: RegisterIn):
    """Create an account and return a bearer token (auto sign-in)."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    if auth.is_reserved_username(body.username):
        raise HTTPException(
            status_code=400, detail="Username is reserved, pick another one"
        )
    # Retry the unique index lazily: Mongo may have been down at boot.
    # Without the constraint, concurrent same-username inserts could both
    # succeed and break the 409 contract — refuse instead.
    if not auth.ensure_user_index(app.state.db):
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        existing = app.state.db.users.find_one({"username": body.username})
    except Exception as e:
        print(f"user lookup failed for {body.username!r}: {e}")
        raise HTTPException(status_code=503, detail="Database not available")
    if existing is not None:
        raise HTTPException(status_code=409, detail="Username is taken")
    try:
        app.state.db.users.insert_one(
            {
                "username": body.username,
                "password_hash": auth.hash_password(body.password),
                "createdAt": datetime.utcnow(),
            }
        )
    except DuplicateKeyError:
        # Lost a same-username race on the unique index.
        raise HTTPException(status_code=409, detail="Username is taken")
    except Exception as e:
        print(f"user insert failed for {body.username!r}: {e}")
        raise HTTPException(status_code=503, detail="Database not available")
    return TokenOut(username=body.username, token=auth.create_token(body.username))


@app.post("/auth/login", response_model=TokenOut)
def login_user(body: LoginIn):
    """Exchange username + password for a bearer token."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    try:
        doc = app.state.db.users.find_one({"username": body.username})
    except Exception as e:
        print(f"user lookup failed for {body.username!r}: {e}")
        raise HTTPException(status_code=503, detail="Database not available")
    if (
        doc is None
        or auth.is_reserved_username(doc.get("username"))
        or not auth.verify_password(doc.get("password_hash"), body.password)
    ):
        # Same message either way: don't reveal which half was wrong.
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return TokenOut(username=doc["username"], token=auth.create_token(doc["username"]))
