from picamera2 import Picamera2
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel
import cv2
import numpy as np
import requests
import time
import threading
import queue
import uvicorn
from collections import deque

CLOUD_IP = "100.83.225.124"
UPLOAD_URL = f"http://{CLOUD_IP}:8000/analyze"
DISPLAY_W, DISPLAY_H = 640, 480

app = FastAPI()

# --- CẤU HÌNH ĐIỀU KHIỂN ĐỘNG ---
settings_lock = threading.Lock()
config_state = {
    "flip_camera": True,       # True: xoay ngược 180 độ, False: bình thường
    "swap_direction": False,   # False: Trái=TRONG / Phải=NGOÀI | True: ngược lại
    "line_x": DISPLAY_W // 2   # Vị trí vạch phân cách (mặc định 320)
}

# --- CLASS ĐẾM NGƯỜI THEO QUÁN TÍNH ---
class PeopleCounter:
    def __init__(self, max_disappeared=20, max_distance=220):
        self.trackable_objects = {}
        self.next_object_id = 0
        self.max_disappeared = max_disappeared
        self.max_distance = max_distance
        self.total_in = 0
        self.total_out = 0
        self.in_room = 0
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

    def update(self, objects, line_x, swap_direction):
        """Nhận danh sách box từ Cloud, cập nhật tracking và đếm người"""
        current_centroids = []
        for obj in objects:
            x, y, w, h = obj["x"], obj["y"], obj["w"], obj["h"]
            cx = int(x + w / 2.0)
            cy = int(y + h / 2.0)
            current_centroids.append((cx, cy, x, y, w, h))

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

            # 1. Khớp đối tượng cũ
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

            # 2. Đăng ký đối tượng mới
            for i, (cx, cy, x, y, w, h) in enumerate(current_centroids):
                if i not in used_centroids:
                    zone = self._get_zone(cx, line_x, swap_direction)
                    obj_id = self.next_object_id
                    self.next_object_id += 1
                    updated[obj_id] = (cx, cy, 0, 0, deque([zone], maxlen=10), 0)
                    active_boxes.append((obj_id, x, y, w, h, cx, cy))
                    used_ids.add(obj_id)

            # 3. Kiểm tra vượt vạch (OUTSIDE -> INSIDE là VÀO, INSIDE -> OUTSIDE là RA)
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
                            self.in_room = self.total_in - self.total_out
                            updated[obj_id] = (cx, cy, dx, dy, deque(["INSIDE"], maxlen=10), 0)
                        elif idx_in < idx_out and self.in_room > 0:
                            self.total_out += 1
                            self.in_room = self.total_in - self.total_out
                            updated[obj_id] = (cx, cy, dx, dy, deque(["OUTSIDE"], maxlen=10), 0)

            # 4. Giữ lại các đối tượng tạm thời khuất hình
            for obj_id, (old_cx, old_cy, dx, dy, zone_hist, disappeared) in self.trackable_objects.items():
                if obj_id not in used_ids:
                    disappeared += 1
                    if disappeared <= self.max_disappeared:
                        updated[obj_id] = (old_cx, old_cy, dx, dy, zone_hist, disappeared)

            self.trackable_objects = updated
            return active_boxes, self.total_in, self.total_out, self.in_room

counter = PeopleCounter()

# --- QUẢN LÝ ẢNH & THỐNG KÊ ---
latest_drawn_frame = None
frame_lock = threading.Lock()
new_frame_event = threading.Event()

lost_frames_in_sec = 0
processed_fps = 0
latest_e2e_ms = 0.0
stats_history = deque(maxlen=60)
stats_lock = threading.Lock()

def record_loss(count=1):
    global lost_frames_in_sec
    with stats_lock:
        lost_frames_in_sec += count

def stats_worker():
    global lost_frames_in_sec, processed_fps
    while True:
        now = time.strftime("%H:%M:%S", time.localtime())
        with stats_lock:
            stats_history.append({
                "time": now,
                "lost": lost_frames_in_sec,
                "fps": processed_fps
            })
            lost_frames_in_sec = 0
            processed_fps = 0
        time.sleep(1.0)

threading.Thread(target=stats_worker, daemon=True).start()

# --- THIẾT LẬP CAMERA (GÓC RỘNG TỐI ĐA) ---
picam2 = Picamera2()
cam_config = picam2.create_video_configuration(
    main={"size": (DISPLAY_W, DISPLAY_H), "format": "BGR888"},
    sensor={"output_size": (1640, 1232)}
)
picam2.configure(cam_config)
picam2.start()
time.sleep(2)

session = requests.Session()
upload_queue = queue.Queue(maxsize=1)
current_frame_id = 0

def sender_worker():
    global latest_drawn_frame, processed_fps, latest_e2e_ms
    while True:
        frame_id, img_encoded, raw_frame, t_capture = upload_queue.get()

        try:
            response = session.post(
                UPLOAD_URL,
                data={"frame_id": frame_id},
                files={"file": ("frame.jpg", img_encoded.tobytes(), "image/jpeg")},
                timeout=3.0
            )

            if response.status_code == 200:
                objects = response.json().get("objects", [])

                with settings_lock:
                    line_x = config_state["line_x"]
                    swap_dir = config_state["swap_direction"]

                # Cập nhật đếm người
                active_boxes, total_in, total_out, in_room = counter.update(objects, line_x, swap_dir)

                # Vẽ vạch phân cách & nhãn TRONG / NGOÀI
                cv2.line(raw_frame, (line_x, 0), (line_x, DISPLAY_H), (0, 255, 255), 2)
                left_label = "OUTSIDE" if swap_dir else "INSIDE"
                right_label = "INSIDE" if swap_dir else "OUTSIDE"
                cv2.putText(raw_frame, f"<-- {left_label}", (max(10, line_x - 125), 30),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 255), 2)
                cv2.putText(raw_frame, f"{right_label} -->", (min(DISPLAY_W - 135, line_x + 12), 30),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 255), 2)

                # Vẽ khung người & tâm
                for obj_id, x, y, w, h, cx, cy in active_boxes:
                    cv2.rectangle(raw_frame, (x, y), (x + w, y + h), (0, 255, 0), 2)
                    cv2.circle(raw_frame, (cx, cy), 4, (0, 0, 255), -1)
                    cv2.putText(raw_frame, f"ID:{obj_id}", (x, max(y - 8, 15)),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 0), 2)

                # Vẽ thông số tổng hợp lên góc dưới ảnh
                e2e_ms = round((time.perf_counter() - t_capture) * 1000, 1)
                info_text = f"IN: {total_in} | OUT: {total_out} | ROOM: {in_room} | {e2e_ms}ms"
                cv2.rectangle(raw_frame, (0, DISPLAY_H - 34), (DISPLAY_W, DISPLAY_H), (0, 0, 0), -1)
                cv2.putText(raw_frame, info_text, (12, DISPLAY_H - 10),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.65, (0, 255, 0), 2)

                _, buffer = cv2.imencode('.jpg', raw_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
                with frame_lock:
                    latest_drawn_frame = buffer.tobytes()
                new_frame_event.set()

                with stats_lock:
                    processed_fps += 1
                    latest_e2e_ms = e2e_ms
            else:
                record_loss(1)

        except Exception as e:
            print(f"Lỗi gửi ảnh: {e}")
            record_loss(1)

threading.Thread(target=sender_worker, daemon=True).start()

def camera_capture_worker():
    global current_frame_id
    while True:
        try:
            t_capture = time.perf_counter()
            frame = picam2.capture_array("main")
            frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

            with settings_lock:
                do_flip = config_state["flip_camera"]
            if do_flip:
                frame = cv2.flip(frame, -1)

            _, img_encoded = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 68])
            current_frame_id += 1

            if upload_queue.full():
                try:
                    upload_queue.get_nowait()
                    record_loss(1)
                except queue.Empty:
                    pass

            upload_queue.put((current_frame_id, img_encoded, frame, t_capture))
            time.sleep(0.03)
        except Exception as e:
            print(f"Lỗi camera: {e}")
            time.sleep(0.1)

threading.Thread(target=camera_capture_worker, daemon=True).start()

# --- API ĐIỀU KHIỂN & LUỒNG VIDEO ---
class SettingsUpdate(BaseModel):
    flip_camera: bool | None = None
    swap_direction: bool | None = None
    line_x: int | None = None

@app.post("/api/settings")
async def update_settings(data: SettingsUpdate):
    with settings_lock:
        if data.flip_camera is not None:
            config_state["flip_camera"] = data.flip_camera
            counter.clear_tracks()
        if data.swap_direction is not None:
            config_state["swap_direction"] = data.swap_direction
            counter.clear_tracks()
        if data.line_x is not None:
            config_state["line_x"] = max(40, min(DISPLAY_W - 40, data.line_x))
        return dict(config_state)

@app.post("/api/reset_counts")
async def reset_counts():
    counter.reset_counts()
    return {"status": "ok"}

@app.get("/api/dashboard_data")
async def get_dashboard_data():
    with stats_lock:
        hist = list(stats_history)
        e2e = latest_e2e_ms
        fps = hist[-1]["fps"] if hist else 0
    with counter.lock:
        c_in, c_out, c_room = counter.total_in, counter.total_out, counter.in_room
    with settings_lock:
        cfg = dict(config_state)
    return {
        "in": c_in, "out": c_out, "room": c_room,
        "fps": fps, "e2e_ms": e2e,
        "config": cfg, "history": hist
    }

def generate_mjpeg():
    while True:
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
    <html>
    <head>
        <title>Pi Camera — Đếm Người AI</title>
        <script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
        <style>
            body { background:#121212; color:#eee; font-family: 'Segoe UI', sans-serif; margin: 0; padding: 16px; }
            h2 { text-align: center; color: #00e676; margin: 0 0 16px; }
            .main { display: flex; flex-wrap: wrap; justify-content: center; gap: 20px; max-width: 1120px; margin: auto; }
            .left { display: flex; flex-direction: column; align-items: center; gap: 14px; }
            img { width: 640px; max-width: 100%; border: 2px solid #00e676; border-radius: 8px; background: #000; }
            .panel { width: 360px; display: flex; flex-direction: column; gap: 14px; }
            .cards { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; }
            .card { background: #1e1e1e; padding: 12px; border-radius: 8px; text-align: center; border: 1px solid #333; }
            .card .lbl { font-size: 11px; color: #aaa; text-transform: uppercase; }
            .card .val { font-size: 24px; font-weight: bold; margin-top: 4px; }
            .green { color: #00e676; } .orange { color: #ffab40; } .blue { color: #40c4ff; }
            .controls { background: #1e1e1e; padding: 16px; border-radius: 8px; border: 1px solid #333; display: flex; flex-direction: column; gap: 12px; }
            .btn-row { display: flex; gap: 8px; }
            button { flex: 1; padding: 10px; border: none; border-radius: 6px; font-weight: bold; cursor: pointer; background: #2e7d32; color: #fff; }
            button:hover { opacity: 0.9; }
            button.sec { background: #1565c0; }
            button.danger { background: #c62828; }
            .slider-box { display: flex; flex-direction: column; gap: 4px; font-size: 13px; }
            input[type=range] { width: 100%; accent-color: #00e676; }
            .chart-box { width: 640px; max-width: 100%; background: #1e1e1e; padding: 12px; border-radius: 8px; border: 1px solid #333; }
        </style>
    </head>
    <body>
        <h2>Hệ thống Đếm Người AI (Edge–Cloud)</h2>
        <div class="main">
            <div class="left">
                <img src="/video_feed" />
                <div class="chart-box">
                    <canvas id="lossChart" height="110"></canvas>
                </div>
            </div>

            <div class="panel">
                <div class="cards">
                    <div class="card"><div class="lbl">Vào (IN)</div><div class="val green" id="c_in">0</div></div>
                    <div class="card"><div class="lbl">Ra (OUT)</div><div class="val orange" id="c_out">0</div></div>
                    <div class="card"><div class="lbl">Trong phòng</div><div class="val blue" id="c_room">0</div></div>
                </div>
                <div class="cards" style="grid-template-columns: repeat(2, 1fr);">
                    <div class="card"><div class="lbl">FPS thực tế</div><div class="val green" id="fps">0</div></div>
                    <div class="card"><div class="lbl">Độ trễ toàn trình</div><div class="val orange" id="e2e">0 ms</div></div>
                </div>

                <div class="controls">
                    <div class="slider-box">
                        <label>Vị trí vạch phân cách (X): <b id="line_val">320</b> px</label>
                        <input type="range" id="line_slider" min="40" max="600" value="320" oninput="updateLine(this.value)">
                    </div>
                    <div class="btn-row">
                        <button onclick="toggleFlip()" id="btn_flip">Quay ngược Camera</button>
                        <button class="sec" onclick="toggleDir()" id="btn_dir">Đổi hướng Trong/Ngoài</button>
                    </div>
                    <button class="danger" onclick="resetCounts()">Reset bộ đếm về 0</button>
                </div>
            </div>
        </div>

        <script>
            let currentCfg = { flip_camera: true, swap_direction: false, line_x: 320 };
            let sliderDragging = false;

            const ctx = document.getElementById('lossChart').getContext('2d');
            const chart = new Chart(ctx, {
                type: 'bar',
                data: {
                    labels: [],
                    datasets: [
                        { label: 'FPS thành công', data: [], backgroundColor: '#00e676' },
                        { label: 'Frame bỏ qua', data: [], backgroundColor: '#ff5252' }
                    ]
                },
                options: { animation: false, scales: { y: { beginAtZero: true } } }
            });

            async function postSettings(payload) {
                const res = await fetch('/api/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                currentCfg = await res.json();
                syncButtons();
            }

            function syncButtons() {
                document.getElementById('btn_flip').innerText = currentCfg.flip_camera ? 'Camera: Đang xoay 180°' : 'Camera: Bình thường';
                document.getElementById('btn_dir').innerText = currentCfg.swap_direction ? 'Trái: NGOÀI | Phải: TRONG' : 'Trái: TRONG | Phải: NGOÀI';
                if (!sliderDragging) {
                    document.getElementById('line_slider').value = currentCfg.line_x;
                    document.getElementById('line_val').innerText = currentCfg.line_x;
                }
            }

            function toggleFlip() { postSettings({ flip_camera: !currentCfg.flip_camera }); }
            function toggleDir() { postSettings({ swap_direction: !currentCfg.swap_direction }); }
            function updateLine(val) {
                document.getElementById('line_val').innerText = val;
                postSettings({ line_x: parseInt(val) });
            }
            async function resetCounts() { await fetch('/api/reset_counts', { method: 'POST' }); }

            const slider = document.getElementById('line_slider');
            slider.addEventListener('mousedown', () => sliderDragging = true);
            slider.addEventListener('mouseup', () => sliderDragging = false);

            async function refreshData() {
                try {
                    const res = await fetch('/api/dashboard_data');
                    const d = await res.json();
                    document.getElementById('c_in').innerText = d.in;
                    document.getElementById('c_out').innerText = d.out;
                    document.getElementById('c_room').innerText = d.room;
                    document.getElementById('fps').innerText = d.fps + ' FPS';
                    document.getElementById('e2e').innerText = d.e2e_ms + ' ms';
                    currentCfg = d.config;
                    syncButtons();

                    chart.data.labels = d.history.map(h => h.time);
                    chart.data.datasets[0].data = d.history.map(h => h.fps);
                    chart.data.datasets[1].data = d.history.map(h => h.lost);
                    chart.update();
                } catch (e) {}
            }
            setInterval(refreshData, 500);
        </script>
    </body>
    </html>
    """

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)