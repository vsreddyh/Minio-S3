"""One-off backfill: original_sha256 for pre-dedup docs.

Usage (inside the backend container, which already carries the env):

    python3 -m app.sha256_backfill [--prune-missing]

Walks image docs missing ``original_sha256``, streams each object from
MinIO (falling back to S3, so S3-only copies are hashed and converge
instead of lingering hashless), and stores its SHA-256. Objects gone
from every reachable store cannot be hashed: by default they are left
unhashed (and reported), since a later re-upload cannot match them to
anything. Pass ``--prune-missing`` to delete those dead docs instead —
but only after verifying the claimed variant survives nowhere reachable
(MinIO *and* S3 are both checked); any surviving S3 variant is deleted
verified before the doc is pruned, so no "<stem>.webp" orphan is left
behind. S3-only originals are hashed and kept, never pruned.

Identical bytes under two docs are converged, not duplicated: both sides'
bytes are hashed and compared before anything is deleted, so a shared
digest from a hand-edit/restore with different real bytes only gets its
labels fixed (counted as an error, never merged). True duplicates keep
the earliest-created doc as keeper and absorb the other's engagement
(canonical voter set, summed views, most-recent last_viewed_at,
earliest createdAt, higher score/tier carried forward); the duplicate
doc is deleted along with its unreferenced MinIO objects (and S3 copies
when reachable). A variant-less keeper adopts the loser's variant bytes
under its own derived name instead of dropping the capability. Docs
whose recorded keeper vanished out-of-band get their orphaned objects
deleted verified before the digest is handed over. Keeper choice is by
earliest createdAt (not find()
order), so repeated runs converge identically — except a dead keeper
never absorbs a live duplicate: when the keeper's bytes are provably
gone everywhere while the duplicate's survive, the live duplicate
becomes the keeper instead of being deleted. Unknown bytes (store
outage) always skip the merge for a later run. Safe to re-run; already
hashed docs are checked for duplicates too.

Exit status: 0 converged, 1 errors, 2 deferred work remains
(skipped>0: duplicates or prunes awaiting a reachable S3). Re-run with
S3 reachable until skipped==0 and the exit is 0 before relying on the
unique upload index.
"""

import hashlib
import io
import os
import sys

from app.main import _display_views, _voter_ids
from app.variants import variant_name

_MISSING_S3_CODES = ("NoSuchKey", "NoSuchBucket", "NoSuchObject", "NotFound", "404")


def _s3_error_code(err):
    code = getattr(err, "code", None)
    if code:
        return code
    resp = getattr(err, "response", None) or {}
    if isinstance(resp, dict):
        err_info = resp.get("Error") or {}
        if isinstance(err_info, dict):
            return err_info.get("Code")
    return None


def _check_s3(s3_client, bucket, key):
    """Tri-state S3 presence: True / False (provably absent) / None (unknown).

    Unknown covers a missing client with configured creds (transient
    outage) and non-missing errors. Callers must not act on unknown.
    """
    if s3_client is None or not bucket:
        return None
    try:
        s3_client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return False
        return None


def _minio_missing(err) -> bool:
    """True only for a provably absent MinIO object (not outages/denials)."""
    return getattr(err, "code", None) in _MISSING_S3_CODES


def _read_bytes(minio_client, minio_bucket, s3_client, s3_bucket, name):
    """Fetch an object's bytes: MinIO first, S3 fallback.

    Returns (data, status) with status ok/missing/unknown. missing means
    provably absent from every reachable store; unknown covers outages,
    denials, and an unverifiable S3 side (no usable client). Never raises.
    """
    minio_unknown = False
    try:
        obj = minio_client.get_object(minio_bucket, name)
        try:
            return obj.read(), "ok"
        finally:
            try:
                obj.close()
                obj.release_conn()
            except Exception:
                pass
    except Exception as e:
        if not _minio_missing(e):
            minio_unknown = True
    if s3_client is not None and s3_bucket:
        try:
            resp = s3_client.get_object(Bucket=s3_bucket, Key=name)
            body = resp.get("Body") if isinstance(resp, dict) else None
            data = body.read() if body is not None and hasattr(body, "read") else None
            if data is None:
                return None, "unknown"
            return data, "ok"
        except Exception as e:
            if _s3_error_code(e) in _MISSING_S3_CODES:
                return (None, "unknown") if minio_unknown else (None, "missing")
            return None, "unknown"
    return (None, "unknown")


def _read_digest(minio_client, minio_bucket, s3_client, s3_bucket, name):
    """Hash an object's bytes for verification/hashing: MinIO first, S3 fallback.

    Returns (digest, status); see _read_bytes. S3-only copies hash from S3
    so their docs converge instead of lingering hashless. Never raises.
    """
    data, status = _read_bytes(minio_client, minio_bucket, s3_client, s3_bucket, name)
    if status != "ok" or data is None:
        return None, status
    return hashlib.sha256(data).hexdigest(), "ok"


def _resolve_duplicate(db, digest, keeper_name, dup_name, dup_digest, dup_status,
                       minio_client, minio_bucket, s3_client, s3_bucket, stats):
    """Decide a digest duplicate's fate by reading both sides' bytes.

    Returns (action, keeper_doc, keeper_digest) where action is:
      "skip"     — S3 unreachable, or either side unreadable; retry later.
      "ghost"    — recorded keeper doc is gone; caller re-points seen.
      "keeper"   — merge dup into keeper (keeper live with verified bytes,
                   or both copies provably gone so deletes are no-ops).
      "dup"      — merge keeper into dup (keeper provably gone, dup live).
      "mismatch" — real bytes disagree with the claimed digest; the caller
                   fixes labels and never merges.
    No bytes are deleted here. "skip" counts stats["skipped"]. Never raises.
    """
    if not (s3_client and s3_bucket):
        print(f"WARNING: skipping merge of {dup_name!r}: S3 unreachable or "
              f"unconfigured; retry when connected")
        stats["skipped"] += 1
        return "skip", None, None
    keeper_doc = db.images.find_one({"name": keeper_name})
    if keeper_doc is None:
        return "ghost", None, None
    keeper_digest, keeper_status = _read_digest(
        minio_client, minio_bucket, s3_client, s3_bucket, keeper_name)
    if keeper_status == "unknown" or dup_status == "unknown":
        print(f"WARNING: cannot verify bytes for merge of {dup_name!r}; keeping both docs")
        stats["skipped"] += 1
        return "skip", keeper_doc, keeper_digest
    if keeper_status == "missing" and dup_status == "missing":
        # Both copies gone: converge the docs anyway; every delete below
        # is a verified no-op, so nothing servable is lost.
        return "keeper", keeper_doc, keeper_digest
    if keeper_status == "missing":
        # Dead keeper must not absorb the sole surviving copy.
        return "dup", keeper_doc, keeper_digest
    if dup_status == "missing":
        return "keeper", keeper_doc, keeper_digest
    # Both readable: trust bytes, not labels. A shared digest from a
    # hand-edit/restore with different real bytes must never delete
    # unique bytes.
    if keeper_digest == digest and dup_digest == digest:
        return "keeper", keeper_doc, keeper_digest
    return "mismatch", keeper_doc, keeper_digest


def _reconcile_hash_mismatch(db, digest, keeper_name, keeper_doc, keeper_digest,
                             dup_name, dup_digest, dup_hash_stored, stats, seen):
    """Stored digest disagrees with real bytes: fix labels, never merge.

    Sets each mislabeled side's original_sha256 to its actual bytes,
    re-points seen, and counts one error for operator attention. Never
    deletes bytes or docs; a later run converges what is truly identical.
    Never raises.
    """
    print(f"ERROR: hash mismatch around {digest!r}: {keeper_name!r} actually "
          f"hashes to {keeper_digest!r}, {dup_name!r} to {dup_digest!r}; "
          f"fixing labels, not merging")
    try:
        if keeper_digest != digest:
            db.images.update_one(
                {"name": keeper_name}, {"$set": {"original_sha256": keeper_digest}})
    except Exception as e:
        print(f"ERROR: could not fix hash for {keeper_name!r}: {e}")
    if dup_hash_stored:
        try:
            if dup_digest != digest:
                db.images.update_one(
                    {"name": dup_name}, {"$set": {"original_sha256": dup_digest}})
        except Exception as e:
            print(f"ERROR: could not fix hash for {dup_name!r}: {e}")
    # Drop the stale digest link when the keeper no longer claims it (hand
    # the digest to the dup when it still does); index each doc under its
    # actual digest without clobbering an existing live keeper.
    if keeper_digest != digest and seen.get(digest) == keeper_name:
        if dup_digest == digest:
            seen[digest] = dup_name
        else:
            seen.pop(digest, None)
    seen.setdefault(keeper_digest, keeper_name)
    if dup_hash_stored:
        seen.setdefault(dup_digest, dup_name)
    stats["errors"] += 1


def _doc_variant(doc):
    variant = (doc or {}).get("variant")
    return variant if isinstance(variant, str) and variant else None


def _parse_dt(value):
    """Parse createdAt/last_viewed_at (datetime or ISO string); None if junk."""
    from datetime import datetime as _dt

    if isinstance(value, _dt):
        return value
    if isinstance(value, str):
        try:
            return _dt.fromisoformat(value)
        except ValueError:
            return None
    return None


def _clean_score(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    try:
        return max(float(value), 0.0)
    except (ValueError, OverflowError):
        return 0.0


def _minio_delete_verified(minio_client, bucket, name, stats, context):
    """Delete a MinIO object and confirm it is gone. Returns True only on
    confirmed absence afterwards (missing already, or deleted + verified).
    Anything else counts an error and returns False so callers keep the
    referencing doc instead of orphaning bytes."""
    try:
        minio_client.stat_object(bucket, name)
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return True
        print(f"WARNING: cannot verify MinIO object {name!r} for {context}: {e}")
        stats["errors"] += 1
        return False
    try:
        minio_client.remove_object(bucket, name)
    except Exception as e:
        print(f"WARNING: minio delete failed for {name!r} during {context}: {e}")
        stats["errors"] += 1
        return False
    try:
        minio_client.stat_object(bucket, name)
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return True
        print(f"WARNING: minio delete unverified for {name!r} during {context}: {e}")
        stats["errors"] += 1
        return False
    print(f"WARNING: minio delete did not take effect for {name!r} during {context}")
    stats["errors"] += 1
    return False


def _s3_delete_verified(s3_client, bucket, name, stats, context):
    """Same contract as _minio_delete_verified, for an S3 copy."""
    try:
        s3_client.head_object(Bucket=bucket, Key=name)
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return True
        print(f"WARNING: cannot verify S3 object {name!r} for {context}: {e}")
        stats["errors"] += 1
        return False
    try:
        s3_client.delete_object(Bucket=bucket, Key=name)
    except Exception as e:
        print(f"WARNING: s3 delete failed for {name!r} during {context}: {e}")
        stats["errors"] += 1
        return False
    try:
        s3_client.head_object(Bucket=bucket, Key=name)
    except Exception as e:
        if _s3_error_code(e) in _MISSING_S3_CODES:
            return True
        print(f"WARNING: s3 delete unverified for {name!r} during {context}: {e}")
        stats["errors"] += 1
        return False
    print(f"WARNING: s3 delete did not take effect for {name!r} during {context}")
    stats["errors"] += 1
    return False


def _read_adoptable_variant(minio_client, minio_bucket, s3_client, s3_bucket,
                            keeper_name, dup_variant_key):
    """Read a loser's variant bytes for keeper adoption. Best-effort.

    Returns (data, keeper_variant) with data None when there is nothing
    (or nothing reachable) to preserve. Never raises.
    """
    if not keeper_name or not dup_variant_key:
        return None, None
    keeper_variant = variant_name(keeper_name)
    if not keeper_variant or keeper_variant == keeper_name:
        return None, None
    try:
        data, status = _read_bytes(
            minio_client, minio_bucket, s3_client, s3_bucket, dup_variant_key)
    except Exception:
        return None, None
    if status != "ok" or not data:
        return None, None
    return data, keeper_variant


def _store_adopted_variant(minio_client, minio_bucket, s3_client, s3_bucket,
                           keeper_name, keeper_variant, data, dup, stats):
    """Store pre-read variant bytes under the keeper's derived name.

    Drops a stale S3 copy first so tiering recopies fresh bytes (the
    window serves MinIO); the put itself is MinIO-only, tiering handles
    S3. Returns the variant field dict on success, None otherwise. Never
    raises; a failed adoption leaves the keeper variant-less while the
    merge itself still proceeds.
    """
    if s3_client is None or not s3_bucket:
        return None
    if not _s3_delete_verified(s3_client, s3_bucket, keeper_variant,
                               stats, f"variant adoption for {keeper_name!r}"):
        return None
    try:
        minio_client.put_object(minio_bucket, keeper_variant,
                                data=io.BytesIO(data), length=len(data),
                                content_type="image/webp")
    except Exception as e:
        print(f"WARNING: variant adoption upload failed for {keeper_variant!r}: {e}")
        return None
    dup_orig = dup.get("original_bytes")
    orig = (dup_orig if isinstance(dup_orig, int)
            and not isinstance(dup_orig, bool)
            and dup_orig >= len(data)
            else len(data))
    return {
        "variant": keeper_variant,
        "variant_bytes": len(data),
        "original_bytes": orig,
        "bytes_saved": max(orig - len(data), 0),
    }


def _cleanup_ghost_keys(ghost_name, minio_client, minio_bucket,
                        s3_client, s3_bucket, stats):
    """Delete an out-of-band-deleted doc's orphaned objects. Verified.

    The doc is gone but its original and derived variant may survive in
    the stores with no doc left to revisit them. Deletes are verified in
    MinIO always and in S3 when reachable; without an S3 client possible
    stale S3 copies are flagged deferred. Returns True only when
    everything reachable is confirmed gone. Never raises.
    """
    keys = [ghost_name]
    derived = variant_name(ghost_name)
    if derived and derived != ghost_name:
        keys.append(derived)
    clean = True
    for key in keys:
        if not _minio_delete_verified(minio_client, minio_bucket, key,
                                      stats, f"ghost cleanup of {ghost_name!r}"):
            clean = False
    if s3_client is not None and s3_bucket:
        for key in keys:
            if not _s3_delete_verified(s3_client, s3_bucket, key,
                                       stats, f"ghost cleanup of {ghost_name!r}"):
                clean = False
    else:
        print(f"WARNING: ghost doc {ghost_name!r} is gone; possible stale S3 "
              f"copies are unverifiable without an S3 client")
        stats["skipped"] += 1
        clean = False
    return clean


def _merge_into_keeper(db, keeper_name, dup, minio_client, minio_bucket,
                       s3_client, s3_bucket, stats):
    """Fold a duplicate doc's engagement into the keeper and delete the
    duplicate's unreferenced bytes. Every destructive step is verified;
    any failure aborts the merge (doc and engagement untouched) so a later
    run retries instead of orphaning bytes. Never raises."""
    keeper = db.images.find_one({"name": keeper_name})
    if keeper is None:
        return False
    dup_name = dup.get("name")
    dup_keys = [k for k in [dup_name, _doc_variant(dup)] if k]

    # Variant adoption: a variant-less keeper would otherwise lose the
    # loser's servable variant (deleted below) with no regeneration path
    # on the upload hit path. Read the loser's bytes before deleting.
    adopt_data, adopt_key = (None, None)
    if not _doc_variant(keeper) and _doc_variant(dup):
        adopt_data, adopt_key = _read_adoptable_variant(
            minio_client, minio_bucket, s3_client, s3_bucket,
            keeper_name, _doc_variant(dup))

    # Without a usable S3 client, absence of S3 copies is unprovable
    # (stale copies from a credentialed period survive with a cold tier),
    # so merging would orphan them with no doc left to revisit. Defer
    # until S3 is reachable; hashing above still proceeds regardless.
    s3_usable = bool(s3_client and s3_bucket)
    if not s3_usable:
        print(f"WARNING: skipping merge of {dup_name!r}: S3 unreachable or "
              f"unconfigured; retry when connected")
        stats["skipped"] += 1
        return False

    for key in dup_keys:
        if not _minio_delete_verified(minio_client, minio_bucket, key, stats, f"merge of {dup_name!r}"):
            return False
    if s3_usable:
        for key in dup_keys:
            if not _s3_delete_verified(s3_client, s3_bucket, key, stats, f"merge of {dup_name!r}"):
                return False

    # Variant adoption: a variant-less keeper would otherwise lose the
    # loser's servable variant (deleted above) with no regeneration path
    # on the upload hit path. Preserve it under the keeper's derived name
    # in MinIO (tiering recopies to S3 on promotion); a failure here only
    # leaves the keeper variant-less, it never aborts the merge.
    adopted = None
    if adopt_data and adopt_key:
        adopted = _store_adopted_variant(
            minio_client, minio_bucket, s3_client, s3_bucket,
            keeper_name, adopt_key, adopt_data, dup, stats)

    def _as_list(value):
        return value if isinstance(value, list) else []

    voters = _voter_ids(_as_list(keeper.get("liked_by")) + _as_list(dup.get("liked_by")))
    views = _display_views({"views": keeper.get("views")}) + _display_views({"views": dup.get("views")})
    # Deterministic recency/placement: earliest createdAt wins (true first
    # upload keeps gallery order), most recent last_viewed_at wins so the
    # next tiering run scores decay correctly. Score/tier ride with the
    # higher score so a hot duplicate does not demote in the window before
    # the worker recomputes. Variant fields ride along when adoption above
    # preserved the loser's bytes under the keeper's derived name.
    keeper_dt = _parse_dt(keeper.get("createdAt"))
    dup_dt = _parse_dt(dup.get("createdAt"))
    if keeper_dt is not None and dup_dt is not None:
        created = keeper.get("createdAt") if keeper_dt <= dup_dt else dup.get("createdAt")
    else:
        created = keeper.get("createdAt") if keeper_dt is not None else (
            dup.get("createdAt") if dup_dt is not None else keeper.get("createdAt")
        )
    keeper_viewed = _parse_dt(keeper.get("last_viewed_at"))
    dup_viewed = _parse_dt(dup.get("last_viewed_at"))
    if keeper_viewed is not None and dup_viewed is not None:
        viewed = keeper.get("last_viewed_at") if keeper_viewed >= dup_viewed else dup.get("last_viewed_at")
    else:
        viewed = keeper.get("last_viewed_at") if keeper_viewed is not None else (
            dup.get("last_viewed_at") if dup_viewed is not None else keeper.get("last_viewed_at")
        )
    keeper_score = _clean_score(keeper.get("score"))
    dup_score = _clean_score(dup.get("score"))
    if dup_score > keeper_score:
        score = dup_score
        tier = dup.get("tier") if dup.get("tier") in ("hot", "s3", "cold") else "cold"
    else:
        score = keeper_score
        tier = keeper.get("tier") if keeper.get("tier") in ("hot", "s3", "cold") else "cold"
    try:
        merged_set = {
            "liked_by": voters,
            "likes": len(voters),
            "views": max(views, 0),
            "createdAt": created,
            "last_viewed_at": viewed,
            "score": score,
            "tier": tier,
        }
        if adopted is not None:
            merged_set.update(adopted)
        db.images.update_one(
            {"name": keeper_name},
            {"$set": merged_set},
        )
    except Exception as e:
        print(f"ERROR: could not merge engagement into {keeper_name!r}: {e}")
        stats["errors"] += 1
        return False
    try:
        db.images.delete_one({"name": dup_name})
    except Exception as e:
        print(f"ERROR: could not delete duplicate doc {dup_name!r}: {e}")
        stats["errors"] += 1
        return False
    return True


def backfill_missing_hashes(db, minio_client, minio_bucket: str,
                            s3_client=None, s3_bucket=None,
                            prune_missing: bool = False) -> dict:
    """Hash every hashless doc; converge byte-identical duplicates.

    Tracks digests seen this run so reverse-order runs (no unique index
    yet) converge too, instead of merely erroring on the second $set.
    Hashing always proceeds; merge and prune additionally require a
    usable S3 client, because S3 absence is unprovable without one
    (stale copies from a credentialed period survive with a cold tier
    and no configured creds). Deferred duplicates are counted as
    skipped, not errors. With prune_missing=True, hashless docs whose
    objects are gone are deleted instead of skipped (they 404 everywhere
    and can never match a re-upload). Returns run stats; never raises.
    """
    stats = {
        "scanned": 0,
        "hashed": 0,
        "already": 0,
        "missing_objects": 0,
        "merged": 0,
        "pruned": 0,
        "skipped": 0,
        "errors": 0,
    }
    try:
        docs = list(db.images.find({}, {"_id": 0}))
    except Exception as e:
        print(f"ERROR: cannot list images: {e}")
        stats["errors"] += 1
        return stats
    # Deterministic keeper: earliest createdAt wins regardless of find()
    # order, so repeated runs and replica orderings converge identically.
    # Unparseable/missing dates sort last; name breaks ties.
    def _sort_key(d):
        dt = _parse_dt((d or {}).get("createdAt"))
        name = (d or {}).get("name")
        return (dt is None, dt, name if isinstance(name, str) else "")

    try:
        docs = sorted(docs, key=_sort_key)
    except Exception:
        pass
    seen = {}
    for d in docs:
        name = d.get("name")
        if not isinstance(name, str) or not name:
            continue
        stats["scanned"] += 1
        if d.get("original_sha256"):
            # Already hashed — but a duplicate hash is still a duplicate:
            # keep the earliest live doc as keeper and converge the rest, so a
            # later _ensure_upload_index stops failing on duplicate keys.
            # Both sides' bytes are hashed first: a shared digest from a
            # hand-edit/restore with different real bytes must never delete
            # unique bytes, and a dead keeper must not absorb the sole
            # surviving copy.
            claimed = d["original_sha256"]
            keeper = seen.get(claimed)
            if keeper is not None and keeper != name:
                dup_digest, dup_status = _read_digest(
                    minio_client, minio_bucket, s3_client, s3_bucket, name)
                action, keeper_doc, keeper_digest = _resolve_duplicate(
                    db, claimed, keeper, name, dup_digest, dup_status,
                    minio_client, minio_bucket, s3_client, s3_bucket, stats)
                if action == "ghost":
                    # The recorded keeper doc is gone out-of-band, but its
                    # objects may survive with no doc left to revisit them:
                    # delete them verified before handing the digest over.
                    # A failed cleanup keeps the ghost as keeper so the
                    # next run retries instead of leaking with a clean
                    # report (failures already counted errors above).
                    if _cleanup_ghost_keys(keeper, minio_client, minio_bucket,
                                           s3_client, s3_bucket, stats):
                        seen[claimed] = name
                        stats["already"] += 1
                    continue
                if action == "skip":
                    continue
                if action == "mismatch":
                    _reconcile_hash_mismatch(
                        db, claimed, keeper, keeper_doc, keeper_digest,
                        name, dup_digest, True, stats, seen)
                    stats["already"] += 1
                    continue
                if action == "dup":
                    print(f"INFO: keeper {keeper!r} is gone; {name!r} (live copy) becomes keeper")
                    if _merge_into_keeper(db, name, keeper_doc, minio_client, minio_bucket,
                                          s3_client, s3_bucket, stats):
                        stats["merged"] += 1
                        seen[claimed] = name
                    continue
                if _merge_into_keeper(db, keeper, d, minio_client, minio_bucket, s3_client, s3_bucket, stats):
                    stats["merged"] += 1
                continue
            seen.setdefault(d["original_sha256"], name)
            stats["already"] += 1
            continue
        # Hash from MinIO, falling back to S3: an S3-only copy still
        # identifies the bytes, so its doc is hashed and converges like any
        # other instead of lingering hashless while duplicates pile up.
        digest, read_status = _read_digest(
            minio_client, minio_bucket, s3_client, s3_bucket, name)
        if read_status == "unknown":
            # Outage, denial, or an unverifiable S3 side: keep the doc and
            # retry later (deferred prune work counts as skipped).
            print(f"WARNING: cannot verify object for {name!r}; keeping doc")
            stats["skipped" if prune_missing else "missing_objects"] += 1
            continue
        if read_status == "missing" or digest is None:
            # Provably absent from every reachable store. Only prune when
            # the claimed variant cannot survive anywhere reachable
            # either: a surviving S3 variant would orphan on doc delete,
            # so it is deleted verified first and only then is the doc
            # pruned. Unknown S3 states always keep the doc.
            variant = _doc_variant(d)
            variant_key = variant if variant and variant != name else None
            if s3_client is not None and s3_bucket:
                s3_var = _check_s3(s3_client, s3_bucket, variant_key) if variant_key else False
            else:
                # No usable S3 client: unknown. Never assume absent: stale
                # copies from a credentialed period survive with a cold
                # tier and no configured creds.
                s3_var = None
            if s3_var is None:
                print(f"WARNING: cannot verify S3 state for {name!r}; keeping doc")
                stats["skipped" if prune_missing else "missing_objects"] += 1
                continue
            if not prune_missing:
                # Default run is non-destructive: the doc keeps pointing at
                # its variant, so variant bytes stay referenced and must not
                # be touched here.
                print(f"WARNING: object missing for {name!r}; leaving unhashed")
                print("  (re-run with --prune-missing to delete such dead docs)")
                stats["missing_objects"] += 1
                continue
            # Prune path only: the doc goes away, so its claimed variant
            # must be deleted verified first (MinIO and S3) to avoid
            # leaving an unreferenced "<stem>.webp" behind.
            if variant_key:
                if not _minio_delete_verified(minio_client, minio_bucket, variant_key, stats, f"prune of {name!r}"):
                    continue
                if s3_client is not None and s3_bucket:
                    if not _s3_delete_verified(s3_client, s3_bucket, variant_key, stats, f"prune of {name!r}"):
                        continue
            try:
                db.images.delete_one({"name": name})
                stats["pruned"] += 1
                print(f"WARNING: pruned dead doc without object: {name!r}")
            except Exception as e:
                print(f"ERROR: could not prune dead doc {name!r}: {e}")
                stats["errors"] += 1
            continue
        keeper = seen.get(digest)
        if keeper is not None and keeper != name:
            # d was just read from MinIO, so its digest is true and its copy
            # is live. Verify the recorded keeper the same way before
            # deleting anything: a mislabeled keeper must be relabeled (not
            # merged into), and a dead keeper yields to d.
            action, keeper_doc, keeper_digest = _resolve_duplicate(
                db, digest, keeper, name, digest, "ok",
                minio_client, minio_bucket, s3_client, s3_bucket, stats)
            if action == "skip":
                continue
            if action == "ghost":
                if _cleanup_ghost_keys(keeper, minio_client, minio_bucket,
                                       s3_client, s3_bucket, stats):
                    seen[digest] = name
                else:
                    continue
            elif action == "mismatch":
                # Keeper mislabeled (d is true by construction): fix the
                # keeper, then store d's hash normally below.
                _reconcile_hash_mismatch(
                    db, digest, keeper, keeper_doc, keeper_digest,
                    name, digest, False, stats, seen)
                seen[digest] = name
            elif action == "dup":
                print(f"INFO: keeper {keeper!r} is gone; {name!r} (live copy) becomes keeper")
                if _merge_into_keeper(db, name, keeper_doc, minio_client, minio_bucket,
                                      s3_client, s3_bucket, stats):
                    stats["merged"] += 1
                    seen[digest] = name
                else:
                    continue
            else:
                if _merge_into_keeper(db, keeper, d, minio_client, minio_bucket,
                                      s3_client, s3_bucket, stats):
                    stats["merged"] += 1
                continue
        else:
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


def _exit_code(stats) -> int:
    """Exit status for the backfill run: 0 converged, 1 errors, 2 deferred.

    Deferred work (skipped duplicates/prunes awaiting a reachable S3) is
    not an error, but scripting the upgrade must not proceed to the
    unique index while it remains: exit 2 is the re-run gate. Re-run with
    S3 reachable until skipped==0 and the exit is 0.
    """
    if stats.get("errors"):
        return 1
    if stats.get("skipped"):
        print("deferred work remains (skipped>0): re-run with S3 reachable "
              "until skipped==0 before relying on the unique index")
        return 2
    return 0


def main(argv=None) -> int:
    prune = "--prune-missing" in (argv if argv is not None else sys.argv[1:])
    if prune:
        print("prune mode: hashless docs without objects will be deleted")
    try:
        db, minio_client, s3_client = build_clients()
    except Exception as e:
        print(f"ERROR: services unreachable, aborting backfill: {e}")
        return 1
    stats = backfill_missing_hashes(
        db, minio_client, os.getenv("MINIO_BUCKET", "newbucket"),
        s3_client, os.getenv("AWS_S3_BUCKET", "minioands3"),
        prune_missing=prune,
    )
    print(f"sha256 backfill done: {stats}")
    return _exit_code(stats)


if __name__ == "__main__":
    sys.exit(main())
