"""Lightweight tests that do not require MongoDB, MinIO, S3, or Redis."""

import asyncio
import io
import ipaddress
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from minio.error import S3Error

from app import main


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def find(self, *args, **kwargs):
        return list(self.docs)

    def _matches(self, doc, filt):
        for key, cond in (filt or {}).items():
            if isinstance(cond, dict) and "$exists" in cond:
                if (key in doc) != bool(cond["$exists"]):
                    return False
            elif isinstance(cond, dict) and "$ne" in cond:
                val = cond["$ne"]
                cur = doc.get(key)
                if isinstance(cur, list):
                    if val in cur:
                        return False
                elif cur == val:
                    return False
            elif key == "liked_by" and not isinstance(cond, dict):
                cur = doc.get(key) or []
                if cond not in cur:
                    return False
            else:
                if doc.get(key) != cond:
                    return False
        return True

    def _apply_update(self, doc, update):
        for op, changes in update.items():
            if op == "$addToSet":
                for k, v in changes.items():
                    doc.setdefault(k, [])
                    if v not in doc[k]:
                        doc[k].append(v)
            elif op == "$inc":
                for k, v in changes.items():
                    doc[k] = int(doc.get(k, 0) or 0) + v
            elif op == "$pull":
                for k, v in changes.items():
                    doc[k] = [x for x in (doc.get(k) or []) if x != v]
            elif op == "$set":
                for k, v in changes.items():
                    doc[k] = v

    def find_one(self, filt=None, proj=None):
        for doc in self.docs:
            if self._matches(doc, filt):
                return doc
        return None

    def update_one(self, filt, update):
        for doc in self.docs:
            if self._matches(doc, filt):
                self._apply_update(doc, update)
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    def update_many(self, filt, update):
        n = 0
        for doc in self.docs:
            if self._matches(doc, filt):
                self._apply_update(doc, update)
                n += 1
        return SimpleNamespace(matched_count=n, modified_count=n)

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return SimpleNamespace(inserted_id=None)

    def create_index(self, *args, **kwargs):
        self._index_created = True
        return "username_1"


class FakeDB:
    def __init__(self, docs=None):
        self.images = FakeCollection(docs)
        self.users = FakeCollection([])

    def command(self, name):
        return {"ok": 1}


class FakeObject:
    def stream(self, chunk_size):
        yield b"image-bytes"

    def close(self):
        pass

    def release_conn(self):
        pass


class FakeMinio:
    def list_buckets(self):
        return []

    def stat_object(self, bucket, name):
        return SimpleNamespace(content_type="image/png")

    def get_object(self, bucket, name):
        return FakeObject()

    def presigned_get_object(self, bucket, name, expires=None):
        return f"minio-url:{name}"


class FakeS3:
    def list_buckets(self):
        return {}

    def head_object(self, Bucket, Key):
        return {}

    def generate_presigned_url(self, op, Params=None, ExpiresIn=None):
        return f"s3-url:{Params['Key']}"


class FakeS3Error(Exception):
    """Boto-shaped error: code attr + response dict, like ClientError."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code
        self.response = {"Error": {"Code": code}}


class FakeS3File:
    """S3 double that actually stores bytes for /file fallback tests."""

    def __init__(self, files=None, content_type="image/png"):
        self.files = dict(files or {})
        self.content_type = content_type

    def get_object(self, Bucket, Key):
        if Key not in self.files:
            raise FakeS3Error("NoSuchKey")
        return {"Body": FakeS3Body(self.files[Key]), "ContentType": self.content_type}


class FakeS3Body:
    def __init__(self, data):
        self._data = data

    def iter_chunks(self, chunk_size=None):
        yield self._data

    def close(self):
        pass


class FakeRedis:
    def ping(self):
        return True


class FakeRedisWindow:
    """Minimal Redis double exercising the atomic-window rate-limit path."""

    def __init__(self):
        self.vals = {}
        self.with_ttl = set()

    def ping(self):
        return True

    def set(self, key, val, ex=None, nx=False):
        if nx and key in self.vals:
            return None
        self.vals[key] = int(val)
        if ex is not None:
            self.with_ttl.add(key)
        return True

    def incr(self, key):
        self.vals[key] = int(self.vals.get(key, 0)) + 1
        return self.vals[key]

    def ttl(self, key):
        if key not in self.vals:
            return -2
        return 100 if key in self.with_ttl else -1

    def expire(self, key, secs):
        self.with_ttl.add(key)
        return True


@pytest.fixture
def healthy_state():
    main.app.state.db = FakeDB()
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = None
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = FakeRedis()
    main._like_rate_buckets.clear()
    main._view_cooldown.clear()
    yield
    main.app.state.db = None
    main.app.state.minio_client = None
    main.app.state.minio_presign_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None
    main._like_rate_buckets.clear()
    main._view_cooldown.clear()


def _user_token(username="alice", password="password123"):
    os.environ["JWT_SECRET"] = "test-secret"
    main.auth._secret_cache.clear()
    users = getattr(getattr(main.app.state, "db", None), "users", None)
    if users is not None and users.find_one({"username": username}) is None:
        users.insert_one(
            {
                "username": username,
                "password_hash": main.auth.hash_password(password),
                "createdAt": "2026-01-01T00:00:00",
            }
        )
    return main.auth.create_token(username)


def _req(host="1.2.3.4", xff=None, user="alice"):
    headers = {"x-forwarded-for": xff} if xff else {}
    if user is not None:
        headers["authorization"] = f"Bearer {_user_token(user)}"
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=host))


def test_root():
    assert main.read_root() == {"message": "Hello from backend"}


def test_health_healthy(healthy_state):
    body = main.health_check()
    assert body["status"] == "healthy"
    assert body["services"]["mongodb"]["status"] == "healthy"


def test_health_degraded_when_a_service_errors(healthy_state):
    class BrokenRedis:
        def ping(self):
            raise RuntimeError("redis down")

    main.app.state.redis = BrokenRedis()
    with pytest.raises(HTTPException) as exc:
        main.health_check()

    assert exc.value.status_code == 503
    assert exc.value.detail["status"] == "degraded"
    assert exc.value.detail["services"]["redis"]["status"] == "error"


def test_get_image_file_streams_bytes(healthy_state):
    response = main.get_image_file("photo.png")
    assert response.media_type == "image/png"

    async def collect():
        return b"".join([chunk async for chunk in response.body_iterator])

    assert asyncio.run(collect()) == b"image-bytes"


def test_image_out_allows_missing_object_url():
    image = main.ImageOut(name="missing.png", createdAt="2026-01-01T00:00:00")
    assert image.object_url is None


def test_list_images_keeps_unresolvable_objects():
    main.app.state.db = FakeDB(
        [{"name": "missing.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    docs = main.list_images()

    assert docs == [
        {
            "name": "missing.png",
            "createdAt": "2026-01-01T00:00:00",
            "likes": 0,
            "views": 0,
            "last_viewed_at": None,
            "tier": "cold",
            "score": 0.0,
            "variant": None,
            "variant_bytes": 0,
            "original_bytes": 0,
            "bytes_saved": 0,
            "object_url": None,
            "variant_url": None,
        }
    ]


def test_list_images_includes_likes():
    main.app.state.db = FakeDB(
        [
            {
                "name": "a.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 3,
                "liked_by": ["x", "y", "z"],
            }
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    docs = main.list_images()

    assert docs[0]["likes"] == 3
    assert docs[0]["object_url"] is None


def test_like_is_idempotent_per_user(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    first = main.like_image("a.png", _req("9.9.9.9", user="alice"))
    assert (first.name, first.likes, first.liked) == ("a.png", 1, True)

    second = main.like_image("a.png", _req("9.9.9.9", user="alice"))
    assert (second.name, second.likes, second.liked) == ("a.png", 1, True)

    other = main.like_image("a.png", _req("8.8.8.8", user="bob"))
    assert (other.likes, other.liked) == (2, True)


def test_anonymous_like_is_401(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req(user=None))
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        main.unlike_image("a.png", _req(user=None))
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        main.like_image(
            "a.png",
            SimpleNamespace(
                headers={"authorization": "Bearer bogus.token.here"},
                client=SimpleNamespace(host="1.1.1.1"),
            ),
        )
    assert exc.value.status_code == 401


def test_unlike_is_idempotent_and_clamps_at_zero(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    main.like_image("a.png", _req("9.9.9.9"))
    out = main.unlike_image("a.png", _req("9.9.9.9"))
    assert (out.likes, out.liked) == (0, False)

    again = main.unlike_image("a.png", _req("9.9.9.9"))
    assert (again.likes, again.liked) == (0, False)


def test_like_404_for_unknown_image(healthy_state):
    with pytest.raises(HTTPException) as exc:
        main.like_image("nope.png", _req())
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        main.unlike_image("nope.png", _req())
    assert exc.value.status_code == 404


def test_register_and_login_roundtrip(healthy_state):
    main.app.state.db = FakeDB([])

    created = main.register_user(
        main.RegisterIn(username="carol", password="password123")
    )
    assert created.username == "carol"
    assert created.token_type == "bearer"
    assert main.auth.username_from_token(created.token) == "carol"

    logged_in = main.login_user(
        main.LoginIn(username="carol", password="password123")
    )
    assert logged_in.username == "carol"
    assert main.auth.username_from_token(logged_in.token) == "carol"


def test_register_duplicate_is_409(healthy_state):
    main.app.state.db = FakeDB([])
    main.register_user(main.RegisterIn(username="dave", password="password123"))
    with pytest.raises(HTTPException) as exc:
        main.register_user(main.RegisterIn(username="dave", password="otherpass1"))
    assert exc.value.status_code == 409


def test_login_wrong_password_is_401(healthy_state):
    main.app.state.db = FakeDB([])
    main.register_user(main.RegisterIn(username="erin", password="password123"))
    with pytest.raises(HTTPException) as exc:
        main.login_user(main.LoginIn(username="erin", password="wrongpass1"))
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        main.login_user(main.LoginIn(username="nobody", password="password123"))
    assert exc.value.status_code == 401


def test_register_validates_input(healthy_state):
    import pydantic

    main.app.state.db = FakeDB([])
    with pytest.raises(pydantic.ValidationError):
        main.RegisterIn(username="ab", password="password123")
    with pytest.raises(pydantic.ValidationError):
        main.RegisterIn(username="bad name!", password="password123")
    with pytest.raises(pydantic.ValidationError):
        main.RegisterIn(username="fine_name-1", password="short")


def test_expired_token_is_401(healthy_state, monkeypatch):
    import jwt as pyjwt

    main.app.state.db = FakeDB([])
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    main.auth._secret_cache.clear()
    stale = pyjwt.encode(
        {"sub": "alice", "exp": datetime(2000, 1, 1)},
        "test-secret",
        algorithm="HS256",
    )
    req = SimpleNamespace(
        headers={"authorization": f"Bearer {stale}"},
        client=SimpleNamespace(host="1.1.1.1"),
    )
    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", req)
    assert exc.value.status_code == 401


def test_like_rate_limited_shared_bucket(healthy_state, monkeypatch):
    monkeypatch.setattr(main, "LIKE_RATE_LIMIT", 2)
    monkeypatch.setattr(main, "LIKE_RATE_WINDOW_S", 60)
    main.app.state.db = FakeDB(
        [
            {"name": "a.png", "createdAt": "2026-01-01T00:00:00"},
            {"name": "b.png", "createdAt": "2026-01-01T00:00:00"},
        ]
    )

    # like + unlike share one 2-action budget ...
    main.like_image("a.png", _req("7.7.7.7"))
    main.unlike_image("a.png", _req("7.7.7.7"))
    with pytest.raises(HTTPException) as exc:
        main.like_image("b.png", _req("7.7.7.7"))
    assert exc.value.status_code == 429


def test_like_noop_consumes_no_quota(healthy_state, monkeypatch):
    monkeypatch.setattr(main, "LIKE_RATE_LIMIT", 2)
    monkeypatch.setattr(main, "LIKE_RATE_WINDOW_S", 60)
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    main.like_image("a.png", _req("7.7.7.7"))
    # Repeated no-ops are free ...
    main.like_image("a.png", _req("7.7.7.7"))
    main.like_image("a.png", _req("7.7.7.7"))
    # ... so one quota unit is still left for a real action.
    out = main.unlike_image("a.png", _req("7.7.7.7"))
    assert (out.likes, out.liked) == (0, False)
    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req("7.7.7.7"))
    assert exc.value.status_code == 429


def test_caller_identity_ignores_forwarded_header():
    req = _req("1.1.1.1", xff="9.9.9.9, 10.0.0.1")
    assert main._caller_identity(req) == "1.1.1.1"


def test_caller_identity_trusts_xff_only_from_trusted_proxy(monkeypatch):
    monkeypatch.setattr(
        main, "_TRUSTED_PROXY_NETS", [ipaddress.ip_network("10.0.0.0/8")]
    )
    # Trusted proxy peer: rightmost untrusted entry wins ...
    assert main._caller_identity(_req("10.1.2.3", xff="9.9.9.9")) == "9.9.9.9"
    # ... a spoofed leftmost entry can't shadow the proxy-appended client IP.
    assert (
        main._caller_identity(_req("10.1.2.3", xff="9.9.9.9, 8.8.8.8"))
        == "8.8.8.8"
    )
    # ... trusted hops inside the chain are skipped ...
    assert (
        main._caller_identity(_req("10.1.2.3", xff="7.7.7.7, 10.9.9.9"))
        == "7.7.7.7"
    )
    # ... all-trusted chain falls back to the peer ...
    assert main._caller_identity(_req("10.1.2.3", xff="10.9.9.9")) == "10.1.2.3"
    # ... untrusted peer: spoofed header ignored ...
    assert main._caller_identity(_req("1.1.1.1", xff="9.9.9.9")) == "1.1.1.1"
    # ... garbage XFF from a trusted proxy falls back to the peer ...
    assert main._caller_identity(_req("10.1.2.3", xff="not-an-ip")) == "10.1.2.3"
    # ... and a trusted proxy without XFF is just itself.
    assert main._caller_identity(_req("10.1.2.3")) == "10.1.2.3"


def test_spoofed_header_cannot_farm_likes(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    main.like_image("a.png", _req("1.1.1.1", xff="9.9.9.9"))
    out = main.like_image("a.png", _req("1.1.1.1", xff="10.0.0.1"))
    assert (out.likes, out.liked) == (1, True)


def test_ensure_likes_fields_persists_backfill(healthy_state):
    main.app.state.db = FakeDB(
        [
            {"name": "legacy.png", "createdAt": "2026-01-01T00:00:00"},
            {
                "name": "divergent.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 5,
                "liked_by": ["a"],
            },
            {
                "name": "corrupt.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": "oops",
                "liked_by": "not-a-list",
            },
        ]
    )

    main._ensure_likes_fields()

    by_name = {d["name"]: d for d in main.app.state.db.images.docs}
    assert by_name["legacy.png"]["likes"] == 0
    assert by_name["legacy.png"]["liked_by"] == []
    assert by_name["divergent.png"]["likes"] == 1
    assert by_name["corrupt.png"]["likes"] == 0
    assert by_name["corrupt.png"]["liked_by"] == []


def test_like_heals_divergent_count(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "a.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 5,
                "liked_by": [],
            }
        ]
    )

    out = main.like_image("a.png", _req("1.1.1.1"))
    assert out.likes == 1
    assert main.app.state.db.images.docs[0]["likes"] == 1


def test_like_status_missing_doc_is_404(healthy_state):
    main.app.state.db = FakeDB([])
    with pytest.raises(HTTPException) as exc:
        main._like_status("gone.png", "1.1.1.1")
    assert exc.value.status_code == 404


def test_list_and_like_agree_on_corrupt_docs(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "neg.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": -5,
                "liked_by": ["a", "b"],
            },
            {
                "name": "wrongtype.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": "oops",
                "liked_by": ["a"],
            },
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    # GET never 500s and matches the write-path count ...
    docs = main.list_images()
    assert [d["likes"] for d in docs] == [2, 1]

    # ... and the write path heals the stored doc instead of 500ing.
    out = main.like_image("wrongtype.png", _req("9.9.9.9"))
    assert (out.likes, out.liked) == (2, True)
    stored = main.app.state.db.images.find_one({"name": "wrongtype.png"})
    assert stored["likes"] == 2
    assert sorted(stored["liked_by"]) == ["a", "alice"]


def test_corrupt_liked_by_reads_zero_on_both_paths(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "badset.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 3,
                "liked_by": "oops",
            }
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    assert main.list_images()[0]["likes"] == 0

    out = main.like_image("badset.png", _req("1.1.1.1"))
    assert (out.likes, out.liked) == (1, True)
    stored = main.app.state.db.images.find_one({"name": "badset.png"})
    assert stored["likes"] == 1
    assert stored["liked_by"] == ["alice"]


def test_duplicate_voters_never_inflate_count(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "dupes.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 2,
                "liked_by": ["a", "a"],
            }
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    # One voter, not two, on both paths ...
    assert main.list_images()[0]["likes"] == 1
    out = main.like_image("dupes.png", _req("b", user="ivan"))
    assert (out.likes, out.liked) == (2, True)

    # ... and the stored doc is deduped.
    stored = main.app.state.db.images.find_one({"name": "dupes.png"})
    assert stored["likes"] == 2
    assert sorted(stored["liked_by"]) == ["a", "ivan"]


def test_migration_dedupes_voters(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "dupes.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 3,
                "liked_by": ["a", "a", "b"],
            }
        ]
    )

    main._ensure_likes_fields()

    doc = main.app.state.db.images.docs[0]
    assert doc["likes"] == 2
    assert doc["liked_by"] == ["a", "b"]


def test_blank_voters_ignored(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "blanks.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 3,
                "liked_by": ["", "   ", "a"],
            }
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    assert main.list_images()[0]["likes"] == 1

    main._ensure_likes_fields()
    doc = main.app.state.db.images.docs[0]
    assert doc["likes"] == 1
    assert doc["liked_by"] == ["a"]


def test_int_env_falls_back_on_empty_or_typo(monkeypatch, capsys):
    monkeypatch.setenv("LIKE_RATE_LIMIT", "")
    assert main._int_env("LIKE_RATE_LIMIT", 30) == 30
    monkeypatch.setenv("LIKE_RATE_LIMIT", "30/min")
    assert main._int_env("LIKE_RATE_LIMIT", 30) == 30
    assert "WARNING" in capsys.readouterr().out
    monkeypatch.setenv("LIKE_RATE_LIMIT", "45")
    assert main._int_env("LIKE_RATE_LIMIT", 30) == 45


def test_int_env_rejects_non_positive(monkeypatch, capsys):
    monkeypatch.setenv("LIKE_RATE_LIMIT", "0")
    assert main._int_env("LIKE_RATE_LIMIT", 30) == 30
    monkeypatch.setenv("LIKE_RATE_WINDOW_S", "-5")
    assert main._int_env("LIKE_RATE_WINDOW_S", 60) == 60
    out = capsys.readouterr().out
    assert out.count("WARNING") == 2


def test_padded_voters_deduped_and_healed(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "padded.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 3,
                "liked_by": ["a", " a", "a "],
            }
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    assert main.list_images()[0]["likes"] == 1

    main._ensure_likes_fields()
    doc = main.app.state.db.images.docs[0]
    assert doc["likes"] == 1
    assert doc["liked_by"] == ["a"]

    out = main.like_image("padded.png", _req("b"))
    assert (out.likes, out.liked) == (2, True)


def test_coincident_wrong_typed_likes_healed_on_noop(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "strone.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": "1",
                "liked_by": ["a"],
            },
            {
                "name": "floatzero.png",
                "createdAt": "2026-01-01T00:00:00",
                "likes": 0.0,
                "liked_by": [],
            },
        ]
    )

    out = main.unlike_image("strone.png", _req("zzz"))
    assert (out.likes, out.liked) == (1, False)
    stored = main.app.state.db.images.find_one({"name": "strone.png"})
    assert stored["likes"] == 1 and isinstance(stored["likes"], int)

    out = main.unlike_image("floatzero.png", _req("zzz"))
    assert (out.likes, out.liked) == (0, False)
    stored = main.app.state.db.images.find_one({"name": "floatzero.png"})
    assert stored["likes"] == 0 and isinstance(stored["likes"], int)


def test_invalid_proxy_cidr_warns_and_keeps_valid(capsys):
    nets = main._parse_trusted_proxy_cidrs("10.0.0.0/33, 10.0.0.0/8")
    assert nets == [ipaddress.ip_network("10.0.0.0/8")]
    assert "10.0.0.0/33" in capsys.readouterr().out


def test_redis_stuck_key_gets_ttl_and_recovers(healthy_state):
    r = FakeRedisWindow()
    main.app.state.redis = r
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    # Legacy key stuck without a TTL and over the limit: still 429 once ...
    key = "likes:ratelimit:user:alice"
    r.vals[key] = 999
    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req("5.5.5.5"))
    assert exc.value.status_code == 429
    # ... but the TTL is repaired, so the caller is not stuck forever.
    assert key in r.with_ttl

    # Next window (as if the key expired): the action goes through.
    r.vals[key] = 0
    out = main.like_image("a.png", _req("5.5.5.5"))
    assert (out.likes, out.liked) == (1, True)


def test_inmemory_sweep_evicts_stale_callers(healthy_state):
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    main._like_rate_buckets["stale"] = [time.monotonic() - 1000]

    main.like_image("a.png", _req("1.1.1.1"))

    assert "stale" not in main._like_rate_buckets


def _view_route():
    for route in main.app.routes:
        if getattr(route, "path", None) == "/images/{name}/view":
            return route
    raise AssertionError("view route missing")


def test_view_route_is_202():
    assert _view_route().status_code == 202


def test_view_increments_and_stamps(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    before = main.app.state.db.images.docs[0].get("last_viewed_at")

    out = main.record_view("a.png", _req("1.1.1.1"))
    assert (out.name, out.views) == ("a.png", 1)

    doc = main.app.state.db.images.docs[0]
    assert doc["views"] == 1
    assert doc["last_viewed_at"] is not None
    assert doc["last_viewed_at"] != before


def test_view_cooldown_same_caller(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    assert main.record_view("a.png", _req("1.1.1.1")).views == 1
    # Refresh-spam inside the window doesn't count ...
    assert main.record_view("a.png", _req("1.1.1.1")).views == 1
    # ... but another caller does.
    assert main.record_view("a.png", _req("2.2.2.2")).views == 2


def test_view_cooldown_expires(healthy_state, monkeypatch):
    monkeypatch.setattr(main, "VIEW_COOLDOWN_S", 60)
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    main.app.state.redis = None

    assert main.record_view("a.png", _req("1.1.1.1")).views == 1
    main._view_cooldown[("a.png", "1.1.1.1")] = time.monotonic() - 61
    assert main.record_view("a.png", _req("1.1.1.1")).views == 2


def test_view_cooldown_uses_redis(healthy_state):
    r = FakeRedisWindow()
    main.app.state.redis = r
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    assert main.record_view("a.png", _req("1.1.1.1")).views == 1
    assert main.record_view("a.png", _req("1.1.1.1")).views == 1
    assert "views:cooldown:a.png:1.1.1.1" in r.with_ttl
    assert main.record_view("a.png", _req("3.3.3.3")).views == 2


def test_view_404_for_unknown_image(healthy_state):
    with pytest.raises(HTTPException) as exc:
        main.record_view("nope.png", _req())
    assert exc.value.status_code == 404


def test_view_never_5xx_without_db(healthy_state):
    main.app.state.db = None
    out = main.record_view("a.png", _req())
    assert (out.name, out.views) == ("a.png", 0)


def test_view_heals_corrupt_count(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "bad.png",
                "createdAt": "2026-01-01T00:00:00",
                "views": "oops",
            }
        ]
    )

    out = main.record_view("bad.png", _req("1.1.1.1"))
    assert out.views == 1
    assert main.app.state.db.images.docs[0]["views"] == 1


def test_list_images_includes_views(healthy_state):
    main.app.state.db = FakeDB(
        [
            {
                "name": "a.png",
                "createdAt": "2026-01-01T00:00:00",
                "views": 4,
                "last_viewed_at": datetime(2026, 1, 2),
            },
            {
                "name": "bad.png",
                "createdAt": "2026-01-01T00:00:00",
                "views": -2,
                "last_viewed_at": "not-a-date",
            },
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    by_name = {d["name"]: d for d in main.list_images()}
    assert by_name["a.png"]["views"] == 4
    assert by_name["a.png"]["last_viewed_at"] == datetime(2026, 1, 2)
    assert by_name["bad.png"]["views"] == 0
    assert by_name["bad.png"]["last_viewed_at"] is None


def test_ensure_views_fields_persists_backfill(healthy_state):
    main.app.state.db = FakeDB(
        [
            {"name": "legacy.png", "createdAt": "2026-01-01T00:00:00"},
            {
                "name": "neg.png",
                "createdAt": "2026-01-01T00:00:00",
                "views": -3,
                "last_viewed_at": "junk",
            },
        ]
    )

    main._ensure_views_fields()

    by_name = {d["name"]: d for d in main.app.state.db.images.docs}
    assert by_name["legacy.png"]["views"] == 0
    assert by_name["legacy.png"]["last_viewed_at"] is None
    assert by_name["neg.png"]["views"] == 0
    assert by_name["neg.png"]["last_viewed_at"] is None


def test_view_never_5xx_when_mongo_raises(healthy_state):
    class BoomImages:
        def find_one(self, *args, **kwargs):
            raise RuntimeError("mongo timeout")

        def update_one(self, *args, **kwargs):
            raise RuntimeError("mongo timeout")

    main.app.state.db = SimpleNamespace(images=BoomImages())

    out = main.record_view("a.png", _req())
    assert (out.name, out.views) == ("a.png", 0)


def test_view_write_failure_still_202(healthy_state):
    class WriteFailImages(FakeCollection):
        def update_one(self, filt, update):
            raise RuntimeError("mongo timeout")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = WriteFailImages(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00", "views": 3}]
    )

    out = main.record_view("a.png", _req("1.1.1.1"))
    assert (out.name, out.views) == ("a.png", 3)


def test_view_reread_failure_reports_increment(healthy_state):
    class FlakyImages:
        def __init__(self):
            self.stored = {"name": "a.png", "views": 0}
            self.reads = 0

        def find_one(self, *args, **kwargs):
            self.reads += 1
            if self.reads > 1:
                raise RuntimeError("mongo timeout")
            return dict(self.stored)

        def update_one(self, filt, update):
            self.stored["views"] += 1
            return SimpleNamespace(matched_count=1, modified_count=1)

    main.app.state.db = SimpleNamespace(images=FlakyImages())
    main.app.state.redis = None

    out = main.record_view("a.png", _req("1.1.1.1"))
    assert (out.name, out.views) == ("a.png", 1)


def test_list_images_skips_unusable_docs(healthy_state):
    main.app.state.db = FakeDB(
        [
            {"name": "good.png", "createdAt": "2026-01-01T00:00:00"},
            {"createdAt": "2026-01-01T00:00:00"},
            {"name": "nodate.png"},
            {"name": "baddate.png", "createdAt": "junk"},
            {"name": 123, "createdAt": "2026-01-01T00:00:00"},
        ]
    )
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    docs = main.list_images()
    assert [d["name"] for d in docs] == ["good.png"]


def test_view_counts_on_fresh_boot_without_redis(healthy_state, monkeypatch):
    # monotonic() starts near 0 after a (re)start: the first view must
    # count even when uptime is below the cooldown window.
    monkeypatch.setattr(main.time, "monotonic", lambda: 5.0)
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    assert main.record_view("a.png", _req("1.1.1.1")).views == 1


def test_list_images_503_when_mongo_raises(healthy_state):
    class BoomImages(FakeCollection):
        def find(self, *args, **kwargs):
            raise RuntimeError("mongo timeout")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = BoomImages([])

    with pytest.raises(HTTPException) as exc:
        main.list_images()
    assert exc.value.status_code == 503


def _listed(names_tiers):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [
            {
                "name": name,
                "createdAt": "2026-01-01T00:00:00",
                "tier": tier,
                "score": score,
            }
            for name, tier, score in names_tiers
        ]
    )
    return {d["name"]: d for d in main.list_images()}


def test_hot_images_served_from_s3_first(healthy_state):
    by_name = _listed([("hot.png", "hot", 19.0), ("cold.png", "cold", 0.0)])

    assert by_name["hot.png"]["object_url"] == "s3-url:hot.png"
    assert by_name["cold.png"]["object_url"] == "minio-url:cold.png"
    assert by_name["hot.png"]["tier"] == "hot"
    assert by_name["hot.png"]["score"] == 19.0


def test_s3_band_served_minio_first(healthy_state):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [
            {
                "name": "warm.png",
                "createdAt": "2026-01-01T00:00:00",
                "tier": "s3",
                "score": 5.0,
            }
        ]
    )

    docs = main.list_images()
    assert docs[0]["object_url"] == "minio-url:warm.png"
    assert docs[0]["tier"] == "s3"


def test_ensure_tiering_fields_defaults(healthy_state):
    main.app.state.db = FakeDB(
        [
            {"name": "legacy.png", "createdAt": "2026-01-01T00:00:00"},
            {
                "name": "junk.png",
                "createdAt": "2026-01-01T00:00:00",
                "tier": "volcano",
                "score": "lots",
            },
        ]
    )

    main._ensure_tiering_fields()

    by_name = {d["name"]: d for d in main.app.state.db.images.docs}
    assert by_name["legacy.png"]["tier"] == "cold"
    assert by_name["legacy.png"]["score"] == 0.0
    assert by_name["junk.png"]["tier"] == "cold"
    assert by_name["junk.png"]["score"] == 0.0


def test_image_out_tier_score_defaults():
    image = main.ImageOut(name="a.png", createdAt="2026-01-01T00:00:00")
    assert (image.tier, image.score) == ("cold", 0.0)


def _collect(response):
    async def collect():
        return b"".join([chunk async for chunk in response.body_iterator])

    return asyncio.run(collect())


class FakeMinioMissing(FakeMinio):
    def stat_object(self, bucket, name):
        raise S3Error("NoSuchKey", "missing", "", "", "", None)


class FakeMinioDown(FakeMinio):
    def stat_object(self, bucket, name):
        raise RuntimeError("connection refused")


def test_list_images_falls_back_to_s3_on_minio_error(healthy_state):
    main.app.state.minio_client = FakeMinioDown()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00", "tier": "cold"}]
    )

    docs = main.list_images()
    assert docs[0]["object_url"] == "s3-url:a.png"


def test_file_serves_s3_only_survivor(healthy_state):
    main.app.state.minio_client = FakeMinioMissing()
    main.app.state.s3_client = FakeS3File({"a.png": b"s3-bytes"})

    response = main.get_image_file("a.png")
    assert response.media_type == "image/png"
    assert _collect(response) == b"s3-bytes"


def test_file_prefers_minio(healthy_state):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3File({"photo.png": b"s3-bytes"})

    assert _collect(main.get_image_file("photo.png")) == b"image-bytes"


def test_file_minio_outage_served_from_s3(healthy_state):
    main.app.state.minio_client = FakeMinioDown()
    main.app.state.s3_client = FakeS3File({"a.png": b"s3-bytes"})

    assert _collect(main.get_image_file("a.png")) == b"s3-bytes"


def test_file_404_when_in_neither_store(healthy_state):
    main.app.state.minio_client = FakeMinioMissing()
    main.app.state.s3_client = FakeS3File({})

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("ghost.png")
    assert exc.value.status_code == 404


def test_file_500_minio_outage_no_s3(healthy_state):
    main.app.state.minio_client = FakeMinioDown()
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 500


def test_file_503_without_storage(healthy_state):
    main.app.state.minio_client = None
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 503


class FakeMinioDenied(FakeMinio):
    def stat_object(self, bucket, name):
        raise S3Error("AccessDenied", "denied", "", "", "", None)


def test_file_minio_denied_falls_back_to_s3(healthy_state):
    main.app.state.minio_client = FakeMinioDenied()
    main.app.state.s3_client = FakeS3File({"a.png": b"s3-bytes"})

    assert _collect(main.get_image_file("a.png")) == b"s3-bytes"


def test_file_minio_denied_s3_missing_is_500(healthy_state):
    main.app.state.minio_client = FakeMinioDenied()
    main.app.state.s3_client = FakeS3File({})

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 500


class FakeMinioNoBucket(FakeMinio):
    def stat_object(self, bucket, name):
        raise S3Error("NoSuchBucket", "no bucket", "", "", "", None)


def test_file_minio_no_bucket_falls_back_to_s3_or_404(healthy_state):
    main.app.state.minio_client = FakeMinioNoBucket()
    main.app.state.s3_client = FakeS3File({"a.png": b"s3-bytes"})
    assert _collect(main.get_image_file("a.png")) == b"s3-bytes"

    main.app.state.s3_client = FakeS3File({})
    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 404


def test_file_minio_unknown_s3_missing_is_503(healthy_state):
    main.app.state.minio_client = None
    main.app.state.s3_client = FakeS3File({})

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 503


def test_file_minio_missing_s3_unconfigured_is_404(
    healthy_state, monkeypatch
):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    main.app.state.minio_client = FakeMinioMissing()
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 404


def test_file_minio_missing_s3_outage_is_503(healthy_state, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    main.app.state.minio_client = FakeMinioMissing()
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png")
    assert exc.value.status_code == 503


def test_list_images_outage_resolves_null(healthy_state):
    main.app.state.minio_client = FakeMinioDown()
    main.app.state.s3_client = None
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    docs = main.list_images()
    assert docs[0]["object_url"] is None


def test_upload_jpeg_creates_webp_variant(healthy_state):
    from test_variants import photo_jpeg

    jpg = photo_jpeg()
    main.app.state.db = FakeDB([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    from fastapi import UploadFile

    async def run():
        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(jpg),
                filename="photo.jpg",
                headers={"content-type": "image/jpeg"},
            )
        )

    out = asyncio.run(run())
    assert out["name"].endswith(".jpg")
    doc = main.app.state.db.images.docs[0]
    assert doc["variant"] == doc["name"].rsplit(".", 1)[0] + ".webp"
    assert doc["name"] in store.buckets["newbucket"]
    assert doc["variant"] in store.buckets["newbucket"]
    assert doc["original_bytes"] == len(jpg)
    assert doc["bytes_saved"] > 0


def test_upload_text_has_no_variant(healthy_state):
    main.app.state.db = FakeDB([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    from fastapi import UploadFile

    async def run():
        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(b"hello world"),
                filename="note.txt",
                headers={"content-type": "text/plain"},
            )
        )

    asyncio.run(run())
    doc = main.app.state.db.images.docs[0]
    assert doc["variant"] is None
    assert doc["bytes_saved"] == 0
    assert list(store.buckets["newbucket"]) == [doc["name"]]


class FakeMinioUpload(FakeMinio):
    def __init__(self):
        self.buckets = {}

    def bucket_exists(self, bucket):
        return bucket in self.buckets or True

    def make_bucket(self, bucket):
        self.buckets.setdefault(bucket, {})

    def put_object(self, bucket, name, data, length, content_type=None):
        self.buckets.setdefault(bucket, {})[name] = data.read()

    def remove_object(self, bucket, name):
        self.buckets.get(bucket, {}).pop(name, None)

    def stat_object(self, bucket, name):
        if name not in self.buckets.get(bucket, {}):
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return SimpleNamespace(content_type="image/png")

    def get_object(self, bucket, name):
        if name not in self.buckets.get(bucket, {}):
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return FakeBytesObj(self.buckets[bucket][name])


class FakeMinioFiles(FakeMinio):
    def __init__(self, files):
        self.files = files

    def stat_object(self, bucket, name):
        if name not in self.files:
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return SimpleNamespace(content_type="image/png")

    def get_object(self, bucket, name):
        if name not in self.files:
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return FakeBytesObj(self.files[name])


class FakeBytesObj:
    def __init__(self, data):
        self._data = data

    def stream(self, chunk_size):
        yield self._data

    def close(self):
        pass

    def release_conn(self):
        pass


def _doc_with_variant():
    return {
        "name": "a.png",
        "createdAt": "2026-01-01T00:00:00",
        "variant": "a.webp",
        "variant_bytes": 100,
        "original_bytes": 400,
        "bytes_saved": 300,
    }


def _webp_req(accept="image/avif,image/webp,image/png,*/*;q=0.8"):
    return SimpleNamespace(
        headers={"accept": accept}, client=SimpleNamespace(host="1.1.1.1")
    )


def test_list_images_includes_variant_url(healthy_state):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB([_doc_with_variant()])

    docs = main.list_images()
    assert docs[0]["variant_url"] == "minio-url:a.webp"
    assert docs[0]["bytes_saved"] == 300


def test_list_images_no_variant_no_url(healthy_state):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    docs = main.list_images()
    assert docs[0]["variant_url"] is None
    assert docs[0]["variant"] is None
    assert docs[0]["bytes_saved"] == 0


def test_file_serves_webp_when_accepted(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles(
        {"a.png": b"orig-bytes", "a.webp": b"webp-bytes"}
    )
    main.app.state.s3_client = None

    assert _collect(main.get_image_file("a.png", _webp_req())) == b"webp-bytes"


def test_file_serves_original_without_webp_accept(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles(
        {"a.png": b"orig-bytes", "a.webp": b"webp-bytes"}
    )
    main.app.state.s3_client = None

    req = SimpleNamespace(
        headers={"accept": "image/png"}, client=SimpleNamespace(host="1.1.1.1")
    )
    assert _collect(main.get_image_file("a.png", req)) == b"orig-bytes"


def test_file_format_original_forces_original(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles(
        {"a.png": b"orig-bytes", "a.webp": b"webp-bytes"}
    )
    main.app.state.s3_client = None

    assert (
        _collect(main.get_image_file("a.png", _webp_req(), format="original"))
        == b"orig-bytes"
    )


def test_file_invalid_format_is_400(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles({"a.png": b"orig-bytes"})
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png", _webp_req(), format="tiny")
    assert exc.value.status_code == 400


def test_ensure_variant_fields_normalizes(healthy_state):
    main.app.state.db = FakeDB(
        [
            {"name": "legacy.png", "createdAt": "2026-01-01T00:00:00"},
            {
                "name": "junk.png",
                "createdAt": "2026-01-01T00:00:00",
                "variant": 123,
                "variant_bytes": -5,
                "original_bytes": "lots",
                "bytes_saved": -1,
            },
        ]
    )

    main._ensure_variant_fields()

    by_name = {d["name"]: d for d in main.app.state.db.images.docs}
    assert by_name["legacy.png"]["variant"] is None
    assert by_name["legacy.png"]["bytes_saved"] == 0
    assert by_name["junk.png"]["variant"] is None
    assert by_name["junk.png"]["variant_bytes"] == 0
    assert by_name["junk.png"]["original_bytes"] == 0
    assert by_name["junk.png"]["bytes_saved"] == 0


class FakeMinioVariantFails(FakeMinioUpload):
    def put_object(self, bucket, name, data, length, content_type=None):
        if name.endswith(".webp"):
            raise RuntimeError("connection reset")
        return super().put_object(bucket, name, data, length, content_type)


def test_upload_variant_failure_still_succeeds(healthy_state):
    from test_variants import photo_jpeg

    main.app.state.db = FakeDB([])
    store = FakeMinioVariantFails()
    main.app.state.minio_client = store

    from fastapi import UploadFile

    async def run():
        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(photo_jpeg()),
                filename="photo.jpg",
                headers={"content-type": "image/jpeg"},
            )
        )

    out = asyncio.run(run())
    doc = main.app.state.db.images.docs[0]
    assert out["name"] == doc["name"]
    assert doc["variant"] is None
    assert doc["bytes_saved"] == 0
    assert list(store.buckets["newbucket"]) == [doc["name"]]


def test_file_falls_back_to_original_when_variant_missing(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles({"a.png": b"orig-bytes"})
    main.app.state.s3_client = FakeS3File({})

    assert _collect(main.get_image_file("a.png", _webp_req())) == b"orig-bytes"


def test_file_negotiated_response_varies_on_accept(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioFiles(
        {"a.png": b"orig-bytes", "a.webp": b"webp-bytes"}
    )
    main.app.state.s3_client = None

    auto = main.get_image_file("a.png", _webp_req())
    assert auto.headers["vary"] == "Accept"
    fixed = main.get_image_file("a.png", _webp_req(), format="original")
    assert "vary" not in fixed.headers


def test_list_images_clamps_saving_without_variant(healthy_state):
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = None
    main.app.state.db = FakeDB(
        [
            {
                "name": "a.png",
                "createdAt": "2026-01-01T00:00:00",
                "variant": None,
                "bytes_saved": 999,
            },
            {
                "name": "b.png",
                "createdAt": "2026-01-01T00:00:00",
                "variant": "b.webp",
                "variant_bytes": 100,
                "original_bytes": 400,
                "bytes_saved": "lots",
            },
        ]
    )

    by_name = {d["name"]: d for d in main.list_images()}
    assert by_name["a.png"]["bytes_saved"] == 0
    assert by_name["b.png"]["bytes_saved"] == 300


class FakeMinioSelective(FakeMinio):
    """Per-name MinIO behavior: missing names 404, error names raise."""

    def __init__(self, missing=(), errored=()):
        self.missing = set(missing)
        self.errored = set(errored)

    def stat_object(self, bucket, name):
        if name in self.errored:
            raise RuntimeError("timeout")
        if name in self.missing:
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return SimpleNamespace(content_type="image/png")

    def get_object(self, bucket, name):
        if name in self.errored:
            raise RuntimeError("timeout")
        if name in self.missing:
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return FakeBytesObj(b"bytes-for-" + name.encode())


def test_file_variant_missing_original_timeout_is_500(healthy_state):
    # Variant provably absent must not decide the outcome when the original
    # probe itself errored: 500 with error evidence, never 404 (old code
    # 404'd here via the shared minio_missing flag).
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioSelective(
        missing=("a.webp",), errored=("a.png",)
    )
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png", _webp_req())
    assert exc.value.status_code == 500


def test_file_variant_error_original_missing_is_404(healthy_state):
    # The variant probe errored, but verdicts derive from the original
    # only: provably missing original + unconfigured S3 is a 404, the same
    # verdict a non-WebP client gets.
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioSelective(
        missing=("a.png",), errored=("a.webp",)
    )
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png", _webp_req())
    assert exc.value.status_code == 404


def test_file_variant_unknown_no_error_is_503(healthy_state):
    # MinIO never connected (no error evidence) + S3 proven missing on both
    # targets: unknown, not 404.
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = None
    main.app.state.s3_client = FakeS3File({})

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png", _webp_req())
    assert exc.value.status_code == 503


def test_file_both_variants_missing_is_404(healthy_state):
    main.app.state.db = FakeDB([_doc_with_variant()])
    main.app.state.minio_client = FakeMinioSelective(
        missing=("a.png", "a.webp")
    )
    main.app.state.s3_client = None

    with pytest.raises(HTTPException) as exc:
        main.get_image_file("a.png", _webp_req())
    assert exc.value.status_code == 404


def test_upload_mislabeled_webp_keeps_original(healthy_state):
    from test_variants import photo_jpeg

    jpg = photo_jpeg()
    main.app.state.db = FakeDB([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    from fastapi import UploadFile

    async def run():
        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(jpg),
                filename="photo.webp",
                headers={"content-type": "image/jpeg"},
            )
        )

    out = asyncio.run(run())
    doc = main.app.state.db.images.docs[0]
    assert out["name"] == doc["name"]
    assert doc["variant"] is None
    assert doc["bytes_saved"] == 0
    # Original bytes intact under the original name; nothing overwritten.
    assert store.buckets["newbucket"][doc["name"]] == jpg


class BoomImages(FakeCollection):
    def find_one(self, filt=None, proj=None):
        raise RuntimeError("mongo timeout")


class BoomInsertCollection(FakeCollection):
    def __init__(self, exc):
        super().__init__([])
        self._exc = exc

    def insert_one(self, doc):
        raise self._exc


def test_register_db_lookup_failure_is_503(healthy_state):
    main.app.state.db = FakeDB([])
    main.app.state.db.users = BoomImages([])

    with pytest.raises(HTTPException) as exc:
        main.register_user(main.RegisterIn(username="xena", password="password123"))
    assert exc.value.status_code == 503


def test_register_insert_failure_is_503(healthy_state):
    from pymongo.errors import DuplicateKeyError

    main.app.state.db = FakeDB([])
    main.app.state.db.users = BoomInsertCollection(RuntimeError("timeout"))
    with pytest.raises(HTTPException) as exc:
        main.register_user(main.RegisterIn(username="xena", password="password123"))
    assert exc.value.status_code == 503

    main.app.state.db.users = BoomInsertCollection(
        DuplicateKeyError("duplicate key")
    )
    with pytest.raises(HTTPException) as exc:
        main.register_user(main.RegisterIn(username="yara", password="password123"))
    assert exc.value.status_code == 409


def test_login_db_failure_is_503(healthy_state):
    main.app.state.db = FakeDB([])
    main.app.state.db.users = BoomImages([])

    with pytest.raises(HTTPException) as exc:
        main.login_user(main.LoginIn(username="xena", password="password123"))
    assert exc.value.status_code == 503


def test_jwt_secret_empty_generates_ephemeral(monkeypatch, capsys):
    monkeypatch.delenv("JWT_SECRET", raising=False)
    main.auth._secret_cache.clear()
    main.auth._secret_warned["short"] = False

    secret = main.auth.get_jwt_secret()
    assert len(secret) == 64
    assert "not set" in capsys.readouterr().out
    # Cached: same value, no second warning.
    assert main.auth.get_jwt_secret() == secret


def test_jwt_secret_short_warns_but_used(monkeypatch, capsys):
    monkeypatch.setenv("JWT_SECRET", "short")
    main.auth._secret_cache.clear()
    main.auth._secret_warned["short"] = False

    assert main.auth.get_jwt_secret() == "short"
    assert "short" in capsys.readouterr().out.lower()


def test_reserved_usernames_rejected(healthy_state):
    main.app.state.db = FakeDB([])
    for name in ("anon", "Anonymous", "ANONYMOUS"):
        with pytest.raises(HTTPException) as exc:
            main.register_user(
                main.RegisterIn(username=name, password="password123")
            )
        assert exc.value.status_code == 400
    # Near-miss is fine.
    out = main.register_user(
        main.RegisterIn(username="anonx", password="password123")
    )
    assert out.username == "anonx"


def test_index_retry_on_register(healthy_state, capsys):
    class NoIndexCollection(FakeCollection):
        def create_index(self, *args, **kwargs):
            raise RuntimeError("mongo down")

    main.auth._index_ready["users"] = False
    main.app.state.db = FakeDB([])
    main.app.state.db.users = NoIndexCollection([])

    # Index can't be ensured: refuse with 503 rather than risk silent
    # duplicates that would break the 409 contract.
    with pytest.raises(HTTPException) as exc:
        main.register_user(
            main.RegisterIn(username="quinn", password="password123")
        )
    assert exc.value.status_code == 503
    assert "unique index" in capsys.readouterr().out

    # Once Mongo can create it, the flag sticks and later registers skip it.
    main.auth._index_ready["users"] = False
    main.app.state.db = FakeDB([])
    out = main.register_user(
        main.RegisterIn(username="ruth", password="password123")
    )
    assert out.username == "ruth"
    assert main.auth._index_ready["users"] is True
    assert main.app.state.db.users._index_created is True


def test_reserved_username_token_rejected(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    # A token minted before the reservation (or hand-crafted) for a
    # reserved name must not authenticate, even with a valid signature.
    # (_user_token call pins the test JWT secret.)
    _user_token("alice")
    import jwt as pyjwt

    forged = pyjwt.encode({"sub": "anon"}, "test-secret", algorithm="HS256")
    req = SimpleNamespace(
        headers={"authorization": f"Bearer {forged}"},
        client=SimpleNamespace(host="1.1.1.1"),
    )
    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", req)
    assert exc.value.status_code == 401


def test_reserved_username_login_rejected(healthy_state):
    main.app.state.db = FakeDB([])
    main.app.state.db.users.insert_one(
        {
            "username": "anonymous",
            "password_hash": main.auth.hash_password("password123"),
            "createdAt": "2026-01-01T00:00:00",
        }
    )
    with pytest.raises(HTTPException) as exc:
        main.login_user(
            main.LoginIn(username="anonymous", password="password123")
        )
    assert exc.value.status_code == 401


class BoomFindCollection(FakeCollection):
    def find_one(self, *args, **kwargs):
        raise RuntimeError("mongo timeout")


def test_like_read_failure_is_503(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    main.app.state.db.images = BoomFindCollection(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req())
    assert exc.value.status_code == 503

    with pytest.raises(HTTPException) as exc:
        main._like_status("a.png", "alice")
    assert exc.value.status_code == 503

    with pytest.raises(HTTPException) as exc:
        main.unlike_image("a.png", _req())
    assert exc.value.status_code == 503


class BoomUpdateCollection(FakeCollection):
    def update_one(self, filt, update):
        raise RuntimeError("mongo timeout")


def test_like_write_failure_is_503(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )
    main.app.state.db.images = BoomUpdateCollection(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req())
    assert exc.value.status_code == 503


class FakePresignClient:
    def presigned_get_object(self, bucket, name, expires=None):
        return f"public-url:{name}"


class FakeRedisCache:
    def __init__(self, seed=None):
        self.store = dict(seed or {})

    def get(self, key):
        return self.store.get(key)

    def setex(self, key, ttl, value):
        self.store[key] = value

    def delete(self, key):
        self.store.pop(key, None)


def _doc_minimal(name="a.png"):
    return {"name": name, "createdAt": "2026-01-01T00:00:00"}


def test_listing_signs_with_public_endpoint(healthy_state, monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    main.app.state.db = FakeDB([_doc_minimal()])
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = FakePresignClient()
    main.app.state.s3_client = None
    main.app.state.redis = None

    docs = main.list_images()
    assert docs[0]["object_url"] == "public-url:a.png"


def test_listing_prefers_minio_client_without_presign_client(healthy_state):
    main.app.state.db = FakeDB([_doc_minimal()])
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None

    docs = main.list_images()
    assert docs[0]["object_url"] == "minio-url:a.png"


def test_listing_drops_stale_internal_cached_url(healthy_state, monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    main.app.state.db = FakeDB([_doc_minimal()])
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = FakePresignClient()
    main.app.state.s3_client = None
    main.app.state.redis = FakeRedisCache(
        {"signedurl:a.png": "http://minio:9000/newbucket/a.png?stale=1"}
    )

    docs = main.list_images()
    # Stale internal-host URL is recomputed, not served, and replaced.
    assert docs[0]["object_url"] == "public-url:a.png"
    assert main.app.state.redis.store["signedurl:a.png"] == "public-url:a.png"


def test_listing_keeps_fresh_public_cached_url(healthy_state, monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    main.app.state.db = FakeDB([_doc_minimal()])
    main.app.state.minio_client = None
    main.app.state.minio_presign_client = None
    main.app.state.s3_client = None
    main.app.state.redis = FakeRedisCache(
        {"signedurl:a.png": "https://cdn.example.com:9000/newbucket/a.png?fresh=1"}
    )

    docs = main.list_images()
    assert docs[0]["object_url"] == "https://cdn.example.com:9000/newbucket/a.png?fresh=1"


def test_stale_check_only_judges_minio_hosts(monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    assert main._is_stale_cached_url("http://minio:9000/b/o?x=1") is True
    assert main._is_stale_cached_url("http://cdn.example.com:9000/b/o?x=1") is False
    assert (
        main._is_stale_cached_url(
            "https://sb.s3.us-west-2.amazonaws.com/o?x=1"
        )
        is False
    )
    assert main._is_stale_cached_url("not a url") is False


def test_stale_check_catches_port_and_scheme_rotation(monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    # Same host, different port: unreachable from browsers.
    assert main._is_stale_cached_url("http://cdn.example.com:9001/b/o?x=1") is True
    assert main._is_stale_cached_url("http://cdn.example.com:9000/b/o?x=1") is False
    # https flip: mixed-content blocked on an https page, or unreachable.
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "true")
    assert main._is_stale_cached_url("http://cdn.example.com:9000/b/o?x=1") is True
    assert main._is_stale_cached_url("https://cdn.example.com:9000/b/o?x=1") is False


def test_stale_check_uses_public_default_when_unset(monkeypatch):
    monkeypatch.delenv("MINIO_PUBLIC_ENDPOINT", raising=False)
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    # Public default is localhost:9000, not the service endpoint.
    assert main._is_stale_cached_url("http://minio:9000/b/o?x=1") is True
    assert main._is_stale_cached_url("http://localhost:9000/b/o?x=1") is False


def test_public_endpoint_strips_scheme(monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "https://cdn.example.com:9000")
    assert main._public_endpoint() == "cdn.example.com:9000"


def test_public_secure_explicit_wins_over_scheme(monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "https://cdn.example.com:9000")
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    assert main._public_secure() is False
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "true")
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "http://cdn.example.com:9000")
    assert main._public_secure() is True


def test_public_secure_inferred_from_scheme(monkeypatch):
    monkeypatch.delenv("MINIO_PUBLIC_SECURE", raising=False)
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "https://cdn.example.com:9000")
    assert main._public_secure() is True
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    assert main._public_secure() is False


def test_list_images_keeps_cached_s3_url(healthy_state, monkeypatch):
    class CountingS3(FakeS3):
        def __init__(self):
            self.calls = 0

        def generate_presigned_url(self, op, Params=None, ExpiresIn=None):
            self.calls += 1
            return super().generate_presigned_url(op, Params, ExpiresIn)

    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "cdn.example.com:9000")
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00", "tier": "hot"}]
    )
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = FakePresignClient()
    s3 = CountingS3()
    main.app.state.s3_client = s3
    cached = "https://sb.s3.us-west-2.amazonaws.com/a.png?x=1"
    main.app.state.redis = FakeRedisCache({"signedurl:a.png": cached})

    docs = main.list_images()
    assert docs[0]["object_url"] == cached
    assert s3.calls == 0


def test_stale_check_retires_rotated_public_host(monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "tunnel.example.com:9000")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    # Cached URL from the previous public host: dropped and re-signed.
    assert main._is_stale_cached_url("http://localhost:9000/b/o?x=1") is True
    assert main._is_stale_cached_url("https://tunnel.example.com:9000/b/o?x=1") is False


def test_listing_drops_rotated_public_cached_url(healthy_state, monkeypatch):
    monkeypatch.setenv("MINIO_PUBLIC_ENDPOINT", "tunnel.example.com:9000")
    monkeypatch.setenv("MINIO_PUBLIC_SECURE", "false")
    monkeypatch.setattr(main, "MINIO_ENDPOINT", "minio:9000")
    main.app.state.db = FakeDB([_doc_minimal()])
    main.app.state.minio_client = FakeMinio()
    main.app.state.minio_presign_client = FakePresignClient()
    main.app.state.s3_client = None
    main.app.state.redis = FakeRedisCache(
        {"signedurl:a.png": "http://localhost:9000/newbucket/a.png?x=1"}
    )

    docs = main.list_images()
    assert docs[0]["object_url"] == "public-url:a.png"


def _upload_bytes(data, filename="photo.jpg", ctype="image/jpeg"):
    from fastapi import UploadFile

    async def run():
        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(data),
                filename=filename,
                headers={"content-type": ctype},
            )
        )

    return asyncio.run(run())


def test_upload_duplicate_bytes_returns_existing(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((64, 48))
    main.app.state.db = FakeDB([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    first = _upload_bytes(jpg)
    second = _upload_bytes(jpg)
    assert first["name"] == second["name"]
    assert len(main.app.state.db.images.docs) == 1
    assert len(store.buckets["newbucket"]) == 2  # original + its variant
    doc = main.app.state.db.images.docs[0]
    assert doc["original_sha256"] == hashlib.sha256(jpg).hexdigest()


def test_upload_different_bytes_stores_both(healthy_state):
    from test_variants import photo_jpeg

    main.app.state.db = FakeDB([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    first = _upload_bytes(photo_jpeg((32, 32)), filename="a.jpg")
    second = _upload_bytes(photo_jpeg((48, 48)), filename="b.jpg")
    assert first["name"] != second["name"]
    assert len(main.app.state.db.images.docs) == 2


def test_upload_race_returns_winner(healthy_state):
    import hashlib

    from pymongo.errors import DuplicateKeyError

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    winner = {
        "name": "winner.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
    }

    class RaceCollection(FakeCollection):
        """Simulates losing a same-bytes race: our check finds nothing,
        the concurrent uploader's doc lands before our insert."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._finds = 0

        def find_one(self, filt=None, proj=None):
            self._finds += 1
            if self._finds == 1:
                return None
            return dict(winner)

        def insert_one(self, doc):
            raise DuplicateKeyError("E11000 duplicate key")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = RaceCollection([])
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    out = _upload_bytes(jpg)
    assert out["name"] == "winner.jpg"
    assert out["createdAt"] == "2026-01-01T00:00:00"
    # Loser's MinIO objects were cleaned up, not orphaned.
    assert store.buckets.get("newbucket", {}) == {}


def test_upload_reread_failure_is_503(healthy_state):
    import hashlib

    from pymongo.errors import DuplicateKeyError

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))

    class FlakyFindCollection(FakeCollection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._finds = 0

        def find_one(self, filt=None, proj=None):
            self._finds += 1
            if self._finds == 1:
                return None
            raise RuntimeError("mongo timeout")

        def insert_one(self, doc):
            raise DuplicateKeyError("E11000 duplicate key")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = FlakyFindCollection([])
    main.app.state.minio_client = FakeMinioUpload()

    async def run():
        from fastapi import UploadFile

        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(jpg),
                filename="a.jpg",
                headers={"content-type": "image/jpeg"},
            )
        )

    import asyncio as _asyncio

    resp = _asyncio.run(run())
    assert resp.status_code == 503


def test_upload_lookup_failure_is_503(healthy_state):
    from test_variants import photo_jpeg

    class BoomFind(FakeCollection):
        def find_one(self, *args, **kwargs):
            raise RuntimeError("mongo timeout")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = BoomFind([])
    main.app.state.minio_client = FakeMinioUpload()

    async def run():
        from fastapi import UploadFile

        return await main.upload_image(
            UploadFile(
                file=io.BytesIO(photo_jpeg((16, 16))),
                filename="a.jpg",
                headers={"content-type": "image/jpeg"},
            )
        )

    import asyncio as _asyncio

    resp = _asyncio.run(run())
    assert resp.status_code == 503


def test_ensure_upload_index_is_sparse_unique(healthy_state):
    seen = {}

    class IndexCollection(FakeCollection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.calls = 0

        def create_index(self, *args, **kwargs):
            self.calls += 1
            seen["args"] = args
            seen["kwargs"] = kwargs
            return "original_sha256_1"

    main.app.state.db = FakeDB([])
    main.app.state.db.images = IndexCollection([])

    # Attempted on every call (no sticky cached flag): a dropped index
    # or a new DB handle is picked up immediately instead of silently
    # degrading dedup.
    assert main._ensure_upload_index(main.app.state.db) is True
    assert main._ensure_upload_index(main.app.state.db) is True
    assert main.app.state.db.images.calls == 2
    assert seen["args"] == ("original_sha256",)
    assert seen["kwargs"].get("unique") is True
    assert seen["kwargs"].get("sparse") is True


def test_upload_heals_missing_canonical_object(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((64, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "likes": 3,
        "liked_by": ["alice"],
        "views": 5,
        "variant": "canon.webp",
        "variant_bytes": 10,
        "original_bytes": len(jpg),
        "bytes_saved": 1,
    }
    main.app.state.db = FakeDB([dict(doc)])
    # Object gone from MinIO (out-of-band delete), doc says otherwise.
    store = FakeMinioUpload()
    main.app.state.minio_client = store

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"

    stored = main.app.state.db.images.docs[0]
    assert stored["likes"] == 3
    assert stored["liked_by"] == ["alice"]
    assert stored["views"] == 5
    assert stored["variant"] == "canon.webp"
    assert stored["variant_bytes"] > 0
    assert stored["original_bytes"] == len(jpg)
    # Bytes healed in place under the same names.
    assert set(store.buckets["newbucket"]) == {"canon.jpg", "canon.webp"}


class CountingMinioUpload(FakeMinioUpload):
    def __init__(self):
        super().__init__()
        self.puts = []

    def put_object(self, bucket, name, data, length, content_type=None):
        self.puts.append(name)
        return super().put_object(bucket, name, data, length, content_type)


def test_upload_heals_missing_variant_only(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((64, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "canon.webp",
        "variant_bytes": 10,
        "original_bytes": len(jpg),
        "bytes_saved": 1,
    }
    main.app.state.db = FakeDB([dict(doc)])
    # Original present, variant file missing: heal only the variant.
    store = CountingMinioUpload()
    store.buckets.setdefault("newbucket", {})["canon.jpg"] = jpg
    main.app.state.minio_client = store

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"
    # Only the variant was (re)stored; the original was not rewritten.
    assert store.puts == ["canon.webp"]
    stored = main.app.state.db.images.docs[0]
    assert stored["variant"] == "canon.webp"
    assert stored["variant_bytes"] > 0


def test_upload_heal_drops_untranscodable_variant(healthy_state, monkeypatch):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "odd.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "odd.webp",
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    main.app.state.minio_client = store
    monkeypatch.setattr(main.variants, "make_webp_variant", lambda body: None)

    out = _upload_bytes(jpg, filename="other.jpg")
    assert out["name"] == "odd.jpg"
    stored = main.app.state.db.images.docs[0]
    assert stored["variant"] is None
    assert stored["bytes_saved"] == 0
    # Old variant file removed; no unreferenced leftovers.
    assert "odd.webp" not in store.buckets.get("newbucket", {})
    assert set(store.buckets.get("newbucket", {})) == {"odd.jpg"}


def test_upload_heals_missing_variant_only(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((48, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "canon.webp",
        "likes": 2,
        "liked_by": ["carol"],
    }
    main.app.state.db = FakeDB([dict(doc)])

    puts = []

    class CountingMinio(FakeMinioUpload):
        def put_object(self, bucket, name, data, length, content_type=None):
            puts.append(name)
            return super().put_object(bucket, name, data, length, content_type)

    store = CountingMinio()
    store.buckets.setdefault("newbucket", {})["canon.jpg"] = jpg
    main.app.state.minio_client = store

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"
    # Original was already verified present: not re-uploaded.
    assert puts == ["canon.webp"]
    stored = main.app.state.db.images.docs[0]
    assert stored["variant"] == "canon.webp"
    assert stored["liked_by"] == ["carol"]
    assert stored["likes"] == 2


def test_upload_heal_drops_stale_variant(healthy_state, monkeypatch):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    monkeypatch.setattr(main.variants, "make_webp_variant", lambda body: None)
    doc = {
        "name": "odd.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "odd.webp",
        "likes": 1,
        "liked_by": ["dave"],
        "bytes_saved": 100,
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    # Only the stale variant file survived; the original is gone.
    store.buckets.setdefault("newbucket", {})["odd.webp"] = b"stale-variant-bytes"
    main.app.state.minio_client = store

    out = _upload_bytes(jpg, filename="other.jpg")
    assert out["name"] == "odd.jpg"
    stored = main.app.state.db.images.docs[0]
    assert stored["variant"] is None
    assert stored["bytes_saved"] == 0
    assert "odd.webp" not in store.buckets["newbucket"]
    assert store.buckets["newbucket"]["odd.jpg"] == jpg


class StoringFakeS3(FakeS3):
    """S3 double that actually stores bytes (head/put/delete)."""

    def __init__(self, files=None):
        self.files = dict(files or {})

    def head_object(self, Bucket, Key):
        if Key not in self.files:
            raise FakeS3Error("NoSuchKey")
        return {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.files[Key] = Body
        return {}

    def delete_object(self, Bucket, Key):
        self.files.pop(Key, None)
        return {}


def test_upload_heal_drops_s3_stale_variant(healthy_state, monkeypatch):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    monkeypatch.setattr(main.variants, "make_webp_variant", lambda body: None)
    doc = {
        "name": "odd.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "odd.webp",
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    store.buckets.setdefault("newbucket", {})["odd.webp"] = b"stale-variant-bytes"
    main.app.state.minio_client = store
    main.app.state.s3_client = StoringFakeS3({"odd.webp": b"stale-variant-s3"})

    out = _upload_bytes(jpg, filename="other.jpg")
    assert out["name"] == "odd.jpg"
    assert "odd.webp" not in store.buckets["newbucket"]
    assert "odd.webp" not in main.app.state.s3_client.files


def test_upload_heal_refreshes_s3_variant(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((48, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": "canon.webp",
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    store.buckets.setdefault("newbucket", {})["canon.jpg"] = jpg
    main.app.state.minio_client = store
    main.app.state.s3_client = StoringFakeS3({"canon.webp": b"stale-s3-variant"})

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"
    fresh = store.buckets["newbucket"]["canon.webp"]
    assert main.app.state.s3_client.files["canon.webp"] == fresh
    assert main.app.state.s3_client.files["canon.webp"] != b"stale-s3-variant"


def test_upload_race_orphan_cleanup_retries_transient(healthy_state):
    import hashlib

    from pymongo.errors import DuplicateKeyError

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    winner = {
        "name": "winner.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
    }

    class RaceCollection(FakeCollection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._finds = 0

        def find_one(self, filt=None, proj=None):
            self._finds += 1
            if self._finds == 1:
                return None
            return dict(winner)

        def insert_one(self, doc):
            raise DuplicateKeyError("E11000 duplicate key")

    class FlakyRemoveMinio(FakeMinioUpload):
        def __init__(self):
            super().__init__()
            self.failures = 0

        def remove_object(self, bucket, name):
            if self.failures < 1:
                self.failures += 1
                raise RuntimeError("minio blip")
            return super().remove_object(bucket, name)

    main.app.state.db = FakeDB([])
    main.app.state.db.images = RaceCollection([])
    store = FlakyRemoveMinio()
    main.app.state.minio_client = store

    out = _upload_bytes(jpg)
    assert out["name"] == "winner.jpg"
    assert store.buckets.get("newbucket", {}) == {}


def test_upload_race_orphan_persistent_failure_is_error(healthy_state, capsys):
    import hashlib

    from pymongo.errors import DuplicateKeyError

    from test_variants import photo_jpeg

    jpg = photo_jpeg((32, 32))
    digest = hashlib.sha256(jpg).hexdigest()
    winner = {
        "name": "winner.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
    }

    class RaceCollection(FakeCollection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._finds = 0

        def find_one(self, filt=None, proj=None):
            self._finds += 1
            if self._finds == 1:
                return None
            return dict(winner)

        def insert_one(self, doc):
            raise DuplicateKeyError("E11000 duplicate key")

    class DeadRemoveMinio(FakeMinioUpload):
        def remove_object(self, bucket, name):
            raise RuntimeError("minio down")

    main.app.state.db = FakeDB([])
    main.app.state.db.images = RaceCollection([])
    main.app.state.minio_client = DeadRemoveMinio()

    out = _upload_bytes(jpg)
    assert out["name"] == "winner.jpg"
    assert "ERROR" in capsys.readouterr().out


def test_upload_regenerates_variant_for_variant_less_doc(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((64, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": None,
        "likes": 2,
        "liked_by": ["carol"],
        "views": 5,
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    store.buckets.setdefault("newbucket", {})["canon.jpg"] = jpg
    main.app.state.minio_client = store

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"
    stored = main.app.state.db.images.docs[0]
    # Engagement untouched, variant regenerated in place.
    assert stored["likes"] == 2
    assert stored["liked_by"] == ["carol"]
    assert stored["views"] == 5
    assert stored["variant"] == "canon.webp"
    assert stored["variant_bytes"] > 0
    assert len(store.buckets["newbucket"]["canon.webp"]) == stored["variant_bytes"]
    assert "canon.jpg" in store.buckets["newbucket"]


def test_upload_regen_refreshes_stale_s3_variant(healthy_state):
    import hashlib

    from test_variants import photo_jpeg

    jpg = photo_jpeg((64, 48))
    digest = hashlib.sha256(jpg).hexdigest()
    doc = {
        "name": "canon.jpg",
        "createdAt": "2026-01-01T00:00:00",
        "original_sha256": digest,
        "variant": None,
    }
    main.app.state.db = FakeDB([dict(doc)])
    store = FakeMinioUpload()
    store.buckets.setdefault("newbucket", {})["canon.jpg"] = jpg
    main.app.state.minio_client = store
    main.app.state.s3_client = StoringFakeS3({"canon.webp": b"stale-variant"})

    out = _upload_bytes(jpg, filename="other-name.jpg")
    assert out["name"] == "canon.jpg"
    fresh = store.buckets["newbucket"]["canon.webp"]
    assert main.app.state.s3_client.files["canon.webp"] == fresh
    assert fresh != b"stale-variant"
