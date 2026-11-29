"""API sign-in through bonc-auth (every /api route except /api/health needs a verified BONC admin
token) and the API-only mode the server deploy uses (no web pages, Swagger at /docs)."""

import pytest
from fastapi.testclient import TestClient

from app.auth import build_admin_verifier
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
    assert client.post("/api/profile/warmup").status_code == 401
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
        "type": "http", "scheme": "bearer", "description": "BONC admin access token issued by the BONC .NET backend.",
    }
    assert verifier.tokens == []


def test_pages_are_served_by_default(env):  # noqa: F811
    client, _ = env
    assert client.get("/").status_code == 200 and "<html" in client.get("/").text.lower()


def test_verifier_is_built_from_settings():
    verifier = build_admin_verifier(Settings(
        auth_verify_url="https://bonc.example/api/auth/verify-admin",
        auth_service_headers={"X-Api-Key": "k"},
    ))
    assert verifier.verify_url == "https://bonc.example/api/auth/verify-admin"
    assert verifier.service_headers == {"X-Api-Key": "k"}
    with pytest.raises(ValueError):  # bonc-auth refuses plain HTTP to a remote verifier
        build_admin_verifier(Settings(auth_verify_url="http://bonc.example/verify"))
