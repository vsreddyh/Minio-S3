"""Firebase-only authentication (verified email required).

Client signs in with the Firebase JS SDK (email/password + verification
email, optionally Google). It sends the Firebase ID token as
``Authorization: Bearer <idToken>``. This module verifies that token with
``firebase-admin`` and rejects anything unverified:

- missing/bad/expired token -> 401
- valid token but ``email_verified`` is False -> 403

The stable voter identity is the Firebase ``uid`` (not the email, which
can change). A lightweight user record is upserted into Mongo
(``users`` keyed by ``firebase_uid``) so likes keep working and the
gallery can display an email if needed.

Setup (no secrets in code):
  backend env: FIREBASE_PROJECT_ID (required),
    FIREBASE_CREDENTIALS_JSON (service-account JSON string, preferred in
    compose/k8s) or FIREBASE_CREDENTIALS_PATH (mounted file) or ADC
    (GOOGLE_APPLICATION_CREDENTIALS) when running on GCP.
"""

import json
import os

from fastapi import HTTPException, Request

_init_state = {"done": False, "error": None}


def project_id() -> str:
    return (os.getenv("FIREBASE_PROJECT_ID", "") or "").strip()


def _credential():
    """Service-account credential, or None for ADC.

    Order: FIREBASE_CREDENTIALS_JSON > FIREBASE_CREDENTIALS_PATH >
    /run/secrets/firebase.json (the docker-compose mount convention).
    Entries that are not regular files (e.g. an empty directory Docker
    creates when the host file is missing) are skipped instead of
    crashing Certificate(). Every decision is logged so a default
    `compose up` says exactly which file was tried.
    """
    from firebase_admin import credentials

    tried = []
    raw_json = os.getenv("FIREBASE_CREDENTIALS_JSON", "")
    if raw_json.strip():
        print("Firebase Admin using service account from FIREBASE_CREDENTIALS_JSON")
        return credentials.Certificate(json.loads(raw_json))
    for candidate in (
        (os.getenv("FIREBASE_CREDENTIALS_PATH", "") or "").strip(),
        "/run/secrets/firebase.json",
    ):
        if not candidate:
            continue
        tried.append(candidate)
        if os.path.isfile(candidate):
            print(f"Firebase Admin using service account file {candidate}")
            return credentials.Certificate(candidate)
        print(f"WARNING: Firebase credential file not found, skipping: {candidate}")
    if tried:
        print(
            "WARNING: no Firebase service-account key found "
            f"(tried: {', '.join(tried)}); falling back to ADC"
        )
    else:
        print("WARNING: no Firebase credential configured; falling back to ADC")
    return None


def _init_app():
    """Init firebase_admin once. Never raises; records error for 503s."""
    if _init_state["done"]:
        return
    _init_state["done"] = True
    try:
        import firebase_admin
    except Exception as e:
        _init_state["error"] = f"firebase-admin not installed ({e})"
        return
    try:
        if firebase_admin._apps:
            return
        cred = _credential()
        pid = project_id() or None
        if cred is not None:
            firebase_admin.initialize_app(cred, {"projectId": pid} if pid else None)
        elif pid:
            # ADC credentials (GOOGLE_APPLICATION_CREDENTIALS / metadata)
            # with an explicit project id — initialize_app() alone would
            # ignore FIREBASE_PROJECT_ID and fail to ascertain one.
            firebase_admin.initialize_app(None, {"projectId": pid})
        else:
            firebase_admin.initialize_app()
    except Exception as e:
        _init_state["error"] = str(e)


def verify_id_token(id_token: str) -> dict:
    """Verify a Firebase ID token. Returns {uid, email, email_verified}."""
    _init_app()
    if _init_state["error"]:
        # Client stays generic (no operator paths leak); the cause is in
        # the backend logs from _credential()/init.
        print(f"WARNING: Firebase auth unavailable: {_init_state['error']}")
        raise HTTPException(status_code=503, detail="Auth not configured")
    try:
        from firebase_admin import auth as fb_auth
    except Exception:
        raise HTTPException(status_code=503, detail="Auth not configured")
    try:
        decoded = fb_auth.verify_id_token(id_token.strip())
    except Exception:
        raise HTTPException(status_code=401, detail="Authentication required")
    uid = decoded.get("uid") or ""
    if not uid:
        raise HTTPException(status_code=401, detail="Authentication required")
    return {
        "uid": uid,
        "email": (decoded.get("email") or "").strip().lower(),
        "email_verified": bool(decoded.get("email_verified", False)),
    }


def require_verified_user(request: Request | None) -> dict:
    """Verified Firebase user or 401/403. Never returns unverified users."""
    auth = ""
    try:
        auth = (request.headers.get("authorization", "") if request else "") or ""
    except Exception:
        auth = ""
    scheme, _, token = auth.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="Authentication required")
    claims = verify_id_token(token)
    if not claims.get("email_verified"):
        raise HTTPException(
            status_code=403, detail="Email not verified, check your inbox"
        )
    return claims


def upsert_user(db, claims: dict) -> None:
    """Best-effort user record for the verified uid. Never raises."""
    if db is None:
        return
    try:
        from datetime import datetime

        db.users.update_one(
            {"firebase_uid": claims["uid"]},
            {
                "$set": {
                    "firebase_uid": claims["uid"],
                    "email": claims.get("email") or "",
                    "email_verified": True,
                },
                "$setOnInsert": {"createdAt": datetime.utcnow()},
            },
            upsert=True,
        )
    except Exception as e:
        print(f"WARNING: firebase user upsert failed ({e})")
