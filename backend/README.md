# Backend (FastAPI)

FastAPI service for image ingestion, listing, health reporting, and
popularity tiering. MongoDB stores metadata, MinIO is the hot ingest store
and source of truth, AWS S3 is the hot-copy store for promoted images
(cold tail stays MinIO-only), and Redis caches presigned URLs.

## Local setup

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --port 8000
```

The API expects MongoDB, MinIO, and Redis to be reachable. AWS credentials are
optional: without them the S3 read paths are skipped and everything is
served MinIO-only. The nightly job still scores every image; hot scores
keep their tier (nothing to copy to) while decayed scores demote in
metadata — but actual S3 copies are never deleted until credentials
return, at which point the next run converges and cleans up. The nightly
job is `python3 -m app.tiering` via `cronjob.sh` (00:00): it scores
engagement and converges placement with hysteresis — see `TIER_*` below.

Configuration is read from the environment (see `../.env.example`):
`MONGO_URI`, `MONGO_DB`, `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`,
`MINIO_SECRET_KEY`, `MINIO_BUCKET`, `MINIO_PUBLIC_ENDPOINT`,
`MINIO_PUBLIC_SECURE` (browser-facing signing endpoint, plain host:port
without scheme; defaults to `localhost:9000`/plain HTTP), `AWS_ACCESS_KEY_ID`,
`AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `AWS_S3_BUCKET`, `REDIS_URL`
(or legacy `REDIS_HOST`/`REDIS_PORT`/`REDIS_PASSWORD`, and
`AWS_DEFAULT_REGION` as the region fallback),
`LIKE_RATE_LIMIT`, `LIKE_RATE_WINDOW_S` (per-user like quota),
`TRUSTED_PROXY_CIDRS` (views cooldown identity only),
`VIEW_COOLDOWN_S`,
`TIER_W_LIKES`, `TIER_W_VIEWS`, `TIER_HALFLIFE_DAYS`, `TIER_PROMOTE`,
`TIER_DEMOTE` (score = `likes*W_L + views*W_V` with halflife decay;
`hot` at/above promote, `cold` below demote — the S3 copy is dropped only
when a MinIO copy exists, an S3-only last copy below promote stays `s3` —
`s3` keeps a copy in between),
`WEBP_QUALITY` (WebP variant quality, 1-100, default 80),
`FIREBASE_PROJECT_ID` + `FIREBASE_CREDENTIALS_JSON` /
`FIREBASE_CREDENTIALS_PATH` (verified-email auth; likes and `/auth/me`
answer 503 until a service-account key is configured).
Legacy `JWT_SECRET` / `JWT_EXPIRY_HOURS` are unused since the Firebase-only
migration (kept only so old `.env` files still boot).

## Tests

```bash
cd backend
source .venv/bin/activate
pytest -q
```

The tests mock MongoDB/MinIO/S3/Redis, so they do not need Docker or any
running services.
