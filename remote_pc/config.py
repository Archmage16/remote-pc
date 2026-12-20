from __future__ import annotations

import getpass
import hashlib
import hmac
import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

from . import (
    CERTS_DIR,
    CONFIG_PATH,
    KRDP_CERT_PATH,
    KRDP_ENV_PATH,
    KRDP_KEY_PATH,
    SSH_AUTHORIZED_KEYS_PATH,
    SSH_CLIENT_KEY_PATH,
    SSH_HOST_KEY_PATH,
    SSH_KNOWN_HOSTS_PATH,
    SSH_PID_PATH,
    SSH_PORT,
    SSHD_CONFIG_PATH,
)

# Unambiguous alphanumeric alphabet (no O/0/l/1/I) for easy typing on mobile.
_PW_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def _run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, capture_output=True)


def generate_friendly_password(length: int = 12) -> str:
    return "".join(secrets.choice(_PW_ALPHABET) for _ in range(length))


PBKDF2_ITERATIONS = 200_000


def hash_password(password: str, salt_hex: str | None = None) -> tuple[str, str]:
    salt = salt_hex or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS)
    return salt, dk.hex()


def verify_web_password(cfg: dict[str, Any], username: str, password: str) -> bool:
    if not hmac.compare_digest(str(username), str(cfg.get("web_user", ""))):
        return False
    salt = str(cfg.get("web_password_salt", ""))
    expected = str(cfg.get("web_password_hash", ""))
    if not salt or not expected:
        return False
    _, actual = hash_password(password, salt)
    return hmac.compare_digest(actual, expected)


def set_web_password(cfg: dict[str, Any], password: str) -> None:
    salt, digest = hash_password(password)
    cfg["web_password_salt"] = salt
    cfg["web_password_hash"] = digest


def detect_tailscale_info() -> dict[str, str]:
    ip_res = _run(["tailscale", "ip", "-4"], check=False)
    ts_ip = ip_res.stdout.strip().splitlines()[0].strip() if ip_res.returncode == 0 and ip_res.stdout.strip() else ""

    dns_name = ""
    hostname = ""
    st_res = _run(["tailscale", "status", "--json"], check=False)
    if st_res.returncode == 0 and st_res.stdout.strip():
        try:
            data = json.loads(st_res.stdout)
            self_node = data.get("Self") or {}
            dns_name = str(self_node.get("DNSName", "")).rstrip(".")
            hostname = str(self_node.get("HostName", "")).strip()
            if not ts_ip:
                ips = self_node.get("TailscaleIPs") or []
                for cand in ips:
                    if "." in cand:
                        ts_ip = cand
                        break
        except json.JSONDecodeError:
            pass

    if not ts_ip:
        raise RuntimeError("Could not detect Tailscale IPv4 address. Ensure Tailscale is running.")

    return {
        "tailscale_ip": ts_ip,
        "dns_name": dns_name,
        "hostname": hostname or (dns_name.split(".")[0] if dns_name else "fedora"),
    }


def save_config(cfg: dict[str, Any]) -> None:
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)
    os.chmod(CONFIG_PATH, 0o600)


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.is_file():
        return init_config()
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def init_config(force_regen_cert: bool = False) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if CONFIG_PATH.is_file():
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    ts = detect_tailscale_info()
    prev_ip = cfg.get("tailscale_ip")
    prev_dns = cfg.get("dns_name")

    cfg["tailscale_ip"] = ts["tailscale_ip"]
    cfg["dns_name"] = ts["dns_name"]
    cfg["hostname"] = ts["hostname"]

    if not cfg.get("ssh_user"):
        cfg["ssh_user"] = getpass.getuser()

    if not cfg.get("rdp_user"):
        cfg["rdp_user"] = cfg["ssh_user"]

    if not cfg.get("rdp_password"):
        cfg["rdp_password"] = generate_friendly_password(12)

    if cfg.get("rdp_mode") not in ("h264", "progressive"):
        cfg["rdp_mode"] = "h264"

    if not isinstance(cfg.get("rdp_quality"), int):
        cfg["rdp_quality"] = 75

    if not cfg.get("web_user"):
        cfg["web_user"] = cfg["rdp_user"]

    if not cfg.get("web_password_hash") or not cfg.get("web_password_salt"):
        set_web_password(cfg, str(cfg["rdp_password"]))

    if not cfg.get("session_secret"):
        cfg["session_secret"] = secrets.token_hex(32)

    if cfg.get("stream_preset") not in ("eco", "fast", "hd"):
        cfg["stream_preset"] = "fast"

    cfg.setdefault("portal_restore_token", "")
    cfg.setdefault("tg_token", "")
    if not isinstance(cfg.get("tg_allowed_ids"), list):
        cfg["tg_allowed_ids"] = []

    save_config(cfg)

    ip_or_dns_changed = (prev_ip and prev_ip != ts["tailscale_ip"]) or (prev_dns and prev_dns != ts["dns_name"])
    ensure_certs_and_keys(cfg, force_cert=force_regen_cert or bool(ip_or_dns_changed))
    write_krdp_env(cfg)
    write_sshd_config(cfg)
    return cfg


def ensure_certs_and_keys(cfg: dict[str, Any], force_cert: bool = False) -> None:
    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CERTS_DIR, 0o700)

    ts_ip = cfg["tailscale_ip"]
    dns_name = cfg.get("dns_name", "")
    hostname = cfg.get("hostname", "fedora")

    # KRdp TLS certificate with SAN matching Tailscale DNS and IP
    if force_cert or not KRDP_CERT_PATH.is_file() or not KRDP_KEY_PATH.is_file():
        sans = []
        if dns_name:
            sans.append(f"DNS:{dns_name}")
        if hostname and hostname != dns_name:
            sans.append(f"DNS:{hostname}")
        sans.append(f"IP:{ts_ip}")
        cn = dns_name or hostname or ts_ip
        _run(
            [
                "/usr/bin/openssl",
                "req",
                "-nodes",
                "-new",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-keyout",
                str(KRDP_KEY_PATH),
                "-out",
                str(KRDP_CERT_PATH),
                "-days",
                "3650",
                "-subj",
                f"/CN={cn}",
                "-addext",
                f"subjectAltName={','.join(sans)}",
                "-batch",
            ]
        )
    os.chmod(KRDP_KEY_PATH, 0o600)
    os.chmod(KRDP_CERT_PATH, 0o644)

    # SSH host Ed25519 key (preserve existing if present)
    host_pub = Path(f"{SSH_HOST_KEY_PATH}.pub")
    if not SSH_HOST_KEY_PATH.is_file() or not host_pub.is_file():
        for p in (SSH_HOST_KEY_PATH, host_pub):
            if p.exists():
                p.unlink()
        _run(
            [
                "/usr/bin/ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "remote-pc-host",
                "-f",
                str(SSH_HOST_KEY_PATH),
            ]
        )
    os.chmod(SSH_HOST_KEY_PATH, 0o600)
    os.chmod(host_pub, 0o644)

    # SSH client Ed25519 key (preserve existing if present)
    client_pub = Path(f"{SSH_CLIENT_KEY_PATH}.pub")
    if not SSH_CLIENT_KEY_PATH.is_file() or not client_pub.is_file():
        for p in (SSH_CLIENT_KEY_PATH, client_pub):
            if p.exists():
                p.unlink()
        _run(
            [
                "/usr/bin/ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                "remote-pc-client",
                "-f",
                str(SSH_CLIENT_KEY_PATH),
            ]
        )
    os.chmod(SSH_CLIENT_KEY_PATH, 0o600)
    os.chmod(client_pub, 0o644)

    # Ensure client pubkey is present in authorized_keys (keep any extra added keys)
    client_key_line = client_pub.read_text(encoding="utf-8").strip()
    existing_keys: list[str] = []
    if SSH_AUTHORIZED_KEYS_PATH.is_file():
        existing_keys = [
            ln.strip()
            for ln in SSH_AUTHORIZED_KEYS_PATH.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
    if client_key_line not in existing_keys:
        existing_keys.insert(0, client_key_line)
    SSH_AUTHORIZED_KEYS_PATH.write_text("\n".join(existing_keys) + "\n", encoding="utf-8")
    os.chmod(SSH_AUTHORIZED_KEYS_PATH, 0o600)

    # known_hosts pinned to Tailscale IP and MagicDNS name
    parts = host_pub.read_text(encoding="utf-8").strip().split()
    if len(parts) >= 2:
        kh_lines = [f"[{ts_ip}]:{SSH_PORT} {parts[0]} {parts[1]}"]
        if dns_name:
            kh_lines.append(f"[{dns_name}]:{SSH_PORT} {parts[0]} {parts[1]}")
        SSH_KNOWN_HOSTS_PATH.write_text("\n".join(kh_lines) + "\n", encoding="utf-8")
        os.chmod(SSH_KNOWN_HOSTS_PATH, 0o600)


def write_krdp_env(cfg: dict[str, Any]) -> None:
    lines = [
        f"KRDP_USER={cfg['rdp_user']}",
        f"KRDP_PASSWORD={cfg['rdp_password']}",
    ]
    if cfg.get("rdp_mode") == "progressive":
        lines.append("KRDP_DISABLE_H264=1")
    KRDP_ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(KRDP_ENV_PATH, 0o600)


def write_sshd_config(cfg: dict[str, Any]) -> None:
    ts_ip = cfg["tailscale_ip"]
    content = "\n".join(
        [
            f"Port {SSH_PORT}",
            f"ListenAddress {ts_ip}",
            f"HostKey {SSH_HOST_KEY_PATH}",
            f"PidFile {SSH_PID_PATH}",
            f"AuthorizedKeysFile {SSH_AUTHORIZED_KEYS_PATH} .ssh/authorized_keys",
            "UsePAM no",
            "PasswordAuthentication no",
            "KbdInteractiveAuthentication no",
            "PubkeyAuthentication yes",
            f"AllowUsers {cfg['ssh_user']}",
            "StrictModes no",
            "Subsystem sftp internal-sftp",
            "LogLevel ERROR",
            "",
        ]
    )
    SSHD_CONFIG_PATH.write_text(content, encoding="utf-8")
    os.chmod(SSHD_CONFIG_PATH, 0o600)


def add_authorized_ssh_key(pubkey: str) -> None:
    key = pubkey.strip()
    if not key or not (
        key.startswith("ssh-ed25519 ")
        or key.startswith("ssh-rsa ")
        or key.startswith("ecdsa-sha2-")
    ):
        raise ValueError("Expected an OpenSSH public key line (ssh-ed25519 / ssh-rsa / ecdsa-sha2-*).")

    CERTS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CERTS_DIR, 0o700)
    existing: list[str] = []
    if SSH_AUTHORIZED_KEYS_PATH.is_file():
        existing = [
            ln.strip()
            for ln in SSH_AUTHORIZED_KEYS_PATH.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
    if key not in existing:
        existing.append(key)
        SSH_AUTHORIZED_KEYS_PATH.write_text("\n".join(existing) + "\n", encoding="utf-8")
    os.chmod(SSH_AUTHORIZED_KEYS_PATH, 0o600)
