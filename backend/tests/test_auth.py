"""API sign-in through bonc-auth (every /api route except /api/health needs a verified BONC admin
token) and the API-only mode the server deploy uses (no web pages, Swagger at /docs)."""

import pytest
from fastapi.testclient import TestClient

import asyncio
import base64
import json

import httpx

from app.auth import CachedVerifier, UserDetailAuth, build_admin_verifier
from app.config import Settings
from app.main import create_app
from bonc_auth import AuthServiceUnavailable, Forbidden, InvalidToken
from tests.test_api import env  # noqa: F401  (fixture)


class FakeVerifier:
    """Stands in for the BONC .NET verify endpoint."""

    def __init__(self):
        self.tokens = []

    async def verify_async(self, token):
        self.tokens.append(token)
        if token == "admin-token":
            return {"adminId": "admin-1", "role": "Admin", "sessionId": "s1"}
        if token == "user-token":
            raise Forbidden()
        if token == "verifier-down":
            raise AuthServiceUnavailable()
        raise InvalidToken()


@pytest.fixture
def server_env(env):  # noqa: F811
    """The app as deployed: sign-in on, web pages off."""
    _, container = env
    container.settings.serve_ui = False
    verifier = FakeVerifier()
    with TestClient(create_app(container=container, admin_verifier=verifier)) as client:
        yield client, verifier


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def test_sign_in_is_off_without_a_verify_url(env):  # noqa: F811
    client, _ = env
    assert Settings().auth_verify_url is None
    assert build_admin_verifier(Settings()) is None
    assert client.get("/api/documents").status_code == 200


def test_api_needs_a_verified_admin_token(server_env):
    client, verifier = server_env
    assert client.get("/api/documents").status_code == 401
    assert client.get("/api/documents", headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.get("/api/documents", headers=bearer("expired")).status_code == 401
    assert client.get("/api/documents", headers=bearer("user-token")).status_code == 403
    assert client.get("/api/documents", headers=bearer("verifier-down")).status_code == 503  # fails closed
    assert client.post("/api/profile/extract-resume").status_code == 401
    assert client.get("/api/admin/sql-schemas").status_code == 401
    assert client.get("/api/documents", headers=bearer("admin-token")).status_code == 200
    assert "admin-token" in verifier.tokens


def test_server_serves_only_the_api_and_swagger(server_env):
    client, verifier = server_env
    assert client.get("/api/health").status_code == 200
    assert client.get("/docs").status_code == 200
    root = client.get("/", follow_redirects=False)
    assert root.status_code in (302, 307) and root.headers["location"] == "/docs"
    for page in ("/index.html", "/demo.html", "/profile.html"):
        assert client.get(page).status_code == 404
    # Swagger's "Authorize" button sends the BONC token as a Bearer header.
    schema = client.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["BONC admin token"] == {
        "type": "http", "scheme": "bearer", "description": "BONC admin access token (the AuthToken from the BONC .NET sign-in).",
    }
    assert verifier.tokens == []


def test_pages_are_served_by_default(env):  # noqa: F811
    client, _ = env
    assert client.get("/").status_code == 200 and "<html" in client.get("/").text.lower()


def test_verifier_is_built_from_settings():
    verifier = build_admin_verifier(Settings(
        auth_verify_url="https://bonc.example/api/auth/verify-admin",
        auth_service_headers={"X-Api-Key": "k"},
        auth_cache_seconds=0,
    ))
    assert verifier.verify_url == "https://bonc.example/api/auth/verify-admin"
    assert verifier.service_headers == {"X-Api-Key": "k"}
    with pytest.raises(ValueError):  # bonc-auth refuses plain HTTP to a remote verifier
        build_admin_verifier(Settings(auth_verify_url="http://bonc.example/verify"))


# --- user-detail style: .NET's existing getUserDetail, roles checked here -------------------------

USER_DETAIL_URL = "https://bonc.example/api/userService/getUserDetail"


def jwt(claims):
    """An unsigned JWT-shaped token (.NET checks signatures; this service only reads the claims)."""
    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'HS256'})}.{part(claims)}.sig"


def fake_dotnet(records, status=200, calls=None):
    """getUserDetail as .NET answers it: {Success, Data} for the userRowId asked about."""
    def handler(request: httpx.Request):
        if calls is not None:
            calls.append(request)
        if status != 200:
            return httpx.Response(status)
        rid = request.url.params["userRowId"]
        return httpx.Response(200, json={"Success": True, "Message": "", "Data": records.get(rid, {"UserRowId": rid})})
    return httpx.MockTransport(handler)


def user_detail(records, status=200, calls=None):
    return UserDetailAuth(USER_DETAIL_URL, admin_roles=["Admin", "SuperAdmin"],
                          transport=fake_dotnet(records, status, calls))


def verify(verifier, token):
    return asyncio.run(verifier.verify_async(token))


def test_user_detail_lets_in_an_active_admin():
    calls = []
    v = user_detail({"u-1": {"UserRowId": "U-1", "IsActive": True, "UserRoles": "Basic, superadmin"}}, calls=calls)
    token = jwt({"UserRowId": "u-1"})
    assert verify(v, token) == {"adminId": "U-1", "role": "SuperAdmin", "sessionId": None}
    req = calls[0]
    assert req.url.params["userRowId"] == "u-1"
    assert req.headers["Authorization"] == f"Bearer {token}"


def test_user_detail_refusals_fail_closed():
    records = {
        "basic": {"UserRowId": "basic", "IsActive": True, "UserRoles": "Basic"},
        "off": {"UserRowId": "off", "IsActive": False, "UserRoles": "Admin"},
        "other": {"UserRowId": "someone-else", "UserRoles": "Admin"},
    }
    v = user_detail(records)
    with pytest.raises(Forbidden):
        verify(v, jwt({"UserRowId": "basic"}))           # signed in, not an admin -> 403
    with pytest.raises(InvalidToken):
        verify(v, jwt({"UserRowId": "off"}))             # deactivated -> 401
    with pytest.raises(AuthServiceUnavailable):
        verify(v, jwt({"UserRowId": "other"}))           # record for a different user -> 503
    for token in ("not-a-jwt", jwt({"sub": "x"})):
        with pytest.raises(InvalidToken):                # no UserRowId claim -> 401, .NET not asked
            verify(v, token)
    with pytest.raises(InvalidToken):
        verify(user_detail({}, status=401), jwt({"UserRowId": "x"}))
    with pytest.raises(AuthServiceUnavailable):
        verify(user_detail({}, status=500), jwt({"UserRowId": "x"}))

    def success_false(_):
        return httpx.Response(200, json={"Success": False, "Message": "nope", "Data": None})
    v2 = UserDetailAuth(USER_DETAIL_URL, admin_roles=["Admin"], transport=httpx.MockTransport(success_false))
    with pytest.raises(AuthServiceUnavailable):
        verify(v2, jwt({"UserRowId": "x"}))


def test_cache_keeps_only_acceptances():
    calls = []
    now = [0.0]
    records = {"a": {"UserRowId": "a", "UserRoles": "Admin"}, "b": {"UserRowId": "b", "UserRoles": "Basic"}}
    v = CachedVerifier(user_detail(records, calls=calls), ttl=60, clock=lambda: now[0])
    admin, basic = jwt({"UserRowId": "a"}), jwt({"UserRowId": "b"})
    verify(v, admin); verify(v, admin)
    assert len(calls) == 1
    for _ in range(2):
        with pytest.raises(Forbidden):
            verify(v, basic)
    assert len(calls) == 3                      # refusals are asked again every time
    now[0] = 61
    verify(v, admin)
    assert len(calls) == 4                      # expired -> asked again


def test_user_detail_style_from_settings():
    v = build_admin_verifier(Settings(auth_verify_url=USER_DETAIL_URL, auth_style="User-Detail",
                                      auth_admin_roles="Admin, SuperAdmin"))
    assert isinstance(v, CachedVerifier) and v.ttl == 60
    assert isinstance(v.inner, UserDetailAuth) and set(v.inner.admin_roles.values()) == {"Admin", "SuperAdmin"}
    with pytest.raises(ValueError):
        build_admin_verifier(Settings(auth_verify_url=USER_DETAIL_URL, auth_style="user-detail", auth_admin_roles=" , "))


# --- CORS for the BONC admin frontend ------------------------------------------------------------

def test_cors_origins_are_exact():
    s = Settings(cors_origins="https://admin.example.com/, https://stage.example.com,http://localhost:5173")
    assert s.cors_origin_list == ["https://admin.example.com", "https://stage.example.com", "http://localhost:5173"]
    assert Settings().cors_origin_list == []
    for bad in ("*", "https://*.example.com", "admin.example.com", "https://admin.example.com/login"):
        with pytest.raises(ValueError):
            Settings(cors_origins=bad)


def test_cors_lets_listed_frontends_call_the_api(env):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    container.settings.cors_origins = "https://admin.example.com"
    verifier = FakeVerifier()
    with TestClient(create_app(container=container, admin_verifier=verifier)) as client:
        pre = client.options("/api/documents", headers={
            "Origin": "https://admin.example.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        })
        assert pre.status_code == 200                                     # preflight needs no token
        assert pre.headers["access-control-allow-origin"] == "https://admin.example.com"
        assert "authorization" in pre.headers["access-control-allow-headers"].lower()
        assert "access-control-allow-credentials" not in pre.headers
        ok = client.get("/api/documents", headers={**bearer("admin-token"), "Origin": "https://admin.example.com"})
        assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://admin.example.com"
        other = client.get("/api/documents", headers={**bearer("admin-token"), "Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in other.headers
        assert client.get("/api/documents", headers={"Origin": "https://admin.example.com"}).status_code == 401


def _preflight(client, origin, method="POST", headers="authorization"):
    return client.options("/api/profile/resume-jobs", headers={
        "Origin": origin, "Access-Control-Request-Method": method, "Access-Control-Request-Headers": headers})


def test_cors_refusals_say_why(env, caplog):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    container.settings.cors_origins = "https://admin.example.com"
    with TestClient(create_app(container=container, admin_verifier=FakeVerifier())) as client:
        # an origin that is not listed: JSON error with a code, not a bare "Disallowed CORS origin"
        with caplog.at_level("WARNING", logger="app.cors"):
            r = _preflight(client, "https://www.example.com")
            _preflight(client, "https://www.example.com")              # same origin again: logged once
        assert r.status_code == 400 and "access-control-allow-origin" not in r.headers
        err = r.json()["error"]
        assert err["code"] == "CORS_ORIGIN_NOT_ALLOWED" and "https://www.example.com" in err["message"]
        assert err["details"]["origin"] == "https://www.example.com"
        assert "LEGAL_CORS_ORIGINS" in err["details"]["how_to_fix"]
        logged = [m for m in caplog.messages if "CORS_ORIGIN_NOT_ALLOWED" in m]
        assert len(logged) == 1 and "origin=https://www.example.com" in logged[0] and "preflight" in logged[0]

        # a listed origin sending a header the API does not take
        r = _preflight(client, "https://admin.example.com", headers="authorization, x-client-version")
        assert r.status_code == 400 and r.json()["error"]["code"] == "CORS_HEADER_NOT_ALLOWED"
        assert r.json()["error"]["details"]["headers"] == ["x-client-version"]
        assert _preflight(client, "https://admin.example.com", method="TRACE").json()["error"]["code"] == "CORS_METHOD_NOT_ALLOWED"
        assert _preflight(client, "null").json()["error"]["code"] == "CORS_ORIGIN_NOT_ALLOWED"
        ok = _preflight(client, "https://admin.example.com", headers="authorization, content-type, accept")
        assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://admin.example.com"

        # a plain call (no preflight) from an unlisted origin still runs, but is marked and logged
        with caplog.at_level("WARNING", logger="app.cors"):
            r = client.get("/api/health", headers={"Origin": "https://other.example.com"})
        assert r.status_code == 200 and r.headers["x-cors-error"] == "CORS_ORIGIN_NOT_ALLOWED"
        assert "access-control-allow-origin" not in r.headers
        assert any("origin=https://other.example.com" in m and "hides the answer" in m for m in caplog.messages)
        # the same site, servers (no Origin) and listed origins are not marked
        assert "x-cors-error" not in client.get("/api/health", headers={"Origin": "http://testserver"}).headers
        assert "x-cors-error" not in client.get("/api/health").headers
        assert "x-cors-error" not in client.get("/api/health", headers={"Origin": "https://admin.example.com"}).headers


def test_cors_check_answers_any_page(env):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    container.settings.cors_origins = "https://admin.example.com"
    with TestClient(create_app(container=container, admin_verifier=FakeVerifier())) as client:
        r = client.get("/api/cors-check", headers={"Origin": "https://www.example.com"})   # no token needed
        assert r.status_code == 200 and r.headers["access-control-allow-origin"] == "*"   # readable by the page
        body = r.json()
        assert body["allowed"] is False and body["code"] == "CORS_ORIGIN_NOT_ALLOWED"
        assert body["origin"] == "https://www.example.com" and "LEGAL_CORS_ORIGINS" in body["how_to_fix"]
        good = client.get("/api/cors-check?method=POST&headers=authorization", headers={"Origin": "https://admin.example.com"}).json()
        assert good["allowed"] is True and good["code"] == "CORS_OK"
        bad = client.get("/api/cors-check?headers=x-trace-id", headers={"Origin": "https://admin.example.com"}).json()
        assert bad["allowed"] is False and bad["code"] == "CORS_HEADER_NOT_ALLOWED"
        assert client.get("/api/cors-check").json()["code"] == "NO_ORIGIN"
        pre = client.options("/api/cors-check", headers={"Origin": "https://www.example.com", "Access-Control-Request-Method": "GET"})
        assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "*"


def test_cors_not_configured_says_so(env):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    container.settings.cors_origins = ""
    with TestClient(create_app(container=container, admin_verifier=FakeVerifier())) as client:
        r = _preflight(client, "https://www.example.com")
        assert r.status_code == 400 and r.json()["error"]["code"] == "CORS_NOT_CONFIGURED"
        assert client.get("/api/cors-check", headers={"Origin": "https://www.example.com"}).json()["code"] == "CORS_NOT_CONFIGURED"


# --- Served under a path of a shared domain (deploy URL_PREFIX -> uvicorn --root-path), e.g. /svm ---

def test_api_under_a_path_prefix(env):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    verifier = FakeVerifier()
    app = create_app(container=container, admin_verifier=verifier)

    async def uvicorn_root_path(scope, receive, send):
        """What `uvicorn --root-path /svm` does to each request nginx forwards (prefix stripped)."""
        if scope["type"] == "http":
            scope = {**scope, "root_path": "/svm", "path": "/svm" + scope["path"],
                     "raw_path": b"/svm" + scope.get("raw_path", scope["path"].encode())}
        await app(scope, receive, send)

    with TestClient(uvicorn_root_path) as client:
        assert client.get("/api/health").status_code == 200                       # still public
        assert client.get("/api/cors-check").json()["code"] == "NO_ORIGIN"     # /svm/api/cors-check
        assert client.get("/api/documents").status_code == 401
        assert client.get("/api/documents", headers=bearer("admin-token")).status_code == 200
        docs = client.get("/docs")
        assert docs.status_code == 200 and "/svm/openapi.json" in docs.text
        assert client.get("/openapi.json").json()["servers"] == [{"url": "/svm"}]   # "Try it out" -> /svm/api/...
        assert client.get("/", follow_redirects=False).headers["location"] == "/svm/docs"
    assert verifier.tokens == ["admin-token"]


def _demo_client(env, *, open_pages=True, serve_ui=True, root_path=""):  # noqa: F811
    _, container = env
    container.settings.serve_ui = serve_ui
    container.settings.demo_pages_open = open_pages
    return TestClient(create_app(container=container, admin_verifier=FakeVerifier()), root_path=root_path)


def test_demo_pages_can_skip_sign_in_when_allowed(env):  # noqa: F811
    with _demo_client(env) as client:
        page = {"Referer": "http://testserver/profile.html"}
        assert client.get("/api/profile/fields", headers=page).status_code == 200
        assert client.get("/api/admin/sql-schemas", headers={**page, "Origin": "http://testserver"}).status_code == 200
        assert client.get("/api/documents", headers={"Referer": "http://testserver/"}).status_code == 200
        # Not from a demo page: still needs a token.
        assert client.get("/api/profile/fields").status_code == 401                                   # no Referer
        assert client.get("/api/profile/fields", headers={"Referer": "http://testserver/docs"}).status_code == 401  # Swagger
        assert client.get("/api/profile/fields", headers={"Referer": "https://evil.example/profile.html"}).status_code == 401
        assert client.get("/api/profile/fields", headers={**page, "Origin": "https://evil.example"}).status_code == 401
        assert client.get("/api/profile/fields", headers=bearer("admin-token")).status_code == 200    # tokens still work


def test_demo_pages_under_a_prefix_only_count_for_this_app(env):  # noqa: F811
    with _demo_client(env, root_path="/svm") as client:
        assert client.get("/svm/api/profile/fields", headers={"Referer": "http://testserver/svm/profile.html"}).status_code == 200
        # Another app on the same domain (e.g. the moderation API's own pages) doesn't qualify.
        assert client.get("/svm/api/profile/fields", headers={"Referer": "http://testserver/profile.html"}).status_code == 401
        assert client.get("/svm/api/profile/fields", headers={"Referer": "http://testserver/svm/docs"}).status_code == 401


def test_demo_pages_need_sign_in_by_default_and_without_pages(env):  # noqa: F811
    page = {"Referer": "http://testserver/profile.html"}
    with _demo_client(env, open_pages=False) as client:
        assert client.get("/api/profile/fields", headers=page).status_code == 401
    with _demo_client(env, serve_ui=False) as client:  # pages dropped from the server: access closes too
        assert client.get("/api/profile/fields", headers=page).status_code == 401
    assert Settings().demo_pages_open is False


@pytest.mark.parametrize("open_endpoints", [True, False])
def test_resume_endpoints_are_open_while_the_setting_is_on(env, open_endpoints):  # noqa: F811
    _, container = env
    container.settings.serve_ui = False
    container.settings.resume_endpoints_open = open_endpoints
    with TestClient(create_app(container=container, admin_verifier=FakeVerifier())) as client:
        job = client.get("/api/profile/resume-jobs/" + "0" * 32)
        prod_job = client.get("/api/prod/profile/resume-jobs/" + "0" * 32)
        batch = client.get("/api/profile/stored-resumes/batches/" + "0" * 32)
        stored = client.post("/api/profile/stored-resumes/process", json={})
        if open_endpoints:  # reached the endpoints: unknown ids, no database configured
            assert job.status_code == prod_job.status_code == batch.status_code == 404 and stored.status_code == 503
        else:
            assert job.status_code == prod_job.status_code == batch.status_code == stored.status_code == 401
        assert client.get("/api/prod/profile/stored-resumes/batches/" + "0" * 32).status_code in {401, 404}  # no prod batches
        # Everything else still needs a token.
        assert client.get("/api/documents").status_code == 401
        assert client.post("/api/profile/extract-resume").status_code == 401


def test_disabled_stored_resumes_are_404_even_with_sign_in(env):  # noqa: F811
    _, container = env
    container.settings.stored_resumes_enabled = False
    with TestClient(create_app(container=container, admin_verifier=FakeVerifier())) as client:
        assert client.post("/api/profile/stored-resumes/process", json={}).status_code == 404
        assert client.get("/api/profile/stored-resumes/batches/" + "0" * 32).status_code == 404
        assert client.delete("/api/profile/stored-resumes/batches/" + "0" * 32).status_code == 404
