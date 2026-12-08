"""STARLIGHT dashboard: FastAPI JSON API + static single-page app (no build step, no CDN).

Security model (local-only, single owner):
* Served on 127.0.0.1 only (see worker.py); requests whose Host is not a loopback name are refused
  (DNS-rebinding guard).
* Token login -> HttpOnly SameSite=Strict HMAC session cookie (12h). Every /api/* route except login
  requires it. Mutations also require the X-Starlight-CSRF header and a same-origin Origin (if sent).
* Strict CSP (no inline script or style), nosniff, no referrer, no framing.
* Every mutation goes through core.settings_store / orchestrator.dispatch / core.tasks with
  permissions.system_user() and is written to audit_logs with actor 'dashboard'.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from ..core import tasks as taskq
from ..core.activity import activity, audit
from ..core.permissions import system_user
from ..core.settings_store import DEFAULTS, set_module_enabled, set_setting
from ..db import execute, query_one, utcnow
from . import queries as q
from .auth import COOKIE_NAME, CSRF_HEADER, Authenticator, Session

log = logging.getLogger("dashboard")

STATIC_DIR = Path(__file__).resolve().parent / "static"
ACTOR = "dashboard"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
DELETE_COMMAND = "telegram.delete_chats"

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; font-src 'self'; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
SECURITY_HEADERS = {
    "Content-Security-Policy": CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}


# ------------------------------------------------------------------ request bodies

class LoginBody(BaseModel):
    token: str = Field(min_length=1, max_length=512)


class ModuleToggle(BaseModel):
    enabled: bool
    confirm: bool = False          # required to disable a critical module (core, dashboard, telegram_bot)


class SettingUpdate(BaseModel):
    key: str = Field(min_length=1, max_length=100)
    value: Any = None


class GroupAdd(BaseModel):
    chat_id: int
    title: str | None = Field(default=None, max_length=200)
    parse_signals: bool = True


class GroupUpdate(BaseModel):
    enabled: bool | None = None
    parse_signals: bool | None = None


class DeleteRequest(BaseModel):
    chat_ids: list[int] = Field(min_length=1, max_length=200)


class CommandRequest(BaseModel):
    command: str = Field(min_length=3, max_length=80)
    params: dict[str, Any] = Field(default_factory=dict)


class UserUpdate(BaseModel):
    role: str | None = None
    is_active: bool | None = None


# ------------------------------------------------------------------ helpers

def _command_catalog() -> list[dict]:
    """Registered commands, or [] if the registry cannot be built (another module broken/missing)."""
    try:
        from ..orchestrator.registry import get_registry
        reg = get_registry()
    except Exception:
        log.exception("command registry unavailable")
        return []
    out = []
    for c in reg.all():
        schema = c.params_model.model_json_schema()
        out.append({"name": c.name, "module": c.module, "summary": c.summary, "destructive": c.destructive,
                    "permission": c.permission, "needs_params": bool(schema.get("required"))})
    return sorted(out, key=lambda c: c["name"])


def _command_available(name: str) -> bool:
    try:
        from ..orchestrator.registry import get_registry
        return get_registry().get(name) is not None
    except Exception:
        return False


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _audit(action: str, outcome: str, target: str | None = None, details: Any = None) -> None:
    audit(ACTOR, action, outcome, target=target, details=details)


def _origin_ok(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return True            # same-origin fetch from older browsers / non-browser clients; CSRF header still required
    try:
        o = urlsplit(origin)
    except ValueError:
        return False
    # the Host header itself was already checked against the loopback allow-list by the middleware
    return o.scheme in ("http", "https") and o.netloc.lower() == request.headers.get("host", "").lower()


def _outcome_dict(o) -> dict:
    return {"status": o.status, "message": o.message, "task_id": o.task_id, "token": o.token}


# ------------------------------------------------------------------ app factory

def create_app(settings: Settings | None = None, *, allowed_hosts: set[str] | None = None) -> FastAPI:
    settings = settings or get_settings()
    auth = Authenticator(settings.dashboard_token)     # raises if the token is missing/short: never serve without auth
    hosts = set(allowed_hosts or LOOPBACK_HOSTS)

    app = FastAPI(title="STARLIGHT", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.auth = auth

    # ---------------------------------------------------------- middleware
    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").strip()
        hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
        if hostname.lower() not in hosts:
            resp: Response = JSONResponse({"detail": "Host tidak diizinkan"}, status_code=400)
        else:
            try:
                resp = await call_next(request)
            except Exception:  # pragma: no cover - last resort, keep the worker alive
                log.exception("unhandled error on %s", request.url.path)
                resp = JSONResponse({"detail": "Kesalahan server"}, status_code=500)
        for k, v in SECURITY_HEADERS.items():
            resp.headers.setdefault(k, v)
        if request.url.path.startswith("/api/") or request.url.path in ("/", "/login"):
            resp.headers["Cache-Control"] = "no-store"
        elif request.url.path.startswith("/static/"):
            resp.headers["Cache-Control"] = "no-cache"      # revalidate (ETag) so an update is never stale
        return resp

    # ---------------------------------------------------------- dependencies
    def session(request: Request) -> Session:
        s = auth.verify(request.cookies.get(COOKIE_NAME))
        if s is None:
            raise HTTPException(status_code=401, detail="Sesi tidak valid. Silakan masuk lagi.")
        return s

    def mutation(request: Request, s: Session = Depends(session)) -> Session:
        if not _origin_ok(request):
            _audit("dashboard.csrf", "denied", target=request.url.path, details={"reason": "origin"})
            raise HTTPException(status_code=403, detail="Origin tidak diizinkan.")
        if not auth.check_csrf(s, request.headers.get(CSRF_HEADER)):
            _audit("dashboard.csrf", "denied", target=request.url.path, details={"reason": "csrf"})
            raise HTTPException(status_code=403, detail="Token CSRF tidak valid. Muat ulang halaman.")
        return s

    # ---------------------------------------------------------- pages
    @app.get("/", include_in_schema=False)
    def index(request: Request):
        if auth.verify(request.cookies.get(COOKIE_NAME)) is None:
            return RedirectResponse("/login", status_code=303)
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request):
        if auth.verify(request.cookies.get(COOKIE_NAME)) is not None:
            return RedirectResponse("/", status_code=303)
        return FileResponse(STATIC_DIR / "login.html", media_type="text/html")

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    # ---------------------------------------------------------- auth api
    async def _read_token(request: Request) -> tuple[str | None, bool]:
        ctype = request.headers.get("content-type", "")
        raw = await request.body()
        if len(raw) > 4096:
            return None, False
        if ctype.startswith("application/json"):
            try:
                body = LoginBody.model_validate(json.loads(raw or b"{}"))
            except Exception:
                return None, False
            return body.token, False
        form = parse_qs(raw.decode("utf-8", "replace"))
        return (form.get("token") or [None])[0], True

    @app.post("/api/login")
    async def login(request: Request):
        ip = _client_ip(request)
        if not _origin_ok(request):
            raise HTTPException(status_code=403, detail="Origin tidak diizinkan.")
        if not auth.allow_login_attempt(ip):
            _audit("dashboard.login", "denied", target=ip, details={"reason": "rate_limited"})
            raise HTTPException(status_code=429, detail="Terlalu banyak percobaan. Coba lagi dalam 1 menit.")
        token, is_form = await _read_token(request)
        if not auth.check_token(token):
            _audit("dashboard.login", "failure", target=ip)
            if is_form:
                return RedirectResponse("/login?gagal=1", status_code=303)
            raise HTTPException(status_code=401, detail="Token salah.")
        cookie, s = auth.issue()
        _audit("dashboard.login", "success", target=ip)
        activity("dashboard", "login", "Login dashboard berhasil", actor=ACTOR)
        resp: Response = RedirectResponse("/", status_code=303) if is_form else JSONResponse(
            {"ok": True, "csrf": s.csrf, "expires": s.expires})
        resp.set_cookie(COOKIE_NAME, cookie, max_age=auth.ttl_sec, httponly=True, samesite="strict", path="/",
                        secure=False)  # plain http on loopback; Secure would drop the cookie
        return resp

    @app.post("/api/logout")
    def logout(s: Session = Depends(mutation)):
        auth.revoke(s)
        _audit("dashboard.logout", "success")
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp

    @app.get("/api/session")
    def get_session(s: Session = Depends(session)):
        return {"ok": True, "csrf": s.csrf, "expires": s.expires, "server_time": utcnow()}

    # ---------------------------------------------------------- A overview
    @app.get("/api/overview")
    def api_overview(_: Session = Depends(session)):
        return q.overview()

    # ---------------------------------------------------------- B communication
    @app.get("/api/communication")
    def api_communication(_: Session = Depends(session)):
        data = q.communication()
        data["delete_available"] = _command_available(DELETE_COMMAND)
        data["pending_confirmations"] = [c for c in q.pending_confirmations() if c["kind"] == DELETE_COMMAND]
        return data

    @app.post("/api/groups")
    def add_group(body: GroupAdd, _: Session = Depends(mutation)):
        chat = query_one("SELECT chat_id, title, type FROM telegram_chats WHERE chat_id=?", (body.chat_id,))
        if chat is None:
            _audit("telegram.monitor_add", "failure", target=str(body.chat_id), details={"reason": "unknown chat"})
            raise HTTPException(status_code=404, detail="Chat tidak ditemukan di daftar chat Telegram.")
        if query_one("SELECT 1 FROM monitored_groups WHERE chat_id=?", (body.chat_id,)):
            raise HTTPException(status_code=409, detail="Grup sudah dipantau.")
        title = body.title or chat["title"]
        execute("INSERT INTO monitored_groups(chat_id, title, enabled, parse_signals, added_by, added_at) "
                "VALUES (?,?,1,?,?,?)", (body.chat_id, title, 1 if body.parse_signals else 0, ACTOR, utcnow()))
        # telegram_user keeps is_monitored consistent too; set it now so the UI is immediately right
        execute("UPDATE telegram_chats SET is_monitored=1, updated_at=? WHERE chat_id=?", (utcnow(), body.chat_id))
        _audit("telegram.monitor_add", "success", target=str(body.chat_id), details={"title": title,
                                                                                   "parse_signals": body.parse_signals})
        activity("dashboard", "monitor_add", f"Grup dipantau: {title}", actor=ACTOR)
        return {"ok": True}

    @app.post("/api/groups/{chat_id}")
    def update_group(chat_id: int, body: GroupUpdate, _: Session = Depends(mutation)):
        row = query_one("SELECT * FROM monitored_groups WHERE chat_id=?", (chat_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="Grup tidak dipantau.")
        changes = {}
        if body.enabled is not None:
            changes["enabled"] = 1 if body.enabled else 0
        if body.parse_signals is not None:
            changes["parse_signals"] = 1 if body.parse_signals else 0
        if not changes:
            raise HTTPException(status_code=422, detail="Tidak ada perubahan.")
        sets = ", ".join(f"{k}=?" for k in changes)
        execute(f"UPDATE monitored_groups SET {sets} WHERE chat_id=?", (*changes.values(), chat_id))
        if "enabled" in changes:
            execute("UPDATE telegram_chats SET is_monitored=?, updated_at=? WHERE chat_id=?",
                    (changes["enabled"], utcnow(), chat_id))
        _audit("telegram.monitor_update", "success", target=str(chat_id), details=changes)
        return {"ok": True}

    @app.post("/api/chats/delete-request")
    def request_delete(body: DeleteRequest, _: Session = Depends(mutation)):
        if not _command_available(DELETE_COMMAND):
            _audit(DELETE_COMMAND, "failure", details={"reason": "command not registered"})
            raise HTTPException(status_code=409, detail="Perintah hapus chat belum tersedia.")
        ids = sorted(set(body.chat_ids))
        from ..orchestrator.dispatch import enqueue_command
        outcome = enqueue_command(system_user(), DELETE_COMMAND, {"chat_ids": ids})
        _audit(DELETE_COMMAND, "requested" if outcome.status in ("awaiting_confirmation", "queued") else "failure",
               target=",".join(map(str, ids[:20])), details=_outcome_dict(outcome))
        if outcome.status not in ("awaiting_confirmation", "queued"):
            raise HTTPException(status_code=422, detail=outcome.message)
        summary = None
        if outcome.token:
            c = query_one("SELECT summary, expires_at FROM confirmations WHERE token=?", (outcome.token,))
            summary = dict(c) if c else None
        return {**_outcome_dict(outcome), "chat_ids": ids, "confirmation": summary}

    # ---------------------------------------------------------- confirmations
    def _decide(token: str, approve: bool):
        if not token.isdigit() or len(token) > 12:
            raise HTTPException(status_code=404, detail="Kode konfirmasi tidak dikenal.")
        row = query_one("SELECT task_id, action FROM confirmations WHERE token=?", (token,))
        ok, msg = taskq.decide_confirmation(token, None, approve)
        _audit("confirmation." + ("confirm" if approve else "reject"), "success" if ok else "failure",
               target=row["action"] if row else token, details={"task_id": row["task_id"] if row else None,
                                                                "message": msg})
        if ok:
            activity("dashboard", "confirmation", f"Task #{row['task_id']} {'dikonfirmasi' if approve else 'ditolak'} "
                     f"dari dashboard", actor=ACTOR)
        if not ok:
            raise HTTPException(status_code=409, detail=msg)
        return {"ok": True, "message": msg, "task_id": row["task_id"] if row else None}

    @app.post("/api/confirmations/{token}/confirm")
    def confirm(token: str, _: Session = Depends(mutation)):
        return _decide(token, True)

    @app.post("/api/confirmations/{token}/reject")
    def reject(token: str, _: Session = Depends(mutation)):
        return _decide(token, False)

    # ---------------------------------------------------------- C signals
    @app.get("/api/signals")
    def api_signals(_: Session = Depends(session),
                    group: int | None = None,
                    pair: str | None = Query(default=None, max_length=20),
                    status: str | None = None,
                    date_from: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
                    date_to: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$"),
                    limit: int = Query(default=100, ge=1, le=500),
                    offset: int = Query(default=0, ge=0)):
        if status and status not in q.SIGNAL_STATUSES:
            raise HTTPException(status_code=422, detail="Status tidak dikenal.")
        try:
            return q.signals(group, pair or None, status or None, date_from, date_to, limit, offset)
        except ValueError:
            raise HTTPException(status_code=422, detail="Tanggal tidak valid.")

    @app.get("/api/signals/{signal_id}")
    def api_signal(signal_id: int, _: Session = Depends(session)):
        d = q.signal_detail(signal_id)
        if d is None:
            raise HTTPException(status_code=404, detail="Sinyal tidak ditemukan.")
        return d

    # ---------------------------------------------------------- D research
    @app.get("/api/research")
    def api_research(_: Session = Depends(session)):
        return q.research()

    # ---------------------------------------------------------- E system
    @app.get("/api/system")
    def api_system(_: Session = Depends(session)):
        return q.system(_command_catalog())

    @app.get("/api/logs")
    def api_logs(_: Session = Depends(session), file: str = Query(min_length=1, max_length=120),
                 lines: int = Query(default=200, ge=10, le=200)):
        out = q.tail_log(file, lines)
        if out is None:
            raise HTTPException(status_code=404, detail="File log tidak ditemukan.")
        return {"file": file, "lines": out}

    @app.post("/api/modules/{name}")
    def toggle_module(name: str, body: ModuleToggle, _: Session = Depends(mutation)):
        if query_one("SELECT 1 FROM modules WHERE name=?", (name,)) is None:
            raise HTTPException(status_code=404, detail="Modul tidak dikenal.")
        if not body.enabled and name in q.CRITICAL_MODULES and not body.confirm:
            _audit("module.disable", "denied", target=name, details={"reason": "confirmation required"})
            raise HTTPException(status_code=409, detail=f"Menonaktifkan {name} perlu konfirmasi.")
        set_module_enabled(name, body.enabled, by=ACTOR)
        _audit("module." + ("enable" if body.enabled else "disable"), "success", target=name)
        activity("dashboard", "module", f"Modul {name} {'diaktifkan' if body.enabled else 'dinonaktifkan'}",
                 actor=ACTOR, level="info" if body.enabled else "warning")
        return {"ok": True, "name": name, "enabled": body.enabled}

    @app.post("/api/settings")
    def update_setting(body: SettingUpdate, _: Session = Depends(mutation)):
        if body.key not in DEFAULTS:
            _audit("settings.update", "denied", target=body.key, details={"reason": "unknown key"})
            raise HTTPException(status_code=422, detail="Kunci pengaturan tidak dikenal.")
        value = coerce_setting(body.key, body.value)
        old = query_one("SELECT value_json FROM system_settings WHERE key=?", (body.key,))
        set_setting(body.key, value, by=ACTOR)
        _audit("settings.update", "success", target=body.key,
               details={"old": json.loads(old["value_json"]) if old else DEFAULTS[body.key], "new": value})
        return {"ok": True, "key": body.key, "value": value}

    @app.post("/api/commands")
    def run_command(body: CommandRequest, _: Session = Depends(mutation)):
        from ..orchestrator.dispatch import enqueue_command
        try:
            outcome = enqueue_command(system_user(), body.command, body.params)
        except Exception as e:
            log.exception("enqueue failed")
            _audit("command.enqueue", "failure", target=body.command, details={"error": type(e).__name__})
            raise HTTPException(status_code=503, detail="Registry perintah tidak tersedia.")
        _audit("command.enqueue", "requested" if outcome.status in ("queued", "awaiting_confirmation") else "failure",
               target=body.command, details=_outcome_dict(outcome))
        if outcome.status in ("unknown", "invalid", "denied"):
            raise HTTPException(status_code=422 if outcome.status != "denied" else 403, detail=outcome.message)
        return _outcome_dict(outcome)

    @app.post("/api/users/{user_id}")
    def update_user(user_id: int, body: UserUpdate, _: Session = Depends(mutation)):
        row = query_one("SELECT * FROM users WHERE id=?", (user_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")
        if body.role is not None and body.role not in q.ROLES:
            raise HTTPException(status_code=422, detail="Peran tidak dikenal.")
        new_role = body.role if body.role is not None else row["role"]
        new_active = int(body.is_active) if body.is_active is not None else row["is_active"]
        if row["role"] == "owner" and row["is_active"] and (new_role != "owner" or not new_active):
            others = query_one("SELECT COUNT(*) FROM users WHERE role='owner' AND is_active=1 AND id<>?", (user_id,))[0]
            if not others:
                _audit("users.update", "denied", target=str(user_id), details={"reason": "last owner"})
                raise HTTPException(status_code=409, detail="Tidak bisa menurunkan/menonaktifkan owner terakhir.")
        execute("UPDATE users SET role=?, is_active=? WHERE id=?", (new_role, new_active, user_id))
        _audit("users.update", "success", target=str(user_id),
               details={"role": [row["role"], new_role], "is_active": [row["is_active"], new_active]})
        return {"ok": True}

    # ---------------------------------------------------------- static assets (public: no data inside)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def coerce_setting(key: str, value: Any) -> Any:
    """Strict type check against DEFAULTS (no silent string->number guessing beyond int->float)."""
    kind = q.setting_type(key)
    if kind == "bool":
        if not isinstance(value, bool):
            raise HTTPException(status_code=422, detail="Nilai harus ya/tidak (boolean).")
        return value
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            if isinstance(value, float) and value.is_integer():
                value = int(value)
            else:
                raise HTTPException(status_code=422, detail="Nilai harus bilangan bulat.")
    elif kind == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise HTTPException(status_code=422, detail="Nilai harus angka.")
        value = float(value)
    elif kind == "str":
        if not isinstance(value, str) or len(value) > 500:
            raise HTTPException(status_code=422, detail="Nilai harus teks.")
        return value
    bounds = q.SETTING_BOUNDS.get(key)
    if bounds and not (bounds[0] <= value <= bounds[1]):
        raise HTTPException(status_code=422, detail=f"Nilai harus antara {bounds[0]:g} dan {bounds[1]:g}.")
    return value
