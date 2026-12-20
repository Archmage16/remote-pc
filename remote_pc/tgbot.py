from __future__ import annotations

import asyncio
import getpass
import html
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import aiohttp

from . import KRDP_PORT, SSH_PORT
from . import sunshine
from .config import load_config, save_config
from .services import get_status
from .web import make_login_token

log = logging.getLogger("remote_pc.tgbot")

SHOT_PATH = Path("/tmp/rpc_shot.png")
DOWNLOADS_DIR = Path.home() / "Downloads"
MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_DOC_BYTES = 50 * 1024 * 1024

MAIN_KEYBOARD = {
    "keyboard": [
        [{"text": "🖥 Рабочий стол"}, {"text": "📸 Скриншот"}],
        [{"text": "📊 Статус"}, {"text": "🔒 Блок"}, {"text": "🔓 Разблок"}],
        [{"text": "🔊+"}, {"text": "🔉−"}, {"text": "🔇"}],
        [{"text": "💤 Сон"}, {"text": "🔁 Перезагрузка"}, {"text": "⏻ Выключить"}],
    ],
    "resize_keyboard": True,
}

BOT_COMMANDS = [
    {"command": "start", "description": "Показать меню / привязать аккаунт"},
    {"command": "desktop", "description": "Открыть рабочий стол (Mini App / ссылка)"},
    {"command": "screen", "description": "Сделать скриншот экрана"},
    {"command": "status", "description": "Статус системы и сервисов"},
    {"command": "pin", "description": "Ввести PIN для Moonlight (/pin 1234)"},
    {"command": "cmd", "description": "Выполнить команду в bash"},
    {"command": "open", "description": "Открыть URL на ПК"},
    {"command": "get", "description": "Скачать файл с ПК (/get путь)"},
    {"command": "lock", "description": "Заблокировать экран"},
    {"command": "unlock", "description": "Разблокировать экран"},
]


async def _tg_call(
    session: aiohttp.ClientSession,
    token: str,
    method: str,
    data: dict[str, Any] | aiohttp.FormData | None = None,
    timeout: float = 65.0,
) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=timeout)}
    if isinstance(data, aiohttp.FormData):
        kw["data"] = data
    elif data is not None:
        kw["json"] = data
    async with session.post(url, **kw) as resp:
        res = await resp.json(content_type=None)
        if not res.get("ok"):
            log.warning("TG %s failed: %s", method, res)
        return res


async def validate_token(token: str) -> dict[str, Any]:
    async with aiohttp.ClientSession() as session:
        res = await _tg_call(session, token, "getMe", timeout=15.0)
        if not res.get("ok"):
            raise RuntimeError(f"Invalid Telegram token: {res.get('description', res)}")
        return dict(res["result"])


async def send_message(
    session: aiohttp.ClientSession,
    token: str,
    chat_id: int,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = None,
) -> None:
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode
    await _tg_call(session, token, "sendMessage", payload, timeout=20.0)


def _format_status(cfg: dict[str, Any]) -> str:
    st = get_status(cfg)
    try:
        la1, la5, la15 = os.getloadavg()
        load_str = f"{la1:.2f} / {la5:.2f} / {la15:.2f}"
    except Exception:
        load_str = "—"

    ram_str = "—"
    try:
        mem: dict[str, int] = {}
        for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = ln.split()
            if len(parts) >= 2:
                mem[parts[0].rstrip(":")] = int(parts[1])
        total = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        if total:
            used_gb = (total - avail) / (1024 * 1024)
            tot_gb = total / (1024 * 1024)
            ram_str = f"{used_gb:.1f} / {tot_gb:.1f} ГБ"
    except Exception:
        pass

    bat_str = "—"
    try:
        bats = sorted(Path("/sys/class/power_supply").glob("BAT*"))
        if bats:
            cap = (bats[0] / "capacity").read_text(encoding="utf-8").strip()
            bstat = (bats[0] / "status").read_text(encoding="utf-8").strip()
            bat_str = f"{cap}% ({bstat})"
    except Exception:
        pass

    uptime_str = "—"
    try:
        secs = int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
        h, rem = divmod(secs, 3600)
        m, _ = divmod(rem, 60)
        uptime_str = f"{h}ч {m}м"
    except Exception:
        pass

    sun = st.get("sunshine", {})
    va_flag = "VA-API ✅" if st.get("has_va_encoder") else "CPU (нет VA-API)"
    return (
        f"🖥 {cfg.get('dns_name') or cfg.get('tailscale_ip')}\n"
        f"🌐 Tailscale IP: {cfg.get('tailscale_ip')}\n"
        f"⏱ Uptime: {uptime_str}\n"
        f"📈 Load: {load_str}\n"
        f"💾 RAM: {ram_str}\n"
        f"🔋 Батарея: {bat_str}\n"
        f"🎞 Кодировщик: {va_flag}\n\n"
        f"Сервисы:\n"
        f"• KRdp (:{KRDP_PORT}): {st.get('krdp')}\n"
        f"• SSH (:{SSH_PORT}): {st.get('sshd')}\n"
        f"• WebRTC сайт: {st.get('web')}\n"
        f"• Sunshine: {sun.get('state', 'not-installed')}"
    )


def _run_cmd_sync(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)


async def _send_desktop_link(session: aiohttp.ClientSession, cfg: dict[str, Any], chat_id: int) -> None:
    dns = cfg.get("dns_name") or cfg.get("tailscale_ip")
    tok = make_login_token(str(cfg["session_secret"]), str(cfg.get("web_user") or getpass.getuser()))
    url = f"https://{dns}/login?t={tok}"
    kb = {
        "inline_keyboard": [
            [{"text": "🖥 Открыть в Telegram (Mini App)", "web_app": {"url": url}}],
            [{"text": "🌐 Открыть в Safari", "url": url}],
        ]
    }
    await send_message(
        session,
        cfg["tg_token"],
        chat_id,
        "Одноразовая ссылка (действует 2 минуты, нужен включённый Tailscale):",
        reply_markup=kb,
    )


async def _send_screenshot(session: aiohttp.ClientSession, token: str, chat_id: int) -> None:
    if SHOT_PATH.exists():
        SHOT_PATH.unlink(missing_ok=True)
    res = await asyncio.to_thread(_run_cmd_sync, ["spectacle", "-b", "-n", "-f", "-o", str(SHOT_PATH)], 30)
    if res.returncode != 0 or not SHOT_PATH.is_file():
        await send_message(session, token, chat_id, f"Не удалось сделать скриншот: {res.stderr.strip() or res.returncode}")
        return
    size = SHOT_PATH.stat().st_size
    data = SHOT_PATH.read_bytes()
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if size <= MAX_PHOTO_BYTES:
        form.add_field("photo", data, filename="screenshot.png", content_type="image/png")
        await _tg_call(session, token, "sendPhoto", form, timeout=40.0)
    else:
        form.add_field("document", data, filename="screenshot.png", content_type="image/png")
        await _tg_call(session, token, "sendDocument", form, timeout=60.0)


async def _send_file(session: aiohttp.ClientSession, token: str, chat_id: int, raw_path: str) -> None:
    path = Path(raw_path).expanduser()
    if not path.is_file():
        await send_message(session, token, chat_id, f"Файл не найден: {path}")
        return
    if path.stat().st_size > MAX_DOC_BYTES:
        await send_message(session, token, chat_id, "Файл больше 50 МБ (лимит Telegram).")
        return
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("document", path.read_bytes(), filename=path.name)
    await _tg_call(session, token, "sendDocument", form, timeout=120.0)


async def _download_incoming(session: aiohttp.ClientSession, token: str, file_id: str, filename: str, chat_id: int) -> None:
    res = await _tg_call(session, token, "getFile", {"file_id": file_id}, timeout=20.0)
    file_path = (res.get("result") or {}).get("file_path")
    if not file_path:
        await send_message(session, token, chat_id, "Не удалось получить файл от Telegram.")
        return
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = Path(filename).name or f"tg_{int(time.time())}"
    dest = DOWNLOADS_DIR / safe_name
    url = f"https://api.telegram.org/file/bot{token}/{file_path}"
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=120)) as resp:
        if resp.status != 200:
            await send_message(session, token, chat_id, f"Ошибка скачивания ({resp.status}).")
            return
        dest.write_bytes(await resp.read())
    await send_message(session, token, chat_id, f"Сохранено: {dest}")


async def _confirm_power(session: aiohttp.ClientSession, token: str, chat_id: int, action: str, label: str) -> None:
    kb = {
        "inline_keyboard": [
            [
                {"text": f"Да, {label}", "callback_data": f"power:{action}"},
                {"text": "Отмена", "callback_data": "power:cancel"},
            ]
        ]
    }
    await send_message(session, token, chat_id, f"Подтвердить действие: {label}?", reply_markup=kb)


async def _handle_callback(session: aiohttp.ClientSession, cfg: dict[str, Any], cb: dict[str, Any]) -> None:
    token = cfg["tg_token"]
    cb_id = cb.get("id")
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    data = str(cb.get("data", ""))
    allowed = [int(x) for x in cfg.get("tg_allowed_ids", [])]
    if chat_id not in allowed:
        await _tg_call(session, token, "answerCallbackQuery", {"callback_query_id": cb_id, "text": "Нет доступа"}, 10.0)
        return
    await _tg_call(session, token, "answerCallbackQuery", {"callback_query_id": cb_id}, 10.0)

    if data == "power:cancel":
        await send_message(session, token, chat_id, "Отменено.")
    elif data in ("power:suspend", "power:reboot", "power:poweroff"):
        verb = data.split(":", 1)[1]
        await send_message(session, token, chat_id, f"Выполняю: systemctl {verb}...")
        await asyncio.to_thread(_run_cmd_sync, ["systemctl", verb], 15)


async def _handle_message(session: aiohttp.ClientSession, msg: dict[str, Any]) -> None:
    cfg = load_config()
    token = str(cfg.get("tg_token", ""))
    chat = msg.get("chat") or {}
    chat_id = int(chat.get("id", 0))
    text = str(msg.get("text", "")).strip()
    allowed = [int(x) for x in cfg.get("tg_allowed_ids", [])]

    # Pairing flow: /start <code>
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2:
            code = parts[1].strip()
            expected = str(cfg.get("tg_pair_code", ""))
            expires = float(cfg.get("tg_pair_expires", 0))
            if expected and time.time() <= expires and code == expected:
                if chat_id not in allowed:
                    allowed.append(chat_id)
                cfg["tg_allowed_ids"] = allowed
                cfg["tg_pair_code"] = ""
                cfg["tg_pair_expires"] = 0
                save_config(cfg)
                await send_message(
                    session,
                    token,
                    chat_id,
                    "✅ Привязано! Теперь ты можешь управлять ПК.",
                    reply_markup=MAIN_KEYBOARD,
                )
                return

    if chat_id not in allowed:
        await send_message(session, token, chat_id, "Нет доступа.")
        return

    # Incoming files / photos
    if msg.get("document"):
        doc = msg["document"]
        await _download_incoming(session, token, doc["file_id"], doc.get("file_name") or "file.bin", chat_id)
        return
    if msg.get("photo"):
        largest = msg["photo"][-1]
        await _download_incoming(session, token, largest["file_id"], f"photo_{int(time.time())}.jpg", chat_id)
        return

    if text in ("/start", "/menu"):
        await send_message(session, token, chat_id, "Меню управления ПК:", reply_markup=MAIN_KEYBOARD)
    elif text in ("🖥 Рабочий стол", "/desktop"):
        await _send_desktop_link(session, cfg, chat_id)
    elif text in ("📸 Скриншот", "/screen"):
        await _send_screenshot(session, token, chat_id)
    elif text in ("📊 Статус", "/status"):
        await send_message(session, token, chat_id, _format_status(cfg))
    elif text in ("🔒 Блок", "/lock"):
        await asyncio.to_thread(_run_cmd_sync, ["loginctl", "lock-session"], 10)
        await send_message(session, token, chat_id, "🔒 Экран заблокирован.")
    elif text in ("🔓 Разблок", "/unlock"):
        await asyncio.to_thread(_run_cmd_sync, ["loginctl", "unlock-session"], 10)
        await send_message(session, token, chat_id, "🔓 Экран разблокирован.")
    elif text == "🔊+":
        await asyncio.to_thread(_run_cmd_sync, ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%+"], 10)
        await send_message(session, token, chat_id, "🔊 +5%")
    elif text == "🔉−":
        await asyncio.to_thread(_run_cmd_sync, ["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", "5%-"], 10)
        await send_message(session, token, chat_id, "🔉 −5%")
    elif text == "🔇":
        await asyncio.to_thread(_run_cmd_sync, ["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle"], 10)
        await send_message(session, token, chat_id, "🔇 Звук переключён")
    elif text == "💤 Сон":
        await _confirm_power(session, token, chat_id, "suspend", "перейти в сон")
    elif text == "🔁 Перезагрузка":
        await _confirm_power(session, token, chat_id, "reboot", "перезагрузить ПК")
    elif text == "⏻ Выключить":
        await _confirm_power(session, token, chat_id, "poweroff", "выключить ПК")
    elif text.startswith("/pin"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            await send_message(session, token, chat_id, "Использование: /pin 1234")
            return
        try:
            await sunshine.send_pin(cfg, parts[1].strip())
            await send_message(session, token, chat_id, "✅ PIN отправлен в Sunshine.")
        except Exception as exc:
            await send_message(session, token, chat_id, f"Ошибка PIN: {exc}")
    elif text.startswith("/cmd"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await send_message(session, token, chat_id, "Использование: /cmd <команда>")
            return
        try:
            res = await asyncio.to_thread(_run_cmd_sync, ["bash", "-lc", parts[1].strip()], 60)
            out = ((res.stdout or "") + (res.stderr or "")).strip() or f"(код {res.returncode})"
            if len(out) > 3500:
                out = out[:3500] + "\n... (обрезано)"
            await send_message(session, token, chat_id, f"<pre>{html.escape(out)}</pre>", parse_mode="HTML")
        except subprocess.TimeoutExpired:
            await send_message(session, token, chat_id, "Таймаут команды (60 сек).")
    elif text.startswith("/open"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await send_message(session, token, chat_id, "Использование: /open https://...")
            return
        subprocess.Popen(["xdg-open", parts[1].strip()], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        await send_message(session, token, chat_id, f"Открываю: {parts[1].strip()}")
    elif text.startswith("/get"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await send_message(session, token, chat_id, "Использование: /get /путь/к/файлу")
            return
        await _send_file(session, token, chat_id, parts[1].strip())
    else:
        await send_message(session, token, chat_id, "Неизвестная команда. Нажми /start для меню.", reply_markup=MAIN_KEYBOARD)


async def _poll_loop() -> None:
    cfg = load_config()
    token = str(cfg.get("tg_token", "")).strip()
    if not token:
        raise RuntimeError("tg_token is not configured. Run: python3 main.py tg-setup")

    async with aiohttp.ClientSession() as session:
        await _tg_call(session, token, "setMyCommands", {"commands": BOT_COMMANDS}, timeout=15.0)
        offset = 0
        log.info("Telegram bot started polling")
        while True:
            try:
                res = await _tg_call(
                    session,
                    token,
                    "getUpdates",
                    {"offset": offset, "timeout": 50, "allowed_updates": ["message", "callback_query"]},
                    timeout=65.0,
                )
                for upd in res.get("result") or []:
                    offset = max(offset, int(upd["update_id"]) + 1)
                    try:
                        if upd.get("message"):
                            await _handle_message(session, upd["message"])
                        elif upd.get("callback_query"):
                            await _handle_callback(session, load_config(), upd["callback_query"])
                    except Exception as exc:
                        log.exception("Update handler error: %s", exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Polling error: %s", exc)
                await asyncio.sleep(3.0)


def run_tgbot() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_poll_loop())
