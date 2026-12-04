from fastapi import FastAPI, File, UploadFile, Form
from fastapi.responses import HTMLResponse, StreamingResponse
from ultralytics import YOLO
import numpy as np
import cv2
import threading
import time

app = FastAPI()
model = YOLO('yolov8n.pt')
ai_lock = threading.Lock()

next_object_id = 0

# --- BIẾN THEO DÕI (DASHBOARD) ---
latest_server_frame = None
frame_lock = threading.Lock()
new_frame_event = threading.Event()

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
    """Tính FPS thực tế Server xử lý được mỗi giây"""
    global fps_counter
    while True:
        time.sleep(1.0)
        with stats_lock:
            server_stats["fps"] = fps_counter
            fps_counter = 0

threading.Thread(target=fps_worker, daemon=True).start()


@app.post("/analyze")
async def analyze_frame(frame_id: int = Form(...), file: UploadFile = File(...)):
    global next_object_id, latest_server_frame, fps_counter
    t_start = time.perf_counter()

    # 1. Nhận và giải mã ảnh
    contents = await file.read()
    img_size_kb = len(contents) / 1024.0
    
    nparr = np.frombuffer(contents, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    t_decode = time.perf_counter()
    
    if img is None:
        return {"error": "Lỗi ảnh"}

    h_img, w_img = img.shape[:2]
    detected_objects = []

    # 2. Chạy AI (YOLO)
    t_yolo_start = time.perf_counter()
    with ai_lock:
        results = model(img, classes=[0], imgsz=320, verbose=False)
        for box in results[0].boxes:
            x1, y1, x2, y2 = map(int, box.xyxy[0].cpu().tolist())
            conf = float(box.conf[0].cpu())
            
            obj_id = next_object_id
            next_object_id += 1
            
            detected_objects.append({
                "id": obj_id,
                "x": x1,
                "y": y1,
                "w": x2 - x1,
                "h": y2 - y1
            })
            
            # Vẽ khung để hiển thị trên Dashboard của Server
            cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
            cv2.putText(img, f"ID:{obj_id} ({conf:.2f})", (x1, max(y1 - 8, 15)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 255, 255), 2)

    t_yolo_end = time.perf_counter()

    # 3. Cập nhật ảnh cho Web Dashboard Server
    _, buffer = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 65])
    with frame_lock:
        latest_server_frame = buffer.tobytes()
    new_frame_event.set()

    # 4. Cập nhật thông số giám sát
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

    # Trả JSON gọn nhẹ cho Raspberry Pi
    return {
        "frame_id": frame_id,
        "objects": detected_objects
    }


# --- API CHO WEB DASHBOARD TRÊN SERVER ---
def generate_server_stream():
    while True:
        new_frame_event.wait(timeout=1.0)
        new_frame_event.clear()
        with frame_lock:
            frame_bytes = latest_server_frame
        if frame_bytes:
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')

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
    <html>
    <head>
        <title>Cloud AI Server Monitor</title>
        <style>
            body { background: #121212; color: #e0e0e0; font-family: 'Segoe UI', sans-serif; margin: 0; padding: 20px; }
            h2 { text-align: center; color: #00e676; margin-bottom: 20px; }
            .layout { display: flex; flex-wrap: wrap; justify-content: center; gap: 24px; max-width: 1100px; margin: auto; }
            .video-box { background: #1e1e1e; padding: 12px; border-radius: 10px; border: 1px solid #333; }
            .video-box img { width: 640px; max-width: 100%; border-radius: 6px; display: block; background: #000; }
            .stats-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; width: 340px; align-content: start; }
            .card { background: #1e1e1e; padding: 14px; border-radius: 8px; border: 1px solid #333; }
            .card .label { font-size: 12px; color: #9e9e9e; text-transform: uppercase; }
            .card .value { font-size: 22px; font-weight: bold; color: #fff; margin-top: 4px; }
            .highlight { color: #00e676 !important; }
            .warn { color: #ffab40 !important; }
        </style>
    </head>
    <body>
        <h2>Cloud AI Server — Giám sát nhận & xử lý ảnh</h2>
        <div class="layout">
            <div class="video-box">
                <img src="/server_video" alt="Đang chờ ảnh từ Raspberry Pi..." />
            </div>
            <div class="stats-grid">
                <div class="card"><div class="label">Tốc độ xử lý</div><div class="value highlight" id="fps">0 FPS</div></div>
                <div class="card"><div class="label">Đối tượng (Người)</div><div class="value" id="objects">0</div></div>
                <div class="card"><div class="label">Thời gian YOLO</div><div class="value warn" id="yolo_ms">0 ms</div></div>
                <div class="card"><div class="label">Tổng xử lý / Frame</div><div class="value" id="total_ms">0 ms</div></div>
                <div class="card"><div class="label">Giải mã ảnh</div><div class="value" id="decode_ms">0 ms</div></div>
                <div class="card"><div class="label">Dung lượng ảnh</div><div class="value" id="size_kb">0 KB</div></div>
                <div class="card"><div class="label">Độ phân giải</div><div class="value" id="res">-</div></div>
                <div class="card"><div class="label">Frame ID / Tổng</div><div class="value" id="frames">0</div></div>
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
                } catch (e) {}
            }
            setInterval(fetchStats, 500);
        </script>
    </body>
    </html>
    """