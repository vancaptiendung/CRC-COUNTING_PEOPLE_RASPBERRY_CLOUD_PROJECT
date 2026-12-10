import os
import hmac
import time
import struct
import asyncio
import logging
import threading
from logging.handlers import RotatingFileHandler
from contextlib import asynccontextmanager

import cv2
import numpy as np
import psutil
from dotenv import load_dotenv
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, StreamingResponse
from ultralytics import YOLO

load_dotenv()
WS_TOKEN = os.getenv("WS_TOKEN", "")

# --- CẤU HÌNH LOG CHẨN ĐOÁN TRÊN CLOUD ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

cloud_logger = logging.getLogger("CloudAI")
cloud_logger.setLevel(logging.INFO)
cloud_logger.propagate = False
if not cloud_logger.handlers:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = RotatingFileHandler(
        os.path.join(LOG_DIR, "cloud_ws.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8"
    )
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    cloud_logger.addHandler(fh)
    cloud_logger.addHandler(sh)

stop_event = threading.Event()
latest_server_frame = None
frame_lock = threading.Lock()
new_frame_event = threading.Event()
active_viewers = 0

@asynccontextmanager
async def lifespan(app: FastAPI):
    cloud_logger.info("[SERVER] Khởi động Cloud AI Inference Server...")
    yield
    cloud_logger.info("[SERVER] Đang dừng Cloud AI Inference Server...")
    stop_event.set()
    new_frame_event.set()

app = FastAPI(lifespan=lifespan)
model = YOLO('yolov8n.pt')
ai_lock = threading.Lock()

server_stats = {
    "frame_id": 0,
    "total_processed": 0,
    "img_size_kb": 0.0,
    "resolution": "0x0",
    "decode_ms": 0.0,
    "yolo_ms": 0.0,
    "total_ms": 0.0,
    "objects_count": 0,
    "fps": 0.0,
    "last_update": "Chưa có dữ liệu"
}
fps_counter = 0
stats_lock = threading.Lock()

def fps_worker():
    global fps_counter
    while not stop_event.is_set():
        stop_event.wait(1.0)
        with stats_lock:
            server_stats["fps"] = fps_counter
            fps_counter = 0

threading.Thread(target=fps_worker, daemon=True).start()

def run_yolo_sync(frame_id: int, contents: bytes, draw_preview: bool):
    global latest_server_frame, fps_counter
    t_start = time.perf_counter()

    img_size_kb = len(contents) / 1024.0
    nparr = np.frombuffer(contents, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    t_decode = time.perf_counter()

    if img is None:
        return None

    h_img, w_img = img.shape[:2]
    detected_objects = []

    t_yolo_start = time.perf_counter()
    with ai_lock:
        results = model(img, classes=[0], imgsz=320, verbose=False)
        for box in results[0].boxes:
            x1, y1, x2, y2 = map(int, box.xyxy[0].cpu().tolist())
            conf = float(box.conf[0].cpu())

            detected_objects.append({
                "x": x1,
                "y": y1,
                "w": x2 - x1,
                "h": y2 - y1
            })

            if draw_preview:
                cv2.rectangle(img, (x1, y1), (x2, y2), (16, 185, 129), 2)
                cv2.putText(img, f"{conf:.2f}", (x1, max(y1 - 6, 15)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (56, 189, 248), 2)

    t_yolo_end = time.perf_counter()

    if draw_preview:
        _, buffer = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 68])
        with frame_lock:
            latest_server_frame = buffer.tobytes()
        new_frame_event.set()

    t_end = time.perf_counter()
    with stats_lock:
        fps_counter += 1
        server_stats["frame_id"] = frame_id
        server_stats["total_processed"] += 1
        server_stats["img_size_kb"] = round(img_size_kb, 1)
        server_stats["resolution"] = f"{w_img}x{h_img}"
        server_stats["decode_ms"] = round((t_decode - t_start) * 1000, 1)
        server_stats["yolo_ms"] = round((t_yolo_end - t_yolo_start) * 1000, 1)
        server_stats["total_ms"] = round((t_end - t_start) * 1000, 1)
        server_stats["objects_count"] = len(detected_objects)
        server_stats["last_update"] = time.strftime("%H:%M:%S")

    return {
        "frame_id": frame_id,
        "objects": detected_objects
    }

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    client_ip = websocket.client.host if websocket.client else "unknown"
    auth_header = websocket.headers.get("authorization", "")
    expected = f"Bearer {WS_TOKEN}"
    if WS_TOKEN and not hmac.compare_digest(auth_header, expected):
        cloud_logger.warning(f"[WS] Từ chối kết nối sai Token từ {client_ip}")
        await websocket.close(code=1008)  # Policy Violation
        return

    await websocket.accept()
    cloud_logger.info(f"[WS] Raspberry Pi kết nối thành công từ {client_ip}")
    loop = asyncio.get_running_loop()

    last_rx_ts = time.perf_counter()
    last_frame_id = 0
    max_yolo_ms = 0.0

    # Watchdog theo dõi xem luồng nhận từ Pi có bị "đứng hình" quá 8s không
    async def watchdog_task():
        while not stop_event.is_set():
            await asyncio.sleep(5.0)
            idle_sec = time.perf_counter() - last_rx_ts
            if idle_sec > 8.0:
                cpu = psutil.cpu_percent()
                ram = psutil.virtual_memory().percent
                cloud_logger.warning(
                    f"[WATCHDOG] Không nhận được gói nào từ Pi suốt {idle_sec:.1f}s! "
                    f"(Last Frame #{last_frame_id} | Cloud CPU: {cpu}% | RAM: {ram}%)"
                )

    wd = asyncio.create_task(watchdog_task())

    try:
        while not stop_event.is_set():
            data = await websocket.receive_bytes()
            now = time.perf_counter()
            gap_ms = (now - last_rx_ts) * 1000
            last_rx_ts = now

            if gap_ms > 3000:
                cloud_logger.warning(
                    f"[NET-LAG] Khoảng trống giữa 2 gói lên tới {gap_ms:.0f} ms tại Frame #{last_frame_id}"
                )

            if len(data) < 12:
                continue

            frame_id, t_capture = struct.unpack("!Id", data[:12])
            last_frame_id = frame_id
            jpg_bytes = data[12:]

            t_exec_wait = time.perf_counter()
            result = await loop.run_in_executor(
                None, run_yolo_sync, frame_id, jpg_bytes, active_viewers > 0
            )
            exec_total_ms = (time.perf_counter() - t_exec_wait) * 1000
            if exec_total_ms > max_yolo_ms:
                max_yolo_ms = exec_total_ms

            if exec_total_ms > 1000:
                cloud_logger.warning(
                    f"[CPU-SPIKE] Frame #{frame_id} xử lý mất {exec_total_ms:.0f} ms "
                    f"(CPU: {psutil.cpu_percent()}%)"
                )

            if result is not None:
                result["t_capture"] = t_capture
                result["cloud_ts"] = time.time()
                await websocket.send_json(result)

    except WebSocketDisconnect as e:
        cloud_logger.error(
            f"[WS-CLOSE] Raspberry Pi ngắt kết nối! Code={e.code}, Reason='{e.reason}', "
            f"LastFrame=#{last_frame_id}, MaxExec={max_yolo_ms:.1f}ms, CPU={psutil.cpu_percent()}%"
        )
    except Exception as e:
        if not stop_event.is_set():
            cloud_logger.error(
                f"[WS-ERR] Lỗi ngoại lệ WebSocket ({type(e).__name__}: {e}) tại Frame #{last_frame_id}"
            )
    finally:
        wd.cancel()

def generate_server_stream():
    global active_viewers
    active_viewers += 1
    try:
        while not stop_event.is_set():
            new_frame_event.wait(timeout=1.0)
            new_frame_event.clear()
            with frame_lock:
                frame_bytes = latest_server_frame
            if frame_bytes:
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')
    finally:
        active_viewers = max(0, active_viewers - 1)

@app.get("/server_video")
async def server_video():
    return StreamingResponse(generate_server_stream(), media_type="multipart/x-mixed-replace; boundary=frame")

@app.get("/server_stats")
async def get_server_stats():
    with stats_lock:
        return dict(server_stats)

@app.get("/", response_class=HTMLResponse)
async def server_dashboard():
    return """
    <!DOCTYPE html>
    <html lang="vi">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Cloud AI Inference Monitor</title>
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
            }
            * { box-sizing: border-box; margin: 0; padding: 0; }
            body {
                background: var(--bg-body); color: var(--text-main);
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                padding: 24px;
            }
            .container { max-width: 1120px; margin: 0 auto; }
            header {
                display: flex; justify-content: space-between; align-items: center;
                padding-bottom: 16px; margin-bottom: 20px; border-bottom: 1px solid var(--border);
            }
            header h1 { font-size: 20px; font-weight: 700; }
            header span { font-size: 13px; color: var(--text-muted); }
            .layout { display: grid; grid-template-columns: 1.4fr 1fr; gap: 20px; }
            @media (max-width: 900px) { .layout { grid-template-columns: 1fr; } }
            .card {
                background: var(--bg-card); border: 1px solid var(--border);
                border-radius: 14px; padding: 16px;
            }
            .card-title {
                font-size: 12px; font-weight: 600; color: var(--text-muted);
                text-transform: uppercase; letter-spacing: 0.5px; margin-bottom: 12px;
            }
            .video-box {
                border-radius: 10px; overflow: hidden; background: #000;
                border: 1px solid var(--border); aspect-ratio: 4 / 3;
            }
            .video-box img { width: 100%; height: 100%; object-fit: cover; display: block; }
            .stats-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
            .stat-item {
                background: var(--bg-elevated); border: 1px solid var(--border);
                border-radius: 10px; padding: 14px;
            }
            .stat-item .lbl { font-size: 11px; color: var(--text-muted); text-transform: uppercase; font-weight: 600; }
            .stat-item .val { font-size: 22px; font-weight: 700; margin-top: 6px; font-variant-numeric: tabular-nums; }
            .green { color: var(--accent-green); }
            .amber { color: var(--accent-amber); }
            .blue { color: var(--accent-blue); }
        </style>
    </head>
    <body>
        <div class="container">
            <header>
                <div>
                    <h1>Cloud AI Server — YOLOv8n Inference</h1>
                    <span>Nhận luồng WebSocket nhị phân từ Raspberry Pi</span>
                </div>
                <span id="last_upd">Cập nhật: --:--:--</span>
            </header>

            <div class="layout">
                <div class="card">
                    <div class="card-title">Khung hình nhận diện trên Server (320×240)</div>
                    <div class="video-box">
                        <img src="/server_video" alt="Đang chờ luồng từ Raspberry Pi..." />
                    </div>
                </div>

                <div class="card">
                    <div class="card-title">Thông số xử lý thời gian thực</div>
                    <div class="stats-grid">
                        <div class="stat-item"><div class="lbl">Tốc độ xử lý</div><div class="val green" id="fps">0 FPS</div></div>
                        <div class="stat-item"><div class="lbl">Người phát hiện</div><div class="val blue" id="objects">0</div></div>
                        <div class="stat-item"><div class="lbl">Thời gian YOLO</div><div class="val amber" id="yolo_ms">0 ms</div></div>
                        <div class="stat-item"><div class="lbl">Tổng xử lý / Frame</div><div class="val" id="total_ms">0 ms</div></div>
                        <div class="stat-item"><div class="lbl">Giải mã JPEG</div><div class="val" id="decode_ms">0 ms</div></div>
                        <div class="stat-item"><div class="lbl">Dung lượng gói</div><div class="val" id="size_kb">0 KB</div></div>
                        <div class="stat-item"><div class="lbl">Độ phân giải gửi</div><div class="val" id="res">-</div></div>
                        <div class="stat-item"><div class="lbl">Frame ID / Tổng</div><div class="val" id="frames">0</div></div>
                    </div>
                </div>
            </div>
        </div>

        <script>
            async function fetchStats() {
                try {
                    const res = await fetch('/server_stats');
                    const d = await res.json();
                    document.getElementById('fps').innerText = d.fps + ' FPS';
                    document.getElementById('objects').innerText = d.objects_count;
                    document.getElementById('yolo_ms').innerText = d.yolo_ms + ' ms';
                    document.getElementById('total_ms').innerText = d.total_ms + ' ms';
                    document.getElementById('decode_ms').innerText = d.decode_ms + ' ms';
                    document.getElementById('size_kb').innerText = d.img_size_kb + ' KB';
                    document.getElementById('res').innerText = d.resolution;
                    document.getElementById('frames').innerText = '#' + d.frame_id + ' (' + d.total_processed + ')';
                    document.getElementById('last_upd').innerText = 'Cập nhật: ' + d.last_update;
                } catch (e) {}
            }
            setInterval(fetchStats, 500);
        </script>
    </body>
    </html>
    """