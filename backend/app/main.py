from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from typing import List
from datetime import datetime, timedelta
import os
import time
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

from pymongo import MongoClient
from pymongo.errors import ServerSelectionTimeoutError
from minio import Minio
from minio.error import S3Error
from fastapi import UploadFile, File, Form, status
from fastapi.responses import JSONResponse, StreamingResponse
from uuid import uuid4
import io
import boto3
from botocore.exceptions import ClientError
import redis

from .schemas import Image, ImageOut, LikeResponse


MONGO_URI = os.getenv("MONGO_URI", "mongodb://admin:password123@localhost:27017")
DB_NAME = os.getenv("MONGO_DB", "minios3_db")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "localhost:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "newbucket")

# AWS S3 Configuration (fallback)
AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY")
AWS_REGION = os.getenv("AWS_REGION", "us-west-2")
AWS_S3_BUCKET = os.getenv("AWS_S3_BUCKET", "minioands3")
# Redis configuration
REDIS_URL = os.getenv("REDIS_URL", "redis://:redispassword123@localhost:6379/0")
# print(f"AWS S3 Config: {AWS_ACCESS_KEY_ID}, {AWS_REGION}, {AWS_S3_BUCKET}")

# Likes rate limit: max like/unlike actions per caller per window.
LIKE_RATE_LIMIT = int(os.getenv("LIKE_RATE_LIMIT", "30"))
LIKE_RATE_WINDOW_S = int(os.getenv("LIKE_RATE_WINDOW_S", "60"))
# In-memory fallback when Redis is unavailable (per-process only).
_like_rate_buckets: dict = {}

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


def _ensure_likes_fields() -> None:
    """Persisted backfill for docs written before likes existed (issue #9).

    GET /images also defaults missing likes to 0 in-memory, but direct-Mongo
    consumers (popularity tiering in #11, aggregations/sorts on `likes`)
    need the fields on the stored docs. Failures are swallowed so a
    half-reachable Mongo never breaks startup.
    """
    db = getattr(app.state, "db", None)
    if db is None:
        return
    for field, default in (("likes", 0), ("liked_by", [])):
        try:
            db.images.update_many(
                {field: {"$exists": False}}, {"$set": {field: default}}
            )
        except Exception:
            pass


@app.on_event("shutdown")
def shutdown_db_client():
    client = getattr(app.state, "mongo_client", None)
    if client:
        client.close()


def _caller_identity(request: Request) -> str:
    """Pre-auth per-caller id: the direct peer IP.

    X-Forwarded-For is deliberately ignored: it is client-controlled, so
    trusting it would let anyone mint a fresh identity per request and
    farm likes / vote as someone else. Real auth is issue #14.
    """
    client = getattr(request, "client", None) if request else None
    host = getattr(client, "host", None)
    if host:
        return host
    return "anonymous"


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

    docs = list(app.state.db.images.find({}, {"_id": 0}))

    def cache_key(name: str) -> str:
        return f"signedurl:{name}"

    r = getattr(app.state, "redis", None)
    minio_client = getattr(app.state, "minio_client", None)
    s3_client = getattr(app.state, "s3_client", None)

    for d in docs:
        # Backfill likes for docs written before the likes field existed.
        d.setdefault("likes", 0)
        url = None
        key = cache_key(d["name"])
        # try cache first
        if r is not None:
            try:
                url = r.get(key)
            except Exception:
                url = None
        if url:
            d["object_url"] = url
            continue

        # compute signed URL
        try:
            object_exists_in_minio = False
            if minio_client:
                try:
                    minio_client.stat_object(MINIO_BUCKET, d["name"])
                    object_exists_in_minio = True
                except S3Error:
                    object_exists_in_minio = False

            if minio_client and object_exists_in_minio:
                url = minio_client.presigned_get_object(
                    MINIO_BUCKET, d["name"], expires=timedelta(hours=1)
                )
            elif s3_client:
                url = s3_client.generate_presigned_url(
                    "get_object",
                    Params={
                        "Bucket": AWS_S3_BUCKET,
                        "Key": f"{d['name']}",
                    },
                    ExpiresIn=3600,
                )
            else:
                url = None
        except Exception as e:
            print(f"Error generating signed URL: {e}")
            url = None

        d["object_url"] = url
        # cache the result with TTL slightly less than signed URL expiry (e.g., 55 minutes)
        if r is not None and url:
            try:
                r.setex(key, 55 * 60, url)
            except Exception:
                pass

    print(docs)
    return docs


@app.get("/images/file/{name}")
def get_image_file(name: str):
    """Return the image bytes by object name from MinIO only."""
    minio_client = getattr(app.state, "minio_client", None)
    if minio_client is None:
        raise HTTPException(status_code=503, detail="Storage not available")

    try:
        stat = minio_client.stat_object(MINIO_BUCKET, name)
        obj = minio_client.get_object(MINIO_BUCKET, name)

        def minio_stream():
            try:
                for chunk in obj.stream(32 * 1024):
                    yield chunk
            finally:
                obj.close()
                obj.release_conn()

        media_type = getattr(stat, "content_type", None) or "application/octet-stream"
        headers = {"Content-Disposition": f'inline; filename="{name}"'}
        return StreamingResponse(minio_stream(), media_type=media_type, headers=headers)
    except S3Error as e:
        code = getattr(e, "code", None)
        if code in ("NoSuchKey", "NoSuchObject", "404"):
            raise HTTPException(status_code=404, detail="Image not found")
        raise HTTPException(status_code=500, detail=f"MinIO error: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"MinIO error: {e}")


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

    # pick a safe object name
    ext = ""
    if "." in file.filename:
        ext = file.filename.split(".")[-1]
    obj_name = f"{uuid4().hex}.{ext}" if ext else uuid4().hex

    # read bytes and upload to MinIO
    body = await file.read()
    try:
        minio_client.put_object(
            MINIO_BUCKET,
            obj_name,
            data=io.BytesIO(body),
            length=len(body),
            content_type=file.content_type,
        )
    except S3Error as e:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": f"MinIO upload failed: {e}"},
        )

    created_dt = datetime.utcnow()

    # persist metadata in MongoDB and return result
    doc = {"name": obj_name, "createdAt": created_dt, "likes": 0, "liked_by": []}
    app.state.db.images.insert_one(doc)
    return {"name": obj_name, "createdAt": created_dt.isoformat()}


def _like_status(name: str, caller: str) -> LikeResponse:
    doc = app.state.db.images.find_one({"name": name}, {"_id": 0})
    if doc is None:
        # Deleted between the existence check and this read.
        raise HTTPException(status_code=404, detail="Image not found")
    liked_by = doc.get("liked_by") or []
    true_count = len(liked_by)
    if int(doc.get("likes", 0) or 0) != true_count:
        # Heal count-vs-set divergence (legacy edits, torn writes):
        # liked_by is the source of truth, so every like/unlike call
        # converges the stored count instead of drifting further.
        try:
            app.state.db.images.update_one(
                {"name": name}, {"$set": {"likes": true_count}}
            )
        except Exception:
            pass
    return LikeResponse(name=name, likes=true_count, liked=caller in liked_by)


@app.post("/images/{name}/like", response_model=LikeResponse)
def like_image(name: str, request: Request):
    """Idempotently like an image as the caller. Double-like doesn't double-count."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = app.state.db.images.find_one({"name": name}, {"_id": 0})
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    caller = _caller_identity(request)
    if caller in (doc.get("liked_by") or []):
        return _like_status(name, caller)  # no-op: consumes no quota
    _check_like_rate_limit(caller)
    # Atomic: only increment when this caller hasn't liked yet. Also backfills
    # pre-likes docs (missing liked_by/likes) via $addToSet/$inc.
    app.state.db.images.update_one(
        {"name": name, "liked_by": {"$ne": caller}},
        {"$addToSet": {"liked_by": caller}, "$inc": {"likes": 1}},
    )
    return _like_status(name, caller)


@app.post("/images/{name}/unlike", response_model=LikeResponse)
def unlike_image(name: str, request: Request):
    """Idempotently remove the caller's like. Unliking twice stays at one decrement."""
    if app.state.db is None:
        raise HTTPException(status_code=503, detail="Database not available")
    doc = app.state.db.images.find_one({"name": name}, {"_id": 0})
    if doc is None:
        raise HTTPException(status_code=404, detail="Image not found")
    caller = _caller_identity(request)
    if caller not in (doc.get("liked_by") or []):
        return _like_status(name, caller)  # no-op: consumes no quota
    _check_like_rate_limit(caller)
    app.state.db.images.update_one(
        {"name": name, "liked_by": caller},
        {"$pull": {"liked_by": caller}, "$inc": {"likes": -1}},
    )
    return _like_status(name, caller)
