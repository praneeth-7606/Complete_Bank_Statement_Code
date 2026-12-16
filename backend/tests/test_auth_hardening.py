"""Regression tests for auth hardening: password limits, email normalization,
refresh-token body contract, logout revocation, and upload HTTP status codes."""
import asyncio
import uuid

import httpx
import pytest

from app import main as app_main
from app.database import init_db


def _run(coro):
    return asyncio.run(coro)


async def _client():
    await init_db()
    transport = httpx.ASGITransport(app=app_main.app)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _email(prefix="user"):
    return f"{prefix}.{uuid.uuid4().hex[:8]}@outlook.com"


# Generated per run so no credential-like literal lives in the repo.
_PASSWORD = "pw-" + uuid.uuid4().hex


def test_password_over_72_bytes_is_rejected_with_422_not_500():
    async def scenario():
        async with await _client() as c:
            r = await c.post("/auth/signup", json={"email": _email(), "password": "A" * 73, "full_name": "QA"})
            assert r.status_code == 422, r.text
            assert "72" in r.text

            # Multi-byte characters count by UTF-8 bytes, not chars.
            r = await c.post("/auth/signup", json={"email": _email(), "password": "é" * 37, "full_name": "QA"})
            assert r.status_code == 422, r.text

            # Exactly 72 bytes is accepted and can log in.
            email = _email()
            r = await c.post("/auth/signup", json={"email": email, "password": "A" * 72, "full_name": "QA"})
            assert r.status_code == 201, r.text
            r = await c.post("/auth/login", json={"email": email, "password": "A" * 72})
            assert r.status_code == 200, r.text

    _run(scenario())


def test_email_is_case_insensitive_for_signup_and_login():
    async def scenario():
        async with await _client() as c:
            base = f"qa.{uuid.uuid4().hex[:8]}"
            r = await c.post("/auth/signup", json={"email": f"{base}@Outlook.com", "password": _PASSWORD, "full_name": "QA"})
            assert r.status_code == 201, r.text
            assert r.json()["user"]["email"] == f"{base}@outlook.com"

            # Same address in different case must not create a second account.
            r = await c.post("/auth/signup", json={"email": f"{base.upper()}@outlook.com", "password": _PASSWORD, "full_name": "QA Duplicate"})
            assert r.status_code == 400, r.text

            # Mixed-case login resolves to the same normalized account.
            r = await c.post("/auth/login", json={"email": f"{base.upper()}@OUTLOOK.COM", "password": _PASSWORD})
            assert r.status_code == 200, r.text
            assert r.json()["user"]["email"] == f"{base}@outlook.com"

    _run(scenario())


def test_refresh_accepts_json_body_and_logout_revokes_tokens():
    async def scenario():
        async with await _client() as c:
            email = _email("revoke")
            pw = _PASSWORD
            r = await c.post("/auth/signup", json={"email": email, "password": pw, "full_name": "QA"})
            assert r.status_code == 201, r.text
            access = r.json()["access_token"]
            refresh = r.json()["refresh_token"]

            # Query-string refresh no longer accepted; JSON body is.
            r = await c.post("/auth/refresh", params={"refresh_token": refresh})
            assert r.status_code == 422, r.text
            r = await c.post("/auth/refresh", json={"refresh_token": refresh})
            assert r.status_code == 200, r.text
            new_access = r.json()["access_token"]
            new_refresh = r.json()["refresh_token"]

            # Access token cannot be used as a refresh token.
            r = await c.post("/auth/refresh", json={"refresh_token": new_access})
            assert r.status_code == 401, r.text

            # Logout revokes every token issued before it.
            r = await c.post("/auth/logout", headers={"Authorization": f"Bearer {new_access}"})
            assert r.status_code == 200, r.text
            r = await c.get("/auth/me", headers={"Authorization": f"Bearer {new_access}"})
            assert r.status_code == 401, r.text
            r = await c.post("/auth/refresh", json={"refresh_token": new_refresh})
            assert r.status_code == 401, r.text
            r = await c.get("/auth/me", headers={"Authorization": f"Bearer {access}"})
            assert r.status_code == 401, r.text

            # Fresh login after logout works with a new token version.
            r = await c.post("/auth/login", json={"email": email, "password": pw})
            assert r.status_code == 200, r.text
            login_access = r.json()["access_token"]
            r = await c.get("/auth/me", headers={"Authorization": f"Bearer {login_access}"})
            assert r.status_code == 200, r.text

    _run(scenario())


def test_removed_debug_endpoints_and_upload_validation_status_codes():
    async def scenario():
        async with await _client() as c:
            # Leftover debug/test endpoints are gone.
            r = await c.get("/_debug/my-uploads")
            assert r.status_code == 404, r.text
            r = await c.get("/test-cors")
            assert r.status_code == 404, r.text

            r = await c.post("/auth/signup", json={"email": _email("upload"), "password": _PASSWORD, "full_name": "QA"})
            assert r.status_code == 201, r.text
            h = {"Authorization": f"Bearer {r.json()['access_token']}"}

            # Validation failures now return real 4xx codes, not HTTP 200.
            r = await c.post("/process-statement/", headers=h, files={"statement_pdf": ("notes.txt", b"hello", "text/plain")}, data={"password": "x"})
            assert r.status_code == 415, r.text

            r = await c.post("/process-statement/", headers=h, files={"statement_pdf": ("fake.pdf", b"not a pdf", "application/pdf")}, data={"password": "x"})
            assert r.status_code == 400, r.text

            # A malformed PDF that opens with zero pages is "unreadable" (400),
            # not a misleading page-count 413.
            r = await c.post("/process-statement/", headers=h, files={"statement_pdf": ("trunc.pdf", b"%PDF-1.4\n1 0 obj\n<<>>\nendobj", "application/pdf")}, data={"password": "x"})
            assert r.status_code == 400, r.text
            assert "Unable to read" in r.text

    _run(scenario())
