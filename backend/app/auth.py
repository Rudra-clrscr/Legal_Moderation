"""BONC admin sign-in for the API, through the shared ``bonc-auth`` package.

There is no login here: the BONC .NET backend issues the user's token, and every ``/api`` request
must carry it as ``Authorization: Bearer <token>``. ``bonc-auth`` forwards the token to the .NET
verify endpoint (``LEGAL_AUTH_VERIFY_URL``) and the request is allowed only on HTTP 200:
401 = invalid / expired / logged-out session, 403 = not an admin, 503 = verifier unreachable
(fails closed).

Sign-in is off when ``LEGAL_AUTH_VERIFY_URL`` is unset (local development, tests). The deploy kit
(``deploy/``) refuses to start without it.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from fastapi import Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings

logger = logging.getLogger(__name__)

# Paths that never need a token: the uptime / container health check.
PUBLIC_API_PATHS = frozenset({"/api/health"})

# Declares the Bearer scheme in the OpenAPI schema, so Swagger UI (/docs) shows an "Authorize"
# button and sends the token with "Try it out". The token itself is checked by bonc-auth below.
_bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BONC admin token",
    description="BONC admin access token issued by the BONC .NET backend.",
)


class AdminVerifier(Protocol):
    async def verify_async(self, token: str) -> dict[str, Any]: ...


def build_admin_verifier(settings: Settings) -> AdminVerifier | None:
    if not settings.auth_verify_url:
        logger.warning("API sign-in is OFF (LEGAL_AUTH_VERIFY_URL is not set). Do not expose this server publicly.")
        return None
    from bonc_auth import BoncAuth  # only needed when sign-in is on

    logger.info("API sign-in is on: BONC admin tokens are verified by the BONC auth service")
    return BoncAuth(
        settings.auth_verify_url,
        method=settings.auth_verify_method,
        timeout=settings.auth_timeout_s,
        service_headers=settings.auth_service_headers,
    )


async def require_admin(
    request: Request,
    _: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> dict[str, Any] | None:
    """Router dependency: the verified admin (``adminId``, ``role``, ``sessionId``), or None when off."""
    verifier: AdminVerifier | None = getattr(request.app.state, "admin_verifier", None)
    if verifier is None or request.url.path in PUBLIC_API_PATHS:
        return None
    from bonc_auth.fastapi import FastAPIAdminGuard

    admin = await FastAPIAdminGuard(verifier).require_admin(request)
    request.state.admin = admin
    return admin
