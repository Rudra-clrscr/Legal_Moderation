"""BONC admin sign-in for the API, built on the shared ``bonc-auth`` package.

There is no login here: the BONC .NET backend issues the user's token, and every ``/api`` request
must carry it as ``Authorization: Bearer <token>``. The token is checked with .NET at
``LEGAL_AUTH_VERIFY_URL``, in one of two ways (``LEGAL_AUTH_STYLE``):

* ``verify-admin`` (default): a purpose-built .NET endpoint, called through ``bonc-auth``, that
  answers 200 ``{adminId, role, sessionId}`` / 401 / 403.
* ``user-detail``: .NET's existing ``GET /api/userService/getUserDetail?userRowId=<id>``
  (what BONC staging uses). The request is let in only if the record returned is the same user
  the token names, is active, and has one of ``LEGAL_AUTH_ADMIN_ROLES`` in ``UserRoles``.

Either way: 401 = invalid / expired / signed-out token, 403 = signed in but not an admin,
503 = .NET unreachable or gave an unexpected answer (fails closed, never lets a request through).
An accepted token is trusted for ``LEGAL_AUTH_CACHE_SECONDS`` before .NET is asked again.

The resume autofill endpoints (``OPEN_RESUME_PATHS``) skip sign-in while
``LEGAL_RESUME_ENDPOINTS_OPEN`` is on (the default).

Sign-in is off when ``LEGAL_AUTH_VERIFY_URL`` is unset (local development, tests). The deploy kit
(``deploy/``) refuses to start without it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from urllib.parse import urlsplit
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

import httpx
from fastapi import Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import Settings

logger = logging.getLogger(__name__)

# Paths that never need a token: the uptime / container health check.
PUBLIC_API_PATHS = frozenset({"/api/health"})
# Resume autofill endpoints that skip sign-in while LEGAL_RESUME_ENDPOINTS_OPEN is on (the default).
OPEN_RESUME_PATHS = ("/api/profile/resume-jobs", "/api/profile/stored-resumes", "/api/prod/profile/resume-jobs")


def _is_open_resume_path(request: Request, path: str) -> bool:
    container = getattr(request.app.state, "container", None)
    settings = getattr(container, "settings", None)
    if not (settings and settings.resume_endpoints_open):
        return False
    if not settings.stored_resumes_enabled and (
        path == "/api/profile/stored-resumes" or path.startswith("/api/profile/stored-resumes/")
    ):
        return False
    return any(path == p or path.startswith(p + "/") for p in OPEN_RESUME_PATHS)


# The web pages whose API calls may skip sign-in when LEGAL_DEMO_PAGES_OPEN is on (not /docs).
DEMO_PAGES = frozenset({"/", "/index.html", "/profile.html", "/demo.html"})

# Declares the Bearer scheme in the OpenAPI schema, so Swagger UI (/docs) shows an "Authorize"
# button and sends the token with "Try it out". The token itself is checked below.
_bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BONC admin token",
    description="BONC admin access token (the AuthToken from the BONC .NET sign-in).",
)


class AdminVerifier(Protocol):
    async def verify_async(self, token: str) -> dict[str, Any]: ...


def _jwt_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT, NOT signature-checked: .NET checks the token on the same request.

    Read only to learn which user the token claims to be, so that user's record can be asked for
    and the answer compared with it. Nothing here is trusted on its own.
    """
    parts = token.split(".")
    if len(parts) != 3 or len(token) > 8192:
        return {}
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, UnicodeDecodeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _role_names(detail: Mapping[str, Any]) -> list[str]:
    """Every role the .NET user record names. ``UserRoles`` is a string ("Basic", or several joined
    with commas); ``RoleNames`` / ``RoleName`` are read too in case a .NET build fills those."""
    out: list[str] = []
    for key in ("UserRoles", "RoleNames", "RoleName"):
        value = detail.get(key)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str):
                out += [r.strip() for r in re.split(r"[,;|]", item) if r.strip()]
    return out


class UserDetailAuth:
    """Admin check on the .NET API that exists today::

        GET /api/userService/getUserDetail?userRowId=<the token's UserRowId>
        Authorization: Bearer <token>

    .NET checks the token (401 when missing, invalid or expired) and returns the user record in
    its ``{Success, Data}`` envelope. An active user with one of ``admin_roles`` is an admin;
    anyone else signed in is a 403. The answer must be about the user the token names, so a .NET
    quirk that returned some other record (an admin's, say) is a 503, never someone else's access.
    Raises the same errors as ``bonc_auth.BoncAuth``.
    """

    def __init__(
        self,
        verify_url: str,
        *,
        admin_roles: Iterable[str],
        timeout: float = 5.0,
        service_headers: Mapping[str, str] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        from bonc_auth import BoncAuth

        BoncAuth(verify_url, timeout=timeout, service_headers=service_headers)  # same URL rules
        self.admin_roles = {r.strip().lower(): r.strip() for r in admin_roles if r.strip()}
        if not self.admin_roles:
            raise ValueError("LEGAL_AUTH_STYLE=user-detail needs LEGAL_AUTH_ADMIN_ROLES (e.g. Admin,SuperAdmin)")
        self.verify_url = verify_url
        self.timeout = timeout
        self.service_headers = dict(service_headers or {})
        self._transport = transport

    async def verify_async(self, token: str) -> dict[str, Any]:
        from bonc_auth import AuthServiceUnavailable, Forbidden, InvalidToken

        if not token:
            raise InvalidToken("Bearer token is empty.")
        user_id = str(_jwt_claims(token).get("UserRowId") or "").strip()
        if not user_id or len(user_id) > 128:
            raise InvalidToken("Not a BONC sign-in token (no UserRowId claim).")
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=False, transport=self._transport
            ) as client:
                resp = await client.get(
                    self.verify_url,
                    params={"userRowId": user_id},
                    headers={**self.service_headers, "Accept": "application/json", "Authorization": f"Bearer {token}"},
                )
        except httpx.RequestError as exc:
            raise AuthServiceUnavailable("Could not reach BONC authentication service.") from exc
        if resp.status_code == 401:
            raise InvalidToken("Token is invalid, expired, or the session is no longer active.")
        if resp.status_code == 403:
            raise Forbidden("Admin access is required.")
        if resp.status_code != 200:
            raise AuthServiceUnavailable(f"BONC getUserDetail returned HTTP {resp.status_code}.")
        try:
            body = resp.json()
        except ValueError as exc:
            raise AuthServiceUnavailable("BONC returned an invalid JSON response.") from exc
        if not isinstance(body, dict):
            raise AuthServiceUnavailable("BONC getUserDetail did not return a JSON object.")
        if body.get("Success") is False:
            raise AuthServiceUnavailable(f"BONC getUserDetail said Success=false: {str(body.get('Message'))[:200]}")
        detail = body["Data"] if isinstance(body.get("Data"), dict) else body
        if str(detail.get("UserRowId") or "").strip().lower() != user_id.lower():
            raise AuthServiceUnavailable("BONC getUserDetail answered for a different user than the token names.")
        if detail.get("IsActive") is False:
            raise InvalidToken("This BONC account is deactivated.")
        roles = [self.admin_roles[r.lower()] for r in _role_names(detail) if r.lower() in self.admin_roles]
        if not roles:
            raise Forbidden("Admin access is required.")
        return {"adminId": str(detail["UserRowId"]), "role": roles[0], "sessionId": None}


class CachedVerifier:
    """Remembers tokens .NET accepted, for ``ttl`` seconds, so a burst of calls costs one check.

    Only acceptances are kept: a refusal (401/403) or a failure is asked again every time, so an
    outage is not held open after .NET recovers. Keys are SHA-256 of the token; the raw token is
    never stored. The trade-off: signing out of BONC takes up to ``ttl`` to reach this service.
    """

    MAX_ENTRIES = 2000

    def __init__(self, inner: AdminVerifier, ttl: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.inner, self.ttl, self._clock = inner, ttl, clock
        self._seen: dict[str, tuple[float, dict[str, Any]]] = {}

    async def verify_async(self, token: str) -> dict[str, Any]:
        key = hashlib.sha256(token.encode()).hexdigest()
        hit = self._seen.get(key)
        if hit and hit[0] > self._clock():
            return dict(hit[1])
        who = await self.inner.verify_async(token)  # raises on refusal: nothing is stored
        now = self._clock()
        if len(self._seen) >= self.MAX_ENTRIES:
            self._seen = {k: v for k, v in self._seen.items() if v[0] > now}
            if len(self._seen) >= self.MAX_ENTRIES:
                self._seen.clear()
        self._seen[key] = (now + self.ttl, dict(who))
        return dict(who)


def build_admin_verifier(settings: Settings) -> AdminVerifier | None:
    if not settings.auth_verify_url:
        logger.warning("API sign-in is OFF (LEGAL_AUTH_VERIFY_URL is not set). Do not expose this server publicly.")
        return None
    from bonc_auth import BoncAuth  # only needed when sign-in is on

    verifier: AdminVerifier
    if settings.auth_style == "user-detail":
        verifier = UserDetailAuth(
            settings.auth_verify_url,
            admin_roles=settings.auth_admin_role_list,
            timeout=settings.auth_timeout_s,
            service_headers=settings.auth_service_headers,
        )
    else:
        verifier = BoncAuth(
            settings.auth_verify_url,
            method=settings.auth_verify_method,
            timeout=settings.auth_timeout_s,
            service_headers=settings.auth_service_headers,
        )
    ttl = settings.auth_cache_seconds
    logger.info(
        "API sign-in is on: BONC tokens are verified by the BONC auth service (%s)%s",
        settings.auth_style,
        f", accepted tokens trusted for {ttl:g} s" if ttl > 0 else "",
    )
    return CachedVerifier(verifier, ttl) if ttl > 0 else verifier


def _from_open_demo_page(request: Request, prefix: str) -> bool:
    """True for a call made by one of the served demo pages on this host, when the server allows
    those without sign-in (LEGAL_DEMO_PAGES_OPEN + LEGAL_SERVE_UI). Browsers set Referer (and Origin
    on POST) themselves, so other websites can't claim it; a script can, which is the accepted cost."""
    container = getattr(request.app.state, "container", None)
    settings = getattr(container, "settings", None)
    if not (settings and settings.demo_pages_open and settings.serve_ui):
        return False
    referer = urlsplit(request.headers.get("referer") or "")
    own = request.base_url  # scheme and host as the browser saw them (uvicorn --proxy-headers)
    if (referer.scheme, referer.netloc.lower()) != (own.scheme, own.netloc.lower()):
        return False
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/").lower() != f"{own.scheme}://{own.netloc}".lower():
        return False
    page = referer.path or "/"
    if prefix:  # served under a path of a shared domain: only this app's pages, not the other app's
        if page != prefix and not page.startswith(prefix + "/"):
            return False
        page = page[len(prefix):] or "/"
    return page in DEMO_PAGES


async def require_admin(
    request: Request,
    _: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> dict[str, Any] | None:
    """Router dependency: the verified admin (``adminId``, ``role``, ``sessionId``), or None when off."""
    verifier: AdminVerifier | None = getattr(request.app.state, "admin_verifier", None)
    path, prefix = request.url.path, request.scope.get("root_path", "")
    if prefix and path.startswith(prefix + "/"):  # served under a path prefix (uvicorn --root-path)
        path = path[len(prefix):]
    if verifier is None or path in PUBLIC_API_PATHS or _is_open_resume_path(request, path):
        return None
    if _from_open_demo_page(request, prefix):
        return None
    from bonc_auth.fastapi import FastAPIAdminGuard

    admin = await FastAPIAdminGuard(verifier).require_admin(request)  # type: ignore[arg-type]
    request.state.admin = admin
    return admin
