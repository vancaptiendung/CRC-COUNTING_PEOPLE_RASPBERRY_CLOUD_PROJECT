from picamera2 import Picamera2
import cv2
import requests
import time
import threading
import queue

CLOUD_IP = "100.83.225.124"
UPLOAD_URL = f"http://{CLOUD_IP}:8000/upload"

picam2 = Picamera2()
config = picam2.create_video_configuration(main={"size": (1024, 768), "format": "BGR888"})
picam2.configure(config)
picam2.start()
time.sleep(2)

session = requests.Session()
# Hàng đợi chứa ảnh để luồng gửi mạng xử lý
upload_queue = queue.Queue(maxsize=10)

def sender_worker():
    """Luồng chạy ngầm: Lấy ảnh từ hàng đợi và gửi qua Tailscale"""
    while True:
        img_encoded = upload_queue.get()
        try:
            session.post(
                UPLOAD_URL,
                files={"file": ("frame.jpg", img_encoded.tobytes(), "image/jpeg")},
                timeout=1
            )
        except Exception:
            pass # Bỏ qua lỗi mạng, tiếp tục gửi tấm sau

# Khởi động luồng gửi mạng
threading.Thread(target=sender_worker, daemon=True).start()

print(f"Bat dau STREAM (Da luong) len {UPLOAD_URL} ...")


while True:
    try:
        frame = picam2.capture_array("main")
        frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
        frame = cv2.flip(frame, -1)
        
        # 2. BƯỚC QUAN TRỌNG: Resize ảnh xuống 640x480 bằng OpenCV trước khi nén
        # Việc này giúp giữ nguyên góc nhìn rộng nhưng giảm dung lượng mạng đi 4 lần
        frame_resized = cv2.resize(frame, (640, 480))
        
        # 3. Nén ảnh đã resize
        _, img_encoded = cv2.imencode('.jpg', frame_resized, [int(cv2.IMWRITE_JPEG_QUALITY), 70])

        if upload_queue.full():
            upload_queue.get()
        upload_queue.put(img_encoded)
        
    except Exception as e:
        print(f"Loi chup: {e}")
        time.sleep(0.5)