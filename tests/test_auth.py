import os
import unittest
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from app.auth import AuthenticationMiddleware
from app.main import app


AUTH = {
    "WEB_AUTH_USERNAME": "test-user",
    "WEB_AUTH_PASSWORD": "test-password",
    "WEB_SESSION_SECRET": "s" * 32,
    "WEB_COOKIE_SECURE": "false",
}


class AuthenticationTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_configuration_fails_closed(self):
        with patch.dict(os.environ, {"WEB_AUTH_USERNAME": "", "WEB_AUTH_PASSWORD": "", "WEB_SESSION_SECRET": ""}):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                self.assertEqual((await client.get("/")).status_code, 503)
                self.assertEqual((await client.get("/api/status")).status_code, 503)
                self.assertEqual((await client.get("/login")).status_code, 503)

    async def test_login_protects_pages_static_and_api_and_blocks_cross_origin(self):
        with patch.dict(os.environ, AUTH):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                self.assertEqual((await client.get("/")).headers["location"], "/login")
                self.assertEqual((await client.get("/static/app.js")).status_code, 303)
                self.assertEqual((await client.get("/api/config")).status_code, 401)
                self.assertEqual((await client.get("/openapi.json")).status_code, 303)
                self.assertEqual((await client.get("/login")).status_code, 200)
                wrong = await client.post("/login", data={"username": "test-user", "password": "wrong"},
                                          headers={"Origin": "http://test"})
                self.assertEqual(wrong.status_code, 401)
                blocked = await client.post("/login", data={"username": "test-user", "password": "test-password"},
                                            headers={"Origin": "http://attacker"})
                self.assertEqual(blocked.status_code, 403)
                login = await client.post("/login", data={"username": "test-user", "password": "test-password"},
                                          headers={"Origin": "http://test"})
                self.assertEqual(login.status_code, 303)
                self.assertIn("HttpOnly", login.headers["set-cookie"])
                self.assertIn("SameSite=strict", login.headers["set-cookie"])
                self.assertEqual((await client.get("/api/config")).status_code, 200)
                self.assertEqual((await client.post("/api/automatic", json={"enabled": True},
                                                     headers={"Origin": "http://attacker"})).status_code, 403)
                with patch.dict(os.environ, {"WEB_AUTH_PASSWORD": "changed-password"}):
                    self.assertEqual((await client.get("/api/config")).status_code, 401)
                logout = await client.post("/logout", headers={"Origin": "http://test"})
                self.assertEqual(logout.status_code, 303)
                self.assertEqual((await client.get("/api/config")).status_code, 401)

    async def test_secure_cookie_by_default_and_rejects_tampering(self):
        with patch.dict(os.environ, {**AUTH, "WEB_COOKIE_SECURE": "true"}):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
                login = await client.post("/login", data={"username": "test-user", "password": "test-password"},
                                          headers={"Origin": "https://test"})
                self.assertIn("Secure", login.headers["set-cookie"])
                self.assertEqual((await client.get("/api/config")).status_code, 200)
                client.cookies.set("macro_session", "tampered", domain="test.local", path="/")
                self.assertEqual((await client.get("/api/config")).status_code, 401)

    async def test_failed_attempts_are_rate_limited(self):
        limited_app = FastAPI()
        limited_app.add_middleware(AuthenticationMiddleware)
        with patch.dict(os.environ, AUTH):
            async with AsyncClient(transport=ASGITransport(app=limited_app), base_url="http://test") as client:
                for _ in range(5):
                    response = await client.post("/login", data={"username": "x", "password": "x"},
                                                 headers={"Origin": "http://test"})
                    self.assertEqual(response.status_code, 401)
                response = await client.post("/login", data={"username": "test-user", "password": "test-password"},
                                             headers={"Origin": "http://test"})
                self.assertEqual(response.status_code, 429)
