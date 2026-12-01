"""Zero-Trust internal boundary security for ZenFit AI Engine.
Extracts trusted headers (X-User-Id, X-User-Role) injected downstream by Go API Gateway.
External untrusted client headers were already stripped at the Gateway boundary.
"""

import hmac
from typing import Optional
from fastapi import Request, Header
from app.config import settings
from app.core.errors import UnauthorizedError, ForbiddenError


def verify_internal_secret(
    request: Request,
    x_internal_secret: Optional[str] = Header(default=None, alias="X-Internal-Secret"),
) -> None:
    """Verifies that the request originates from the trusted API Gateway."""
    expected = settings.INTERNAL_SHARED_SECRET
    # Enforce in production or whenever non-default secret is configured
    if settings.is_production or (expected and expected != "zenfit_internal_secret_key_change_in_prod"):
        if not x_internal_secret or not hmac.compare_digest(x_internal_secret, expected):
            raise ForbiddenError("Invalid or missing X-Internal-Secret: direct upstream access rejected")


def get_current_user_id(
    request: Request,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> str:
    """Extracts and verifies the caller's user ID from internal Gateway headers."""
    # 1. Primary: Trusted header forwarded by Go API Gateway
    if x_user_id and x_user_id.strip():
        return x_user_id.strip()

    # 2. Check if present in request state or custom attributes
    if hasattr(request.state, "user_id") and request.state.user_id:
        return str(request.state.user_id)

    raise UnauthorizedError("Missing verified X-User-Id header from API Gateway")


def get_current_user_role(
    request: Request,
    x_user_role: Optional[str] = Header(default=None, alias="X-User-Role"),
) -> Optional[str]:
    """Extracts verified user role from internal Gateway headers."""
    if x_user_role and x_user_role.strip():
        return x_user_role.strip()
    return getattr(request.state, "user_role", None)


def get_optional_user_id(
    request: Request,
    x_user_id: Optional[str] = Header(default=None, alias="X-User-Id"),
) -> Optional[str]:
    """Extracts optional user ID for endpoints that permit anonymous or public interactions."""
    if x_user_id and x_user_id.strip():
        return x_user_id.strip()
    if hasattr(request.state, "user_id") and request.state.user_id:
        return str(request.state.user_id)
    return None


def get_request_id(
    x_request_id: Optional[str] = Header(default=None, alias="X-Request-Id"),
) -> str:
    """Extracts correlation ID or returns empty."""
    return x_request_id or ""
