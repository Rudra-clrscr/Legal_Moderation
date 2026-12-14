"""Readable CORS errors.

A browser hides a CORS failure from the page: its JavaScript only sees ``TypeError: Failed to fetch``.
So the reason is put where people can see it:

* a refused preflight (``OPTIONS``) answers a JSON error with a code, e.g. ``CORS_ORIGIN_NOT_ALLOWED``
  (DevTools > Network > the OPTIONS request > Response);
* a call from an origin that is not allowed is logged on the server once per origin every 10 minutes,
  and its answer carries the header ``X-CORS-Error: <code>``;
* ``GET /api/cors-check`` can be read by a page on ANY origin, so a frontend can ask "why was I blocked?"
  and show or log the answer.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import parse_qs

from app.config import Settings

logger = logging.getLogger(__name__)

CORS_CHECK_PATH = "/api/cors-check"
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
CORS_ALLOW_HEADERS = ["Authorization", "Content-Type"]
# Headers a browser may always send (CORS "safelisted"); Starlette's CORSMiddleware allows them too.
_SAFELISTED_HEADERS = ["Accept", "Accept-Language", "Content-Language", "Content-Type"]
_LOG_EVERY_S = 600.0


def _allowed_header_names() -> list[str]:
    return list(dict.fromkeys(CORS_ALLOW_HEADERS + _SAFELISTED_HEADERS))


def cors_problem(settings: Settings, origin: str, method: str = "GET",
                 request_headers: list[str] | None = None) -> dict[str, Any] | None:
    """Why a browser page at ``origin`` may not make this call, or None when it may."""
    allowed = settings.cors_origin_list
    fix_server = (f"On the API server add {origin} to LEGAL_CORS_ORIGINS (deploy/.env, comma-separated) and "
                  "restart the app. Calls from servers (the .NET backend) never need this.")
    if origin == "null":
        return {
            "code": "CORS_ORIGIN_NOT_ALLOWED",
            "message": "The page has no web address (Origin: null): it was opened from a file or a sandboxed "
                       "frame, and this API only answers browser pages on listed web addresses.",
            "how_to_fix": "Serve the page from a web address (e.g. http://localhost:5173) that is in LEGAL_CORS_ORIGINS.",
        }
    if not allowed:
        return {
            "code": "CORS_NOT_CONFIGURED",
            "message": f"This API does not accept calls from browser pages on other sites (no LEGAL_CORS_ORIGINS set), "
                       f"so the browser blocked the page at {origin}.",
            "how_to_fix": fix_server,
        }
    if origin not in allowed:
        return {
            "code": "CORS_ORIGIN_NOT_ALLOWED",
            "message": f"This API does not accept calls from browser pages at {origin}, so the browser blocked the call.",
            "how_to_fix": fix_server + " The address must match exactly: https vs http, www vs no www, and the port count.",
        }
    if method.upper() not in CORS_ALLOW_METHODS:
        return {
            "code": "CORS_METHOD_NOT_ALLOWED",
            "message": f"Browser pages may not send {method.upper()} requests to this API.",
            "how_to_fix": f"Use one of: {', '.join(CORS_ALLOW_METHODS)}.",
        }
    ok_headers = {h.lower() for h in _allowed_header_names()}
    bad = [h for h in (request_headers or []) if h and h.lower() not in ok_headers]
    if bad:
        return {
            "code": "CORS_HEADER_NOT_ALLOWED",
            "message": f"The page tried to send the header(s) {', '.join(bad)}, which this API does not accept from "
                       "browsers, so the browser blocked the call.",
            "how_to_fix": f"Frontend: stop sending {', '.join(bad)}. Allowed headers: {', '.join(_allowed_header_names())}.",
            "headers": bad,
        }
    return None


def _ip(scope) -> str:
    client = scope.get("client")
    return client[0] if client else "?"


def _split_headers(value: str) -> list[str]:
    return [h.strip() for h in value.split(",") if h.strip()]


class CorsDiagnostics:
    """ASGI middleware, outside Starlette's CORSMiddleware: explains CORS refusals (see module doc)."""

    def __init__(self, app, settings: Settings):
        self.app = app
        self.settings = settings
        self._last_logged: dict[tuple[str, str], float] = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        method = scope["method"]
        path = scope["path"]
        root = scope.get("root_path", "")
        app_path = path[len(root):] if root and path.startswith(root) else path
        origin = headers.get("origin")

        if app_path == CORS_CHECK_PATH and method in ("GET", "OPTIONS"):
            await self._cors_check(scope, send, origin, headers)
            return
        if not origin or self._same_origin(scope, origin, headers):
            await self.app(scope, receive, send)
            return

        if method == "OPTIONS" and "access-control-request-method" in headers:  # preflight
            problem = cors_problem(self.settings, origin, headers["access-control-request-method"],
                                   _split_headers(headers.get("access-control-request-headers", "")))
            if problem is None:
                await self.app(scope, receive, send)
                return
            self._log(problem, origin, _ip(scope), f"{headers['access-control-request-method']} {path}",
                      "preflight refused, the browser did not send the call")
            details = {k: v for k, v in problem.items() if k not in ("code", "message")}
            await _send_json(send, 400, {"error": {"code": problem["code"], "message": problem["message"],
                                                   "details": {"origin": origin, **details}}})
            return

        problem = cors_problem(self.settings, origin)  # a plain (non-preflight) call: only the origin counts
        if problem is None:
            await self.app(scope, receive, send)
            return
        self._log(problem, origin, _ip(scope), f"{method} {path}",
                  "the call ran, but the browser hides the answer from the page")
        code = problem["code"].encode()

        async def send_with_code(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), (b"x-cors-error", code)]}
            await send(message)

        await self.app(scope, receive, send_with_code)

    @staticmethod
    def _same_origin(scope, origin: str, headers: dict[str, str]) -> bool:
        if headers.get("sec-fetch-site") == "same-origin":
            return True
        host = headers.get("host", "")
        return bool(host) and origin.rstrip("/") == f"{scope.get('scheme', 'http')}://{host}"

    def _log(self, problem: dict[str, Any], origin: str, ip: str, call: str, effect: str) -> None:
        key = (origin, problem["code"])
        now = time.monotonic()
        if now - self._last_logged.get(key, -_LOG_EVERY_S) < _LOG_EVERY_S:
            return
        self._last_logged[key] = now
        logger.warning("CORS %s origin=%s ip=%s %s (%s): %s Fix: %s (allowed origins: %s; repeats from this origin "
                       "are not logged for 10 min)", problem["code"], origin, ip, call, effect, problem["message"],
                       problem["how_to_fix"], ", ".join(self.settings.cors_origin_list) or "none")

    async def _cors_check(self, scope, send, origin: str | None, headers: dict[str, str]) -> None:
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        method = (query.get("method") or ["GET"])[0]
        wanted = _split_headers(",".join(query.get("headers", [])))
        body: dict[str, Any] = {"origin": origin}
        if not origin:
            body.update(allowed=True, code="NO_ORIGIN",
                        message="No Origin header, so this is not a browser call and CORS does not apply. To test a "
                                "page, run fetch('<api>/api/cors-check') in that page's browser console, or send "
                                "the header Origin: https://your-site.")
        elif self._same_origin(scope, origin, headers):
            body.update(allowed=True, code="CORS_OK", message="Same site as the API: CORS does not apply.")
        else:
            problem = cors_problem(self.settings, origin, method, wanted)
            if problem is None:
                body.update(allowed=True, code="CORS_OK",
                            message=f"Browser pages at {origin} may call this API with {method.upper()}"
                                    + (f" and the headers {', '.join(wanted)}." if wanted else "."))
            else:
                body.update(allowed=False, **problem)
        body.update(allowed_methods=CORS_ALLOW_METHODS, allowed_headers=_allowed_header_names())
        extra = [(b"access-control-allow-origin", b"*")]
        if scope["method"] == "OPTIONS":  # anyone may ask
            extra += [(b"access-control-allow-methods", b"GET, OPTIONS"),
                      (b"access-control-allow-headers", headers.get("access-control-request-headers", "").encode("latin-1"))]
        await _send_json(send, 200, body, extra)


async def _send_json(send, status: int, body: dict[str, Any], extra: list[tuple[bytes, bytes]] | None = None) -> None:
    data = json.dumps(body, ensure_ascii=False).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
                            (b"cache-control", b"no-store"), *(extra or [])]})
    await send({"type": "http.response.body", "body": data})
