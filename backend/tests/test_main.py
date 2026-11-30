"""Lightweight tests that do not require MongoDB, MinIO, S3, or Redis."""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import main


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def find(self, *args, **kwargs):
        return list(self.docs)

    def _matches(self, doc, filt):
        for key, cond in (filt or {}).items():
            if isinstance(cond, dict) and "$ne" in cond:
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

    def find_one(self, filt=None, proj=None):
        for doc in self.docs:
            if self._matches(doc, filt):
                return doc
        return None

    def update_one(self, filt, update):
        for doc in self.docs:
            if self._matches(doc, filt):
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
                return SimpleNamespace(matched_count=1, modified_count=1)
        return SimpleNamespace(matched_count=0, modified_count=0)

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return SimpleNamespace(inserted_id=None)


class FakeDB:
    def __init__(self, docs=None):
        self.images = FakeCollection(docs)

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


class FakeS3:
    def list_buckets(self):
        return {}


class FakeRedis:
    def ping(self):
        return True


@pytest.fixture
def healthy_state():
    main.app.state.db = FakeDB()
    main.app.state.minio_client = FakeMinio()
    main.app.state.s3_client = FakeS3()
    main.app.state.redis = FakeRedis()
    main._like_rate_buckets.clear()
    yield
    main.app.state.db = None
    main.app.state.minio_client = None
    main.app.state.s3_client = None
    main.app.state.redis = None
    main._like_rate_buckets.clear()


def _req(host="1.2.3.4"):
    return SimpleNamespace(headers={}, client=SimpleNamespace(host=host))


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
            "object_url": None,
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


def test_like_is_idempotent_per_caller(healthy_state):
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    first = main.like_image("a.png", _req("9.9.9.9"))
    assert (first.name, first.likes, first.liked) == ("a.png", 1, True)

    second = main.like_image("a.png", _req("9.9.9.9"))
    assert (second.name, second.likes, second.liked) == ("a.png", 1, True)

    other = main.like_image("a.png", _req("8.8.8.8"))
    assert (other.likes, other.liked) == (2, True)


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


def test_like_rate_limited(healthy_state, monkeypatch):
    monkeypatch.setattr(main, "LIKE_RATE_LIMIT", 2)
    monkeypatch.setattr(main, "LIKE_RATE_WINDOW_S", 60)
    main.app.state.db = FakeDB(
        [{"name": "a.png", "createdAt": "2026-01-01T00:00:00"}]
    )

    main.like_image("a.png", _req("7.7.7.7"))
    main.like_image("a.png", _req("7.7.7.7"))
    with pytest.raises(HTTPException) as exc:
        main.like_image("a.png", _req("7.7.7.7"))
    assert exc.value.status_code == 429
