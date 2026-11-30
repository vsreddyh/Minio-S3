"""Tests for popularity-driven tiering (issue #11). No services needed."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from minio.error import S3Error

from app import tiering


class FakeS3Error(Exception):
    """Boto-shaped error: code attr + response dict, like ClientError."""

    def __init__(self, code="NoSuchKey"):
        super().__init__(code)
        self.code = code
        self.response = {"Error": {"Code": code}}


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    # run_once() scores against the wall clock; pin it so engagement
    # fixtures stay fresh and decay math stays deterministic.
    monkeypatch.setattr(tiering, "_now", lambda: datetime(2026, 1, 10))


class FakeMinioObj:
    """Mirrors prod: a bare HTTP-ish body with getheader(), and NO
    .content_type attribute (only stat_object carries the type)."""

    def __init__(self, data, content_type="image/png"):
        self._data = data
        self._content_type = content_type

    def read(self):
        return self._data

    def getheader(self, name):
        if name.lower() == "content-type":
            return self._content_type
        return None

    def close(self):
        pass

    def release_conn(self):
        pass


class FakeMinioStore:
    def __init__(self):
        self.buckets = {}
        self.content_types = {}

    def _b(self, bucket):
        return self.buckets.setdefault(bucket, {})

    def put_bytes(self, bucket, name, data=b"img", content_type=None):
        self._b(bucket)[name] = data
        self.content_types[(bucket, name)] = (
            content_type
            if content_type is not None
            else ("image/webp" if name.endswith(".webp") else "image/png")
        )

    def put_object(self, bucket, name, data, length, content_type=None):
        raw = data.read() if hasattr(data, "read") else data
        self._b(bucket)[name] = raw
        self.content_types[(bucket, name)] = (
            content_type
            if content_type is not None
            else ("image/webp" if name.endswith(".webp") else "image/png")
        )

    def stat_object(self, bucket, name):
        if name not in self._b(bucket):
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return SimpleNamespace(
            content_type=self.content_types.get((bucket, name), "image/png")
        )

    def get_object(self, bucket, name):
        if name not in self._b(bucket):
            raise S3Error("NoSuchKey", "missing", "", "", "", None)
        return FakeMinioObj(
            self._b(bucket)[name],
            self.content_types.get((bucket, name), "image/png"),
        )

    def remove_object(self, bucket, name):
        self._b(bucket).pop(name, None)
        self.content_types.pop((bucket, name), None)


class FakeS3Store:
    def __init__(self):
        self.buckets = {}
        self.content_types = {}

    def put_bytes(self, bucket, name, data=b"img"):
        self.buckets.setdefault(bucket, {})[name] = data

    def head_object(self, Bucket, Key):
        if Key not in self.buckets.get(Bucket, {}):
            raise FakeS3Error("NoSuchKey")
        return {}

    def put_object(self, Bucket, Key, Body, ContentType=None):
        self.buckets.setdefault(Bucket, {})[Key] = Body
        self.content_types[(Bucket, Key)] = ContentType
        return {}

    def get_object(self, Bucket, Key):
        if Key not in self.buckets.get(Bucket, {}):
            raise FakeS3Error("NoSuchKey")
        return {"Body": FakeMinioObj(self.buckets[Bucket][Key])}

    def delete_object(self, Bucket, Key):
        self.buckets.get(Bucket, {}).pop(Key, None)
        return {}


class FakeRedisStore:
    def __init__(self):
        self.deleted = []

    def delete(self, key):
        self.deleted.append(key)
        return 1


class FakeImages:
    def __init__(self, docs):
        self.docs = docs

    def find(self, *args, **kwargs):
        return list(self.docs)

    def find_one(self, filt=None, proj=None):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in (filt or {}).items()):
                return doc
        return None

    def update_one(self, filt, update):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in (filt or {}).items()):
                for op, changes in update.items():
                    if op == "$set":
                        doc.update(changes)
                    elif op == "$inc":
                        for k, v in changes.items():
                            doc[k] = int(doc.get(k, 0) or 0) + v
                return SimpleNamespace(matched_count=1)
        return SimpleNamespace(matched_count=0)

    def delete_one(self, filt):
        for i, doc in enumerate(self.docs):
            if all(doc.get(k) == v for k, v in (filt or {}).items()):
                del self.docs[i]
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)


class FakeDB:
    def __init__(self, docs):
        self.images = FakeImages(docs)


def cfg(**over):
    base = dict(tiering.DEFAULTS)
    base.update(over)
    return base


def test_compute_score_fresh():
    now = datetime(2026, 1, 10)
    score = tiering.compute_score(
        2, 4, now, now - timedelta(days=1), now, 3.0, 1.0, 7.0
    )
    assert score == 10.0


def test_compute_score_decays_with_age():
    now = datetime(2026, 1, 31)
    fresh = tiering.compute_score(10, 0, None, now, now, 3.0, 1.0, 7.0)
    stale = tiering.compute_score(
        10, 0, None, now - timedelta(days=30), now, 3.0, 1.0, 7.0
    )
    assert fresh == 30.0
    assert 0.0 < stale < 5.0


def test_compute_score_corrupt_inputs_zero():
    now = datetime(2026, 1, 10)
    assert tiering.compute_score("oops", None, None, None, now, 3.0, 1.0, 7.0) == 0.0
    assert tiering.compute_score(True, -5, None, None, now, 3.0, 1.0, 7.0) == 0.0


def test_decide_tier_hysteresis():
    assert tiering.decide_tier(10.0, False, 10.0, 2.0) == "hot"
    assert tiering.decide_tier(25.0, True, 10.0, 2.0) == "hot"
    assert tiering.decide_tier(1.9, True, 10.0, 2.0) == "cold"
    assert tiering.decide_tier(1.9, False, 10.0, 2.0) == "cold"
    assert tiering.decide_tier(2.0, True, 10.0, 2.0) == "s3"
    assert tiering.decide_tier(5.0, True, 10.0, 2.0) == "s3"
    assert tiering.decide_tier(5.0, False, 10.0, 2.0) == "cold"


def _run(docs, minio_names=(), s3_names=(), **cfg_over):
    minio = FakeMinioStore()
    for n in minio_names:
        minio.put_bytes("mb", n)
    s3 = FakeS3Store()
    for n in s3_names:
        s3.put_bytes("sb", n)
    redis = FakeRedisStore()
    db = FakeDB(docs)
    stats = tiering.run_once(db, minio, s3, redis, cfg(**cfg_over), "mb", "sb")
    return db, minio, s3, redis, stats


def test_promote_hot_to_s3():
    docs = [
        {
            "name": "hot.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 5,
            "liked_by": ["a"],
            "views": 4,
            "last_viewed_at": datetime(2026, 1, 10),
        }
    ]
    db, minio, s3, redis, stats = _run(docs, minio_names=("hot.png",))

    assert "hot.png" in s3.buckets["sb"]
    assert s3.buckets["sb"]["hot.png"] == b"img"
    doc = db.images.docs[0]
    assert doc["tier"] == "hot"
    assert doc["score"] == 19.0
    assert "hot.png" in minio.buckets["mb"]  # MinIO never purged
    assert "signedurl:hot.png" in redis.deleted
    assert (stats["promoted"], stats["demoted"], stats["errors"]) == (1, 0, 0)


def test_demote_cold_from_s3():
    docs = [
        {
            "name": "cold.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 0,
            "liked_by": [],
            "views": 0,
            "tier": "hot",
        }
    ]
    db, minio, s3, redis, stats = _run(
        docs, minio_names=("cold.png",), s3_names=("cold.png",)
    )

    assert "cold.png" not in s3.buckets.get("sb", {})
    assert "cold.png" in minio.buckets["mb"]  # source of truth kept
    assert db.images.docs[0]["tier"] == "cold"
    assert "signedurl:cold.png" in redis.deleted
    assert (stats["promoted"], stats["demoted"]) == (0, 1)


def test_untouched_never_leaves_minio():
    docs = [{"name": "tail.png", "createdAt": datetime(2026, 1, 10)}]
    db, minio, s3, redis, stats = _run(docs, minio_names=("tail.png",))

    assert s3.buckets.get("sb", {}) == {}
    assert db.images.docs[0]["tier"] == "cold"
    assert db.images.docs[0]["score"] == 0.0
    assert stats["promoted"] == stats["demoted"] == stats["errors"] == 0


def test_band_keeps_s3_copy_as_s3_tier():
    docs = [
        {
            "name": "warm.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 1,
            "views": 2,
            "last_viewed_at": datetime(2026, 1, 10),
        }
    ]
    db, minio, s3, redis, stats = _run(
        docs, minio_names=("warm.png",), s3_names=("warm.png",)
    )

    assert "warm.png" in s3.buckets["sb"]  # no flap on the copy
    assert db.images.docs[0]["tier"] == "s3"
    assert db.images.docs[0]["score"] == 5.0
    assert (stats["promoted"], stats["demoted"]) == (0, 0)


def test_neither_store_is_error_not_loss():
    docs = [{"name": "ghost.png", "createdAt": datetime(2026, 1, 10), "tier": "s3"}]
    db, minio, s3, redis, stats = _run(docs)

    assert stats["errors"] == 1
    assert stats["promoted"] == stats["demoted"] == 0
    assert db.images.docs[0]["tier"] == "s3"  # left as-is, score still stored
    assert db.images.docs[0]["score"] == 0.0
    # No copy anywhere means the cached URL must go, not linger 55min.
    assert "signedurl:ghost.png" in redis.deleted


def test_high_score_s3_only_tiers_hot():
    docs = [{"name": "orphan.png", "createdAt": datetime(2026, 1, 10), "likes": 9}]
    db, minio, s3, redis, stats = _run(docs, s3_names=("orphan.png",))

    # Score-first rule holds without a MinIO copy: hot is S3-first, which
    # is also the only way to serve this object.
    assert db.images.docs[0]["tier"] == "hot"
    assert db.images.docs[0]["score"] == 27.0
    assert stats["s3_only"] == 1
    assert stats["errors"] == 0


def test_minio_client_down_skips_placement():
    docs = [
        {
            "name": "warm.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 1,
            "views": 2,
            "last_viewed_at": datetime(2026, 1, 10),
            "tier": "cold",
        }
    ]
    db = FakeDB(docs)
    s3 = FakeS3Store()
    s3.put_bytes("sb", "warm.png")
    redis = FakeRedisStore()
    stats = tiering.run_once(db, None, s3, redis, cfg(), "mb", "sb")

    # Unreachable MinIO is unknown, not absent: keep tier, store score.
    assert db.images.docs[0]["score"] == 5.0
    assert db.images.docs[0]["tier"] == "cold"
    assert stats["skipped"] == 1
    assert stats["errors"] == stats["s3_only"] == 0
    assert redis.deleted == []


def test_full_outage_skips_everything():
    docs = [
        {"name": "a.png", "createdAt": datetime(2026, 1, 10), "tier": "hot"},
        {"name": "b.png", "createdAt": datetime(2026, 1, 10), "tier": "cold"},
    ]
    db = FakeDB(docs)
    stats = tiering.run_once(
        db, None, None, FakeRedisStore(), cfg(), "mb", "sb"
    )

    assert stats["skipped"] == 2
    assert stats["errors"] == 0
    assert [d["tier"] for d in db.images.docs] == ["hot", "cold"]

def test_hot_to_s3_flip_invalidates_cache():
    docs = [
        {
            "name": "warm.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 1,
            "views": 2,
            "last_viewed_at": datetime(2026, 1, 10),
            "tier": "hot",
        }
    ]
    db, minio, s3, redis, stats = _run(
        docs, minio_names=("warm.png",), s3_names=("warm.png",)
    )

    assert db.images.docs[0]["tier"] == "s3"
    assert (stats["promoted"], stats["demoted"]) == (0, 0)
    # Preference flipped S3-first -> MinIO-first: stale URL must go.
    assert "signedurl:warm.png" in redis.deleted


def test_redis_url_prefers_explicit_then_legacy(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://:pw@h:1/0")
    assert tiering._redis_url() == "redis://:pw@h:1/0"

    monkeypatch.delenv("REDIS_URL")
    monkeypatch.setenv("REDIS_HOST", "rhost")
    monkeypatch.setenv("REDIS_PORT", "6380")
    monkeypatch.setenv("REDIS_PASSWORD", "secret")
    assert tiering._redis_url() == "redis://:secret@rhost:6380/0"

    monkeypatch.delenv("REDIS_PASSWORD")
    assert tiering._redis_url() == "redis://rhost:6380/0"


def test_aws_region_legacy_fallback(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert tiering._aws_region() == "us-west-2"
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-1")
    assert tiering._aws_region() == "eu-west-1"
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    assert tiering._aws_region() == "ap-south-1"


class OutageMinio(FakeMinioStore):
    def stat_object(self, bucket, name):
        raise RuntimeError("connection refused")


class TimeoutS3(FakeS3Store):
    def head_object(self, Bucket, Key):
        raise RuntimeError("timeout")


def test_minio_outage_skips_placement_not_neither():
    docs = [
        {
            "name": "a.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 9,
            "tier": "hot",
        }
    ]
    db = FakeDB(docs)
    redis = FakeRedisStore()
    stats = tiering.run_once(
        db, OutageMinio(), FakeS3Store(), redis, cfg(), "mb", "sb"
    )

    # Not absence: no loss reported, tier kept, score still stored.
    assert stats["skipped"] == 1
    assert stats["errors"] == 0
    assert db.images.docs[0]["tier"] == "hot"
    assert db.images.docs[0]["score"] == 27.0
    assert redis.deleted == []


def test_s3_timeout_keeps_copy_and_tier():
    docs = [
        {
            "name": "warm.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 1,
            "views": 2,
            "last_viewed_at": datetime(2026, 1, 10),
            "tier": "s3",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "warm.png")
    s3 = TimeoutS3()
    s3.put_bytes("sb", "warm.png")
    redis = FakeRedisStore()
    stats = tiering.run_once(db, minio, s3, redis, cfg(), "mb", "sb")

    # Unknown S3 state: neither demote (copy stays) nor re-tier.
    assert stats["skipped"] == 1
    assert stats["demoted"] == 0
    assert db.images.docs[0]["tier"] == "s3"
    assert "warm.png" in s3.buckets["sb"]


def test_is_missing_storage_error_shapes():
    assert tiering._is_missing_storage_error(FakeS3Error("NoSuchKey"))
    assert tiering._is_missing_storage_error(FakeS3Error("404"))
    assert tiering._is_missing_storage_error(
        S3Error("NoSuchKey", "m", "", "", "", None)
    )
    assert not tiering._is_missing_storage_error(RuntimeError("timeout"))
    assert not tiering._is_missing_storage_error(FakeS3Error("AccessDenied"))


def test_promote_copies_variant_too():
    docs = [
        {
            "name": "hot.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 5,
            "liked_by": ["a"],
            "views": 4,
            "last_viewed_at": datetime(2026, 1, 10),
        }
    ]
    db, minio, s3, redis, stats = _run(
        docs, minio_names=("hot.png", "hot.webp")
    )

    assert s3.buckets["sb"]["hot.png"] == b"img"
    assert s3.buckets["sb"]["hot.webp"] == b"img"
    assert s3.content_types[("sb", "hot.png")] == "image/png"
    assert s3.content_types[("sb", "hot.webp")] == "image/webp"
    assert db.images.docs[0]["tier"] == "hot"
    assert stats["promoted"] == 1
    assert "signedurl:hot.png" in redis.deleted
    assert "signedurl:hot.webp:webp" in redis.deleted


def test_demote_deletes_variant_too():
    docs = [
        {
            "name": "cold.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 0,
            "liked_by": [],
            "views": 0,
            "tier": "hot",
        }
    ]
    db, minio, s3, redis, stats = _run(
        docs,
        minio_names=("cold.png", "cold.webp"),
        s3_names=("cold.png", "cold.webp"),
    )

    assert s3.buckets.get("sb", {}) == {}
    assert "cold.png" in minio.buckets["mb"]  # source of truth kept
    assert "cold.webp" in minio.buckets["mb"]  # variant kept locally too
    assert db.images.docs[0]["tier"] == "cold"
    assert stats["demoted"] == 1
    assert "signedurl:cold.webp:webp" in redis.deleted


def test_variant_name_helper():
    from app.variants import variant_name

    assert variant_name("abc123.png") == "abc123.webp"
    assert variant_name("noext") == "noext.webp"


def test_stranded_variant_retried_without_repromote():
    docs = [
        {
            "name": "hot.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 9,
            "liked_by": ["a", "b", "c"],
            "variant": "hot.webp",
            "tier": "hot",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "hot.png", b"orig")
    minio.put_bytes("mb", "hot.webp", b"variant")
    s3 = FakeS3Store()
    s3.put_bytes("sb", "hot.png", b"orig")
    redis = FakeRedisStore()
    stats = tiering.run_once(db, minio, s3, redis, cfg(), "mb", "sb")

    assert s3.buckets["sb"]["hot.webp"] == b"variant"
    assert db.images.docs[0]["tier"] == "hot"
    assert stats["promoted"] == 0  # original already there; variant retried
    assert stats["errors"] == 0
    assert "signedurl:hot.webp:webp" in redis.deleted


def test_hot_with_s3_down_skips_placement(monkeypatch):
    # Unconfigured S3 cannot hold copies: no skip (nothing unknown),
    # hot tier kept as-is until S3 exists, score still stored.
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    docs = [
        {
            "name": "hot.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 9,
            "tier": "s3",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "hot.png", b"orig")
    stats = tiering.run_once(db, minio, None, FakeRedisStore(), cfg(), "mb", "sb")

    assert stats["skipped"] == 0
    assert stats["errors"] == 0
    assert db.images.docs[0]["tier"] == "s3"
    assert db.images.docs[0]["score"] == 27.0


def test_no_creds_hot_keeps_tier_without_error(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    docs = [
        {
            "name": "hot.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 9,
            "tier": "cold",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "hot.png", b"orig")
    stats = tiering.run_once(db, minio, None, FakeRedisStore(), cfg(), "mb", "sb")

    # S3 unconfigured: placement can't converge, but that's config,
    # not failure. Score stored, tier kept.
    assert stats["errors"] == 0
    assert stats["skipped"] == 0
    assert db.images.docs[0]["score"] == 27.0
    assert db.images.docs[0]["tier"] == "cold"


def test_creds_but_no_client_skips_as_unknown(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    docs = [
        {
            "name": "a.png",
            "createdAt": datetime(2026, 1, 10),
            "likes": 9,
            "tier": "cold",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "a.png", b"orig")
    stats = tiering.run_once(db, minio, None, FakeRedisStore(), cfg(), "mb", "sb")

    assert stats["skipped"] == 1
    assert stats["errors"] == 0
    assert db.images.docs[0]["tier"] == "cold"


def test_backfill_hashes_missing_docs():
    import hashlib

    from app import sha256_backfill

    docs = [
        {"name": "new.png", "createdAt": "2026-01-01T00:00:00"},
        {
            "name": "done.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": "preset",
        },
        {"name": "gone.png", "createdAt": "2026-01-01T00:00:00"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "new.png", b"bytes-here")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb")

    assert stats == {
        "scanned": 3,
        "hashed": 1,
        "already": 1,
        "missing_objects": 1,
        "merged": 0,
        "pruned": 0,
        "skipped": 0,
        "errors": 0,
    }
    assert db.images.docs[0]["original_sha256"] == hashlib.sha256(b"bytes-here").hexdigest()
    assert "original_sha256" not in db.images.docs[2]


def test_backfill_merges_duplicate_bytes():
    from app import sha256_backfill

    docs = [
        {
            "name": "keep.png",
            "createdAt": "2026-01-01T00:00:00",
            "likes": 2,
            "liked_by": ["a", "b"],
            "views": 3,
        },
        {
            "name": "dup.png",
            "createdAt": "2026-01-02T00:00:00",
            "likes": 1,
            "liked_by": ["b", "c"],
            "views": 4,
            "variant": "dup.webp",
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "keep.webp", b"same-variant")
    minio.put_bytes("mb", "dup.png", b"same-bytes")
    minio.put_bytes("mb", "dup.webp", b"same-variant")
    s3 = FakeS3Store()
    s3.put_bytes("sb", "dup.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["keep.png"]
    keeper = db.images.docs[0]
    assert keeper["likes"] == 3
    assert keeper["liked_by"] == ["a", "b", "c"]
    assert keeper["views"] == 7
    assert "dup.png" not in minio.buckets["mb"]
    assert "dup.webp" not in minio.buckets["mb"]
    assert "dup.png" not in s3.buckets.get("sb", {})
    assert "keep.png" in minio.buckets["mb"]


def test_backfill_merge_survives_missing_s3(monkeypatch):
    from app import sha256_backfill

    docs = [
        {"name": "keep.png", "createdAt": "2026-01-01T00:00:00"},
        {"name": "dup.png", "createdAt": "2026-01-02T00:00:00"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "dup.png", b"same-bytes")
    s3 = FakeS3Store()  # no copies anywhere

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["keep.png"]


def test_backfill_merges_already_hashed_duplicates():
    import hashlib

    from app import sha256_backfill

    digest = hashlib.sha256(b"img").hexdigest()
    docs = [
        {
            "name": "keep.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
            "likes": 1,
            "liked_by": ["x"],
            "views": 2,
        },
        {
            "name": "dup.png",
            "createdAt": "2026-01-02T00:00:00",
            "original_sha256": digest,
            "likes": 1,
            "liked_by": ["y"],
            "views": 3,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"img")
    minio.put_bytes("mb", "dup.png", b"img")
    s3 = FakeS3Store()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["keep.png"]
    keeper = db.images.docs[0]
    assert keeper["likes"] == 2
    assert keeper["liked_by"] == ["x", "y"]
    assert keeper["views"] == 5
    assert "dup.png" not in minio.buckets["mb"]


def test_backfill_merge_uses_canonical_voter_math():
    from app import sha256_backfill

    docs = [
        {
            "name": "keep.png",
            "createdAt": "2026-01-01T00:00:00",
            "likes": 99,
            "liked_by": "alice",
            "views": "oops",
        },
        {
            "name": "dup.png",
            "createdAt": "2026-01-02T00:00:00",
            "likes": 1,
            "liked_by": [" alice ", "", None, 7, "bob"],
            "views": 4,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "dup.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", FakeS3Store(), "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["keep.png"]
    keeper = db.images.docs[0]
    # Non-list liked_by coerces to []; padded/empty/non-string dropped.
    assert keeper["liked_by"] == ["alice", "bob"]
    assert keeper["likes"] == 2
    # Wrong-typed views count as 0, matching GET /images.
    assert keeper["views"] == 4


def test_backfill_prune_missing_drops_dead_docs():
    from app import sha256_backfill

    docs = [
        {"name": "live.png", "createdAt": "2026-01-01T00:00:00"},
        {"name": "ghost.png", "createdAt": "2026-01-01T00:00:00"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "live.png", b"img-bytes")

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb", prune_missing=True
    )

    assert stats["hashed"] == 1
    assert stats["missing_objects"] == 0
    assert stats["pruned"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["live.png"]


def test_backfill_without_prune_keeps_dead_docs():
    from app import sha256_backfill

    docs = [{"name": "ghost.png", "createdAt": "2026-01-01T00:00:00"}]
    db = FakeDB(docs)
    minio = FakeMinioStore()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb")

    assert stats["missing_objects"] == 1
    assert stats["pruned"] == 0
    assert len(db.images.docs) == 1


def test_backfill_hashes_s3_only_doc():
    import hashlib

    from app import sha256_backfill

    docs = [{"name": "s3only.png", "createdAt": "2026-01-01T00:00:00"}]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    s3 = FakeS3Store()
    s3.put_bytes("sb", "s3only.png", b"img-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb", prune_missing=True)

    # S3-only copies are hashed from S3 (kept, never pruned) so their docs
    # converge like any other instead of lingering hashless.
    assert stats["hashed"] == 1
    assert stats["pruned"] == 0
    assert stats["errors"] == 0
    assert len(db.images.docs) == 1
    assert db.images.docs[0]["original_sha256"] == hashlib.sha256(b"img-bytes").hexdigest()


def test_backfill_converges_s3_only_duplicate():
    import hashlib

    from app import sha256_backfill

    payload = b"shared-s3-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    docs = [
        {"name": "a.png", "createdAt": "2026-01-01T00:00:00"},
        {"name": "b.png", "createdAt": "2026-01-02T00:00:00"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    s3 = FakeS3Store()
    s3.put_bytes("sb", "a.png", payload)
    minio.put_bytes("mb", "b.png", payload)

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["hashed"] == 1
    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [doc["name"] for doc in db.images.docs] == ["a.png"]
    assert db.images.docs[0]["original_sha256"] == digest


def test_backfill_unknown_s3_keeps_doc():
    from app import sha256_backfill

    class FlakyS3(FakeS3Store):
        def head_object(self, Bucket, Key):
            raise RuntimeError("timeout")

        def get_object(self, Bucket, Key):
            raise RuntimeError("timeout")

    docs = [{"name": "maybe.png", "createdAt": "2026-01-01T00:00:00"}]
    db = FakeDB(docs)
    minio = FakeMinioStore()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", FlakyS3(), "sb", prune_missing=True)

    assert stats["skipped"] == 1
    assert stats["missing_objects"] == 0
    assert stats["pruned"] == 0
    assert stats["errors"] == 0
    assert len(db.images.docs) == 1


def test_backfill_hot_tier_no_creds_skips_merge():
    from app import sha256_backfill

    docs = [
        {"name": "keep.png", "createdAt": "2026-01-01T00:00:00", "tier": "hot", "original_sha256": "abc"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"img-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", None, None)

    assert stats["merged"] == 0
    assert stats["errors"] == 0
    assert len(db.images.docs) == 1


def test_backfill_prune_removes_variant_too():
    from app import sha256_backfill

    docs = [
        {
            "name": "gone.png",
            "createdAt": "2026-01-01T00:00:00",
            "variant": "gone.webp",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "gone.webp", b"stale-variant")
    s3 = FakeS3Store()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb", prune_missing=True)

    assert stats["pruned"] == 1
    assert stats["errors"] == 0
    assert db.images.docs == []
    assert "gone.webp" not in minio.buckets.get("mb", {})


def test_backfill_merge_skips_hot_tier_without_creds(monkeypatch):
    import os
    from app import sha256_backfill

    monkeypatch.delenv("AWS_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY", raising=False)
    docs = [
        {"name": "keep.png", "createdAt": "2026-01-01T00:00:00"},
        {
            "name": "dup.png",
            "createdAt": "2026-01-02T00:00:00",
            "tier": "hot",
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "dup.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", None, None)

    assert stats["merged"] == 0
    assert stats["skipped"] == 1
    assert stats["errors"] == 0
    assert len(db.images.docs) == 2


def test_backfill_merge_skips_cold_tier_without_creds():
    # Stale S3 copies from a credentialed period survive with a cold tier,
    # so a cold tier without creds must not merge either (would orphan
    # the duplicate's S3 copies with no doc left to revisit).
    from app import sha256_backfill

    docs = [
        {"name": "keep.png", "createdAt": "2026-01-01T00:00:00", "tier": "cold"},
        {"name": "dup.png", "createdAt": "2026-01-02T00:00:00", "tier": "cold"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "dup.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", None, None)

    assert stats["merged"] == 0
    assert stats["skipped"] == 1
    assert stats["errors"] == 0
    assert len(db.images.docs) == 2


def test_backfill_prune_needs_s3_client():
    # A hashless cold doc without an S3 client is kept even with
    # --prune-missing: it may still be S3-servable from an earlier
    # credentialed period.
    from app import sha256_backfill

    docs = [{"name": "ghost.png", "createdAt": "2026-01-01T00:00:00", "tier": "cold"}]
    db = FakeDB(docs)
    minio = FakeMinioStore()

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", None, None, prune_missing=True
    )

    assert stats["pruned"] == 0
    assert stats["skipped"] == 1
    assert stats["missing_objects"] == 0
    assert stats["errors"] == 0
    assert len(db.images.docs) == 1


def test_backfill_merge_uses_canonical_voters():
    from app import sha256_backfill

    docs = [
        {
            "name": "keep.png",
            "createdAt": "2026-01-01T00:00:00",
            "liked_by": "alice",
            "views": "oops",
        },
        {
            "name": "dup.png",
            "createdAt": "2026-01-02T00:00:00",
            "liked_by": [" alice ", 123, None, "bob", "alice"],
            "views": 4,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "keep.png", b"same-bytes")
    minio.put_bytes("mb", "dup.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", FakeS3Store(), "sb")

    assert stats["merged"] == 1
    keeper = db.images.docs[0]
    assert keeper["liked_by"] == ["alice", "bob"]
    assert keeper["likes"] == 2
    assert keeper["views"] == 4


def test_backfill_prune_cleans_s3_variant_too():
    from app import sha256_backfill

    docs = [
        {
            "name": "gone.png",
            "createdAt": "2026-01-01T00:00:00",
            "variant": "gone.webp",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "gone.webp", b"stale-variant")
    s3 = FakeS3Store()
    s3.put_bytes("sb", "gone.webp", b"stale-variant-s3")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb", prune_missing=True)

    assert stats["pruned"] == 1
    assert stats["errors"] == 0
    assert db.images.docs == []
    assert "gone.webp" not in minio.buckets.get("mb", {})
    assert "gone.webp" not in s3.buckets.get("sb", {})


def test_backfill_prune_keeps_doc_on_unknown_s3_variant():
    from app import sha256_backfill

    class FlakyVariantS3(FakeS3Store):
        def head_object(self, Bucket, Key):
            if Key == "gone.webp":
                raise RuntimeError("timeout")
            raise FakeS3Error("NoSuchKey")

    docs = [
        {
            "name": "gone.png",
            "createdAt": "2026-01-01T00:00:00",
            "variant": "gone.webp",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "gone.webp", b"stale-variant")

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FlakyVariantS3(), "sb", prune_missing=True
    )

    assert stats["pruned"] == 0
    assert stats["skipped"] == 1
    assert stats["missing_objects"] == 0
    assert len(db.images.docs) == 1


def test_backfill_merge_keeps_earliest_created_regardless_of_order():
    from app import sha256_backfill

    docs = [
        {
            "name": "later.png",
            "createdAt": "2026-01-05T00:00:00",
            "likes": 1,
            "liked_by": ["z"],
            "views": 1,
        },
        {
            "name": "earlier.png",
            "createdAt": "2026-01-01T00:00:00",
            "likes": 2,
            "liked_by": ["a", "b"],
            "views": 3,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "later.png", b"same-bytes")
    minio.put_bytes("mb", "earlier.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", FakeS3Store(), "sb")

    assert stats["merged"] == 1
    assert [d["name"] for d in db.images.docs] == ["earlier.png"]
    keeper = db.images.docs[0]
    assert keeper["likes"] == 3
    assert keeper["views"] == 4


def test_backfill_merge_folds_recency_and_placement():
    from app import sha256_backfill

    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "last_viewed_at": "2026-01-02T00:00:00",
            "score": 5.0,
            "tier": "cold",
            "likes": 1,
            "liked_by": ["a"],
            "views": 1,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "last_viewed_at": "2026-01-10T00:00:00",
            "score": 42.0,
            "tier": "hot",
            "likes": 1,
            "liked_by": ["b"],
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "old.png", b"same-bytes")
    minio.put_bytes("mb", "new.png", b"same-bytes")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", FakeS3Store(), "sb")

    assert stats["merged"] == 1
    assert [d["name"] for d in db.images.docs] == ["old.png"]
    keeper = db.images.docs[0]
    assert keeper["createdAt"] == "2026-01-01T00:00:00"
    assert keeper["last_viewed_at"] == "2026-01-10T00:00:00"
    assert keeper["score"] == 42.0
    assert keeper["tier"] == "hot"
    assert keeper["views"] == 3


def test_backfill_merge_dead_keeper_yields_to_live_duplicate():
    import hashlib

    from app import sha256_backfill

    digest = hashlib.sha256(b"sole-surviving-bytes").hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
            "likes": 1,
            "liked_by": ["a"],
            "views": 1,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
            "likes": 2,
            "liked_by": ["b", "c"],
            "views": 4,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    # Keeper's object deleted out-of-band; only the duplicate survives.
    minio.put_bytes("mb", "new.png", b"sole-surviving-bytes")

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb"
    )

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    # Live duplicate becomes the keeper; its bytes are untouched.
    assert [d["name"] for d in db.images.docs] == ["new.png"]
    keeper = db.images.docs[0]
    assert keeper["likes"] == 3
    assert keeper["views"] == 5
    assert minio.buckets["mb"]["new.png"] == b"sole-surviving-bytes"


def test_backfill_merge_both_dead_converges_docs():
    import hashlib

    from app import sha256_backfill

    digest = hashlib.sha256(b"gone-bytes").hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
            "views": 1,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb"
    )

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [d["name"] for d in db.images.docs] == ["old.png"]
    assert db.images.docs[0]["views"] == 3


def test_backfill_merge_unknown_liveness_skips():
    from app import sha256_backfill

    class OutageMinio(FakeMinioStore):
        def stat_object(self, bucket, name):
            raise RuntimeError("minio timeout")

        def get_object(self, bucket, name):
            raise RuntimeError("minio timeout")

    digest = "deadbeef"
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
        },
    ]
    db = FakeDB(docs)

    stats = sha256_backfill.backfill_missing_hashes(
        db, OutageMinio(), "mb", FakeS3Store(), "sb"
    )

    assert stats["merged"] == 0
    assert stats["skipped"] == 1
    assert stats["errors"] == 0
    assert len(db.images.docs) == 2


def test_backfill_default_run_leaves_variant_alone():
    # Non-prune runs are non-destructive: variant bytes stay referenced by
    # the kept doc, so neither MinIO nor S3 copies may be touched.
    from app import sha256_backfill

    docs = [
        {
            "name": "gone.png",
            "createdAt": "2026-01-01T00:00:00",
            "variant": "gone.webp",
        }
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "gone.webp", b"variant-bytes")
    s3 = FakeS3Store()
    s3.put_bytes("sb", "gone.webp", b"variant-bytes-s3")

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["pruned"] == 0
    assert stats["missing_objects"] == 1
    assert stats["errors"] == 0
    assert minio.buckets["mb"]["gone.webp"] == b"variant-bytes"
    assert s3.buckets["sb"]["gone.webp"] == b"variant-bytes-s3"
    assert db.images.docs[0]["variant"] == "gone.webp"


def test_backfill_merge_rejects_mismatched_bytes():
    # Same stored digest but different real bytes (hand-edit/restore):
    # no merge, no deletes; labels are fixed and one error is counted.
    import hashlib

    from app import sha256_backfill

    claimed = "f" * 64
    docs = [
        {
            "name": "a.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": claimed,
            "views": 1,
        },
        {
            "name": "b.png",
            "createdAt": "2026-01-02T00:00:00",
            "original_sha256": claimed,
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "a.png", b"bytes-A")
    minio.put_bytes("mb", "b.png", b"bytes-B")

    stats = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb"
    )

    assert stats["merged"] == 0
    assert stats["errors"] == 1
    assert len(db.images.docs) == 2
    assert minio.buckets["mb"]["a.png"] == b"bytes-A"
    assert minio.buckets["mb"]["b.png"] == b"bytes-B"
    assert db.images.docs[0]["original_sha256"] == hashlib.sha256(b"bytes-A").hexdigest()
    assert db.images.docs[1]["original_sha256"] == hashlib.sha256(b"bytes-B").hexdigest()


def test_backfill_merge_shared_wrong_hash_converges_next_run():
    # Identical bytes under a wrong shared label: first run fixes both
    # labels without merging; the second run converges them.
    import hashlib

    from app import sha256_backfill

    docs = [
        {
            "name": "a.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": "0" * 64,
            "views": 1,
        },
        {
            "name": "b.png",
            "createdAt": "2026-01-02T00:00:00",
            "original_sha256": "0" * 64,
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "a.png", b"same-actual")
    minio.put_bytes("mb", "b.png", b"same-actual")
    actual = hashlib.sha256(b"same-actual").hexdigest()

    first = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb"
    )
    assert first["merged"] == 0
    assert first["errors"] == 1
    assert len(db.images.docs) == 2
    assert all(doc["original_sha256"] == actual for doc in db.images.docs)

    second = sha256_backfill.backfill_missing_hashes(
        db, minio, "mb", FakeS3Store(), "sb"
    )
    assert second["merged"] == 1
    assert second["errors"] == 0
    assert [doc["name"] for doc in db.images.docs] == ["a.png"]
    assert db.images.docs[0]["views"] == 3


def test_backfill_merge_reads_keeper_via_s3_fallback():
    # Keeper missing from MinIO but present in S3 with verified bytes:
    # merges keeper-side instead of yielding to the duplicate.
    import hashlib

    from app import sha256_backfill

    payload = b"s3-backed-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
            "views": 1,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "new.png", payload)
    s3 = FakeS3Store()
    s3.put_bytes("sb", "old.png", payload)

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert [doc["name"] for doc in db.images.docs] == ["old.png"]
    assert db.images.docs[0]["views"] == 3
    assert "new.png" not in minio.buckets.get("mb", {})


def test_backfill_main_exit_codes(monkeypatch):
    from app import sha256_backfill

    # Converged: exit 0.
    monkeypatch.setattr(
        sha256_backfill, "build_clients", lambda: (FakeDB([]), FakeMinioStore(), FakeS3Store())
    )
    assert sha256_backfill.main([]) == 0

    # Deferred duplicates without S3: exit 2 re-run gate.
    docs = [
        {"name": "a.png", "createdAt": "2026-01-01T00:00:00"},
        {"name": "b.png", "createdAt": "2026-01-02T00:00:00"},
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("newbucket", "a.png", b"same")
    minio.put_bytes("newbucket", "b.png", b"same")
    monkeypatch.setattr(
        sha256_backfill, "build_clients", lambda: (db, minio, None)
    )
    assert sha256_backfill.main([]) == 2

    # Unreachable services: exit 1.
    def boom():
        raise RuntimeError("mongo down")

    monkeypatch.setattr(sha256_backfill, "build_clients", boom)
    assert sha256_backfill.main([]) == 1


def test_backfill_ghost_keeper_cleans_orphaned_objects(monkeypatch):
    import hashlib

    from app import sha256_backfill

    payload = b"ghost-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "old.png", payload)
    minio.put_bytes("mb", "old.webp", b"ghost-variant")
    minio.put_bytes("mb", "new.png", payload)
    s3 = FakeS3Store()
    s3.put_bytes("sb", "old.png", payload)
    s3.put_bytes("sb", "old.webp", b"ghost-variant")

    # The recorded keeper doc vanished out-of-band mid-run.
    real_find_one = db.images.find_one

    def hide_ghost(filt=None, proj=None):
        if (filt or {}).get("name") == "old.png":
            return None
        return real_find_one(filt, proj)

    monkeypatch.setattr(db.images, "find_one", hide_ghost)

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["errors"] == 0
    # Ghost objects are gone from both stores; nothing leaks.
    assert "old.png" not in minio.buckets.get("mb", {})
    assert "old.webp" not in minio.buckets.get("mb", {})
    assert "old.png" not in s3.buckets.get("sb", {})
    assert "old.webp" not in s3.buckets.get("sb", {})
    assert minio.buckets["mb"]["new.png"] == payload


def test_backfill_ghost_cleanup_failure_stays_dirty():
    from app import sha256_backfill

    class OutageBoth(FakeMinioStore):
        def stat_object(self, bucket, name):
            raise RuntimeError("minio timeout")

        def get_object(self, bucket, name):
            raise RuntimeError("minio timeout")

    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": "0" * 64,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": "0" * 64,
        },
    ]
    db = FakeDB([dict(d) for d in docs])

    real_find_one = db.images.find_one

    def hide_ghost(filt=None, proj=None):
        # Pretend an earlier-seen keeper doc vanished.
        return None

    db.images.find_one = hide_ghost
    try:
        stats = sha256_backfill.backfill_missing_hashes(
            db, OutageBoth(), "mb", FakeS3Store(), "sb"
        )
    finally:
        db.images.find_one = real_find_one

    # Unverifiable deletes count errors — no clean report over a leak.
    assert stats["errors"] >= 1
    assert stats["merged"] == 0


def test_backfill_merge_adopts_variant_for_variant_less_keeper():
    import hashlib

    from app import sha256_backfill

    payload = b"same-photo-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
            "views": 1,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
            "variant": "new.webp",
            "variant_bytes": 9,
            "original_bytes": len(payload),
            "bytes_saved": max(len(payload) - 9, 0),
            "views": 2,
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "old.png", payload)
    minio.put_bytes("mb", "new.png", payload)
    minio.put_bytes("mb", "new.webp", b"variant!!")
    s3 = FakeS3Store()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    keeper = db.images.docs[0]
    assert keeper["name"] == "old.png"
    assert keeper["variant"] == "old.webp"
    assert keeper["variant_bytes"] == 9
    assert keeper["views"] == 3
    # Adopted bytes preserved under the keeper's name; loser gone.
    assert minio.buckets["mb"]["old.webp"] == b"variant!!"
    assert "new.png" not in minio.buckets.get("mb", {})
    assert "new.webp" not in minio.buckets.get("mb", {})


def test_backfill_merge_variant_less_keeper_without_variant_bytes():
    import hashlib

    from app import sha256_backfill

    payload = b"same-photo-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    docs = [
        {
            "name": "old.png",
            "createdAt": "2026-01-01T00:00:00",
            "original_sha256": digest,
        },
        {
            "name": "new.png",
            "createdAt": "2026-01-09T00:00:00",
            "original_sha256": digest,
            "variant": "new.webp",
        },
    ]
    db = FakeDB(docs)
    minio = FakeMinioStore()
    minio.put_bytes("mb", "old.png", payload)
    minio.put_bytes("mb", "new.png", payload)
    # Loser claims a variant whose bytes are already gone: nothing to
    # adopt, merge still converges, keeper stays variant-less.
    s3 = FakeS3Store()

    stats = sha256_backfill.backfill_missing_hashes(db, minio, "mb", s3, "sb")

    assert stats["merged"] == 1
    assert stats["errors"] == 0
    assert db.images.docs[0]["name"] == "old.png"
    assert db.images.docs[0].get("variant") is None
