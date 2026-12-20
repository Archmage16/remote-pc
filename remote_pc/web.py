from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from typing import Any

from aiohttp import WSMsgType, web

from . import PROJECT_DIR
from . import sunshine
from .config import load_config, save_config, verify_web_password
from .keysyms import key_to_keysym, text_to_keysyms
from .portal import PortalError, RemoteDesktopPortal
from .stream import PRESETS, WebRTCSession, run_selftest

log = logging.getLogger("remote_pc.web")

STATIC_DIR = PROJECT_DIR / "static"
WEB_HOST = "127.0.0.1"
WEB_PORT = 8080
COOKIE_NAME = "rpc_session"
SESSION_TTL = 30 * 24 * 3600
LOGIN_TOKEN_TTL = 120
MAX_FAILS = 5
BAN_SECONDS = 60


# ---------- Signed tokens ----------

def _sign(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def make_session_token(secret: str, user: str, ttl: int = SESSION_TTL) -> str:
    exp = int(time.time()) + ttl
    payload = f"s.{user}.{exp}"
    return f"{payload}.{_sign(secret, payload)}"


def verify_session_token(secret: str, token: str) -> str | None:
    parts = token.split(".")
    if len(parts) != 4 or parts[0] != "s":
        return None
    _, user, exp_s, sig = parts
    payload = f"s.{user}.{exp_s}"
    if not hmac.compare_digest(sig, _sign(secret, payload)):
        return None
    try:
        if int(exp_s) < time.time():
            return None
    except ValueError:
        return None
    return user


def make_login_token(secret: str, user: str, ttl: int = LOGIN_TOKEN_TTL) -> str:
    exp = int(time.time()) + ttl
    nonce = secrets.token_hex(8)
    payload = f"l.{user}.{exp}.{nonce}"
    return f"{payload}.{_sign(secret, payload)}"


def _verify_login_token(secret: str, token: str) -> tuple[str, str] | None:
    parts = token.split(".")
    if len(parts) != 5 or parts[0] != "l":
        return None
    _, user, exp_s, nonce, sig = parts
    payload = f"l.{user}.{exp_s}.{nonce}"
    if not hmac.compare_digest(sig, _sign(secret, payload)):
        return None
    try:
        if int(exp_s) < time.time():
            return None
    except ValueError:
        return None
    return user, nonce


# ---------- Rate limiter ----------

class RateLimiter:
    def __init__(self) -> None:
        self.fails: dict[str, list[float]] = {}
        self.banned: dict[str, float] = {}

    @staticmethod
    def key(request: web.Request) -> str:
        fwd = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        return fwd or request.remote or "unknown"

    def banned_for(self, request: web.Request) -> int:
        k = self.key(request)
        until = self.banned.get(k, 0.0)
        now = time.monotonic()
        if until > now:
            return int(until - now) + 1
        self.banned.pop(k, None)
        return 0

    def fail(self, request: web.Request) -> None:
        k = self.key(request)
        now = time.monotonic()
        lst = [t for t in self.fails.get(k, []) if now - t < BAN_SECONDS]
        lst.append(now)
        if len(lst) >= MAX_FAILS:
            self.banned[k] = now + BAN_SECONDS
            self.fails.pop(k, None)
        else:
            self.fails[k] = lst

    def ok(self, request: web.Request) -> None:
        k = self.key(request)
        self.fails.pop(k, None)
        self.banned.pop(k, None)


# ---------- Helpers ----------

def _cfg(request: web.Request) -> dict[str, Any]:
    return request.app["cfg"]


def _authed_user(request: web.Request) -> str | None:
    tok = request.cookies.get(COOKIE_NAME)
    if not tok:
        return None
    cfg = _cfg(request)
    user = verify_session_token(cfg["session_secret"], tok)
    if user and hmac.compare_digest(user, str(cfg.get("web_user", ""))):
        return user
    return None


def _is_https(request: web.Request) -> bool:
    return request.headers.get("X-Forwarded-Proto", "").lower() == "https" or request.secure


def _set_session_cookie(request: web.Request, resp: web.StreamResponse, user: str) -> None:
    cfg = _cfg(request)
    resp.set_cookie(
        COOKIE_NAME,
        make_session_token(cfg["session_secret"], user),
        max_age=SESSION_TTL,
        httponly=True,
        samesite="Lax",
        secure=_is_https(request),
        path="/",
    )


def _persist_restore_token(app: web.Application, token: str) -> None:
    cfg = app["cfg"]
    cfg["portal_restore_token"] = token
    save_config(cfg)


async def _get_portal(app: web.Application) -> RemoteDesktopPortal:
    portal: RemoteDesktopPortal = app["portal"]
    if not portal.is_active:
        await portal.start()
    return portal


# ---------- Handlers ----------

async def handle_index(request: web.Request) -> web.FileResponse:
    if _authed_user(request):
        return web.FileResponse(STATIC_DIR / "desktop.html", headers={"Cache-Control": "no-store"})
    return web.FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-store"})


async def handle_login(request: web.Request) -> web.Response:
    limiter: RateLimiter = request.app["limiter"]
    wait = limiter.banned_for(request)
    if wait:
        return web.json_response({"error": f"Слишком много попыток. Подождите {wait} сек."}, status=429)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Неверный запрос"}, status=400)
    user = str(body.get("username", "")).strip()
    pw = str(body.get("password", ""))
    if not verify_web_password(_cfg(request), user, pw):
        limiter.fail(request)
        return web.json_response({"error": "Неверный логин или пароль"}, status=401)
    limiter.ok(request)
    resp = web.json_response({"ok": True})
    _set_session_cookie(request, resp, user)
    return resp


async def handle_token_login(request: web.Request) -> web.StreamResponse:
    tok = request.query.get("t", "")
    cfg = _cfg(request)
    parsed = _verify_login_token(cfg["session_secret"], tok) if tok else None
    used: dict[str, float] = request.app["used_nonces"]
    now = time.time()
    for n, exp in list(used.items()):
        if exp < now:
            used.pop(n, None)
    if not parsed or parsed[1] in used or not hmac.compare_digest(parsed[0], str(cfg.get("web_user", ""))):
        raise web.HTTPFound("/")
    used[parsed[1]] = now + LOGIN_TOKEN_TTL + 5
    resp = web.HTTPFound("/")
    _set_session_cookie(request, resp, parsed[0])
    raise resp


async def handle_logout(request: web.Request) -> web.Response:
    resp = web.json_response({"ok": True})
    resp.del_cookie(COOKIE_NAME, path="/")
    return resp


async def handle_moonlight_pin(request: web.Request) -> web.Response:
    if not _authed_user(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    try:
        body = await request.json()
        res = await sunshine.send_pin(_cfg(request), str(body.get("pin", "")))
    except Exception as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "result": res})


async def handle_selftest(request: web.Request) -> web.Response:
    if not _authed_user(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    if request.remote not in ("127.0.0.1", "::1"):
        return web.json_response({"error": "Local only"}, status=403)
    preset = request.query.get("preset", _cfg(request).get("stream_preset", "fast"))
    try:
        portal = await _get_portal(request.app)
    except Exception as exc:
        return web.json_response({"error": f"Portal error: {exc}"}, status=500)
    fd = portal.dup_fd()
    try:
        result = await asyncio.to_thread(
            run_selftest, fd, int(portal.node_id or 0), preset, 3.0, portal.width, portal.height
        )
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return web.json_response(result)


async def handle_ws(request: web.Request) -> web.WebSocketResponse:
    if not _authed_user(request):
        raise web.HTTPUnauthorized(text="Unauthorized")

    ws = web.WebSocketResponse(heartbeat=20.0, compress=False, max_msg_size=4 * 1024 * 1024)
    await ws.prepare(request)
    app = request.app
    loop = asyncio.get_running_loop()
    cfg = _cfg(request)

    prev: dict[str, Any] | None = app.get("active_client")
    if prev:
        try:
            prev["session"].stop()
        except Exception:
            pass
        try:
            await prev["ws"].close(code=4000, message=b"replaced")
        except Exception:
            pass

    out_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    def send_threadsafe(msg: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(out_queue.put_nowait, msg)

    async def sender() -> None:
        while True:
            item = await out_queue.get()
            if item is None or ws.closed:
                break
            try:
                await ws.send_str(json.dumps(item))
            except Exception:
                break

    sender_task = asyncio.create_task(sender())

    try:
        portal = await _get_portal(app)
    except Exception as exc:
        await ws.send_str(json.dumps({"t": "error", "msg": f"Не удалось захватить экран: {exc}"}))
        sender_task.cancel()
        await ws.close()
        return ws

    preset = str(cfg.get("stream_preset", "fast"))
    session = WebRTCSession(portal.dup_fd(), int(portal.node_id or 0), send_threadsafe, preset)
    client = {"ws": ws, "session": session}
    app["active_client"] = client
    await ws.send_str(
        json.dumps({"t": "hello", "width": portal.width, "height": portal.height, "preset": preset})
    )
    session.start()

    modifiers_down: set[int] = set()

    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                if msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                    break
                continue
            try:
                data = json.loads(msg.data)
            except json.JSONDecodeError:
                continue
            t = data.get("t")
            try:
                if t == "move":
                    await portal.pointer_abs(float(data.get("x", 0)), float(data.get("y", 0)))
                elif t == "rel":
                    await portal.pointer_rel(float(data.get("dx", 0)), float(data.get("dy", 0)))
                elif t == "btn":
                    await portal.button(str(data.get("b", "left")), bool(data.get("down")))
                elif t == "click":
                    b = str(data.get("b", "left"))
                    await portal.button(b, True)
                    await portal.button(b, False)
                elif t == "scroll":
                    await portal.scroll(float(data.get("dx", 0)), float(data.get("dy", 0)))
                elif t == "key":
                    sym = key_to_keysym(str(data.get("key", "")))
                    if sym is not None:
                        down = bool(data.get("down"))
                        await portal.keysym(sym, down)
                        if sym in (0xFFE1, 0xFFE2, 0xFFE3, 0xFFE4, 0xFFE9, 0xFFEA, 0xFFEB):
                            if down:
                                modifiers_down.add(sym)
                            else:
                                modifiers_down.discard(sym)
                elif t == "tap":
                    sym = key_to_keysym(str(data.get("key", "")))
                    if sym is not None:
                        await portal.tap_keysym(sym)
                elif t == "text":
                    for sym in text_to_keysyms(str(data.get("text", "")))[:2000]:
                        await portal.tap_keysym(sym)
                elif t == "answer":
                    session.set_remote_answer(str(data.get("sdp", "")))
                elif t == "ice":
                    session.add_ice_candidate(int(data.get("mline", 0)), str(data.get("candidate", "")))
                elif t == "quality":
                    new_preset = str(data.get("preset", "fast"))
                    if new_preset in PRESETS:
                        cfg["stream_preset"] = new_preset
                        save_config(cfg)
                        session.stop()
                        session = WebRTCSession(portal.dup_fd(), int(portal.node_id or 0), send_threadsafe, new_preset)
                        client["session"] = session
                        await ws.send_str(json.dumps({"t": "restart", "preset": new_preset}))
                        session.start()
                elif t == "ping":
                    await ws.send_str(json.dumps({"t": "pong", "ts": data.get("ts")}))
            except PortalError as exc:
                log.warning("Portal input error: %s", exc)
    finally:
        for sym in list(modifiers_down):
            try:
                await portal.keysym(sym, False)
            except Exception:
                pass
        try:
            session.stop()
        except Exception:
            pass
        if app.get("active_client") is client:
            app["active_client"] = None
        out_queue.put_nowait(None)
        sender_task.cancel()
        try:
            await sender_task
        except (asyncio.CancelledError, Exception):
            pass

    return ws


async def _on_shutdown(app: web.Application) -> None:
    client = app.get("active_client")
    if client:
        try:
            client["session"].stop()
        except Exception:
            pass
    portal: RemoteDesktopPortal = app["portal"]
    await portal.close()


def create_app() -> web.Application:
    cfg = load_config()
    app = web.Application(client_max_size=4 * 1024 * 1024)
    app["cfg"] = cfg
    app["limiter"] = RateLimiter()
    app["used_nonces"] = {}
    app["active_client"] = None
    app["portal"] = RemoteDesktopPortal(
        restore_token=str(cfg.get("portal_restore_token", "")),
        on_restore_token=lambda tok: _persist_restore_token(app, tok),
    )
    app.on_shutdown.append(_on_shutdown)

    app.router.add_get("/", handle_index)
    app.router.add_get("/login", handle_token_login)
    app.router.add_post("/api/login", handle_login)
    app.router.add_post("/api/logout", handle_logout)
    app.router.add_post("/api/moonlight-pin", handle_moonlight_pin)
    app.router.add_get("/api/selftest", handle_selftest)
    app.router.add_get("/ws", handle_ws)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


def run_web() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    web.run_app(create_app(), host=WEB_HOST, port=WEB_PORT, print=lambda m: print(m, flush=True))
