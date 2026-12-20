#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import secrets
import sys
import time
import urllib.request

from remote_pc import KRDP_PORT, SSH_CLIENT_KEY_PATH, SSH_KNOWN_HOSTS_PATH, SSH_PORT
from remote_pc import sunshine
from remote_pc.config import (
    add_authorized_ssh_key,
    generate_friendly_password,
    init_config,
    load_config,
    save_config,
    set_web_password,
)
from remote_pc.services import (
    WEB_SERVICE,
    cleanup_web_stack,
    get_status,
    restart_all,
    setup_krdp,
    setup_sshd,
    setup_tgbot,
    setup_web,
    start_all,
    stop_all,
)


def _print_info(cfg: dict[str, object]) -> None:
    dns = cfg.get("dns_name") or cfg.get("tailscale_ip")
    ip = cfg.get("tailscale_ip")
    sun = sunshine.status()
    bot_state = "настроен" if cfg.get("tg_token") else "не настроен (python3 main.py tg-setup)"
    print("=== Удалённый доступ через Tailscale ===")
    print(f"Хост (DNS):   {dns}")
    print(f"IP:           {ip}")
    print()
    print("--- 1. Moonlight + Sunshine (60 FPS, самый быстрый) ---")
    print(f"Хост:         {ip}  (или {dns})")
    print(f"Статус:       {sun.get('state')} (unit: {sun.get('unit') or '—'})")
    print("Привязка PIN: python3 main.py moonlight-pin <4 цифры>")
    print()
    print("--- 2. Сайт WebRTC (Safari / Telegram Mini App) ---")
    print(f"URL:          https://{dns}")
    print(f"Логин:        {cfg.get('web_user')} (пароль как у RDP)")
    print(f"Пресет:       {cfg.get('stream_preset', 'fast')}")
    print()
    print("--- 3. Telegram-бот ---")
    print(f"Статус:       {bot_state}")
    print(f"Разрешённые:  {cfg.get('tg_allowed_ids')}")
    print()
    print("--- 4. RDP (KRdp для Windows / Remmina) ---")
    print(f"Адрес:        {dns}:{KRDP_PORT}  (или {ip}:{KRDP_PORT})")
    print(f"Логин:        {cfg.get('rdp_user')}")
    print(f"Пароль:       {cfg.get('rdp_password')}")
    print(f"Режим:        {cfg.get('rdp_mode')} (quality={cfg.get('rdp_quality')}, adaptive)")
    print()
    print("--- 5. SSH (по ключу Ed25519) ---")
    print(f"Команда:      ssh -p {SSH_PORT} {cfg.get('ssh_user')}@{dns}")
    print(f"Клиент-ключ:  {SSH_CLIENT_KEY_PATH}")
    print(f"Known hosts:  {SSH_KNOWN_HOSTS_PATH}")


def cmd_install_system(_args: argparse.Namespace) -> None:
    from remote_pc.system_install import run_install_system
    sys.exit(run_install_system())


def cmd_setup(_args: argparse.Namespace) -> None:
    print("1/5 Cleaning legacy services...")
    cleanup_web_stack()
    print("2/5 Initializing config, certs, and keys...")
    cfg = init_config()
    print(f"3/5 Configuring KRdp on {cfg['tailscale_ip']}:{KRDP_PORT} and SSH on :{SSH_PORT}...")
    setup_krdp(cfg)
    setup_sshd(cfg)
    print("4/5 Configuring WebRTC site (app-dev.remotepc.web.service + tailscale serve)...")
    setup_web(cfg)
    print("5/5 Configuring Sunshine & Telegram bot (if installed/configured)...")
    sun_res = sunshine.configure(cfg)
    print("  Sunshine:", sun_res)
    if cfg.get("tg_token"):
        setup_tgbot(cfg)
        print("  Telegram bot: restarted")
    else:
        print("  Telegram bot: skipped (no tg_token)")
    print("\nDone!\n")
    _print_info(cfg)


def cmd_web(_args: argparse.Namespace) -> None:
    from remote_pc.web import run_web
    run_web()


def cmd_tgbot(_args: argparse.Namespace) -> None:
    from remote_pc.tgbot import run_tgbot
    run_tgbot()


def cmd_tg_setup(args: argparse.Namespace) -> None:
    from remote_pc.tgbot import validate_token
    cfg = load_config()
    token = (args.token or getpass.getpass("Вставьте токен бота от @BotFather: ")).strip()
    if not token:
        print("Токен пуст.", file=sys.stderr)
        sys.exit(1)
    me = asyncio.run(validate_token(token))
    username = me.get("username", "unknown")
    code = f"{secrets.randbelow(1_000_000):06d}"
    cfg["tg_token"] = token
    cfg["tg_pair_code"] = code
    cfg["tg_pair_expires"] = time.time() + 600
    save_config(cfg)
    setup_tgbot(cfg)
    print(f"Бот @{username} подключён и запущен!")
    print(f"Отправьте боту в Telegram в течение 10 минут:\n  /start {code}")


def cmd_moonlight_pin(args: argparse.Namespace) -> None:
    cfg = load_config()
    res = asyncio.run(sunshine.send_pin(cfg, args.pin, args.name))
    print(json.dumps(res, ensure_ascii=False))


def cmd_selftest(args: argparse.Namespace) -> None:
    from remote_pc.web import COOKIE_NAME, make_session_token
    cfg = load_config()
    tok = make_session_token(str(cfg["session_secret"]), str(cfg.get("web_user") or getpass.getuser()))
    url = f"http://127.0.0.1:8080/api/selftest?preset={args.preset}"
    req = urllib.request.Request(url, headers={"Cookie": f"{COOKIE_NAME}={tok}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        print(resp.read().decode("utf-8"))


def cmd_status(_args: argparse.Namespace) -> None:
    print(json.dumps(get_status(load_config()), indent=2, ensure_ascii=False))


def cmd_info(_args: argparse.Namespace) -> None:
    _print_info(load_config())


def cmd_start(_args: argparse.Namespace) -> None:
    start_all()
    print(json.dumps(get_status(load_config()), indent=2, ensure_ascii=False))


def cmd_stop(_args: argparse.Namespace) -> None:
    stop_all()
    print("Stopped KRdp, SSH, web, and tgbot services.")


def cmd_restart(_args: argparse.Namespace) -> None:
    restart_all()
    print(json.dumps(get_status(load_config()), indent=2, ensure_ascii=False))


def cmd_password(args: argparse.Namespace) -> None:
    import subprocess
    cfg = load_config()
    default_user = str(cfg.get("rdp_user", getpass.getuser()))
    new_user = args.user or input(f"Новый логин [{default_user}]: ").strip() or default_user

    if args.random:
        new_pass = generate_friendly_password(12)
    elif args.password:
        new_pass = args.password
    else:
        new_pass = getpass.getpass("Новый пароль (Enter — сгенерировать): ").strip() or generate_friendly_password(12)

    cfg["rdp_user"] = new_user
    cfg["rdp_password"] = new_pass
    if args.web:
        cfg["web_user"] = new_user
        set_web_password(cfg, new_pass)
    save_config(cfg)
    setup_krdp(cfg)
    if args.web:
        subprocess.run(["systemctl", "--user", "restart", WEB_SERVICE], check=False)
    print(f"Обновлено. Логин: {new_user}  Пароль: {new_pass}" + (" (включая сайт)" if args.web else ""))


def cmd_rdp(args: argparse.Namespace) -> None:
    cfg = load_config()
    changed = False
    if args.mode:
        cfg["rdp_mode"] = args.mode
        changed = True
    if args.quality is not None:
        cfg["rdp_quality"] = max(10, min(100, args.quality))
        changed = True
    if changed:
        save_config(cfg)
        setup_krdp(cfg)
    print(
        json.dumps(
            {
                "rdp_mode": cfg["rdp_mode"],
                "rdp_quality": cfg["rdp_quality"],
                "address": f"{cfg['tailscale_ip']}:{KRDP_PORT}",
            },
            indent=2,
        )
    )


def cmd_ssh_key(_args: argparse.Namespace) -> None:
    print(SSH_CLIENT_KEY_PATH.read_text(encoding="utf-8"), end="")


def cmd_ssh_add_key(args: argparse.Namespace) -> None:
    pubkey = args.pubkey or sys.stdin.read()
    add_authorized_ssh_key(pubkey)
    print("Public key added to certs/authorized_keys.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Remote PC: Moonlight/Sunshine, WebRTC site, Telegram bot, KRdp & SSH")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("install-system", help="Install VA-API, libnice-gstreamer1, Sunshine (run with sudo)")
    sub.add_parser("setup", help="Configure KRdp, SSH, WebRTC site, Sunshine, and Telegram bot")
    sub.add_parser("web", help="Run the aiohttp WebRTC site on 127.0.0.1:8080")
    sub.add_parser("tgbot", help="Run the Telegram control bot")

    p_tg = sub.add_parser("tg-setup", help="Configure and pair the Telegram bot")
    p_tg.add_argument("--token", help="Bot token from @BotFather")

    p_pin = sub.add_parser("moonlight-pin", help="Send a 4-digit Moonlight pairing PIN to Sunshine")
    p_pin.add_argument("pin", help="4-digit PIN shown in Moonlight")
    p_pin.add_argument("--name", default="iphone", help="Client display name")

    p_st = sub.add_parser("selftest", help="Run capture+encode selftest through the running web unit")
    p_st.add_argument("--preset", default="fast", choices=("eco", "fast", "hd"))

    sub.add_parser("status", help="Show service states, encoders, and listening sockets")
    sub.add_parser("info", help="Show connection addresses and credentials")
    sub.add_parser("start", help="Start services")
    sub.add_parser("stop", help="Stop services")
    sub.add_parser("restart", help="Restart services")

    p_pw = sub.add_parser("password", help="Change or regenerate RDP (and optionally web) credentials")
    p_pw.add_argument("--user", help="Username")
    p_pw.add_argument("--password", help="Password")
    p_pw.add_argument("--random", action="store_true", help="Generate a friendly 12-char password")
    p_pw.add_argument("--web", action="store_true", help="Also update website login password")

    p_rdp = sub.add_parser("rdp", help="Show or change KRdp codec mode and quality")
    p_rdp.add_argument("--mode", choices=("h264", "progressive"), help="Video codec mode")
    p_rdp.add_argument("--quality", type=int, help="Adaptive max quality (10-100)")

    sub.add_parser("ssh-key", help="Print the private Ed25519 client key")

    p_add = sub.add_parser("ssh-add-key", help="Add an external public SSH key to authorized_keys")
    p_add.add_argument("pubkey", nargs="?", help="OpenSSH public key string (or pass via stdin)")

    args = parser.parse_args()
    dispatch = {
        "install-system": cmd_install_system,
        "setup": cmd_setup,
        "web": cmd_web,
        "tgbot": cmd_tgbot,
        "tg-setup": cmd_tg_setup,
        "moonlight-pin": cmd_moonlight_pin,
        "selftest": cmd_selftest,
        "status": cmd_status,
        "info": cmd_info,
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "password": cmd_password,
        "rdp": cmd_rdp,
        "ssh-key": cmd_ssh_key,
        "ssh-add-key": cmd_ssh_add_key,
    }
    dispatch[args.command](args)


if __name__ == "__main__":
    main()
