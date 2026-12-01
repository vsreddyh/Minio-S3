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


def _init_app():
    """Init firebase_admin once. Never raises; records error for 503s."""
    if _init_state["done"]:
        return
    _init_state["done"] = True
    try:
        import firebase_admin
        from firebase_admin import credentials
    except Exception as e:
        _init_state["error"] = f"firebase-admin not installed ({e})"
        return
    try:
        if firebase_admin._apps:
            return
        cred_json = os.getenv("FIREBASE_CREDENTIALS_JSON", "")
        cred_path = os.getenv("FIREBASE_CREDENTIALS_PATH", "")
        if cred_json.strip():
            cred = credentials.Certificate(json.loads(cred_json))
            firebase_admin.initialize_app(cred, {"projectId": project_id() or None})
        elif cred_path.strip():
            cred = credentials.Certificate(cred_path.strip())
            firebase_admin.initialize_app(cred, {"projectId": project_id() or None})
        else:
            # ADC (GOOGLE_APPLICATION_CREDENTIALS or GCP metadata).
            firebase_admin.initialize_app()
    except Exception as e:
        _init_state["error"] = str(e)


def verify_id_token(id_token: str) -> dict:
    """Verify a Firebase ID token. Returns {uid, email, email_verified}."""
    _init_app()
    if _init_state["error"]:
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
