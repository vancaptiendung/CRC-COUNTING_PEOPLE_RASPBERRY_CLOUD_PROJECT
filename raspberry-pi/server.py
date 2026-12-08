from dotenv import load_dotenv
load_dotenv()  # Nạp biến từ file .env

from picamera2 import Picamera2
from fastapi import FastAPI, Request, Response, HTTPException, Depends, Query
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse
from pydantic import BaseModel
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
import logging
import cv2
import numpy as np
import websockets
import asyncio
import sqlite3
import struct
import csv
import io
import json
import os
import hmac
import hashlib
import secrets
import time
import datetime
import threading
import queue
import uvicorn
from collections import deque

# --- NẠP CẤU HÌNH TỪ BIẾN MÔI TRƯỜNG (.env) ---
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
STATE_FILE = "pi_counter_state.json"
DB_FILE = "pi_history.db"
LOG_DIR = "logs"
SYSTEM_LOG_FILE = os.path.join(LOG_DIR, "system.log")

stop_event = threading.Event()
settings_lock = threading.Lock()
db_lock = threading.Lock()

# --- LỚP 2: CẤU HÌNH SYSTEM LOGGING CHUẨN (ROTATING FILE) ---
os.makedirs(LOG_DIR, exist_ok=True)
sys_logger = logging.getLogger("EdgeCounter")
sys_logger.setLevel(logging.INFO)
sys_logger.propagate = False

if not sys_logger.handlers:
    log_formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )
    # Giới hạn 5MB/file, lưu tối đa 3 bản sao lưu để bảo vệ thẻ nhớ SD
    file_handler = RotatingFileHandler(
        SYSTEM_LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(log_formatter)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(log_formatter)

    sys_logger.addHandler(file_handler)
    sys_logger.addHandler(console_handler)

# --- LỚP 1: CƠ SỞ DỮ LIỆU SQLITE (NGHIỆP VỤ & KIỂM TOÁN) ---
def init_db():
    with db_lock:
        conn = sqlite3.connect(DB_FILE)
        conn.execute("PRAGMA journal_mode=WAL;")
        # Bảng 1: Chỉ lưu dữ liệu ra/vào phục vụ thống kê & xuất báo cáo
        conn.execute("""
            CREATE TABLE IF NOT EXISTS traffic_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                log_time TEXT NOT NULL,
                event_type TEXT NOT NULL,
                detail TEXT NOT NULL,
                in_count INTEGER NOT NULL,
                out_count INTEGER NOT NULL,
                room_count INTEGER NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_traffic_date ON traffic_logs(log_date);")

        # Bảng 2: Nhật ký kiểm toán thao tác của Admin & lịch vận hành
        conn.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                log_time TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_date ON audit_logs(log_date);")

        # Bảng 3: Tổng kết chốt sổ cuối ngày (18:00)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS daily_summaries (
                log_date TEXT PRIMARY KEY,
                total_in INTEGER NOT NULL,
                total_out INTEGER NOT NULL,
                remaining_room INTEGER NOT NULL,
                disconnect_count INTEGER NOT NULL,
                archived_at TEXT NOT NULL
            )
        """)
        conn.commit()
        conn.close()

init_db()

def record_traffic_event(event_type: str, detail: str, c_in: int, c_out: int, c_room: int):
    """Ghi sự kiện đếm người (IN / OUT / MANUAL) vào SQLite"""
    try:
        now = datetime.datetime.now()
        with db_lock:
            conn = sqlite3.connect(DB_FILE)
            conn.execute(
                "INSERT INTO traffic_logs (log_date, log_time, event_type, detail, in_count, out_count, room_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"), event_type, detail, c_in, c_out, c_room)
            )
            conn.commit()
            conn.close()
    except Exception as e:
        sys_logger.error(f"Lỗi ghi traffic_logs vào SQLite: {e}")

def record_audit_event(actor: str, action: str):
    """Ghi nhật ký kiểm toán thay đổi cấu hình / vận hành"""
    try:
        now = datetime.datetime.now()
        with db_lock:
            conn = sqlite3.connect(DB_FILE)
            conn.execute(
                "INSERT INTO audit_logs (log_date, log_time, actor, action) VALUES (?, ?, ?, ?)",
                (now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"), actor, action)
            )
            conn.commit()
            conn.close()
    except Exception as e:
        sys_logger.error(f"Lỗi ghi audit_logs vào SQLite: {e}")

def count_today_disconnects(target_date: str) -> int:
    """Đếm số lần mất kết nối mạng trong ngày từ file system.log"""
    count = 0
    try:
        if os.path.exists(SYSTEM_LOG_FILE):
            with open(SYSTEM_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if line.startswith(target_date) and "Mất kết nối Cloud AI" in line:
                        count += 1
    except Exception:
        pass
    return count

def archive_daily_summary(c_in: int, c_out: int, c_room: int, target_date: str | None = None):
    """Chốt sổ tổng kết cuối ngày vào SQLite trước khi reset lúc 18:00"""
    try:
        now = datetime.datetime.now()
        if not target_date:
            target_date = now.strftime("%Y-%m-%d")
        archived_at = now.strftime("%Y-%m-%d %H:%M:%S")
        disc_count = count_today_disconnects(target_date)

        with db_lock:
            conn = sqlite3.connect(DB_FILE)
            conn.execute("""
                INSERT INTO daily_summaries (log_date, total_in, total_out, remaining_room, disconnect_count, archived_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(log_date) DO UPDATE SET
                    total_in = excluded.total_in,
                    total_out = excluded.total_out,
                    remaining_room = excluded.remaining_room,
                    disconnect_count = excluded.disconnect_count,
                    archived_at = excluded.archived_at
            """, (target_date, c_in, c_out, c_room, disc_count, archived_at))
            conn.commit()
            conn.close()
        sys_logger.info(f"Đã chốt sổ ngày {target_date}: IN={c_in}, OUT={c_out}, ROOM={c_room}, Mất mạng={disc_count}")
    except Exception as e:
        sys_logger.error(f"Lỗi chốt sổ cuối ngày: {e}")

# --- CHỐNG BRUTE-FORCE ĐĂNG NHẬP ---
login_attempts: dict[str, list] = {}
login_lock = threading.Lock()
MAX_FAIL_ATTEMPTS = 5
LOCKOUT_SECONDS = 300

def check_rate_limit(ip: str):
    now = time.time()
    with login_lock:
        record = login_attempts.get(ip)
        if record and record[1] > now:
            remain = int(record[1] - now)
            raise HTTPException(status_code=429, detail=f"Thử sai quá nhiều lần. Vui lòng đợi {remain}s.")

def record_login_failure(ip: str):
    now = time.time()
    with login_lock:
        count, _ = login_attempts.get(ip, [0, 0])
        count += 1
        lock_until = (now + LOCKOUT_SECONDS) if count >= MAX_FAIL_ATTEMPTS else 0
        login_attempts[ip] = [count, lock_until]

def clear_login_failure(ip: str):
    with login_lock:
        login_attempts.pop(ip, None)

# --- XÁC THỰC TOKEN CÓ THỜI HẠN (HMAC-SHA256) ---
def create_session_token() -> str:
    expires_at = str(int(time.time()) + SESSION_TTL)
    sig = hmac.new(SECRET_KEY.encode(), f"admin:{expires_at}".encode(), hashlib.sha256).hexdigest()
    return f"{expires_at}.{sig}"

def is_admin_request(request: Request) -> bool:
    token = request.cookies.get(COOKIE_NAME)
    if not token or "." not in token:
        return False
    expires_at, sig = token.split(".", 1)
    if not expires_at.isdigit() or int(expires_at) < int(time.time()):
        return False
    expected_sig = hmac.new(SECRET_KEY.encode(), f"admin:{expires_at}".encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected_sig)

def require_admin(request: Request):
    if request.headers.get("X-Requested-With") != "XMLHttpRequest":
        raise HTTPException(status_code=403, detail="Invalid CSRF header")
    if not is_admin_request(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

# --- QUẢN LÝ LƯU TRỮ TRẠNG THÁI ---
def load_saved_state():
    default_state = {
        "flip_camera": True,
        "swap_direction": False,
        "line_x": DISPLAY_W // 2,
        "auto_schedule": True,
        "total_in": 0,
        "total_out": 0,
        "in_room": 0
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
                default_state.update(saved)
        except Exception as e:
            sys_logger.warning(f"Không thể đọc file cấu hình cũ: {e}")
    return default_state

saved_data = load_saved_state()

config_state = {
    "flip_camera": saved_data["flip_camera"],
    "swap_direction": saved_data["swap_direction"],
    "line_x": saved_data["line_x"],
    "auto_schedule": saved_data["auto_schedule"]
}

def persist_state():
    try:
        with settings_lock:
            cfg = dict(config_state)
        with counter.lock:
            counts = {
                "total_in": counter.total_in,
                "total_out": counter.total_out,
                "in_room": counter.in_room
            }
        data = {**cfg, **counts}
        tmp_file = STATE_FILE + ".tmp"
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp_file, STATE_FILE)
    except Exception as e:
        sys_logger.error(f"Lỗi lưu trạng thái xuống JSON: {e}")

# --- CLASS ĐẾM NGƯỜI THEO QUÁN TÍNH ---
class PeopleCounter:
    def __init__(self, init_in=0, init_out=0, init_room=0, max_disappeared=20, max_distance=220):
        self.trackable_objects = {}
        self.next_object_id = 0
        self.max_disappeared = max_disappeared
        self.max_distance = max_distance
        self.total_in = init_in
        self.total_out = init_out
        self.in_room = init_room
        self.lock = threading.Lock()

    def _get_zone(self, cx, line_x, swap_direction):
        if not swap_direction:
            return "INSIDE" if cx < line_x else "OUTSIDE"
        return "OUTSIDE" if cx < line_x else "INSIDE"

    def clear_tracks(self):
        with self.lock:
            self.trackable_objects.clear()

    def reset_counts(self, actor: str = "SYSTEM", reason: str = "Reset bộ đếm về 0"):
        with self.lock:
            self.total_in = 0
            self.total_out = 0
            self.in_room = 0
            self.trackable_objects.clear()
        persist_state()
        record_audit_event(actor, reason)

    def adjust_manual(self, target: str, delta: int):
        changed = False
        with self.lock:
            old_in, old_out = self.total_in, self.total_out
            if target == "in":
                self.total_in = max(self.total_out, self.total_in + delta)
                self.in_room = max(0, self.total_in - self.total_out)
            elif target == "out":
                self.total_out = min(max(0, self.total_out + delta), self.total_in)
                self.in_room = max(0, self.total_in - self.total_out)
            c_in, c_out, c_room = self.total_in, self.total_out, self.in_room
            changed = (c_in != old_in or c_out != old_out)

        if changed:
            persist_state()
            sign = "+" if delta > 0 else ""
            label = "VÀO (IN)" if target == "in" else "RA (OUT)"
            record_traffic_event("MANUAL_ADJUST", f"Admin chỉnh tay {label}: {sign}{delta}", c_in, c_out, c_room)
            record_audit_event("ADMIN", f"Chỉnh tay số người {label}: {sign}{delta} (Hiện tại: {c_in}/{c_out}/{c_room})")

    def update(self, objects, line_x, swap_direction):
        current_centroids = []
        for obj in objects:
            x, y, w, h = obj["x"], obj["y"], obj["w"], obj["h"]
            cx = int(x + w / 2.0)
            cy = int(y + h / 2.0)
            current_centroids.append((cx, cy, x, y, w, h))

        traffic_events = []
        with self.lock:
            matches = []
            for i, (cx, cy, *_) in enumerate(current_centroids):
                for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                    pred_cx = old_cx + dx * (disappeared + 1)
                    pred_cy = old_cy + dy * (disappeared + 1)
                    dist = np.hypot(cx - pred_cx, cy - pred_cy)
                    matches.append((dist, i, obj_id))

            matches.sort(key=lambda item: item[0])

            used_centroids, used_ids = set(), set()
            updated = {}
            active_boxes = []

            for dist, i, obj_id in matches:
                if dist > self.max_distance or i in used_centroids or obj_id in used_ids:
                    continue

                cx, cy, x, y, w, h = current_centroids[i]
                old_cx, old_cy, _, _, zone_hist, _ = self.trackable_objects[obj_id]
                dx, dy = cx - old_cx, cy - old_cy

                zone = self._get_zone(cx, line_x, swap_direction)
                if not zone_hist or zone_hist[-1] != zone:
                    zone_hist.append(zone)

                updated[obj_id] = (cx, cy, dx, dy, zone_hist, 0)
                active_boxes.append((obj_id, x, y, w, h, cx, cy))
                used_centroids.add(i)
                used_ids.add(obj_id)

            for i, (cx, cy, x, y, w, h) in enumerate(current_centroids):
                if i not in used_centroids:
                    zone = self._get_zone(cx, line_x, swap_direction)
                    obj_id = self.next_object_id
                    self.next_object_id += 1
                    updated[obj_id] = (cx, cy, 0, 0, deque([zone], maxlen=10), 0)
                    active_boxes.append((obj_id, x, y, w, h, cx, cy))
                    used_ids.add(obj_id)

            for obj_id, (cx, cy, dx, dy, zone_hist, disappeared) in list(updated.items()):
                if disappeared == 0:
                    comp = []
                    for z in zone_hist:
                        if not comp or comp[-1] != z:
                            comp.append(z)

                    if "OUTSIDE" in comp and "INSIDE" in comp:
                        idx_out = comp.index("OUTSIDE")
                        idx_in = comp.index("INSIDE")

                        if idx_out < idx_in:
                            self.total_in += 1
                            self.in_room = max(0, self.in_room + 1)
                            updated[obj_id] = (cx, cy, dx, dy, deque(["INSIDE"], maxlen=10), 0)
                            traffic_events.append(("PERSON_IN", f"Người vào phòng (Track #{obj_id})", self.total_in, self.total_out, self.in_room))
                        elif idx_in < idx_out and self.in_room > 0:
                            self.total_out += 1
                            self.in_room = max(0, self.in_room - 1)
                            updated[obj_id] = (cx, cy, dx, dy, deque(["OUTSIDE"], maxlen=10), 0)
                            traffic_events.append(("PERSON_OUT", f"Người rời phòng (Track #{obj_id})", self.total_in, self.total_out, self.in_room))

            for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                if obj_id not in used_ids:
                    disappeared += 1
                    if disappeared <= self.max_disappeared:
                        updated[obj_id] = (old_cx, old_cy, dx, dy, zone_hist, disappeared)

            self.trackable_objects = updated
            res = (active_boxes, self.total_in, self.total_out, self.in_room)

        if traffic_events:
            persist_state()
            for ev_type, detail, ci, co, cr in traffic_events:
                record_traffic_event(ev_type, detail, ci, co, cr)
        return res

counter = PeopleCounter(
    init_in=saved_data["total_in"],
    init_out=saved_data["total_out"],
    init_room=saved_data["in_room"]
)

# --- QUẢN LÝ CAMERA & LỊCH HOẠT ĐỘNG ---
picam2 = Picamera2()
cam_config = picam2.create_video_configuration(
    main={"size": (DISPLAY_W, DISPLAY_H), "format": "BGR888"},
    sensor={"output_size": (1640, 1232)}
)
picam2.configure(cam_config)

camera_active = False
manual_override_period = None
camera_lock = threading.Lock()
ws_connected = False

def is_sleep_hours() -> bool:
    hour = datetime.datetime.now().hour
    return hour >= 18 or hour < 6

def build_standby_frame() -> bytes:
    img = np.zeros((DISPLAY_H, DISPLAY_W, 3), dtype=np.uint8)
    img[:] = (19, 26, 42)
    cv2.putText(img, "CAMERA DANG TAT (NGHI 18:00 - 06:00)", (95, 225),
                cv2.FONT_HERSHEY_SIMPLEX, 0.72, (56, 189, 248), 2)
    cv2.putText(img, "Tu dong bat lai luc 06:00 sang", (165, 265),
                cv2.FONT_HERSHEY_SIMPLEX, 0.58, (148, 163, 184), 1)
    _, buf = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
    return buf.tobytes()

STANDBY_FRAME_BYTES = build_standby_frame()

latest_drawn_frame = STANDBY_FRAME_BYTES
frame_lock = threading.Lock()
new_frame_event = threading.Event()
latest_boxes = []
boxes_lock = threading.Lock()

def set_camera_power(turn_on: bool, reset_on_off: bool = False, actor: str = "SYSTEM", reason: str = ""):
    global camera_active, latest_drawn_frame
    with camera_lock:
        if turn_on and not camera_active:
            try:
                picam2.start()
                time.sleep(1.0)
                camera_active = True
                msg = reason or "Bật camera hoạt động"
                sys_logger.info(msg)
                record_audit_event(actor, msg)
            except Exception as e:
                sys_logger.error(f"Lỗi phần cứng khi bật camera: {e}")
        elif not turn_on and camera_active:
            try:
                picam2.stop()
            except Exception as e:
                sys_logger.error(f"Lỗi khi dừng camera: {e}")
            camera_active = False
            with boxes_lock:
                latest_boxes.clear()
            with frame_lock:
                latest_drawn_frame = STANDBY_FRAME_BYTES
            new_frame_event.set()
            msg = reason or "Tắt camera"
            sys_logger.info(msg)
            record_audit_event(actor, msg)

            if reset_on_off:
                with counter.lock:
                    c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
                archive_daily_summary(c_in, c_out, c_room)
                counter.reset_counts(actor=actor, reason="Chốt sổ & reset bộ đếm về 0 khi tắt camera")
        elif not turn_on and not camera_active:
            with frame_lock:
                latest_drawn_frame = STANDBY_FRAME_BYTES
            new_frame_event.set()
            if reset_on_off:
                with counter.lock:
                    c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
                if c_in > 0 or c_out > 0 or c_room > 0:
                    archive_daily_summary(c_in, c_out, c_room)
                    counter.reset_counts(actor=actor, reason="Chốt sổ & reset dữ liệu tồn khi khởi động trong giờ nghỉ")

with settings_lock:
    init_sched = config_state["auto_schedule"]

if init_sched and is_sleep_hours():
    sys_logger.info("Dịch vụ khởi động trong khung giờ nghỉ (18:00–06:00).")
    set_camera_power(False, reset_on_off=True, actor="SYSTEM", reason="Khởi động trong giờ nghỉ -> Giữ camera tắt")
else:
    set_camera_power(True, actor="SYSTEM", reason="Dịch vụ khởi động & bật camera")

# --- QUẢN LÝ THỐNG KÊ & LỊCH TỰ ĐỘNG ---
lost_frames_in_sec = 0
processed_fps = 0
latest_e2e_ms = 0.0
stats_history = deque(maxlen=60)
stats_lock = threading.Lock()
last_drop_log_ts = 0.0

def record_loss(count=1):
    global lost_frames_in_sec
    with stats_lock:
        lost_frames_in_sec += count

def stats_and_schedule_worker():
    global lost_frames_in_sec, processed_fps, manual_override_period, last_drop_log_ts
    while not stop_event.is_set():
        now_str = time.strftime("%H:%M:%S", time.localtime())
        with stats_lock:
            cur_lost = lost_frames_in_sec
            cur_fps = processed_fps
            stats_history.append({
                "time": now_str,
                "lost": cur_lost,
                "fps": cur_fps
            })
            lost_frames_in_sec = 0
            processed_fps = 0

        # Ghi vào system.log nếu nghẽn mạng làm rớt nhiều frame (giới hạn 1 lần / 30 giây)
        if camera_active and ws_connected and cur_lost >= 8:
            now_ts = time.time()
            if now_ts - last_drop_log_ts >= 30:
                last_drop_log_ts = now_ts
                sys_logger.warning(f"Nghẽn băng thông Tailscale: bỏ qua {cur_lost} frame/s (FPS AI={cur_fps})")

        with settings_lock:
            auto_sched = config_state["auto_schedule"]

        current_sleep = is_sleep_hours()
        if manual_override_period is not None and manual_override_period != current_sleep:
            manual_override_period = None

        if auto_sched and manual_override_period is None:
            if current_sleep and camera_active:
                set_camera_power(False, reset_on_off=True, actor="SCHEDULE", reason="Tự động tắt camera theo lịch 18:00")
            elif not current_sleep and not camera_active:
                set_camera_power(True, actor="SCHEDULE", reason="Tự động bật camera theo lịch 06:00")

        stop_event.wait(1.0)

threading.Thread(target=stats_and_schedule_worker, daemon=True).start()

upload_queue = queue.Queue(maxsize=1)
current_frame_id = 0

# --- WORKER WEBSOCKET BẤT ĐỒNG BỘ ---
async def ws_client_loop():
    global processed_fps, latest_e2e_ms, ws_connected
    scale_x = DISPLAY_W / SEND_W
    scale_y = DISPLAY_H / SEND_H
    disconnect_logged = False

    while not stop_event.is_set():
        try:
            async with websockets.connect(
                WS_URL,
                additional_headers={"Authorization": f"Bearer {WS_TOKEN}"},
                ping_interval=10,
                ping_timeout=10,
                max_size=2**20,
                compression=None
            ) as ws:
                ws_connected = True
                if disconnect_logged:
                    sys_logger.info("Đã khôi phục kết nối WebSocket tới Cloud AI.")
                    disconnect_logged = False
                else:
                    sys_logger.info("Kết nối WebSocket tới Cloud AI thành công.")

                in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)

                async def send_loop():
                    loop = asyncio.get_running_loop()
                    while not stop_event.is_set():
                        await in_flight.acquire()
                        packet = await loop.run_in_executor(None, upload_queue.get)
                        if packet is None or stop_event.is_set():
                            break
                        await ws.send(packet)

                async def recv_loop():
                    global processed_fps, latest_e2e_ms
                    while not stop_event.is_set():
                        msg = await ws.recv()
                        in_flight.release()
                        if not camera_active:
                            continue

                        data = json.loads(msg)
                        scaled_objects = []
                        for obj in data.get("objects", []):
                            scaled_objects.append({
                                "x": int(obj["x"] * scale_x),
                                "y": int(obj["y"] * scale_y),
                                "w": int(obj["w"] * scale_x),
                                "h": int(obj["h"] * scale_y),
                            })

                        with settings_lock:
                            line_x = config_state["line_x"]
                            swap_dir = config_state["swap_direction"]

                        active_boxes, _, _, _ = counter.update(scaled_objects, line_x, swap_dir)
                        with boxes_lock:
                            latest_boxes.clear()
                            latest_boxes.extend(active_boxes)

                        t_capture = data.get("t_capture", 0)
                        if t_capture:
                            e2e_ms = round((time.perf_counter() - t_capture) * 1000, 1)
                            with stats_lock:
                                processed_fps += 1
                                latest_e2e_ms = e2e_ms

                await asyncio.gather(send_loop(), recv_loop())

        except Exception as e:
            ws_connected = False
            if not stop_event.is_set():
                if not disconnect_logged:
                    sys_logger.error(f"Mất kết nối Cloud AI — không gửi được ảnh ({type(e).__name__}: {e})")
                    disconnect_logged = True
                record_loss(1)
                await asyncio.sleep(1.5)
        finally:
            ws_connected = False

def start_ws_thread():
    asyncio.run(ws_client_loop())

threading.Thread(target=start_ws_thread, daemon=True).start()

# --- WORKER CHỤP CAMERA & HIỂN THỊ LOCAL ---
def camera_capture_worker():
    global current_frame_id, latest_drawn_frame
    while not stop_event.is_set():
        if not camera_active:
            stop_event.wait(0.5)
            continue

        try:
            t_capture = time.perf_counter()
            frame = picam2.capture_array("main")
            frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

            with settings_lock:
                do_flip = config_state["flip_camera"]
                line_x = config_state["line_x"]
                swap_dir = config_state["swap_direction"]

            if do_flip:
                frame = cv2.flip(frame, -1)

            small_frame = cv2.resize(frame, (SEND_W, SEND_H), interpolation=cv2.INTER_AREA)
            _, img_encoded = cv2.imencode('.jpg', small_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 55])

            current_frame_id += 1
            header = struct.pack("!Id", current_frame_id, t_capture)
            packet = header + img_encoded.tobytes()

            if upload_queue.full():
                try:
                    upload_queue.get_nowait()
                    record_loss(1)
                except queue.Empty:
                    pass
            upload_queue.put(packet)

            cv2.line(frame, (line_x, 0), (line_x, DISPLAY_H), (0, 230, 118), 2)
            left_label = "OUTSIDE" if swap_dir else "INSIDE"
            right_label = "INSIDE" if swap_dir else "OUTSIDE"
            cv2.putText(frame, f"<-- {left_label}", (max(10, line_x - 125), 28),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 230, 118), 2)
            cv2.putText(frame, f"{right_label} -->", (min(DISPLAY_W - 135, line_x + 12), 28),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 230, 118), 2)

            with boxes_lock:
                boxes_snapshot = list(latest_boxes)
            for obj_id, x, y, w, h, cx, cy in boxes_snapshot:
                cv2.rectangle(frame, (x, y), (x + w, y + h), (56, 189, 248), 2)
                cv2.circle(frame, (cx, cy), 4, (244, 63, 94), -1)
                cv2.putText(frame, f"ID:{obj_id}", (x, max(y - 8, 15)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.55, (56, 189, 248), 2)

            with counter.lock:
                c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room

            info_text = f"IN: {c_in}   |   OUT: {c_out}   |   IN ROOM: {c_room}"
            cv2.rectangle(frame, (0, DISPLAY_H - 34), (DISPLAY_W, DISPLAY_H), (15, 23, 42), -1)
            cv2.putText(frame, info_text, (16, DISPLAY_H - 11),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.6, (226, 232, 240), 2)

            _, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
            with frame_lock:
                latest_drawn_frame = buffer.tobytes()
            new_frame_event.set()

            time.sleep(0.025)
        except Exception as e:
            if not stop_event.is_set() and camera_active:
                sys_logger.error(f"Lỗi luồng chụp camera: {e}")
            time.sleep(0.1)

threading.Thread(target=camera_capture_worker, daemon=True).start()

# --- LIFESPAN THOÁT MƯỢT MÀ ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    sys_logger.info("Nhận tín hiệu dừng dịch vụ (Shutdown)...")
    stop_event.set()
    new_frame_event.set()
    try:
        upload_queue.put_nowait(None)
    except Exception:
        pass
    try:
        if camera_active:
            picam2.stop()
    except Exception:
        pass

app = FastAPI(lifespan=lifespan)

# --- MODELS & API XÁC THỰC ---
class LoginRequest(BaseModel):
    password: str

class SettingsUpdate(BaseModel):
    flip_camera: bool | None = None
    swap_direction: bool | None = None
    line_x: int | None = None
    auto_schedule: bool | None = None

class CameraPowerUpdate(BaseModel):
    turn_on: bool

class ManualCountUpdate(BaseModel):
    target: str
    delta: int

@app.post("/api/login")
async def login(data: LoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    check_rate_limit(client_ip)

    if hmac.compare_digest(data.password, ADMIN_PASSWORD):
        clear_login_failure(client_ip)
        response.set_cookie(
            key=COOKIE_NAME,
            value=create_session_token(),
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL
        )
        sys_logger.info(f"Admin đăng nhập thành công từ IP {client_ip}")
        record_audit_event("ADMIN", f"Đăng nhập quản trị thành công (IP: {client_ip})")
        return {"status": "ok"}

    record_login_failure(client_ip)
    sys_logger.warning(f"Đăng nhập quản trị thất bại từ IP {client_ip}")
    await asyncio.sleep(1.0)
    raise HTTPException(status_code=401, detail="Sai mật khẩu quản trị!")

@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME)
    return {"status": "ok"}

# --- API QUẢN TRỊ (YÊU CẦU ĐĂNG NHẬP) ---
@app.post("/api/camera_power", dependencies=[Depends(require_admin)])
async def toggle_camera_power(data: CameraPowerUpdate):
    global manual_override_period
    manual_override_period = is_sleep_hours()
    action_text = "BẬT camera thủ công" if data.turn_on else "TẮT camera thủ công"
    set_camera_power(data.turn_on, reset_on_off=(not data.turn_on), actor="ADMIN", reason=action_text)
    return {"camera_active": camera_active}

@app.post("/api/settings", dependencies=[Depends(require_admin)])
async def update_settings(data: SettingsUpdate):
    global manual_override_period
    changes = []
    with settings_lock:
        if data.flip_camera is not None and data.flip_camera != config_state["flip_camera"]:
            config_state["flip_camera"] = data.flip_camera
            counter.clear_tracks()
            changes.append(f"Xoay 180° -> {'BẬT' if data.flip_camera else 'TẮT'}")
        if data.swap_direction is not None and data.swap_direction != config_state["swap_direction"]:
            config_state["swap_direction"] = data.swap_direction
            counter.clear_tracks()
            changes.append("Đảo hướng Trong/Ngoài")
        if data.line_x is not None:
            new_x = max(40, min(DISPLAY_W - 40, data.line_x))
            if new_x != config_state["line_x"]:
                config_state["line_x"] = new_x
                changes.append(f"Vạch X -> {new_x}px")
        if data.auto_schedule is not None and data.auto_schedule != config_state["auto_schedule"]:
            config_state["auto_schedule"] = data.auto_schedule
            manual_override_period = None
            changes.append(f"Lịch nghỉ 18h-6h -> {'BẬT' if data.auto_schedule else 'TẮT'}")
        cfg = dict(config_state)

    if changes:
        persist_state()
        record_audit_event("ADMIN", "Chỉnh cấu hình: " + ", ".join(changes))
    return cfg

@app.post("/api/manual_count", dependencies=[Depends(require_admin)])
async def manual_count(data: ManualCountUpdate):
    if data.target in ("in", "out"):
        counter.adjust_manual(data.target, data.delta)
    with counter.lock:
        return {"in": counter.total_in, "out": counter.total_out, "room": counter.in_room}

@app.post("/api/reset_counts", dependencies=[Depends(require_admin)])
async def reset_counts():
    counter.reset_counts(actor="ADMIN", reason="Nhấn Reset thủ công toàn bộ số đếm về 0")
    with boxes_lock:
        latest_boxes.clear()
    return {"status": "ok"}

# --- API TRA CỨU DỮ LIỆU SQLITE & SYSTEM LOG (CHỈ ADMIN) ---
@app.get("/api/history")
async def get_history(request: Request, date: str = Query(default="")):
    if not is_admin_request(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    target_date = date.strip() or today_str

    with db_lock:
        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row

        sum_row = conn.execute(
            "SELECT * FROM daily_summaries WHERE log_date = ?", (target_date,)
        ).fetchone()

        traffic_rows = conn.execute(
            "SELECT id, log_time, event_type, detail, in_count, out_count, room_count FROM traffic_logs WHERE log_date = ? ORDER BY id DESC LIMIT 500",
            (target_date,)
        ).fetchall()

        audit_rows = conn.execute(
            "SELECT id, log_time, actor, action FROM audit_logs WHERE log_date = ? ORDER BY id DESC LIMIT 300",
            (target_date,)
        ).fetchall()
        conn.close()

    summary = dict(sum_row) if sum_row else None
    if summary is None and target_date == today_str:
        with counter.lock:
            c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
        summary = {
            "log_date": today_str,
            "total_in": c_in,
            "total_out": c_out,
            "remaining_room": c_room,
            "disconnect_count": count_today_disconnects(today_str),
            "archived_at": "Đang theo dõi (Chốt sổ lúc 18:00)"
        }

    return {
        "date": target_date,
        "summary": summary,
        "traffic": [dict(r) for r in traffic_rows],
        "audit": [dict(r) for r in audit_rows]
    }

@app.get("/api/system_log")
async def get_system_log(request: Request, lines: int = Query(default=80, le=300)):
    if not is_admin_request(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    tail_lines = []
    try:
        if os.path.exists(SYSTEM_LOG_FILE):
            with open(SYSTEM_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                tail_lines = list(deque(f, maxlen=lines))
    except Exception as e:
        tail_lines = [f"Không đọc được file log: {e}"]

    return {"lines": [line.rstrip("\r\n") for line in tail_lines]}

@app.get("/api/history/export")
async def export_traffic_csv(request: Request, date: str = Query(default="")):
    if not is_admin_request(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    target_date = date.strip() or datetime.datetime.now().strftime("%Y-%m-%d")

    with db_lock:
        conn = sqlite3.connect(DB_FILE)
        rows = conn.execute(
            "SELECT log_date, log_time, event_type, detail, in_count, out_count, room_count FROM traffic_logs WHERE log_date = ? ORDER BY id ASC",
            (target_date,)
        ).fetchall()
        sum_row = conn.execute(
            "SELECT total_in, total_out, remaining_room, disconnect_count, archived_at FROM daily_summaries WHERE log_date = ?",
            (target_date,)
        ).fetchone()
        conn.close()

    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)

    if sum_row:
        writer.writerow(["BAO CAO TONG KET NGAY", target_date])
        writer.writerow(["Tong Vao (IN)", "Tong Ra (OUT)", "Con Trong Phong", "So Lan Mat Ket Noi", "Thoi Diem Chot So"])
        writer.writerow(list(sum_row))
        writer.writerow([])

    writer.writerow(["Ngay", "Gio", "Loai Su Kien", "Mo Ta", "Tong Vao", "Tong Ra", "Trong Phong"])
    for r in rows:
        writer.writerow(list(r))

    filename = f"lab_traffic_{target_date}.csv"
    return PlainTextResponse(
        content=output.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )

# --- API DỮ LIỆU CHUNG (PHÂN QUYỀN DỮ LIỆU TRẢ VỀ) ---
@app.get("/api/dashboard_data")
async def get_dashboard_data(request: Request):
    admin = is_admin_request(request)
    with counter.lock:
        c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
    with settings_lock:
        cfg = dict(config_state)

    payload = {
        "is_admin": admin,
        "in": c_in,
        "out": c_out,
        "room": c_room,
        "camera_active": camera_active,
        "server_time": time.strftime("%H:%M:%S"),
        "swap_direction": cfg["swap_direction"]
    }

    if admin:
        with stats_lock:
            hist = list(stats_history)
            e2e = latest_e2e_ms
            fps = hist[-1]["fps"] if hist else 0
        payload.update({
            "fps": fps,
            "e2e_ms": e2e,
            "ws_connected": ws_connected,
            "config": cfg,
            "history": hist
        })

    return payload

def generate_mjpeg():
    while not stop_event.is_set():
        new_frame_event.wait(timeout=1.0)
        new_frame_event.clear()
        with frame_lock:
            frame_bytes = latest_drawn_frame
        if frame_bytes:
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')

@app.get("/video_feed")
async def video_feed():
    return StreamingResponse(generate_mjpeg(), media_type="multipart/x-mixed-replace; boundary=frame")

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
    <!DOCTYPE html>
    <html lang="vi">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Lab Room Monitor — Đếm Người AI</title>
        <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
        <style>
            :root {
                --bg-body: #0b0f19;
                --bg-card: #131a2a;
                --bg-elevated: #1c2539;
                --border: #26324b;
                --text-main: #f1f5f9;
                --text-muted: #94a3b8;
                --accent-green: #10b981;
                --accent-amber: #f59e0b;
                --accent-blue: #38bdf8;
                --accent-red: #ef4444;
            }
            * { box-sizing: border-box; margin: 0; padding: 0; }
            body {
                background: var(--bg-body);
                color: var(--text-main);
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                padding: 20px;
                min-height: 100vh;
            }
            .container { max-width: 1200px; margin: 0 auto; }
            header {
                display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
                gap: 12px; padding-bottom: 18px; margin-bottom: 20px; border-bottom: 1px solid var(--border);
            }
            .title-group h1 { font-size: 20px; font-weight: 700; letter-spacing: -0.3px; }
            .title-group p { font-size: 13px; color: var(--text-muted); margin-top: 2px; }
            .badges { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
            .badge {
                display: inline-flex; align-items: center; gap: 6px;
                background: var(--bg-card); border: 1px solid var(--border);
                padding: 6px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
            }
            .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent-red); }
            .dot.on { background: var(--accent-green); box-shadow: 0 0 8px var(--accent-green); }

            .auth-btn {
                background: rgba(56, 189, 248, 0.14); border: 1px solid rgba(56, 189, 248, 0.4);
                color: var(--accent-blue); padding: 6px 14px; border-radius: 999px;
                font-size: 12px; font-weight: 600; cursor: pointer; transition: 0.15s;
            }
            .auth-btn:hover { background: rgba(56, 189, 248, 0.25); }
            .auth-btn.logged {
                background: rgba(239, 68, 68, 0.14); border-color: rgba(239, 68, 68, 0.4); color: #fca5a5;
            }

            .grid { display: grid; grid-template-columns: 1.55fr 1fr; gap: 20px; }
            @media (max-width: 960px) { .grid { grid-template-columns: 1fr; } }

            .card {
                background: var(--bg-card); border: 1px solid var(--border);
                border-radius: 14px; padding: 16px;
            }
            .card-header {
                display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px;
                margin-bottom: 12px; font-size: 13px; font-weight: 600; color: var(--text-muted);
                text-transform: uppercase; letter-spacing: 0.5px;
            }
            .video-wrap {
                position: relative; width: 100%; border-radius: 10px; overflow: hidden;
                background: #000; border: 1px solid var(--border); aspect-ratio: 4 / 3;
            }
            .video-wrap img { width: 100%; height: 100%; object-fit: cover; display: block; }

            .right-col { display: flex; flex-direction: column; gap: 16px; }
            .kpi-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
            .kpi-box {
                background: var(--bg-elevated); border: 1px solid var(--border);
                border-radius: 12px; padding: 16px 10px; text-align: center;
            }
            .kpi-label { font-size: 11px; color: var(--text-muted); font-weight: 600; text-transform: uppercase; }
            .kpi-val { font-size: 32px; font-weight: 800; margin: 8px 0 4px; font-variant-numeric: tabular-nums; }
            .c-green { color: var(--accent-green); }
            .c-amber { color: var(--accent-amber); }
            .c-blue { color: var(--accent-blue); }

            .step-btns { display: flex; justify-content: center; gap: 8px; margin-top: 8px; }
            .step-btns button {
                width: 34px; height: 28px; border-radius: 6px; border: 1px solid var(--border);
                background: var(--bg-card); color: var(--text-main); font-size: 16px; font-weight: bold;
                cursor: pointer; transition: 0.15s;
            }
            .step-btns button:hover { background: #29354d; }

            .perf-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin-top: 12px; }
            .perf-box {
                background: var(--bg-elevated); border: 1px solid var(--border);
                border-radius: 10px; padding: 12px; display: flex; justify-content: space-between; align-items: center;
            }
            .perf-box span { font-size: 12px; color: var(--text-muted); }
            .perf-box strong { font-size: 16px; font-variant-numeric: tabular-nums; }

            .control-group { display: flex; flex-direction: column; gap: 14px; }
            .slider-header { display: flex; justify-content: space-between; font-size: 13px; margin-bottom: 6px; }
            input[type=range] { width: 100%; accent-color: var(--accent-blue); cursor: pointer; }

            .btn-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
            .btn {
                padding: 10px 12px; border-radius: 8px; border: 1px solid var(--border);
                background: var(--bg-elevated); color: var(--text-main); font-size: 13px; font-weight: 600;
                cursor: pointer; transition: 0.15s; text-align: center;
            }
            .btn:hover { background: #26334d; }
            .btn.active { border-color: var(--accent-green); color: var(--accent-green); background: rgba(16, 185, 129, 0.1); }
            .btn.cam-off { border-color: var(--accent-amber); color: var(--accent-amber); background: rgba(245, 158, 11, 0.12); }
            .btn.danger {
                grid-column: span 2; background: rgba(239, 68, 68, 0.12);
                border-color: rgba(239, 68, 68, 0.4); color: #fca5a5;
            }
            .btn.danger:hover { background: rgba(239, 68, 68, 0.22); }
            .note { font-size: 12px; color: var(--text-muted); line-height: 1.5; }

            /* Khu vực Tabs Nhật ký (SQLite + System Log) */
            .logs-section { margin-top: 20px; }
            .tabs { display: flex; gap: 8px; margin-bottom: 14px; border-bottom: 1px solid var(--border); padding-bottom: 10px; }
            .tab-btn {
                padding: 7px 14px; border-radius: 8px; border: 1px solid transparent;
                background: transparent; color: var(--text-muted); font-size: 13px; font-weight: 600; cursor: pointer;
            }
            .tab-btn.active {
                background: var(--bg-elevated); border-color: var(--border); color: var(--accent-blue);
            }
            .log-toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
            .log-toolbar input[type=date] {
                background: var(--bg-elevated); border: 1px solid var(--border); color: var(--text-main);
                padding: 7px 10px; border-radius: 8px; font-size: 13px;
            }
            .summary-strip {
                display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
                gap: 10px; margin-bottom: 14px;
            }
            .sum-pill {
                background: var(--bg-elevated); border: 1px solid var(--border);
                border-radius: 10px; padding: 10px 12px;
            }
            .sum-pill .lbl { font-size: 11px; color: var(--text-muted); text-transform: uppercase; }
            .sum-pill .val { font-size: 17px; font-weight: 700; margin-top: 3px; }

            .table-wrap {
                max-height: 340px; overflow-y: auto; border: 1px solid var(--border); border-radius: 10px;
            }
            table { width: 100%; border-collapse: collapse; font-size: 13px; text-align: left; }
            thead { position: sticky; top: 0; background: var(--bg-elevated); z-index: 2; }
            th, td { padding: 10px 12px; border-bottom: 1px solid var(--border); }
            th { color: var(--text-muted); font-size: 11px; text-transform: uppercase; font-weight: 600; }
            tr:hover td { background: rgba(255, 255, 255, 0.02); }

            .tag {
                display: inline-block; padding: 3px 8px; border-radius: 6px;
                font-size: 11px; font-weight: 700;
            }
            .tag-in { background: rgba(16, 185, 129, 0.15); color: #34d399; }
            .tag-out { background: rgba(245, 158, 11, 0.15); color: #fbbf24; }
            .tag-adj { background: rgba(168, 85, 247, 0.15); color: #d8b4fe; }
            .tag-actor { background: rgba(56, 189, 248, 0.15); color: #7dd3fc; }

            .sys-console {
                background: #070a11; border: 1px solid var(--border); border-radius: 10px;
                padding: 14px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
                font-size: 12px; line-height: 1.6; color: #cbd5e1; max-height: 340px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-word;
            }
            .log-err { color: #fca5a5; }
            .log-warn { color: #fcd34d; }

            .admin-only { display: none !important; }
            body.is-admin .admin-only { display: flex !important; }
            body.is-admin .admin-only.block { display: block !important; }
            body.is-admin .admin-only.grid-box { display: grid !important; }

            .modal-backdrop {
                display: none; position: fixed; inset: 0; background: rgba(5, 8, 15, 0.75);
                backdrop-filter: blur(4px); z-index: 50; justify-content: center; align-items: center;
            }
            .modal-backdrop.open { display: flex; }
            .modal {
                background: var(--bg-card); border: 1px solid var(--border); border-radius: 14px;
                padding: 24px; width: 100%; max-width: 360px; box-shadow: 0 20px 40px rgba(0,0,0,0.5);
            }
            .modal h3 { font-size: 17px; margin-bottom: 6px; }
            .modal p { font-size: 13px; color: var(--text-muted); margin-bottom: 16px; }
            .modal input[type=password] {
                width: 100%; padding: 11px 12px; border-radius: 8px; border: 1px solid var(--border);
                background: var(--bg-body); color: var(--text-main); font-size: 14px; margin-bottom: 12px;
            }
            .modal input[type=password]:focus { outline: none; border-color: var(--accent-blue); }
            .modal-actions { display: flex; gap: 10px; }
            .err-msg { color: #fca5a5; font-size: 12px; margin-bottom: 10px; display: none; }
        </style>
    </head>
    <body>
        <div class="container">
            <header>
                <div class="title-group">
                    <h1>Giám Sát Phòng Lab</h1>
                    <p id="role_subtitle">Chế độ xem công khai • Cập nhật thời gian thực</p>
                </div>
                <div class="badges">
                    <div class="badge"><span class="dot" id="dot_cam"></span><span id="txt_cam">Camera: --</span></div>
                    <div class="badge admin-only"><span class="dot" id="dot_ws"></span><span id="txt_ws">Cloud AI: --</span></div>
                    <div class="badge">🕒 <span id="srv_time">--:--:--</span></div>
                    <button class="auth-btn" id="btn_auth" onclick="handleAuthClick()">🔒 Quản trị viên</button>
                </div>
            </header>

            <div class="grid">
                <div style="display:flex; flex-direction:column; gap:16px;">
                    <div class="card">
                        <div class="card-header">
                            <span>Camera Trực Tiếp</span>
                            <span id="dir_badge" style="color:var(--accent-green)">Trái: TRONG | Phải: NGOÀI</span>
                        </div>
                        <div class="video-wrap">
                            <img src="/video_feed" alt="Camera Stream" />
                        </div>
                    </div>

                    <div class="card admin-only block">
                        <div class="card-header"><span>Hiệu Suất Truyền Tải AI (60s gần nhất)</span></div>
                        <canvas id="lossChart" height="95"></canvas>
                    </div>
                </div>

                <div class="right-col">
                    <div class="card">
                        <div class="card-header"><span>Số Lượng Người Hiện Tại</span></div>
                        <div class="kpi-grid">
                            <div class="kpi-box">
                                <div class="kpi-label">Vào (IN)</div>
                                <div class="kpi-val c-green" id="c_in">0</div>
                                <div class="step-btns admin-only">
                                    <button onclick="manualAdjust('in', -1)" title="Giảm 1">−</button>
                                    <button onclick="manualAdjust('in', 1)" title="Tăng 1">+</button>
                                </div>
                            </div>
                            <div class="kpi-box">
                                <div class="kpi-label">Ra (OUT)</div>
                                <div class="kpi-val c-amber" id="c_out">0</div>
                                <div class="step-btns admin-only">
                                    <button onclick="manualAdjust('out', -1)" title="Giảm 1">−</button>
                                    <button onclick="manualAdjust('out', 1)" title="Tăng 1">+</button>
                                </div>
                            </div>
                            <div class="kpi-box">
                                <div class="kpi-label">Trong Phòng</div>
                                <div class="kpi-val c-blue" id="c_room">0</div>
                            </div>
                        </div>

                        <div class="perf-grid admin-only grid-box">
                            <div class="perf-box">
                                <span>Tốc độ AI</span>
                                <strong class="c-green" id="fps">0 FPS</strong>
                            </div>
                            <div class="perf-box">
                                <span>Độ trễ E2E</span>
                                <strong class="c-amber" id="e2e">0 ms</strong>
                            </div>
                        </div>
                    </div>

                    <div class="card admin-only block">
                        <div class="card-header"><span>Cấu Hình & Điều Khiển Hệ Thống</span></div>
                        <div class="control-group">
                            <div>
                                <div class="slider-header">
                                    <span>Vị trí vạch phân cách (Trục X)</span>
                                    <strong class="c-blue"><span id="line_val">320</span> px</strong>
                                </div>
                                <input type="range" id="line_slider" min="40" max="600" value="320"
                                       oninput="previewLine(this.value)" onchange="commitLine(this.value)">
                            </div>

                            <div class="btn-grid">
                                <button class="btn" style="grid-column: span 2;" onclick="toggleCamera()" id="btn_cam">
                                    Camera: --
                                </button>
                                <button class="btn" onclick="toggleFlip()" id="btn_flip">Xoay Camera: --</button>
                                <button class="btn" onclick="toggleDir()" id="btn_dir">Đảo Hướng Trong/Ngoài</button>
                                <button class="btn" style="grid-column: span 2;" onclick="toggleSchedule()" id="btn_sched">
                                    Lịch nghỉ 18:00–06:00: --
                                </button>
                                <button class="btn danger" onclick="resetCounts()">Reset Toàn Bộ Số Đếm Về 0</button>
                            </div>
                            <p class="note">
                                • Khung <b>18:00–06:00</b>: Tự tắt camera, lưu chốt sổ vào SQLite & reset số đếm.
                            </p>
                        </div>
                    </div>
                </div>
            </div>

            <!-- KHU VỰC DỮ LIỆU & NHẬT KÝ PHÂN TÁCH (CHỈ ADMIN) -->
            <div class="card admin-only block logs-section">
                <div class="card-header">
                    <span>Dữ Liệu Lịch Sử & Nhật Ký Vận Hành</span>
                    <div class="log-toolbar">
                        <input type="date" id="log_date" onchange="loadHistory()" />
                        <button class="btn" onclick="refreshAllLogs()">🔄 Làm mới</button>
                        <button class="btn active" onclick="exportTrafficCSV()">📥 Xuất Báo Cáo CSV</button>
                    </div>
                </div>

                <div class="summary-strip">
                    <div class="sum-pill"><div class="lbl">Tổng Vào Ngày</div><div class="val c-green" id="sum_in">--</div></div>
                    <div class="sum-pill"><div class="lbl">Tổng Ra Ngày</div><div class="val c-amber" id="sum_out">--</div></div>
                    <div class="sum-pill"><div class="lbl">Còn Trong Phòng</div><div class="val c-blue" id="sum_room">--</div></div>
                    <div class="sum-pill"><div class="lbl">Sự Cố Mất Mạng</div><div class="val" id="sum_disc">--</div></div>
                    <div class="sum-pill"><div class="lbl">Trạng Thái Chốt Sổ</div><div class="val" style="font-size:13px;" id="sum_arch">--</div></div>
                </div>

                <div class="tabs">
                    <button class="tab-btn active" id="tab_traffic" onclick="switchTab('traffic')">👥 Lịch sử Ra / Vào (SQLite)</button>
                    <button class="tab-btn" id="tab_audit" onclick="switchTab('audit')">🛠️ Nhật ký Thao tác Admin (SQLite)</button>
                    <button class="tab-btn" id="tab_sys" onclick="switchTab('sys')">🖥️ System & Network Log (system.log)</button>
                </div>

                <!-- Tab 1: Traffic Logs -->
                <div id="pane_traffic" class="table-wrap">
                    <table>
                        <thead>
                            <tr>
                                <th style="width:100px;">Thời gian</th>
                                <th style="width:135px;">Sự kiện</th>
                                <th>Mô tả</th>
                                <th style="width:160px;">Bộ đếm (Vào/Ra/Phòng)</th>
                            </tr>
                        </thead>
                        <tbody id="tbody_traffic"></tbody>
                    </table>
                </div>

                <!-- Tab 2: Audit Logs -->
                <div id="pane_audit" class="table-wrap" style="display:none;">
                    <table>
                        <thead>
                            <tr>
                                <th style="width:100px;">Thời gian</th>
                                <th style="width:120px;">Nguồn</th>
                                <th>Hành động thực hiện</th>
                            </tr>
                        </thead>
                        <tbody id="tbody_audit"></tbody>
                    </table>
                </div>

                <!-- Tab 3: System Log -->
                <div id="pane_sys" class="sys-console" style="display:none;">Đang tải system.log...</div>
            </div>
        </div>

        <!-- Modal Đăng Nhập -->
        <div class="modal-backdrop" id="login_modal">
            <div class="modal">
                <h3>Đăng Nhập Quản Trị</h3>
                <p>Nhập mật khẩu quản trị viên để mở khóa điều khiển, báo cáo SQLite và log hệ thống.</p>
                <form onsubmit="submitLogin(event)">
                    <input type="password" id="admin_pwd" placeholder="Mật khẩu quản trị..." required />
                    <div class="err-msg" id="login_err">Mật khẩu không chính xác!</div>
                    <div class="modal-actions">
                        <button type="button" class="btn" style="flex:1" onclick="closeModal()">Hủy</button>
                        <button type="submit" class="btn active" style="flex:1">Đăng nhập</button>
                    </div>
                </form>
            </div>
        </div>

        <script>
            let isAdmin = false;
            let currentCfg = { flip_camera: true, swap_direction: false, line_x: 320, auto_schedule: true };
            let isCamActive = true;
            let sliderDragging = false;
            let currentTab = 'traffic';

            const todayLocal = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().split('T')[0];
            document.getElementById('log_date').value = todayLocal;

            const ctx = document.getElementById('lossChart').getContext('2d');
            const chart = new Chart(ctx, {
                type: 'bar',
                data: {
                    labels: [],
                    datasets: [
                        { label: 'FPS AI', data: [], backgroundColor: '#10b981', borderRadius: 3 },
                        { label: 'Frame bỏ qua', data: [], backgroundColor: '#ef4444', borderRadius: 3 }
                    ]
                },
                options: {
                    animation: false,
                    plugins: { legend: { labels: { color: '#94a3b8', font: { size: 11 } } } },
                    scales: {
                        x: { ticks: { color: '#64748b', maxTicksLimit: 10 }, grid: { display: false } },
                        y: { beginAtZero: true, ticks: { color: '#64748b' }, grid: { color: '#1e293b' } }
                    }
                }
            });

            function switchTab(tabName) {
                currentTab = tabName;
                ['traffic', 'audit', 'sys'].forEach(t => {
                    document.getElementById('tab_' + t).classList.toggle('active', t === tabName);
                    document.getElementById('pane_' + t).style.display = (t === tabName) ? 'block' : 'none';
                });
                if (tabName === 'sys') loadSystemLog();
                else loadHistory();
            }

            function setAdminRole(adminState) {
                const changed = (isAdmin !== adminState);
                isAdmin = adminState;
                document.body.classList.toggle('is-admin', isAdmin);
                const btnAuth = document.getElementById('btn_auth');
                const sub = document.getElementById('role_subtitle');
                if (isAdmin) {
                    btnAuth.innerText = '🔓 Đăng xuất Admin';
                    btnAuth.classList.add('logged');
                    sub.innerText = 'Chế độ Quản trị viên • Toàn quyền điều khiển & tra cứu dữ liệu';
                    if (changed) refreshAllLogs();
                } else {
                    btnAuth.innerText = '🔒 Quản trị viên';
                    btnAuth.classList.remove('logged');
                    sub.innerText = 'Chế độ xem công khai • Cập nhật thời gian thực';
                }
            }

            function handleAuthClick() {
                if (isAdmin) {
                    logoutAdmin();
                } else {
                    document.getElementById('login_err').style.display = 'none';
                    document.getElementById('admin_pwd').value = '';
                    document.getElementById('login_modal').classList.add('open');
                    setTimeout(() => document.getElementById('admin_pwd').focus(), 50);
                }
            }

            function closeModal() {
                document.getElementById('login_modal').classList.remove('open');
            }

            async function submitLogin(e) {
                e.preventDefault();
                const pwd = document.getElementById('admin_pwd').value;
                const res = await fetch('/api/login', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ password: pwd })
                });
                if (res.ok) {
                    closeModal();
                    setAdminRole(true);
                    refreshData();
                } else {
                    document.getElementById('login_err').style.display = 'block';
                }
            }

            async function adminPost(url, payload = null) {
                const options = {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                };
                if (payload !== null) {
                    options.headers['Content-Type'] = 'application/json';
                    options.body = JSON.stringify(payload);
                }
                const res = await fetch(url, options);
                if (res.status === 401 || res.status === 403) {
                    setAdminRole(false);
                    return null;
                }
                return res;
            }

            async function logoutAdmin() {
                await fetch('/api/logout', {
                    method: 'POST',
                    headers: { 'X-Requested-With': 'XMLHttpRequest' }
                });
                setAdminRole(false);
            }

            async function postSettings(payload) {
                const res = await adminPost('/api/settings', payload);
                if (!res) return;
                currentCfg = await res.json();
                syncUI();
                refreshAllLogs();
            }

            async function toggleCamera() {
                const res = await adminPost('/api/camera_power', { turn_on: !isCamActive });
                if (!res) return;
                const d = await res.json();
                isCamActive = d.camera_active;
                syncUI();
                refreshAllLogs();
            }

            async function manualAdjust(target, delta) {
                const res = await adminPost('/api/manual_count', { target, delta });
                if (!res) return;
                const d = await res.json();
                document.getElementById('c_in').innerText = d.in;
                document.getElementById('c_out').innerText = d.out;
                document.getElementById('c_room').innerText = d.room;
                refreshAllLogs();
            }

            async function resetCounts() {
                if (confirm('Bạn có chắc muốn đưa toàn bộ số đếm Vào/Ra/Trong phòng về 0?')) {
                    const res = await adminPost('/api/reset_counts');
                    if (res) refreshAllLogs();
                }
            }

            function escapeHtml(str) {
                return String(str).replace(/[&<>"']/g, m => ({
                    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
                }[m]));
            }

            async function loadHistory() {
                if (!isAdmin) return;
                const selectedDate = document.getElementById('log_date').value;
                try {
                    const res = await fetch(`/api/history?date=${encodeURIComponent(selectedDate)}`);
                    if (res.status === 401) { setAdminRole(false); return; }
                    const data = await res.json();

                    if (data.summary) {
                        document.getElementById('sum_in').innerText = data.summary.total_in;
                        document.getElementById('sum_out').innerText = data.summary.total_out;
                        document.getElementById('sum_room').innerText = data.summary.remaining_room;
                        document.getElementById('sum_disc').innerText = data.summary.disconnect_count + ' lần';
                        document.getElementById('sum_arch').innerText = data.summary.archived_at;
                    } else {
                        document.getElementById('sum_in').innerText = '0';
                        document.getElementById('sum_out').innerText = '0';
                        document.getElementById('sum_room').innerText = '0';
                        document.getElementById('sum_disc').innerText = '0 lần';
                        document.getElementById('sum_arch').innerText = 'Không có dữ liệu';
                    }

                    // Render Traffic Logs
                    const tbodyTraffic = document.getElementById('tbody_traffic');
                    const badgeMap = {
                        'PERSON_IN': '<span class="tag tag-in">NGƯỜI VÀO</span>',
                        'PERSON_OUT': '<span class="tag tag-out">NGƯỜI RA</span>',
                        'MANUAL_ADJUST': '<span class="tag tag-adj">CHỈNH TAY</span>'
                    };
                    if (!data.traffic || data.traffic.length === 0) {
                        tbodyTraffic.innerHTML = '<tr><td colspan="4" style="text-align:center; color:var(--text-muted); padding:20px;">Chưa có dữ liệu ra/vào trong ngày này.</td></tr>';
                    } else {
                        tbodyTraffic.innerHTML = data.traffic.map(r => `
                            <tr>
                                <td style="font-variant-numeric:tabular-nums; color:var(--text-muted);">${r.log_time}</td>
                                <td>${badgeMap[r.event_type] || r.event_type}</td>
                                <td>${escapeHtml(r.detail)}</td>
                                <td style="font-variant-numeric:tabular-nums;">
                                    <span class="c-green">${r.in_count}</span> /
                                    <span class="c-amber">${r.out_count}</span> /
                                    <span class="c-blue">${r.room_count}</span>
                                </td>
                            </tr>
                        `).join('');
                    }

                    // Render Audit Logs
                    const tbodyAudit = document.getElementById('tbody_audit');
                    if (!data.audit || data.audit.length === 0) {
                        tbodyAudit.innerHTML = '<tr><td colspan="3" style="text-align:center; color:var(--text-muted); padding:20px;">Chưa có nhật ký thao tác trong ngày này.</td></tr>';
                    } else {
                        tbodyAudit.innerHTML = data.audit.map(r => `
                            <tr>
                                <td style="font-variant-numeric:tabular-nums; color:var(--text-muted);">${r.log_time}</td>
                                <td><span class="tag tag-actor">${escapeHtml(r.actor)}</span></td>
                                <td>${escapeHtml(r.action)}</td>
                            </tr>
                        `).join('');
                    }
                } catch (e) {}
            }

            async function loadSystemLog() {
                if (!isAdmin) return;
                try {
                    const res = await fetch('/api/system_log?lines=100');
                    if (res.status === 401) { setAdminRole(false); return; }
                    const data = await res.json();
                    const box = document.getElementById('pane_sys');
                    if (!data.lines || data.lines.length === 0) {
                        box.innerText = 'File system.log hiện đang trống.';
                        return;
                    }
                    box.innerHTML = data.lines.map(line => {
                        const safe = escapeHtml(line);
                        if (line.includes('[ERROR]')) return `<div class="log-err">${safe}</div>`;
                        if (line.includes('[WARNING]')) return `<div class="log-warn">${safe}</div>`;
                        return `<div>${safe}</div>`;
                    }).join('');
                    box.scrollTop = box.scrollHeight;
                } catch (e) {}
            }

            function refreshAllLogs() {
                loadHistory();
                loadSystemLog();
            }

            function exportTrafficCSV() {
                const selectedDate = document.getElementById('log_date').value;
                window.location.href = `/api/history/export?date=${encodeURIComponent(selectedDate)}`;
            }

            function syncUI() {
                const dirText = currentCfg.swap_direction ? 'Trái: NGOÀI | Phải: TRONG' : 'Trái: TRONG | Phải: NGOÀI';
                document.getElementById('dir_badge').innerText = dirText;

                if (!isAdmin) return;

                const btnCam = document.getElementById('btn_cam');
                btnCam.innerText = isCamActive ? '🟢 Camera Đang BẬT (Bấm để Tắt)' : '🟡 Camera Đang TẮT (Bấm để Bật thủ công)';
                btnCam.classList.toggle('active', isCamActive);
                btnCam.classList.toggle('cam-off', !isCamActive);

                const btnFlip = document.getElementById('btn_flip');
                btnFlip.innerText = currentCfg.flip_camera ? 'Xoay 180°: BẬT' : 'Xoay 180°: TẮT';
                btnFlip.classList.toggle('active', currentCfg.flip_camera);

                const btnSched = document.getElementById('btn_sched');
                btnSched.innerText = currentCfg.auto_schedule
                    ? 'Lịch tự tắt 18:00–06:00: ĐANG BẬT'
                    : 'Lịch tự tắt 18:00–06:00: ĐÃ TẮT (Chạy 24/7)';
                btnSched.classList.toggle('active', currentCfg.auto_schedule);

                if (!sliderDragging) {
                    document.getElementById('line_slider').value = currentCfg.line_x;
                    document.getElementById('line_val').innerText = currentCfg.line_x;
                }
            }

            function toggleFlip() { postSettings({ flip_camera: !currentCfg.flip_camera }); }
            function toggleDir() { postSettings({ swap_direction: !currentCfg.swap_direction }); }
            function toggleSchedule() { postSettings({ auto_schedule: !currentCfg.auto_schedule }); }

            function previewLine(val) {
                sliderDragging = true;
                document.getElementById('line_val').innerText = val;
            }
            function commitLine(val) {
                sliderDragging = false;
                postSettings({ line_x: parseInt(val) });
            }

            let lastLogPoll = 0;
            async function refreshData() {
                try {
                    const res = await fetch('/api/dashboard_data');
                    const d = await res.json();

                    if (d.is_admin !== isAdmin) {
                        setAdminRole(d.is_admin);
                    }

                    document.getElementById('c_in').innerText = d.in;
                    document.getElementById('c_out').innerText = d.out;
                    document.getElementById('c_room').innerText = d.room;
                    document.getElementById('srv_time').innerText = d.server_time;

                    isCamActive = d.camera_active;
                    document.getElementById('dot_cam').classList.toggle('on', d.camera_active);
                    document.getElementById('txt_cam').innerText = d.camera_active ? 'Camera: Hoạt động' : 'Camera: Đang nghỉ';

                    currentCfg.swap_direction = d.swap_direction;

                    if (d.is_admin) {
                        document.getElementById('fps').innerText = d.fps + ' FPS';
                        document.getElementById('e2e').innerText = d.e2e_ms + ' ms';
                        document.getElementById('dot_ws').classList.toggle('on', d.ws_connected);
                        document.getElementById('txt_ws').innerText = d.ws_connected ? 'Cloud AI: Đã kết nối' : 'Cloud AI: Mất kết nối';

                        currentCfg = d.config;
                        chart.data.labels = d.history.map(h => h.time);
                        chart.data.datasets[0].data = d.history.map(h => h.fps);
                        chart.data.datasets[1].data = d.history.map(h => h.lost);
                        chart.update();

                        if (Date.now() - lastLogPoll > 5000) {
                            lastLogPoll = Date.now();
                            if (currentTab === 'sys') loadSystemLog();
                            else if (document.getElementById('log_date').value === todayLocal) loadHistory();
                        }
                    }

                    syncUI();
                } catch (e) {}
            }
            setInterval(refreshData, 500);
            refreshData();
        </script>
    </body>
    </html>
    """

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)