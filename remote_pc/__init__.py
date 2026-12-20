from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_DIR / "config.json"
CERTS_DIR = PROJECT_DIR / "certs"

KRDP_CERT_PATH = CERTS_DIR / "krdp.crt"
KRDP_KEY_PATH = CERTS_DIR / "krdp.key"
KRDP_ENV_PATH = CERTS_DIR / "krdp.env"

SSH_HOST_KEY_PATH = CERTS_DIR / "ssh_host_ed25519_key"
SSH_CLIENT_KEY_PATH = CERTS_DIR / "ssh_client_ed25519"
SSH_AUTHORIZED_KEYS_PATH = CERTS_DIR / "authorized_keys"
SSH_KNOWN_HOSTS_PATH = CERTS_DIR / "known_hosts"
SSH_PID_PATH = CERTS_DIR / "sshd.pid"
SSHD_CONFIG_PATH = CERTS_DIR / "sshd_config"

KRDP_PORT = 3389
SSH_PORT = 2222
