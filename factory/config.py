import os
import re
from pathlib import Path
from dotenv import load_dotenv
from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

FACTORY_BOT_TOKEN = os.environ.get("FACTORY_BOT_TOKEN") or os.environ.get("BOT_TOKEN", "")
MONGO_URL = os.environ.get("MONGO_URL", "")
FACTORY_DB_NAME = os.environ.get("FACTORY_DB_NAME", "tokspy_factory")

_raw_admins = os.environ.get("ADMIN_ID", "7933086359,8625825633,6641619062,8871412834")
ADMIN_IDS: set[int] = {7933086359, 8625825633, 6641619062, 8871412834}
for _a in str(_raw_admins).replace(";", ",").split(","):
    _a = _a.strip()
    if _a.isdigit():
        ADMIN_IDS.add(int(_a))

MAX_INSTANCES = int(os.environ.get("MAX_INSTANCES", "20"))
LOGS_DIR = ROOT / "logs"
LOGS_DIR.mkdir(parents=True, exist_ok=True)

# Fernet Secret Key Management
KEY_FILE = ROOT / ".factory_key"
_env_key = os.environ.get("FACTORY_SECRET_KEY")

if _env_key:
    _fernet_key = _env_key.encode("utf-8") if isinstance(_env_key, str) else _env_key
elif KEY_FILE.exists():
    try:
        _fernet_key = KEY_FILE.read_bytes().strip()
    except Exception:
        _fernet_key = Fernet.generate_key()
        KEY_FILE.write_bytes(_fernet_key)
else:
    _fernet_key = Fernet.generate_key()
    try:
        KEY_FILE.write_bytes(_fernet_key)
    except Exception:
        pass

_cipher = Fernet(_fernet_key)


def encrypt_token(token: str) -> str:
    """Encrypt a plaintext bot token."""
    if not token:
        return ""
    return _cipher.encrypt(token.strip().encode("utf-8")).decode("utf-8")


def decrypt_token(enc_token: str) -> str:
    """Decrypt an encrypted bot token."""
    if not enc_token:
        return ""
    return _cipher.decrypt(enc_token.strip().encode("utf-8")).decode("utf-8")


def mask_token(token: str) -> str:
    """Mask a token for safe UI display (e.g. 8996956...:AAH...v8Tc)."""
    if not token:
        return "N/A"
    clean = token.strip()
    if ":" in clean:
        bot_id, secret = clean.split(":", 1)
        masked_id = bot_id[:4] + "***" if len(bot_id) > 4 else bot_id
        masked_secret = secret[:3] + "..." + secret[-3:] if len(secret) > 6 else "***"
        return f"{masked_id}:{masked_secret}"
    if len(clean) > 8:
        return clean[:4] + "..." + clean[-4:]
    return "***"


def is_admin(user_id: int) -> bool:
    """Check if telegram user is an authorized factory admin."""
    return user_id in ADMIN_IDS
