from dotenv import load_dotenv
load_dotenv()  # Nạp biến từ file .env

from picamera2 import Picamera2
from fastapi import FastAPI, Request, Response, HTTPException, Depends
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
from contextlib import asynccontextmanager
import cv2
import numpy as np
import websockets
import asyncio
import struct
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

stop_event = threading.Event()
settings_lock = threading.Lock()

# --- CHỐNG BRUTE-FORCE ĐĂNG NHẬP ---
login_attempts: dict[str, list] = {}  # ip -> [fail_count, lock_until_timestamp]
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
    # Chống CSRF: bắt buộc request POST phải đi kèm custom header từ fetch()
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
            print(f"Không thể đọc file cấu hình cũ: {e}")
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
        print(f"Lỗi lưu trạng thái: {e}")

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

    def reset_counts(self):
        with self.lock:
            self.total_in = 0
            self.total_out = 0
            self.in_room = 0
            self.trackable_objects.clear()
        persist_state()

    def adjust_manual(self, target: str, delta: int):
        with self.lock:
            if target == "in":
                self.total_in = max(0, self.total_in + delta)
                self.in_room = max(0, self.total_in - self.total_out)
            elif target == "out":
                self.total_out = max(0, self.total_out + delta)
                self.in_room = max(0, self.total_in - self.total_out)
            elif target == "room":
                self.in_room = max(0, self.in_room + delta)
        persist_state()

    def update(self, objects, line_x, swap_direction):
        current_centroids = []
        for obj in objects:
            x, y, w, h = obj["x"], obj["y"], obj["w"], obj["h"]
            cx = int(x + w / 2.0)
            cy = int(y + h / 2.0)
            current_centroids.append((cx, cy, x, y, w, h))

        count_changed = False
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
                            count_changed = True
                        elif idx_in < idx_out and self.in_room > 0:
                            self.total_out += 1
                            self.in_room = max(0, self.in_room - 1)
                            updated[obj_id] = (cx, cy, dx, dy, deque(["OUTSIDE"], maxlen=10), 0)
                            count_changed = True

            for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                if obj_id not in used_ids:
                    disappeared += 1
                    if disappeared <= self.max_disappeared:
                        updated[obj_id] = (old_cx, old_cy, dx, dy, zone_hist, disappeared)

            self.trackable_objects = updated
            res = (active_boxes, self.total_in, self.total_out, self.in_room)

        if count_changed:
            persist_state()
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

def set_camera_power(turn_on: bool, reset_on_off: bool = False):
    global camera_active, latest_drawn_frame
    with camera_lock:
        if turn_on and not camera_active:
            try:
                picam2.start()
                time.sleep(1.0)
                camera_active = True
                print(f"[{time.strftime('%H:%M:%S')}] Đã BẬT camera.")
            except Exception as e:
                print(f"[Camera] Lỗi khi bật: {e}")
        elif not turn_on and camera_active:
            try:
                picam2.stop()
            except Exception as e:
                print(f"[Camera] Lỗi khi tắt: {e}")
            camera_active = False
            with boxes_lock:
                latest_boxes.clear()
            with frame_lock:
                latest_drawn_frame = STANDBY_FRAME_BYTES
            new_frame_event.set()
            print(f"[{time.strftime('%H:%M:%S')}] Đã TẮT camera.")
            if reset_on_off:
                counter.reset_counts()
                print("[Counter] Đã tự động reset số đếm về 0.")
        elif not turn_on and not camera_active:
            with frame_lock:
                latest_drawn_frame = STANDBY_FRAME_BYTES
            new_frame_event.set()
            if reset_on_off:
                counter.reset_counts()

with settings_lock:
    init_sched = config_state["auto_schedule"]

if init_sched and is_sleep_hours():
    set_camera_power(False, reset_on_off=True)
else:
    set_camera_power(True)

# --- QUẢN LÝ THỐNG KÊ & LỊCH TỰ ĐỘNG ---
lost_frames_in_sec = 0
processed_fps = 0
latest_e2e_ms = 0.0
stats_history = deque(maxlen=60)
stats_lock = threading.Lock()

def record_loss(count=1):
    global lost_frames_in_sec
    with stats_lock:
        lost_frames_in_sec += count

def stats_and_schedule_worker():
    global lost_frames_in_sec, processed_fps, manual_override_period
    while not stop_event.is_set():
        now = time.strftime("%H:%M:%S", time.localtime())
        with stats_lock:
            stats_history.append({
                "time": now,
                "lost": lost_frames_in_sec,
                "fps": processed_fps
            })
            lost_frames_in_sec = 0
            processed_fps = 0

        with settings_lock:
            auto_sched = config_state["auto_schedule"]

        current_sleep = is_sleep_hours()
        if manual_override_period is not None and manual_override_period != current_sleep:
            manual_override_period = None

        if auto_sched and manual_override_period is None:
            if current_sleep and camera_active:
                set_camera_power(False, reset_on_off=True)
            elif not current_sleep and not camera_active:
                set_camera_power(True)

        stop_event.wait(1.0)

threading.Thread(target=stats_and_schedule_worker, daemon=True).start()

upload_queue = queue.Queue(maxsize=1)
current_frame_id = 0

# --- WORKER WEBSOCKET BẤT ĐỒNG BỘ ---
async def ws_client_loop():
    global processed_fps, latest_e2e_ms, ws_connected
    scale_x = DISPLAY_W / SEND_W
    scale_y = DISPLAY_H / SEND_H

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
                record_loss(1)
                await asyncio.sleep(1.0)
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

            # Chỉ hiển thị số đếm cơ bản lên góc ảnh (không lộ thông số kỹ thuật)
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
                print(f"Lỗi camera: {e}")
            time.sleep(0.1)

threading.Thread(target=camera_capture_worker, daemon=True).start()

# --- LIFESPAN THOÁT MƯỢT MÀ ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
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
            samesite="strict",
            max_age=SESSION_TTL
        )
        return {"status": "ok"}

    record_login_failure(client_ip)
    await asyncio.sleep(1.0)  # Làm chậm phản hồi khi nhập sai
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
    set_camera_power(data.turn_on, reset_on_off=(not data.turn_on))
    return {"camera_active": camera_active}

@app.post("/api/settings", dependencies=[Depends(require_admin)])
async def update_settings(data: SettingsUpdate):
    global manual_override_period
    with settings_lock:
        if data.flip_camera is not None:
            config_state["flip_camera"] = data.flip_camera
            counter.clear_tracks()
        if data.swap_direction is not None:
            config_state["swap_direction"] = data.swap_direction
            counter.clear_tracks()
        if data.line_x is not None:
            config_state["line_x"] = max(40, min(DISPLAY_W - 40, data.line_x))
        if data.auto_schedule is not None:
            config_state["auto_schedule"] = data.auto_schedule
            manual_override_period = None
        cfg = dict(config_state)
    persist_state()
    return cfg

@app.post("/api/manual_count", dependencies=[Depends(require_admin)])
async def manual_count(data: ManualCountUpdate):
    if data.target in ("in", "out", "room"):
        counter.adjust_manual(data.target, data.delta)
    with counter.lock:
        return {"in": counter.total_in, "out": counter.total_out, "room": counter.in_room}

@app.post("/api/reset_counts", dependencies=[Depends(require_admin)])
async def reset_counts():
    counter.reset_counts()
    with boxes_lock:
        latest_boxes.clear()
    return {"status": "ok"}

# --- API DỮ LIỆU CHUNG (PHÂN QUYỀN DỮ LIỆU TRẢ VỀ) ---
@app.get("/api/dashboard_data")
async def get_dashboard_data(request: Request):
    admin = is_admin_request(request)
    with counter.lock:
        c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
    with settings_lock:
        cfg = dict(config_state)

    # Dữ liệu công khai cho mọi người trong phòng lab
    payload = {
        "is_admin": admin,
        "in": c_in,
        "out": c_out,
        "room": c_room,
        "camera_active": camera_active,
        "server_time": time.strftime("%H:%M:%S"),
        "swap_direction": cfg["swap_direction"]
    }

    # Chỉ gửi thông số FPS, độ trễ, biểu đồ và cấu hình chi tiết khi đã đăng nhập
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

            /* Bố cục cho khách (gọn gàng) và Admin (2 cột đầy đủ) */
            .grid { display: grid; grid-template-columns: 1.55fr 1fr; gap: 20px; }
            @media (max-width: 960px) { .grid { grid-template-columns: 1fr; } }

            .card {
                background: var(--bg-card); border: 1px solid var(--border);
                border-radius: 14px; padding: 16px;
            }
            .card-header {
                display: flex; justify-content: space-between; align-items: center;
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
                padding: 11px 12px; border-radius: 8px; border: 1px solid var(--border);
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

            /* Ẩn mặc định các thành phần chỉ dành cho Admin */
            .admin-only { display: none !important; }
            body.is-admin .admin-only { display: flex !important; }
            body.is-admin .admin-only.block { display: block !important; }
            body.is-admin .admin-only.grid-box { display: grid !important; }

            /* Modal Đăng nhập */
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
                                <div class="step-btns admin-only">
                                    <button onclick="manualAdjust('room', -1)" title="Giảm 1">−</button>
                                    <button onclick="manualAdjust('room', 1)" title="Tăng 1">+</button>
                                </div>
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
                                • Khung <b>18:00–06:00</b>: Tự tắt camera & reset số đếm. Bạn có thể bấm nút <b>Bật Camera</b> ở trên để dùng thủ công.
                            </p>
                        </div>
                    </div>
                </div>
            </div>
        </div>

        <!-- Modal Đăng Nhập -->
        <div class="modal-backdrop" id="login_modal">
            <div class="modal">
                <h3>Đăng Nhập Quản Trị</h3>
                <p>Nhập mật khẩu quản trị viên để mở khóa điều khiển và thông số hệ thống.</p>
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

            function setAdminRole(adminState) {
                isAdmin = adminState;
                document.body.classList.toggle('is-admin', isAdmin);
                const btnAuth = document.getElementById('btn_auth');
                const sub = document.getElementById('role_subtitle');
                if (isAdmin) {
                    btnAuth.innerText = '🔓 Đăng xuất Admin';
                    btnAuth.classList.add('logged');
                    sub.innerText = 'Chế độ Quản trị viên • Toàn quyền điều khiển';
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

            async function logoutAdmin() {
                await fetch('/api/logout', { method: 'POST' });
                setAdminRole(false);
            }

            async function postSettings(payload) {
                const res = await fetch('/api/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                if (res.status === 401) { setAdminRole(false); return; }
                currentCfg = await res.json();
                syncUI();
            }

            async function toggleCamera() {
                const res = await fetch('/api/camera_power', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ turn_on: !isCamActive })
                });
                if (res.status === 401) { setAdminRole(false); return; }
                const d = await res.json();
                isCamActive = d.camera_active;
                syncUI();
            }

            async function manualAdjust(target, delta) {
                const res = await fetch('/api/manual_count', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ target, delta })
                });
                if (res.status === 401) { setAdminRole(false); return; }
                const d = await res.json();
                document.getElementById('c_in').innerText = d.in;
                document.getElementById('c_out').innerText = d.out;
                document.getElementById('c_room').innerText = d.room;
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

            async function resetCounts() {
                if (confirm('Bạn có chắc muốn đưa toàn bộ số đếm Vào/Ra/Trong phòng về 0?')) {
                    const res = await fetch('/api/reset_counts', { method: 'POST' });
                    if (res.status === 401) setAdminRole(false);
                }
            }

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