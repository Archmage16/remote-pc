from __future__ import annotations

import getpass
import os
import shutil
import ssl
import subprocess
from pathlib import Path
from typing import Any
import aiohttp

SUNSHINE_CONF_PATH = Path.home() / ".config" / "sunshine" / "sunshine.conf"
SUNSHINE_API_BASE = "https://localhost:47990"


def _run(cmd: list[str], check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def is_installed() -> bool:
    return shutil.which("sunshine") is not None


def detect_unit_name() -> str | None:
    res = _run(["systemctl", "--user", "list-unit-files", "--no-legend"])
    if res.returncode != 0:
        return None
    candidates: list[str] = []
    for ln in res.stdout.splitlines():
        parts = ln.split()
        if parts and "sunshine" in parts[0].lower() and parts[0].endswith(".service"):
            candidates.append(parts[0])
    if not candidates:
        return None
    for preferred in ("sunshine.service", "app-dev.lizardbyte.app.Sunshine.service"):
        if preferred in candidates:
            return preferred
    return candidates[0]


def _supports_bind_address() -> bool:
    res = _run(["sunshine", "--help"])
    text = (res.stdout or "") + (res.stderr or "")
    return "bind_address" in text


def _read_conf(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        data[k.strip()] = v.strip()
    return data


def _write_conf(path: Path, data: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{k} = {v}" for k, v in data.items()]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def configure(cfg: dict[str, Any]) -> dict[str, Any]:
    if not is_installed():
        return {"installed": False, "message": "Sunshine не установлен. Выполните: sudo python3 main.py install-system"}

    conf = _read_conf(SUNSHINE_CONF_PATH)
    conf["sunshine_name"] = str(cfg.get("hostname") or "fedora")
    conf["capture"] = "kms"
    conf["encoder"] = "vaapi"
    conf["adapter_name"] = "/dev/dri/renderD128"
    conf["origin_web_ui_allowed"] = "pc"
    bind_supported = _supports_bind_address()
    if bind_supported and cfg.get("tailscale_ip"):
        conf["bind_address"] = str(cfg["tailscale_ip"])
    _write_conf(SUNSHINE_CONF_PATH, conf)

    user = str(cfg.get("web_user") or cfg.get("rdp_user") or getpass.getuser())
    password = str(cfg.get("rdp_password") or "")
    if password:
        _run(["sunshine", "--creds", user, password])

    unit = detect_unit_name()
    if unit:
        _run(["systemctl", "--user", "daemon-reload"])
        _run(["systemctl", "--user", "enable", unit])
        _run(["systemctl", "--user", "restart", unit])

    return {
        "installed": True,
        "unit": unit,
        "bind_address_set": bool(bind_supported and cfg.get("tailscale_ip")),
        "state": status().get("state"),
    }


def status() -> dict[str, Any]:
    if not is_installed():
        return {"installed": False, "unit": None, "state": "not-installed"}
    unit = detect_unit_name()
    state = "unknown"
    if unit:
        res = _run(["systemctl", "--user", "is-active", unit])
        state = res.stdout.strip() or "inactive"
    return {"installed": True, "unit": unit, "state": state}


async def send_pin(cfg: dict[str, Any], pin: str, name: str = "iphone") -> dict[str, Any]:
    if not is_installed():
        raise RuntimeError("Sunshine не установлен.")
    clean_pin = "".join(ch for ch in str(pin) if ch.isdigit())
    if len(clean_pin) != 4:
        raise ValueError("PIN должен состоять из 4 цифр.")

    user = str(cfg.get("web_user") or cfg.get("rdp_user") or getpass.getuser())
    password = str(cfg.get("rdp_password") or "")
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    auth = aiohttp.BasicAuth(user, password)
    async with aiohttp.ClientSession(auth=auth) as session:
        async with session.post(
            f"{SUNSHINE_API_BASE}/api/pin",
            json={"pin": clean_pin, "name": name},
            ssl=ssl_ctx,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Sunshine API error ({resp.status}): {text[:200]}")
            try:
                return await resp.json(content_type=None)
            except Exception:
                return {"raw": text, "status": resp.status}
