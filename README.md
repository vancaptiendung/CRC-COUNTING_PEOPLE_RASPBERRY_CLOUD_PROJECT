# Edge–Cloud AI People Counter (Raspberry Pi + Cloud YOLOv8)

Hệ thống giám sát và đếm người ra/vào phòng theo thời gian thực dựa trên kiến trúc phân tán **Edge–Cloud**:
* **Edge Node (Raspberry Pi + Picamera2):** Thu thập hình ảnh góc rộng, xử lý tiền kỳ (xoay khung hình, resize `320×240`), truyền dữ liệu bất đồng bộ qua **WebSocket Pipelining**, thực hiện thuật toán theo dõi đa đối tượng theo quán tính (Centroid + Velocity Prediction) và cung cấp giao diện Web Dashboard phân quyền.
* **Cloud Inference Node (FastAPI + YOLOv8n):** Nhận luồng nhị phân qua mạng VPN lưới **Tailscale**, chạy suy luận nhận diện người (`person`, `imgsz=320`) và trả về tọa độ bounding box với độ trễ thấp.

---

## 1. Cấu trúc thư mục

```text
CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/
├── raspberry-pi/
│   ├── server.py               # Ứng dụng Edge chính (Camera, WebSocket Client, Tracking, Web UI)
│   ├── .env                    # Biến môi trường cục bộ (không commit lên Git)
│   └── pi_counter_state.json   # Tự động lưu trạng thái đếm & cấu hình (không commit)
├── cloud-server/
│   ├── web_server.py           # Server AI suy luận YOLOv8n & WebSocket Endpoint
│   └── .env                    # Token xác thực WebSocket cục bộ (không commit lên Git)
├── .env.example                # Mẫu cấu hình biến môi trường
├── .gitignore                  # Chặn các file nhạy cảm, file tạm và trọng số model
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
| **Lịch vận hành** | Tự tắt `18:00` (kèm reset số đếm) — Tự bật `06:00` | Hỗ trợ nút bật/tắt thủ công override trên giao diện |

---

## 3. Hướng dẫn cài đặt và vận hành

### Bước 1: Chuẩn bị môi trường trên cả 2 máy
Cài đặt các thư viện cần thiết:

* **Trên Raspberry Pi:**
  ```bash
  pip install fastapi uvicorn websockets opencv-python-headless numpy python-dotenv
  # Đảm bảo đã cài sẵn picamera2 trên Raspberry Pi OS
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

### Bước 3: Chạy thủ công để kiểm tra
1. **Khởi động Cloud Server trước (cổng `8000`):**
   ```bash
   cd cloud-server
   uvicorn web_server:app --host 0.0.0.0 --port 8000
   ```
2. **Khởi động Raspberry Pi (cổng `8080`):**
   ```bash
   cd raspberry-pi
   python3 server.py
   ```
3. Truy cập giao diện quản lý phòng lab tại `http://<IP_RASPBERRY_PI>:8080`.

### Bước 4: Cấu hình tự khởi động cùng hệ thống (`systemd`)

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
  ExecStart=/usr/bin/python3 /home/pi/CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/raspberry-pi/server.py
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

Kích hoạt dịch vụ trên cả 2 máy:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pi-counter   # Trên Pi
sudo systemctl enable --now cloud-ai     # Trên Cloud
```

---

## 4. Các vấn đề thực tế đã gặp & Giải pháp khắc phục

### Vấn đề 1: Nghẽn cổ chai mạng qua Tailscale (chỉ đạt 6–7 FPS)
* **Nguyên nhân:** Kiến trúc HTTP POST tuần tự buộc Raspberry Pi phải chờ phản hồi của frame trước mới gửi frame tiếp theo, cộng thêm việc gửi ảnh `640×480` (~40 KB) trong khi YOLOv8 chỉ suy luận ở `imgsz=320`. Luồng hiển thị web trên Pi cũng bị khóa theo tốc độ phản hồi của Cloud.
* **Giải pháp:**
  1. Chuyển sang **WebSocket Pipelining** bất đồng bộ với gói tin nhị phân (`struct.pack("!Id", ...)`), cho phép tối đa `MAX_IN_FLIGHT = 2` frame truyền gối đầu qua Tailscale.
  2. Resize ảnh xuống **`320×240`** (JPEG quality `55`) trước khi gửi, giảm ~75% dung lượng gói tin và tự nhân đôi tọa độ khi nhận kết quả về.
  3. Tách luồng vẽ giao diện video local trên Pi khỏi luồng mạng AI, giúp video hiển thị mượt ~30 FPS độc lập với độ trễ đường truyền.

### Vấn đề 2: Treo tiến trình khi nhấn `Ctrl + C`
* **Nguyên nhân:** Các generator MJPEG (`/video_feed`, `/server_video`) và vòng lặp WebSocket chạy vô tận khiến Uvicorn đứng chờ đóng kết nối (`Waiting for connections to close`) khi nhận tín hiệu dừng.
* **Giải pháp:** Sử dụng cơ chế `lifespan` của FastAPI kết hợp cờ `threading.Event()` (`stop_event`) để chủ động đánh thức và ngắt toàn bộ luồng streaming, giải phóng `Picamera2` ngay lập tức trong chưa đầy 0.5 giây.

### Vấn đề 3: Lịch tự động tắt 18:00 – 06:00 hoạt động sai giờ hoặc không kích hoạt khi khởi động muộn
* **Nguyên nhân:** Hệ điều hành Raspberry Pi mặc định dùng múi giờ UTC (chậm hơn giờ Việt Nam 7 tiếng), và logic bắt sự kiện giao thừa bỏ sót trường hợp thiết bị được bật lên sau 18:00.
* **Giải pháp:**
  1. Đồng bộ múi giờ hệ thống sang `Asia/Ho_Chi_Minh` (`timedatectl`).
  2. Kiểm tra khung giờ ngay tại bước khởi tạo ứng dụng: nếu nằm trong `18:00 – 06:00` sẽ giữ camera ở trạng thái nghỉ và reset số đếm; đồng thời bổ sung cơ chế `manual_override_period` cho phép quản trị viên bật/tắt camera thủ công bất kỳ lúc nào mà không bị lịch tự động ghi đè cho tới ca tiếp theo.

### Vấn đề 4: Mất dữ liệu đếm và cấu hình khi mất điện / khởi động lại
* **Nguyên nhân:** Số đếm người và vị trí vạch phân cách chỉ lưu trên RAM.
* **Giải pháp:** Xây dựng cơ chế ghi file nguyên tử (`atomic write` qua file tạm `.tmp` rồi `os.replace`) xuống `pi_counter_state.json` mỗi khi có người vượt vạch, hiệu chỉnh tay hoặc thay đổi cấu hình.

### Vấn đề 5: Bảo mật giao diện công khai cho phòng Lab & An toàn mã nguồn Public
* **Nguyên nhân:** Dashboard trên Raspberry Pi chia sẻ cho nhiều người trong phòng lab cùng xem, cần ngăn người lạ tự ý chỉnh sửa cấu hình hoặc xem thông số hạ tầng; đồng thời tránh lộ IP Tailscale và mật khẩu khi đẩy code lên GitHub Public.
* **Giải pháp:**
  1. **Phân quyền 2 lớp:** Khách truy cập chỉ xem được video trực tiếp và 3 thẻ số đếm (`Vào`, `Ra`, `Trong phòng`). Toàn bộ thông số FPS, độ trễ E2E, biểu đồ, nút cộng/trừ thủ công và bảng điều khiển đều bị ẩn trên UI và khóa ở tầng API backend.
  2. **Chống tấn công Web:** Ký cookie phiên bằng `HMAC-SHA256` kèm thời hạn (`HttpOnly`, `SameSite=Strict`), kiểm tra header chống CSRF (`X-Requested-With`), giới hạn tốc độ đăng nhập (khóa IP 5 phút sau 5 lần nhập sai) và xác thực kết nối WebSocket Pi–Cloud bằng `WS_TOKEN`.
  3. **Tách bí mật:** Đưa toàn bộ thông tin nhạy cảm vào `.env` và loại trừ khỏi Git qua `.gitignore`.