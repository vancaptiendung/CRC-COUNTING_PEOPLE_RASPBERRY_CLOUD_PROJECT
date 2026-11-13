from fastapi import FastAPI, File, UploadFile
from fastapi.responses import HTMLResponse, Response
from ultralytics import YOLO
import cv2
import numpy as np
import time
import threading
import queue
from collections import deque
from datetime import datetime

app = FastAPI()
latest_frame = b""
frame_queue = queue.Queue(maxsize=30) 

print("Dang tai mo hinh AI...")
model = YOLO('yolov8n.pt') 

# ==============================================================
# CÁC BIẾN TOÀN CỤC CHO LOGIC THEO DÕI VÀ ĐẾM NGƯỜI
# ==============================================================
LINE_X = 320  # Đường ranh giới ở giữa (Do Pi gửi lên ảnh 640x480 nên giữa là 320)
MAX_DISAPPEARED = 10
MAX_DISTANCE = 150 # Giới hạn khoảng cách nhận diện cùng một người

trackable_objects = {}
next_object_id = 0
TOTAL_IN = 0
TOTAL_OUT = 0
PEOPLE_IN_ROOM = 0

def ai_worker():
    """Luồng chạy ngầm: Chuyên lấy ảnh từ hàng đợi ra để xử lý AI và Đếm người"""
    global latest_frame, trackable_objects, next_object_id
    global TOTAL_IN, TOTAL_OUT, PEOPLE_IN_ROOM
    
    prev_time = time.time()
    
    while True:
        if not frame_queue.empty():
            img = frame_queue.get()
            
            # Tính FPS
            current_time = time.time()
            fps = 1 / (current_time - prev_time) if prev_time > 0 else 0
            prev_time = current_time

            # Chạy YOLOv8
            results = model(img, classes=[0], imgsz=320, verbose=False)
            
            # Lấy frame đã vẽ sẵn Bounding Box của YOLO
            display_frame = results[0].plot()
            DISPLAY_H, DISPLAY_W = display_frame.shape[:2]

            # 1. Trích xuất tâm (Centroids) từ YOLOv8
            current_centroids = []
            for box in results[0].boxes:
                # Trích xuất tọa độ [x1, y1, x2, y2]
                x1, y1, x2, y2 = box.xyxy[0].cpu().numpy()
                cX = int((x1 + x2) / 2.0)
                cY = int((y1 + y2) / 2.0)
                current_centroids.append((cX, cY, int(x1), int(y1), int(x2), int(y2)))

            # ==============================================================
            # 2. LOGIC THEO DÕI & ĐẾM QUÁN TÍNH (TỪ CODE CŨ CỦA BẠN)
            # ==============================================================
            matches = []
            for i, (cX, cY, startX, startY, endX, endY) in enumerate(current_centroids):
                for obj_id, obj_data in trackable_objects.items():
                    if len(obj_data) == 4:
                        old_cX, old_cY, zone_history, disappeared = obj_data
                        dx, dy = 0, 0
                    else:
                        old_cX, old_cY, dx, dy, zone_history, disappeared = obj_data
                    
                    pred_cX = old_cX + (dx * (disappeared + 1))
                    pred_cY = old_cY + (dy * (disappeared + 1))
                    d = np.hypot(cX - pred_cX, cY - pred_cY)
                    matches.append((d, i, obj_id))

            matches.sort(key=lambda x: x[0])
            
            used_centroids, used_ids = set(), set()
            updated_trackable_objects = {}

            for d, i, obj_id in matches:
                if d > MAX_DISTANCE or i in used_centroids or obj_id in used_ids: 
                    continue

                cX, cY, startX, startY, endX, endY = current_centroids[i]
                obj_data = trackable_objects[obj_id]
                old_cX, old_cY = obj_data[0], obj_data[1]
                dx, dy = cX - old_cX, cY - old_cY

                zone_history = obj_data[2] if len(obj_data) == 4 else obj_data[4]
                zone = "INSIDE" if cX < LINE_X else "OUTSIDE"
                
                if len(zone_history) == 0 or zone_history[-1] != zone:
                    zone_history.append(zone)

                updated_trackable_objects[obj_id] = (cX, cY, dx, dy, zone_history, 0)
                used_centroids.add(i)
                used_ids.add(obj_id)

            for i, (cX, cY, startX, startY, endX, endY) in enumerate(current_centroids):
                if i not in used_centroids:
                    zone = "INSIDE" if cX < LINE_X else "OUTSIDE"
                    updated_trackable_objects[next_object_id] = (cX, cY, 0, 0, deque([zone], maxlen=10), 0)
                    used_ids.add(next_object_id)
                    next_object_id += 1

            for obj_id, data in updated_trackable_objects.items():
                cX, cY, dx, dy, zone_history, disappeared = data
                if disappeared == 0: 
                    final_comp = []
                    for z in zone_history:
                        if not final_comp or final_comp[-1] != z: 
                            final_comp.append(z)

                    if "OUTSIDE" in final_comp and "INSIDE" in final_comp:
                        idx_out = final_comp.index("OUTSIDE")
                        idx_in = final_comp.index("INSIDE")
                        
                        if idx_out < idx_in: 
                            TOTAL_IN += 1
                            PEOPLE_IN_ROOM = TOTAL_IN - TOTAL_OUT
                            updated_trackable_objects[obj_id] = (cX, cY, dx, dy, deque(["INSIDE"], maxlen=10), 0)
                            # Có thể gọi log SQL IN ở đây
                            
                        elif idx_in < idx_out and PEOPLE_IN_ROOM > 0: 
                            TOTAL_OUT += 1
                            PEOPLE_IN_ROOM = TOTAL_IN - TOTAL_OUT
                            updated_trackable_objects[obj_id] = (cX, cY, dx, dy, deque(["OUTSIDE"], maxlen=10), 0)
                            # Có thể gọi log SQL OUT ở đây

            for obj_id, obj_data in trackable_objects.items():
                if obj_id not in used_ids:
                    if len(obj_data) == 4:
                        old_cX, old_cY, zone_history, disappeared = obj_data
                        dx, dy = 0, 0
                    else:
                        old_cX, old_cY, dx, dy, zone_history, disappeared = obj_data
                    
                    disappeared += 1
                    if disappeared <= MAX_DISAPPEARED:
                        updated_trackable_objects[obj_id] = (old_cX, old_cY, dx, dy, zone_history, disappeared)

            trackable_objects = updated_trackable_objects

            # ==============================================================
            # 3. VẼ GIAO DIỆN HIỂN THỊ (DEBUG MODE)
            # ==============================================================
            # Vẽ vạch ranh giới
            cv2.line(display_frame, (LINE_X, 0), (LINE_X, DISPLAY_H), (0, 255, 255), 2)
            
            # Ghi rõ bên nào là Trong, bên nào là Ngoài lên màn hình
            cv2.putText(display_frame, "INSIDE", (10, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)
            cv2.putText(display_frame, "OUTSIDE", (LINE_X + 10, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 255, 255), 2)

            # Vẽ mã ID và vị trí bám theo người di chuyển
            for obj_id, data in trackable_objects.items():
                cX, cY = data[0], data[1]
                zone_history = data[4]
                disappeared = data[5]
                
                if disappeared == 0:
                    current_zone = zone_history[-1] if len(zone_history) > 0 else "UNKNOWN"
                    cv2.circle(display_frame, (cX, cY), 5, (0, 0, 255), -1)
                    
                    # Text bám theo người, VD: "ID: 1 | OUTSIDE"
                    debug_text = f"ID: {obj_id} | {current_zone}"
                    cv2.putText(display_frame, debug_text, (cX - 30, cY - 20), 
                                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 0, 255), 2)

            info_str = f"IN: {TOTAL_IN} | OUT: {TOTAL_OUT} | ROOM: {PEOPLE_IN_ROOM}"
            cv2.putText(display_frame, f"FPS: {fps:.1f}", (15, 25), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 255), 2)
            cv2.putText(display_frame, info_str, (15, 55), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 255, 0), 2)

            _, buffer = cv2.imencode('.jpg', display_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            latest_frame = buffer.tobytes()
        else:
            time.sleep(0.01) # Nghỉ nhẹ nếu hàng đợi trống

# Khởi động luồng AI
threading.Thread(target=ai_worker, daemon=True).start()

@app.post("/upload")
async def upload_image(file: UploadFile = File(...)):
    contents = await file.read()
    nparr = np.frombuffer(contents, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
    
    if img is not None:
        if frame_queue.full():
            frame_queue.get()
        frame_queue.put(img)
        
    return {"status": "ok"}

@app.get("/latest.jpg")
async def get_latest_image():
    if latest_frame:
        return Response(content=latest_frame, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    return {"error": "Chua co anh"}

@app.get("/", response_class=HTMLResponse)
async def index():
    return """
    <!DOCTYPE html>
    <html>
    <head><title>AI Lab Camera</title><style>img { max-width: 90%; border: 3px solid #00f; border-radius: 8px; }</style></head>
    <body style="text-align:center; background:#1a1a1a; color:#fff;">
        <h2>Hệ thống AI - Tracking & Counting</h2>
        <img id="cam" src="/latest.jpg" />
        <script>
            const img = document.getElementById('cam');
            function fetchNextFrame() {
                img.src = '/latest.jpg?t=' + new Date().getTime();
            }
            img.onload = function() { setTimeout(fetchNextFrame, 30); }; 
            img.onerror = function() { setTimeout(fetchNextFrame, 200); };
            setTimeout(fetchNextFrame, 30);
        </script>
    </body>
    </html>
    """