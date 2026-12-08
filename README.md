# Edge–Cloud AI People Counter (Raspberry Pi + Cloud YOLOv8)

Hệ thống giám sát và đếm người ra/vào phòng theo thời gian thực dựa trên kiến trúc phân tán **Edge–Cloud**:
* **Edge Node (Raspberry Pi + Picamera2):** Thu thập hình ảnh góc rộng, xử lý tiền kỳ (`320×240`), truyền dữ liệu bất đồng bộ qua **WebSocket Pipelining**, theo dõi đa đối tượng theo quán tính (Centroid + Velocity Prediction), lưu trữ lịch sử SQLite phân lớp và cung cấp Web Dashboard phân quyền.
* **Cloud Inference Node (FastAPI + YOLOv8n):** Nhận luồng nhị phân qua mạng VPN lưới **Tailscale**, chạy suy luận nhận diện người (`person`, `imgsz=320`) và trả về tọa độ bounding box với độ trễ thấp.

---

## 1. Cấu trúc thư mục (Modular Architecture)

```text
CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/
├── raspberry-pi/
│   ├── main.py                 # Khởi tạo FastAPI, quản lý vòng đời (lifespan) & Uvicorn
│   ├── server.py               # Entry point tương thích ngược với systemd service
│   ├── config.py               # Nạp biến môi trường (.env), hằng số cấu hình & RotatingFileHandler
│   ├── security.py             # Lớp SecurityManager (HMAC-SHA256 session, chống CSRF & Brute-force)
│   ├── state.py                # Quản lý trạng thái runtime & lưu trữ JSON nguyên tử (atomic write)
│   ├── database.py             # Lớp SQLiteHistoryManager (traffic_logs, audit_logs, daily_summaries)
│   ├── tracker.py              # Lớp PeopleCounter (thuật toán theo dõi quán tính & kiểm đếm)
│   ├── camera_service.py       # Lớp CameraManager (Picamera2, lịch nghỉ 18:00–06:00, MJPEG stream)
│   ├── ws_client.py            # Lớp CloudWSClient (WebSocket Pipelining bất đồng bộ)
│   ├── routes.py               # Định nghĩa các REST API (Auth, Admin Control, Logs, Export CSV)
│   ├── templates/
│   │   └── dashboard.html      # Giao diện Web Dashboard tách biệt hoàn toàn khỏi logic Python
│   ├── .env                    # Biến môi trường cục bộ (không commit lên Git)
│   ├── pi_counter_state.json   # Trạng thái bộ đếm & cấu hình gần nhất (không commit)
│   ├── pi_history.db           # Cơ sở dữ liệu SQLite lưu lịch sử & chốt sổ ngày (không commit)
│   └── logs/
│       └── system.log          # Nhật ký kỹ thuật & mạng xoay vòng tối đa 5MB x 3 file (không commit)
├── cloud-server/
│   ├── web_server.py           # Server AI suy luận YOLOv8n & WebSocket Endpoint
│   └── .env                    # Token xác thực WebSocket cục bộ (không commit lên Git)
├── .gitignore                  # Chặn các file nhạy cảm, DB, log và trọng số model
└── README.md
```

---

## 2. Thông số kỹ thuật & Hiệu năng

| Thành phần | Thông số cấu hình | Ghi chú |
| :--- | :--- | :--- |
| **Camera Capture** | Sensor `1640×1232` $\rightarrow$ Main `640×480` (`BGR888`) | Góc rộng tối đa, hiển thị local mượt ~30 FPS |
| **Luồng gửi AI** | Resize `320×240`, JPEG Quality `55` (~8–12 KB/frame) | Khớp trực tiếp với kích thước đầu vào của YOLO |
| **Giao thức truyền** | Binary WebSocket (`!Id` header + JPEG payload) | Pipelining tối đa `MAX_IN_FLIGHT = 2` frame |
| **Mạng kết nối** | Tailscale Mesh VPN (WireGuard P2P) | Xác thực qua header `Authorization: Bearer <WS_TOKEN>` |
| **Model AI** | `YOLOv8n` (`classes=[0]`, `imgsz=320`) | Chỉ lọc class người (`person`) để tối ưu tốc độ |
| **Tốc độ thực tế** | **18–25+ FPS** (E2E latency ~60–110 ms) | Cải thiện gấp 3–4 lần so với kiến trúc HTTP tuần tự ban đầu |
| **Lịch vận hành** | Tự tắt `18:00` (chốt sổ SQLite + reset) — Tự bật `06:00` | Hỗ trợ nút bật/tắt thủ công override trên giao diện |
| **Lưu trữ & Logging** | SQLite WAL (`pi_history.db`) + `RotatingFileHandler` | Tách biệt dữ liệu báo cáo CSV và log kỹ thuật hệ thống |

---

## 3. Hướng dẫn cài đặt và vận hành

### Bước 1: Cài đặt thư viện trên cả 2 máy
* **Trên Raspberry Pi:**
  ```bash
  pip install fastapi uvicorn websockets opencv-python-headless numpy python-dotenv
  # Đảm bảo đã cài sẵn python3-picamera2 trên Raspberry Pi OS
  ```
* **Trên Cloud Server:**
  ```bash
  pip install fastapi uvicorn websockets ultralytics opencv-python-headless numpy python-dotenv
  ```

### Bước 2: Cấu hình biến môi trường (`.env`)
Tạo chuỗi khóa ngẫu nhiên bằng lệnh:
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

1. **Trên Raspberry Pi (`raspberry-pi/.env`):**
   ```env
   CLOUD_IP=100.x.x.x
   ADMIN_PASSWORD=MatKhauQuanTriManh
   SECRET_KEY=<chuoi_hex_64_ky_tu_ngau_nhien>
   WS_TOKEN=<ma_xac_thuc_websocket_chung>
   ```
2. **Trên Cloud Server (`cloud-server/.env`):**
   ```env
   WS_TOKEN=<ma_xac_thuc_websocket_chung>
   ```

### Bước 3: Khởi chạy dịch vụ (`systemd`)
* **Trên Raspberry Pi (`/etc/systemd/system/pi-counter.service`):**
  ```ini
  [Unit]
  Description=Edge AI People Counter (Raspberry Pi)
  After=network-online.target tailscaled.service
  Wants=network-online.target

  [Service]
  Type=simple
  User=pi
  WorkingDirectory=/home/pi/CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/raspberry-pi
  ExecStart=/usr/bin/python3 /home/pi/CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/raspberry-pi/main.py
  Restart=always
  RestartSec=3
  Environment=PYTHONUNBUFFERED=1

  [Install]
  WantedBy=multi-user.target
  ```
* **Trên Cloud Server (`/etc/systemd/system/cloud-ai.service`):**
  ```ini
  [Unit]
  Description=Cloud AI YOLO Inference Server
  After=network-online.target tailscaled.service
  Wants=network-online.target

  [Service]
  Type=simple
  User=ubuntu
  WorkingDirectory=/home/ubuntu/CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/cloud-server
  ExecStart=/usr/local/bin/uvicorn web_server:app --host 0.0.0.0 --port 8000
  Restart=always
  RestartSec=3
  Environment=PYTHONUNBUFFERED=1

  [Install]
  WantedBy=multi-user.target
  ```

---

## 4. Các vấn đề thực tế đã gặp & Giải pháp khắc phục

### Vấn đề 1: Nghẽn cổ chai mạng qua Tailscale (chỉ đạt 6–7 FPS)
* **Nguyên nhân:** Kiến trúc HTTP POST tuần tự buộc Raspberry Pi phải chờ phản hồi của frame trước mới gửi frame tiếp theo, cộng thêm việc gửi ảnh `640×480` (~40 KB) trong khi YOLOv8 chỉ suy luận ở `imgsz=320`.
* **Giải pháp:** Chuyển sang **WebSocket Pipelining** bất đồng bộ với gói tin nhị phân (`MAX_IN_FLIGHT = 2`), resize ảnh xuống **`320×240`** (JPEG quality `55`) trước khi gửi và tách luồng vẽ video local khỏi luồng mạng AI.

### Vấn đề 2: Treo tiến trình khi dừng dịch vụ hoặc nhấn `Ctrl + C`
* **Nguyên nhân:** Các generator MJPEG (`/video_feed`) và vòng lặp WebSocket chạy vô tận khiến Uvicorn đứng chờ đóng kết nối khi nhận tín hiệu dừng.
* **Giải pháp:** Sử dụng `lifespan` của FastAPI kết hợp cờ `threading.Event()` (`stop_event`) để chủ động ngắt toàn bộ luồng streaming và giải phóng `Picamera2` ngay lập tức.

### Vấn đề 3: Lịch tự động tắt 18:00 – 06:00 & Chốt sổ dữ liệu cuối ngày
* **Nguyên nhân:** Hệ điều hành mặc định dùng múi giờ UTC, và nếu reset bộ đếm vào 18:00 mà không lưu trữ thì dữ liệu thống kê trong ngày sẽ mất.
* **Giải pháp:** Đồng bộ múi giờ hệ thống sang `Asia/Ho_Chi_Minh`; bổ sung cơ chế tự động chốt sổ tổng kết ngày (`total_in`, `total_out`, `remaining_room`, `disconnect_count`) vào bảng `daily_summaries` của SQLite lúc **18:00** trước khi reset bộ đếm về `0`, đồng thời hỗ trợ `manual_override_period` cho phép bật/tắt thủ công bất cứ lúc nào.

### Vấn đề 4: Tách bạch dữ liệu báo cáo & Nhật ký kỹ thuật hệ thống
* **Nguyên nhân:** Gộp chung sự kiện người ra/vào với lỗi rớt mạng và thao tác cấu hình vào cùng một bảng làm nhiễu báo cáo CSV và tăng tần suất ghi thẻ nhớ SD.
* **Giải pháp:** Phân tách thành 2 lớp chuẩn:
  1. **SQLite (`pi_history.db` — chế độ WAL):** Tách riêng 3 bảng `traffic_logs` (ra/vào/chỉnh tay), `audit_logs` (thao tác Admin & lịch vận hành) và `daily_summaries` (tổng kết 18:00), hỗ trợ tra cứu theo ngày và xuất CSV sạch.
  2. **System Log (`logs/system.log`):** Dùng `RotatingFileHandler` (giới hạn 5MB × 3 file) ghi nhận lỗi kết nối WebSocket, nghẽn băng thông và sự cố phần cứng.

### Vấn đề 5: Bảo mật giao diện công khai & An toàn mã nguồn Public
* **Nguyên nhân:** Dashboard chia sẻ công khai trong phòng lab và mã nguồn đặt ở chế độ Public trên GitHub.
* **Giải pháp:** Phân quyền 2 lớp (khách chỉ xem camera & số đếm; Admin mở khóa điều khiển qua cookie `HMAC-SHA256` + header chống CSRF `X-Requested-With` + giới hạn đăng nhập sai 5 lần); tách toàn bộ bí mật (`CLOUD_IP`, `ADMIN_PASSWORD`, `SECRET_KEY`, `WS_TOKEN`) vào `.env` và loại trừ khỏi Git qua `.gitignore`.