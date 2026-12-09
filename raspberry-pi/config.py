import os
import secrets
import logging
from logging.handlers import RotatingFileHandler
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

CLOUD_IP = os.getenv("CLOUD_IP", "127.0.0.1")
WS_TOKEN = os.getenv("WS_TOKEN", "")
WS_URL = f"ws://{CLOUD_IP}:8000/ws"

ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
if not ADMIN_PASSWORD:
    raise RuntimeError("Thiếu biến môi trường ADMIN_PASSWORD trong file .env!")

SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
COOKIE_NAME = "pi_admin_session"
SESSION_TTL = 86400 * 7  # 7 ngày

DISPLAY_W, DISPLAY_H = 640, 480
SEND_W, SEND_H = 320, 240
MAX_IN_FLIGHT = 2

STATE_FILE = os.path.join(BASE_DIR, "pi_counter_state.json")
DB_FILE = os.path.join(BASE_DIR, "pi_history.db")
LOG_DIR = os.path.join(BASE_DIR, "logs")
SYSTEM_LOG_FILE = os.path.join(LOG_DIR, "system.log")
TEMPLATE_FILE = os.path.join(BASE_DIR, "templates", "dashboard.html")

RECORD_DIR = os.path.join(BASE_DIR, "recordings")
ARCHIVE_DIR = os.path.join(BASE_DIR, "archives")
MAX_ARCHIVE_DAYS = 7
MAX_STORAGE_GB = 18.0

os.makedirs(LOG_DIR, exist_ok=True)
os.makedirs(RECORD_DIR, exist_ok=True)
os.makedirs(ARCHIVE_DIR, exist_ok=True)

sys_logger = logging.getLogger("EdgeCounter")
sys_logger.setLevel(logging.INFO)
sys_logger.propagate = False

if not sys_logger.handlers:
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    file_handler = RotatingFileHandler(
        SYSTEM_LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)

    sys_logger.addHandler(file_handler)
    sys_logger.addHandler(console_handler)