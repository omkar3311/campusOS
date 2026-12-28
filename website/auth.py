import os
import datetime
import secrets
import warnings
from typing import Optional, List, Dict, Any
import jwt
from fastapi import Request, HTTPException, Depends
from fastapi.responses import RedirectResponse, Response

_APP_ENV = os.getenv("APP_ENV", os.getenv("ENV", "development")).strip().lower()
_IS_PRODUCTION = _APP_ENV in {"prod", "production"}

JWT_SECRET = os.getenv("JWT_SECRET", "").strip()
if not JWT_SECRET:
    if _IS_PRODUCTION:
        raise RuntimeError(
            "JWT_SECRET environment variable must be set when APP_ENV/ENV=production."
        )
    JWT_SECRET = secrets.token_urlsafe(48)
    warnings.warn(
        "JWT_SECRET is not set; using an ephemeral random secret for this process. "
        "Set JWT_SECRET in your environment before deploying.",
        RuntimeWarning,
        stacklevel=2,
    )

_cookie_secure_env = os.getenv("COOKIE_SECURE", "").strip().lower()
COOKIE_SECURE = (
    _cookie_secure_env in {"1", "true", "yes"}
    if _cookie_secure_env
    else _IS_PRODUCTION
)

JWT_ALGORITHM = "HS256"
JWT_COOKIE_NAME = "campusos_token"
PENDING_AUTH_COOKIE_NAME = "campusos_pending_auth"
JWT_EXPIRATION_DAYS = int(os.getenv("JWT_EXPIRATION_DAYS", "7"))

# Role Hierarchy levels: hod (3) > teacher (2) > student (1)
ROLE_LEVELS = {
    "student": 1,
    "teacher": 2,
    "hod": 3
}


def create_access_token(data: dict, expires_delta: Optional[datetime.timedelta] = None) -> str:
    """Create a signed JWT access token with role, user claims, and unique session jti."""
    to_encode = data.copy()
    now = datetime.datetime.now(datetime.timezone.utc)
    expire = now + (expires_delta or datetime.timedelta(days=JWT_EXPIRATION_DAYS))
    to_encode.update({
        "exp": expire,
        "iat": now,
        "jti": to_encode.get("jti") or secrets.token_urlsafe(16),
        "token_type": "access",
    })
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_access_token(token: str) -> Optional[dict]:
    """Verify and decode a signed full-session JWT access token."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("token_type") == "pending_auth":
            return None
        return payload
    except Exception:
        return None


def create_pending_auth_token(data: dict, ttl_seconds: int = 300) -> str:
    """Create a short-lived signed token for pre-OTP pending HOD authentication."""
    to_encode = data.copy()
    now = datetime.datetime.now(datetime.timezone.utc)
    to_encode.update({
        "exp": now + datetime.timedelta(seconds=max(60, int(ttl_seconds))),
        "iat": now,
        "jti": secrets.token_urlsafe(16),
        "token_type": "pending_auth",
    })
    return jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)


def decode_pending_auth_token(token: str) -> Optional[dict]:
    """Verify and decode a pending pre-OTP authentication token."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("token_type") != "pending_auth":
            return None
        return payload
    except Exception:
        return None


def get_current_user_from_request(request: Request) -> Optional[dict]:
    """Extract authenticated user payload from HttpOnly cookie or Authorization header."""
    token = request.cookies.get(JWT_COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ")[1]
    if not token:
        return None
    return decode_access_token(token)


def set_auth_cookie(response: Response, token: str):
    """Set the HttpOnly, secure JWT cookie in the HTTP response."""
    response.set_cookie(
        key=JWT_COOKIE_NAME,
        value=token,
        httponly=True,
        max_age=60 * 60 * 24 * JWT_EXPIRATION_DAYS,
        expires=60 * 60 * 24 * JWT_EXPIRATION_DAYS,
        samesite="lax",
        secure=COOKIE_SECURE,
        path="/"
    )


def clear_auth_cookie(response: Response):
    """Delete the JWT authentication cookie on logout."""
    response.delete_cookie(
        key=JWT_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
    )


def set_pending_auth_cookie(response: Response, token: str, max_age: int = 300):
    """Set the short-lived HttpOnly cookie for pending HOD OTP verification."""
    response.set_cookie(
        key=PENDING_AUTH_COOKIE_NAME,
        value=token,
        httponly=True,
        max_age=max_age,
        expires=max_age,
        samesite="lax",
        secure=COOKIE_SECURE,
        path="/",
    )


def clear_pending_auth_cookie(response: Response):
    """Delete the pending HOD OTP verification cookie."""
    response.delete_cookie(
        key=PENDING_AUTH_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=COOKIE_SECURE,
    )


def has_role_permission(
    user_role: Optional[str],
    min_role: str = "student",
    allowed_roles: Optional[List[str]] = None,
) -> bool:
    """Check whether a user's role satisfies the required permission hierarchy."""
    role = (user_role or "").strip().lower()
    if allowed_roles:
        return role in {r.strip().lower() for r in allowed_roles}
    return ROLE_LEVELS.get(role, 0) >= ROLE_LEVELS.get(min_role, 1)


def require_auth(request: Request) -> dict:
    """Ensure user is logged in, or redirect to login page."""
    user = get_current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


def require_role(min_role: str = "student", allowed_roles: Optional[List[str]] = None):
    """
    Enforce role hierarchy for page routes:
    - min_role="teacher" allows "teacher" and "hod"
    - min_role="hod" allows only "hod"
    - allowed_roles allows explicit whitelisted roles
    """
    def role_dependency(request: Request) -> dict:
        user = get_current_user_from_request(request)
        if not user:
            raise HTTPException(status_code=303, headers={"Location": "/login"})

        user_role = (user.get("role") or "").strip().lower()
        if not has_role_permission(user_role, min_role=min_role, allowed_roles=allowed_roles):
            if user_role == "student":
                raise HTTPException(status_code=303, headers={"Location": "/student/dashboard"})
            if user_role == "teacher" and min_role == "hod":
                raise HTTPException(status_code=303, headers={"Location": "/dashboard"})
            raise HTTPException(status_code=403, detail="Insufficient permission level")

        return user
    return role_dependency


def require_api_role(min_role: str = "student", allowed_roles: Optional[List[str]] = None):
    """
    Enforce role hierarchy for JSON API endpoints:
    - Returns 401 when unauthenticated
    - Returns 403 when role lacks required permission level
    - Ensures staff/HOD tokens have a college_id bound
    """
    def api_role_dependency(request: Request) -> dict:
        user = get_current_user_from_request(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required.")

        user_role = (user.get("role") or "").strip().lower()
        if not has_role_permission(user_role, min_role=min_role, allowed_roles=allowed_roles):
            if min_role == "hod":
                raise HTTPException(status_code=403, detail="Unauthorized: HOD access required.")
            raise HTTPException(status_code=403, detail="Unauthorized.")

        if user_role in {"teacher", "hod"} and not user.get("college_id"):
            raise HTTPException(status_code=403, detail="College context missing.")

        return user
    return api_role_dependency
