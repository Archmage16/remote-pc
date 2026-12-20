from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from . import (
    KRDP_CERT_PATH,
    KRDP_ENV_PATH,
    KRDP_KEY_PATH,
    KRDP_PORT,
    PROJECT_DIR,
    SSH_PORT,
    SSHD_CONFIG_PATH,
)
from . import sunshine
from .config import write_krdp_env, write_sshd_config

USER_SYSTEMD_DIR = Path.home() / ".config" / "systemd" / "user"
DESKTOP_DIR = Path.home() / ".local" / "share" / "applications"
KRDP_SERVICE = "app-org.kde.krdpserver.service"
SSHD_SERVICE = "remote-pc-sshd.service"
WEB_APP_ID = "dev.remotepc.web"
WEB_SERVICE = f"app-{WEB_APP_ID}.service"
TGBOT_SERVICE = "remote-pc-tgbot.service"
LEGACY_SERVICES = (
    "remote-pc-web.service",
    "remote-pc-guacamole.service",
    "guacamole-remote.service",
)
POD_NAME = "guacamole-pod"


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def _systemd_state(unit: str) -> str:
    res = _run(["systemctl", "--user", "is-active", unit], check=False)
    return res.stdout.strip() or "inactive"


def cleanup_web_stack() -> None:
    for svc in LEGACY_SERVICES:
        _run(["systemctl", "--user", "disable", "--now", svc], check=False)
        unit_path = USER_SYSTEMD_DIR / svc
        if unit_path.exists():
            unit_path.unlink()
    _run(["systemctl", "--user", "daemon-reload"], check=False)

    exists = _run(["podman", "pod", "exists", POD_NAME], check=False)
    if exists.returncode == 0:
        _run(["podman", "pod", "rm", "-f", POD_NAME], check=False)


def setup_krdp(cfg: dict[str, Any]) -> None:
    write_krdp_env(cfg)
    _run(
        ["flatpak", "permission-set", "kde-authorized", "remote-desktop", "org.kde.krdpserver", "yes"],
        check=False,
    )

    ts_ip = cfg["tailscale_ip"]
    quality = max(10, min(100, int(cfg.get("rdp_quality", 75))))
    override_dir = USER_SYSTEMD_DIR / f"{KRDP_SERVICE}.d"
    override_dir.mkdir(parents=True, exist_ok=True)
    override_content = f"""[Unit]
After=network-online.target

[Service]
EnvironmentFile={KRDP_ENV_PATH}
ExecStart=
ExecStart=/usr/bin/krdpserver --address {ts_ip} --port {KRDP_PORT} --adaptive-quality --quality {quality} --certificate {KRDP_CERT_PATH} --certificate-key {KRDP_KEY_PATH} -u ${{KRDP_USER}} -p ${{KRDP_PASSWORD}}
Restart=on-failure
RestartSec=3
"""
    (override_dir / "override.conf").write_text(override_content, encoding="utf-8")

    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", KRDP_SERVICE])
    _run(["systemctl", "--user", "restart", KRDP_SERVICE])


def setup_sshd(cfg: dict[str, Any]) -> None:
    write_sshd_config(cfg)
    val = _run(["/usr/bin/sshd", "-t", "-f", str(SSHD_CONFIG_PATH)], check=False)
    if val.returncode != 0:
        raise RuntimeError(f"sshd config validation failed: {val.stderr.strip() or val.stdout.strip()}")

    ts_ip = cfg["tailscale_ip"]
    USER_SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    unit_content = f"""[Unit]
Description=Remote PC Direct Rootless OpenSSH ({ts_ip}:{SSH_PORT})
After=network-online.target

[Service]
Type=simple
ExecStart=/usr/bin/sshd -D -e -f {SSHD_CONFIG_PATH}
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
"""
    (USER_SYSTEMD_DIR / SSHD_SERVICE).write_text(unit_content, encoding="utf-8")

    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", SSHD_SERVICE])
    _run(["systemctl", "--user", "restart", SSHD_SERVICE])


def setup_web(cfg: dict[str, Any]) -> None:
    # Desktop file + kde-authorized permission + app-<id>.service give portal app-id dev.remotepc.web
    DESKTOP_DIR.mkdir(parents=True, exist_ok=True)
    desktop_path = DESKTOP_DIR / f"{WEB_APP_ID}.desktop"
    main_py = PROJECT_DIR / "main.py"
    desktop_path.write_text(
        f"""[Desktop Entry]
Type=Application
Name=Remote PC Web
Exec=/usr/bin/python3 {main_py} web
NoDisplay=true
""",
        encoding="utf-8",
    )

    _run(
        ["flatpak", "permission-set", "kde-authorized", "remote-desktop", WEB_APP_ID, "yes"],
        check=False,
    )

    USER_SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    unit_content = f"""[Unit]
Description=Remote PC WebRTC Site (127.0.0.1:8080)
After=graphical-session.target

[Service]
Type=simple
WorkingDirectory={PROJECT_DIR}
ExecStart=/usr/bin/python3 {main_py} web
Restart=always
RestartSec=2
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    (USER_SYSTEMD_DIR / WEB_SERVICE).write_text(unit_content, encoding="utf-8")

    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", WEB_SERVICE])
    _run(["systemctl", "--user", "restart", WEB_SERVICE])

    ts = _run(["tailscale", "serve", "--bg", "http://127.0.0.1:8080"], check=False)
    if ts.returncode != 0:
        raise RuntimeError(f"tailscale serve failed: {(ts.stderr or ts.stdout).strip()}")


def setup_tgbot(cfg: dict[str, Any]) -> bool:
    if not cfg.get("tg_token"):
        return False
    USER_SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    main_py = PROJECT_DIR / "main.py"
    unit_content = f"""[Unit]
Description=Remote PC Telegram Bot
After=network-online.target {WEB_SERVICE}

[Service]
Type=simple
WorkingDirectory={PROJECT_DIR}
ExecStart=/usr/bin/python3 {main_py} tgbot
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
"""
    (USER_SYSTEMD_DIR / TGBOT_SERVICE).write_text(unit_content, encoding="utf-8")
    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", TGBOT_SERVICE])
    _run(["systemctl", "--user", "restart", TGBOT_SERVICE])
    return True


def start_all() -> None:
    units = [KRDP_SERVICE, SSHD_SERVICE, WEB_SERVICE]
    if (USER_SYSTEMD_DIR / TGBOT_SERVICE).exists():
        units.append(TGBOT_SERVICE)
    _run(["systemctl", "--user", "start", *units], check=False)


def stop_all() -> None:
    _run(["systemctl", "--user", "stop", KRDP_SERVICE, SSHD_SERVICE, WEB_SERVICE, TGBOT_SERVICE], check=False)


def restart_all() -> None:
    units = [KRDP_SERVICE, SSHD_SERVICE, WEB_SERVICE]
    if (USER_SYSTEMD_DIR / TGBOT_SERVICE).exists():
        units.append(TGBOT_SERVICE)
    _run(["systemctl", "--user", "restart", *units], check=False)


def get_listening_sockets() -> list[str]:
    res = _run(["ss", "-tln"], check=False)
    lines = []
    for ln in res.stdout.splitlines():
        for port in (KRDP_PORT, SSH_PORT, 8080, 47984, 47989, 47990):
            if f":{port} " in ln or f":{port}\t" in ln:
                parts = ln.split()
                if len(parts) >= 4:
                    lines.append(parts[3])
                break
    return sorted(set(lines))


def _gst_exists(element: str) -> bool:
    return _run(["gst-inspect-1.0", "--exists", element], check=False).returncode == 0


def get_status(cfg: dict[str, Any]) -> dict[str, Any]:
    ts_serve = _run(["tailscale", "serve", "status"], check=False)
    ts_serve_raw = (ts_serve.stdout + " " + ts_serve.stderr).strip()
    return {
        "tailscale_ip": cfg.get("tailscale_ip"),
        "dns_name": cfg.get("dns_name"),
        "krdp": _systemd_state(KRDP_SERVICE),
        "sshd": _systemd_state(SSHD_SERVICE),
        "web": _systemd_state(WEB_SERVICE),
        "tgbot": _systemd_state(TGBOT_SERVICE) if cfg.get("tg_token") else "not-configured",
        "sunshine": sunshine.status(),
        "rdp_mode": cfg.get("rdp_mode"),
        "rdp_quality": cfg.get("rdp_quality"),
        "stream_preset": cfg.get("stream_preset", "fast"),
        "has_va_encoder": _gst_exists("vah264enc") and _gst_exists("vapostproc"),
        "has_webrtc_nice": _gst_exists("nicesrc"),
        "listening": get_listening_sockets(),
        "tailscale_serve": ts_serve_raw or "No serve config",
    }
