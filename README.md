# MinIO-S3 — Cost-Optimized Image Ingestion Pipeline

Uploads hit self-hosted MinIO for fast, bursty ingest; a nightly worker scores
engagement and copies hot images to AWS S3 (hot-copy store; cold tail stays
MinIO-only). Reads go through short-lived presigned URLs cached in Redis.
Metadata lives in MongoDB.

## Architecture

```
React (Bun/Vite) ──► FastAPI :8000 ──┬──► MinIO (hot ingest)
                                     ├──► MongoDB (image index)
                                     ├──► Redis (cached signed URLs, 55 min TTL)
                                     └──► AWS S3 (hot-copy store, nightly tiering)
```

- `POST /images/upload` stores bytes in MinIO (uuid-hex object names) + metadata
  in MongoDB (`backend/app/main.py`). The MinIO bucket is created automatically
  on the first upload. Byte-identical uploads are deduped by SHA-256
  (`original_sha256`, sparse-unique indexed): re-uploading the same bytes
  returns the canonical object instead of storing another copy. Upgrading
  an existing DB: backfill hashes and converge any legacy duplicates with
  `docker compose exec backend python3 -m app.sha256_backfill` (hashing
  always proceeds and is non-destructive: objects are read from MinIO
  with an S3 fallback, so S3-only originals are hashed and kept — never
  pruned — and converge like any other instead of lingering hashless
  while duplicates pile up; unhashable docs are left unhashed with their
  variants untouched. Convergence additionally requires a reachable S3,
  because S3 absence is unprovable without one — stale copies from a
  credentialed period survive cred removal with a cold tier, so without
  S3 the run defers duplicates/prunes as `skipped` instead of risking
  orphans or deleting S3-servable docs. With S3 reachable: both sides'
  bytes are hashed and compared before anything is deleted — a shared
  digest with different real bytes only gets its labels fixed, never
  merged; true duplicates merge engagement into the earliest-created
  doc (summed views, canonical voters, most-recent view time,
  carried-forward score/tier; a dead keeper never absorbs a live
  duplicate, and a variant-less keeper adopts the loser's variant bytes
  instead of dropping the capability) and delete verified-unreferenced
  copies including S3 ones; docs whose recorded keeper vanished
  out-of-band get their orphaned objects deleted verified before the
  digest is handed over; `--prune-missing` additionally drops hashless
  docs whose objects are proven gone from every reachable store, with
  surviving S3 variants deleted verified first so no orphan is left.
  Re-uploading identical bytes also regenerates a missing variant in
  place. Exit status is the re-run gate: 0 converged, 1 errors,
  2 deferred work remains — re-run with S3 reachable until `skipped==0`
  and the exit is 0 before relying on the unique upload index). Photographic uploads also yield a WebP variant
  (`<stem>.webp`, `WEBP_QUALITY`, default 80) stored alongside the original
  when it is smaller; `variant` + `bytes_saved` are tracked per doc.
- `GET /images` resolves each image to a presigned URL: Redis → tier-aware
  store (`hot` images S3 first, otherwise MinIO first, 1h URLs) → fallback
  store, then caches in Redis. `variant_url` carries the presigned WebP for
  `<picture>` sources (None when no variant). MinIO URLs are signed for the
  browser-reachable `MINIO_PUBLIC_ENDPOINT` (default `localhost:9000`;
  plain host:port, no scheme — `https` comes from `MINIO_PUBLIC_SECURE=true`;
  point it at the tunnel host/domain in deployed setups), falling back to
  the service endpoint only if the presign client fails to construct
  (check logs). There is no pagination: every addressable
  document is returned (docs with an unusable `name` are skipped loudly by
  both the API and the worker; docs with a bad `createdAt` but a usable
  `name` are skipped by the API yet still scored by the worker, which falls
  back to `now`). `object_url` is `null` when the object can't be resolved
  from the reachable stores right now — missing, or a store unreachable or
  unconfigured — and that does not fail the rest of the listing. (A cached
  URL from before an outage may still be served; nulls are never cached.)
- `GET /images/file/{name}` streams the object bytes — MinIO first, S3
  fallback. With the default `format=auto`, a stored WebP variant is served
  when the client advertises `image/webp` in Accept (browsers do for
  `<img>`); `format=original` forces the uploaded bytes (full-res /
  download). 404 when the object is provably in neither store; 500 when a
  MinIO outage can't be compensated by S3; 503 when a needed store can't
  be verified or no storage backend is available at all.
- `POST /images/{name}/view` records a real display (202 for known images —
  404 for unknown names — and never 5xx): the
  gallery fires it once per image per page-load via IntersectionObserver
  (skipped where unsupported — the gallery never depends on it), the backend
  increments `views`, stamps `last_viewed_at`, and ignores repeat views from
  the same caller inside `VIEW_COOLDOWN_S` (default 5 min). The cooldown is
  Redis-backed: while Redis is down a per-process fallback applies and the
  effective limit multiplies by worker count (same degraded mode as likes).
  The cooldown identity is the direct peer IP (or the rightmost untrusted
  `X-Forwarded-For` entry behind `TRUSTED_PROXY_CIDRS` proxies).
- `POST /images/{name}/like` / `POST /images/{name}/unlike` record an
  idempotent like for the signed-in user (`liked_by` voter set + `likes`
  count in MongoDB, included in `GET /images`); anonymous calls get 401.
  State-changing actions are rate-limited to 30/min per user
  (`LIKE_RATE_LIMIT` / `LIKE_RATE_WINDOW_S`); repeat no-ops are free. The
  limiter is Redis-backed: while Redis is down a per-process fallback applies
  and the effective limit multiplies by worker count (degraded mode only).
- Gallery (`frontend/src/components/MasonryGrid.jsx`): heart button on each
  card with live count — optimistic increment, rollback on API error. Liked
  state persists per signed-in user in `localStorage`
  (`minios3:liked:<email>`, one-time carry-over from the pre-auth key,
  then deleted); anonymous viewers are prompted to sign in instead of
  toggling, so nothing is stored for them. Auth is Firebase-only
  (email/password + verification email, or Google if enabled): the client
  holds the Firebase session and fetches a fresh ID token per like — no
  app token is stored. Cards render a
  `<picture>` element with the WebP `variant_url` source and original-format
  `<img>` fallback. Clicking a card opens a floating preview (lightbox)
  with a like button and share links (copy link, native share, X,
  WhatsApp); Esc or backdrop click closes it.
  Sort toggle: Recent (newest first) vs Top (likes desc, views break ties —
  a UI ordering, not the worker's decayed tiering score). All calls use
  the build-time `VITE_API_BASE_URL`, so tunnel URLs work unmodified.
- Auth is Firebase-only (verified email required): sign in with the
  Firebase SDK in the gallery (email/password; a verification link is
  emailed on register, plus `Forgot password?` reset and resend). The
  client sends the Firebase ID token as `Bearer`; the backend verifies it
  with `firebase-admin` (`FIREBASE_PROJECT_ID` + service-account key —
  see `docker-compose.yml`; likes/`GET /auth/me` answer 503 `Auth not
  configured` until those are set). Tokens with `email_verified: false`
  get 403; the legacy `POST /auth/register|login` JWT endpoints are gone
  (410). The stable voter id is the Firebase `uid`.
- `GET /health` pings all four backing services. Overall status is `degraded`
  (HTTP 503) whenever any service reports `error`; when every service is
  `healthy`/`unavailable`, Mongo decides between `healthy` and `degraded`.
- Nightly sync (`backend/cronjob.sh`, midnight cron in the backend image): the
  entrypoint persists the container environment to `/etc/minio-sync.env`,
  the job runs the popularity-tiering worker (`python3 -m app.tiering`),
  which scores every image (`likes * TIER_W_LIKES + views * TIER_W_VIEWS`
  with `TIER_HALFLIFE_DAYS` exponential decay from `last_viewed_at`) and
  converges placement with hysteresis: score ≥ `TIER_PROMOTE` → `hot`
  (copied to S3, served S3-first); score < `TIER_DEMOTE` → `cold` (S3 copy
  deleted when a MinIO copy exists, MinIO only); in between keeps placement
  (`s3` = S3 copy kept, served MinIO-first). A last surviving S3 copy is
  never deleted: an S3-only object below promote stays `s3`. The worker never deletes from MinIO itself, so
  nothing it places ends up with no copy anywhere (out-of-band deletes
  are reported, not hidden); changed placements or tier preferences
  invalidate `signedurl:<obj>` in Redis. `tier` + `score` are stored on each doc and visible in
  `GET /images`, which resolves hot images S3-first and the rest
  MinIO-first. Score decay still demotes tiers in metadata without AWS
  credentials (hot scores keep their tier since there is nothing to copy
  to); actual S3 copies are never deleted until credentials return, at
  which point the next run converges and cleans up.

## Run (Docker Compose)

```bash
cp .env.example .env   # fill in credentials
docker compose up --build
```

Both app services have `build:` sections, so `--build` builds `backend/` and
`frontend/` from this checkout (and tags the prebuilt image names). The frontend
API base is a build arg, not a runtime variable, because Vite inlines `VITE_*`
values into the static bundle:

```bash
VITE_API_BASE_URL=http://localhost:8000 docker compose build frontend
```

Use a browser-reachable URL (the default `http://localhost:8000`), not the
compose-internal `backend:8000` hostname.

Firebase Web keys are build args too (`VITE_FIREBASE_API_KEY`,
`VITE_FIREBASE_AUTH_DOMAIN`, `VITE_FIREBASE_APP_ID`, and
`VITE_FIREBASE_PROJECT_ID` which falls back to `FIREBASE_PROJECT_ID`);
after changing any `VITE_*` value or `FIREBASE_PROJECT_ID`, rebuild or the
browser keeps the old bundle:

```bash
docker compose up --build   # rebuilds images so new VITE_* values take effect
```

Services: `frontend`, `backend` (`vsreddyh/minios3backend`), `mongo:noble`,
`redis:latest`, `minio` via `cgr.dev/chainguard/minio:latest` — see `docker-compose.yml`.
The backend needs MinIO/S3 bucket env (see `.env.example`) and optionally
AWS credentials for hot promotion and S3 reads; without them everything
stays MinIO-only.

## Run backend locally

```bash
cd backend && python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --port 8000   # needs MinIO + MongoDB + Redis running
```

## Tests

```bash
cd backend && source .venv/bin/activate
pytest -q
```

The tests mock the backing services and do not require Docker.

## Known limitations

- No delete endpoint or pagination yet. Likes require a signed-in account
  (uploads stay anonymous); view cooldowns are still keyed to client IP,
  so NAT/proxy sharing collapses multiple humans into one identity there.
- MongoDB, MinIO, S3, and Redis clients silently degrade to `None` when they are
  unreachable; the API still starts and `/health` shows which service is down.
- The frontend shows a broken image if `object_url` is `null`. That means
  the object can't be resolved from the reachable stores right now — check
  `/health` first: during a store blip copies usually still exist. A `null`
  that persists with all backends healthy means the object is in neither
  store (only possible if deleted out-of-band, since the tiering worker
  never purges MinIO).
