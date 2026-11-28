"""Authentication & session management for Public Read-Only / Admin Edit mode."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel

from .config import APP_ACCESS_TOKEN
from .security import SlidingWindowRateLimiter, get_client_ip

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Domain-separated secret used exclusively to sign session tokens (distinct from raw APP_ACCESS_TOKEN)
_EXPLICIT_COOKIE_SECRET = os.getenv("COOKIE_SECRET", "").strip()
COOKIE_SECRET = (
    _EXPLICIT_COOKIE_SECRET
    if _EXPLICIT_COOKIE_SECRET
    else hmac.new(
        (APP_ACCESS_TOKEN or "atelier-default-secret-key").encode("utf-8"),
        b"atelier-session-cookie-signing-v1",
        hashlib.sha256,
    ).hexdigest()
)
COOKIE_NAME = "atelier_admin_session"

# Rate-limit failed passcode guesses per client IP (max 8 failed attempts per 5 minutes)
_AUTH_FAIL_WINDOW_SECONDS = 300
_AUTH_MAX_FAILURES = 8
_auth_fail_limiter = SlidingWindowRateLimiter()

# Server-side revocation set for explicitly logged-out session nonces
_revoked_token_sigs: set[str] = set()


def _constant_time_passcode_match(candidate: str) -> bool:
    """Compare candidate passcode against APP_ACCESS_TOKEN in constant time."""
    if not APP_ACCESS_TOKEN or not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), APP_ACCESS_TOKEN.encode("utf-8"))


def create_session_token() -> str:
    """Generate a tamper-proof timestamped + nonced session token."""
    ts = str(int(time.time()))
    nonce = secrets.token_hex(8)
    payload = f"{ts}.{nonce}"
    sig = hmac.new(COOKIE_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def verify_session_token(token: str | None, max_age_days: int = 30) -> bool:
    """Verify that a session token was signed with our secret, is not expired, and wasn't logged out."""
    if not token or "." not in token:
        return False
    parts = token.split(".")
    if len(parts) == 3:
        ts_str, nonce, sig = parts
        signed_payload = f"{ts_str}.{nonce}"
    elif len(parts) == 2:
        # Backward compatibility for active legacy 2-part tokens
        ts_str, sig = parts
        signed_payload = ts_str
    else:
        return False

    if sig in _revoked_token_sigs:
        return False

    try:
        ts = int(ts_str)
    except ValueError:
        return False

    now = time.time()
    if ts > now + 300 or (now - ts) > max_age_days * 86400:
        return False

    expected_sig = hmac.new(
        COOKIE_SECRET.encode("utf-8"),
        signed_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return hmac.compare_digest(sig, expected_sig)


def _revoke_token(token: str | None) -> None:
    if not token or "." not in token:
        return
    sig = token.rsplit(".", 1)[-1]
    if sig:
        if len(_revoked_token_sigs) > 4096:
            _revoked_token_sigs.clear()
        _revoked_token_sigs.add(sig)


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    return forwarded_proto.split(",")[0].strip().lower() == "https"


def is_authenticated_admin(request: Request) -> bool:
    """Check if the current request has valid admin credentials."""
    if not APP_ACCESS_TOKEN:
        return True

    client_ip = get_client_ip(request)
    limited, _ = _auth_fail_limiter.is_limited(client_ip, _AUTH_MAX_FAILURES, _AUTH_FAIL_WINDOW_SECONDS)
    if limited:
        return False

    # 1. Check HttpOnly Session Cookie
    cookie_token = request.cookies.get(COOKIE_NAME)
    if verify_session_token(cookie_token):
        return True

    supplied_header_credential = False

    # 2. Check Authorization Header (Bearer or Basic)
    auth_header = request.headers.get("Authorization")
    if auth_header:
        supplied_header_credential = True
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            if verify_session_token(token) or _constant_time_passcode_match(token):
                return True
        elif auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                parts = decoded.split(":", 1)
                token = parts[1] if len(parts) > 1 and parts[1] else parts[0]
                if _constant_time_passcode_match(token):
                    return True
            except Exception:
                pass

    # 3. Check X-Admin-Token or X-App-Token header (accepts signed session token or constant-time passcode)
    header_token = request.headers.get("X-Admin-Token") or request.headers.get("X-App-Token")
    if header_token:
        supplied_header_credential = True
        clean_tok = header_token.strip()
        if verify_session_token(clean_tok) or _constant_time_passcode_match(clean_tok):
            return True

    if supplied_header_credential:
        _auth_fail_limiter.record(client_ip, _AUTH_FAIL_WINDOW_SECONDS)

    return False


def require_admin(request: Request) -> None:
    """FastAPI dependency to protect admin-only endpoints."""
    client_ip = get_client_ip(request)
    limited, retry_after = _auth_fail_limiter.is_limited(
        client_ip, _AUTH_MAX_FAILURES, _AUTH_FAIL_WINDOW_SECONDS
    )
    if limited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed authentication attempts. Please wait a few minutes.",
            headers={"Retry-After": str(retry_after)},
        )
    if not is_authenticated_admin(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin passcode required for editing or mutating data.",
        )


class LoginRequest(BaseModel):
    passcode: str


class AuthStatusResponse(BaseModel):
    is_admin: bool
    auth_enabled: bool
    session_token: str | None = None


@router.get("/status", response_model=AuthStatusResponse)
def get_auth_status(request: Request) -> AuthStatusResponse:
    """Return whether the current viewer has admin privileges and if auth is configured."""
    auth_enabled = bool(APP_ACCESS_TOKEN)
    is_admin = is_authenticated_admin(request)
    return AuthStatusResponse(is_admin=is_admin, auth_enabled=auth_enabled)


@router.post("/login", response_model=AuthStatusResponse)
def login(payload: LoginRequest, request: Request, response: Response) -> AuthStatusResponse:
    """Validate admin passcode with rate limiting and set signed session cookie."""
    if not APP_ACCESS_TOKEN:
        return AuthStatusResponse(is_admin=True, auth_enabled=False)

    client_ip = get_client_ip(request)
    limited, retry_after = _auth_fail_limiter.is_limited(
        client_ip, _AUTH_MAX_FAILURES, _AUTH_FAIL_WINDOW_SECONDS
    )
    if limited:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed passcode attempts. Please try again in a few minutes.",
            headers={"Retry-After": str(retry_after)},
        )

    if not _constant_time_passcode_match(payload.passcode.strip()):
        _auth_fail_limiter.record(client_ip, _AUTH_FAIL_WINDOW_SECONDS)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid admin passcode.")

    token = create_session_token()
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24 * 30,  # 30 days
        secure=_is_https_request(request),
    )
    return AuthStatusResponse(is_admin=True, auth_enabled=True, session_token=token)


@router.post("/logout", response_model=AuthStatusResponse)
def logout(request: Request, response: Response) -> AuthStatusResponse:
    """Revoke active session token and clear admin session cookie."""
    _revoke_token(request.cookies.get(COOKIE_NAME))
    _revoke_token(request.headers.get("X-Admin-Token"))
    response.delete_cookie(key=COOKIE_NAME)
    auth_enabled = bool(APP_ACCESS_TOKEN)
    return AuthStatusResponse(is_admin=not auth_enabled, auth_enabled=auth_enabled)
