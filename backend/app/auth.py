"""Simple token auth for engagement endpoints (issue #14).

Register + login with argon2-hashed passwords, JWT bearer tokens (HS256,
long-lived expiry to start). The secret comes from ``JWT_SECRET`` so
backend restarts don't invalidate outstanding tokens; when unset a random
per-boot secret is generated with a loud warning (dev convenience only —
set it in production).
"""

import os
import secrets

from fastapi import HTTPException, Request

JWT_SECRET_ENV = "JWT_SECRET"
JWT_EXPIRY_ENV = "JWT_EXPIRY_HOURS"
DEFAULT_EXPIRY_HOURS = 24 * 30

_secret_cache: dict = {}
_secret_warned: dict = {"short": False}


def get_jwt_secret() -> str:
    """Configured secret, else a generated per-boot one (dev only).

    An empty/unset secret means outstanding tokens die with the process:
    set JWT_SECRET in production. Short (<32 char) secrets also warn,
    since HS256 strength is the secret.
    """
    if "secret" not in _secret_cache:
        configured = os.getenv(JWT_SECRET_ENV, "")
        if configured:
            _secret_cache["secret"] = configured
            if len(configured) < 32 and not _secret_warned["short"]:
                _secret_warned["short"] = True
                print(
                    f"WARNING: {JWT_SECRET_ENV} is short (<32 chars); "
                    "use a long random value in production."
                )
        else:
            _secret_cache["secret"] = secrets.token_hex(32)
            print(
                f"WARNING: {JWT_SECRET_ENV} is not set; using a random "
                "per-boot secret. Outstanding tokens will NOT survive a "
                "restart. Set it in production (.env.example)."
            )
    return _secret_cache["secret"]


def _expiry_hours() -> int:
    from .main import _int_env

    return _int_env(JWT_EXPIRY_ENV, DEFAULT_EXPIRY_HOURS, minimum=1)


def hash_password(password: str) -> str:
    from argon2 import PasswordHasher

    return PasswordHasher().hash(password)


def verify_password(password_hash, password: str) -> bool:
    if not isinstance(password_hash, str) or not password_hash:
        return False
    try:
        from argon2 import PasswordHasher

        return PasswordHasher().verify(password_hash, password)
    except Exception:
        return False


def create_token(username: str) -> str:
    import jwt
    from datetime import datetime, timedelta

    now = datetime.utcnow()
    payload = {
        "sub": username,
        "iat": now,
        "exp": now + timedelta(hours=_expiry_hours()),
    }
    return jwt.encode(payload, get_jwt_secret(), algorithm="HS256")


def username_from_token(token: str) -> str | None:
    """Username for a valid token, else None (bad/expired/missing)."""
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        import jwt

        payload = jwt.decode(
            token.strip(), get_jwt_secret(), algorithms=["HS256"]
        )
    except Exception:
        return None
    username = payload.get("sub")
    return username if isinstance(username, str) and username else None


def require_user(request: Request | None) -> str:
    """Authenticated username or 401. Likes are signed-in only (#14)."""
    auth = ""
    try:
        auth = (request.headers.get("authorization", "") if request else "") or ""
    except Exception:
        auth = ""
    scheme, _, token = auth.partition(" ")
    username = (
        username_from_token(token)
        if scheme.lower() == "bearer" and token.strip()
        else None
    )
    # Reserved names can exist from before the reservation (or a token
    # minted then): never honor them, even with a valid signature.
    if username is None or is_reserved_username(username):
        raise HTTPException(status_code=401, detail="Authentication required")
    return username


# Usernames that collide with pre-auth identity namespaces and must never
# become accounts (case-insensitive): the frontend `:anon` liked bucket
# and the legacy `"anonymous"` voter id, which a matching username would
# inherit (spurious liked state plus someone else's decrementable votes).
RESERVED_USERNAMES = frozenset({"anon", "anonymous"})


def is_reserved_username(username: str) -> bool:
    return isinstance(username, str) and username.lower() in RESERVED_USERNAMES


_index_ready = {"users": False}


def ensure_user_index(db) -> bool:
    """Create the unique username index, retrying lazily on every register.

    Returns True once the index is known to exist. A False return is
    logged loudly (not swallowed): without the constraint, concurrent
    same-username inserts could both succeed until Mongo is reachable.
    """
    if db is None:
        return False
    if _index_ready["users"]:
        return True
    try:
        db.users.create_index("username", unique=True)
    except Exception as e:
        print(
            f"WARNING: could not ensure users unique index ({e}); "
            "duplicate usernames possible until Mongo is reachable"
        )
        return False
    _index_ready["users"] = True
    return True
