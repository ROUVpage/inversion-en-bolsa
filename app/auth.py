from __future__ import annotations

import hmac
import os
import threading
import time
from urllib.parse import parse_qs, urlsplit

from itsdangerous import BadSignature, URLSafeTimedSerializer
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

SESSION_MAX_AGE = 8 * 60 * 60
COOKIE_NAME = "macro_session"
LOGIN_PAGE = """<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Iniciar sesión · Macro Desk</title>
<style>body{font-family:system-ui;background:#101513;color:#edf4ee;display:grid;place-items:center;min-height:100vh;margin:0}
main{width:min(360px,calc(100vw - 64px));background:#171e1b;border:1px solid #344139;border-radius:8px;padding:32px}
h1{font-size:24px}label{display:block;margin:20px 0 6px}input,button{box-sizing:border-box;width:100%;padding:12px;border-radius:5px;font:inherit}
input{background:#101513;color:white;border:1px solid #526356}button{margin-top:24px;background:#a6e2bd;color:#101513;border:0;cursor:pointer}
.error{color:#ffa5a5}</style></head><body><main><h1>Macro Desk</h1><p>Inicia sesión para continuar.</p>
{error}<form method="post" action="/login"><label for="username">Usuario</label>
<input id="username" name="username" autocomplete="username" required autofocus>
<label for="password">Contraseña</label><input id="password" name="password" type="password" autocomplete="current-password" required>
<button type="submit">Entrar</button></form></main></body></html>"""


def _settings() -> tuple[str, str, str] | None:
    username = os.getenv("WEB_AUTH_USERNAME", "")
    password = os.getenv("WEB_AUTH_PASSWORD", "")
    secret = os.getenv("WEB_SESSION_SECRET", "")
    if not username or not password or len(secret) < 32:
        return None
    return username, password, secret


def _secure_cookie() -> bool:
    return os.getenv("WEB_COOKIE_SECURE", "true").strip().lower() != "false"


def _same_origin(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    try:
        parsed = urlsplit(origin)
        expected_scheme = "https" if _secure_cookie() else "http"
        return (
            parsed.scheme == expected_scheme
            and bool(parsed.netloc)
            and parsed.netloc.lower() == request.headers.get("host", "").lower()
            and parsed.path == ""
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


class AuthenticationMiddleware(BaseHTTPMiddleware):
    def __init__(self, app):
        super().__init__(app)
        self.failures: list[float] = []
        self.lock = threading.Lock()

    def _reserve_attempt(self) -> bool:
        with self.lock:
            now = time.monotonic()
            self.failures = [failure for failure in self.failures if now - failure < 300]
            if len(self.failures) >= 5:
                return False
            self.failures.append(now)
            return True

    async def dispatch(self, request: Request, call_next):
        settings = _settings()
        if settings is None:
            return Response(
                "Acceso no configurado: define WEB_AUTH_USERNAME, WEB_AUTH_PASSWORD y WEB_SESSION_SECRET (mínimo 32 caracteres).",
                status_code=503, headers={"Cache-Control": "no-store"},
            )
        username, password, secret = settings
        signer = URLSafeTimedSerializer(secret + "\0" + password, salt="macro-dashboard-session")
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"} and not _same_origin(request):
            return Response("Origen no permitido.", status_code=403)
        if path == "/login" and request.method == "GET":
            return HTMLResponse(LOGIN_PAGE.replace("{error}", ""), headers={"Cache-Control": "no-store"})
        if path == "/login" and request.method == "POST":
            if not self._reserve_attempt():
                return Response("Demasiados intentos. Espera cinco minutos.", status_code=429)
            if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/x-www-form-urlencoded":
                return Response("Tipo de formulario no permitido.", status_code=415)
            try:
                body = bytearray()
                async for chunk in request.stream():
                    body.extend(chunk)
                    if len(body) > 4096:
                        return Response("Formulario demasiado grande.", status_code=413)
                form = parse_qs(body.decode("utf-8"), max_num_fields=4)
                supplied_user = form.get("username", [""])[0].encode("utf-8")
                supplied_password = form.get("password", [""])[0].encode("utf-8")
            except (UnicodeDecodeError, ValueError):
                return Response("Formulario inválido.", status_code=400)
            user_ok = hmac.compare_digest(supplied_user, username.encode("utf-8"))
            password_ok = hmac.compare_digest(supplied_password, password.encode("utf-8"))
            if not (user_ok and password_ok):
                return HTMLResponse(
                    LOGIN_PAGE.replace("{error}", '<p class="error">Usuario o contraseña incorrectos.</p>'),
                    status_code=401, headers={"Cache-Control": "no-store"},
                )
            with self.lock:
                self.failures.clear()
            response = RedirectResponse("/", status_code=303, headers={"Cache-Control": "no-store"})
            response.set_cookie(COOKIE_NAME, signer.dumps({"user": username}), max_age=SESSION_MAX_AGE,
                                httponly=True, secure=_secure_cookie(), samesite="strict", path="/")
            return response
        authenticated = False
        try:
            session = signer.loads(request.cookies.get(COOKIE_NAME, ""), max_age=SESSION_MAX_AGE)
            authenticated = isinstance(session, dict) and session.get("user") == username
        except BadSignature:
            pass
        if not authenticated:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Es necesario iniciar sesión."}, status_code=401,
                                    headers={"Cache-Control": "no-store"})
            return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
        if path == "/logout" and request.method == "POST":
            response = RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
            response.delete_cookie(COOKIE_NAME, path="/", secure=_secure_cookie(), httponly=True, samesite="strict")
            return response
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response
