# Edge–Cloud AI People Counter & Stealth Security Recorder

Hệ thống giám sát, kiểm đếm lưu lượng người ra/vào phòng theo thời gian thực, tự động bù sáng thông minh, ghi hình an ninh ngầm và giám sát sức khỏe phần cứng/mạng 24 giờ dựa trên kiến trúc phân tán **Edge–Cloud**:

* **Edge Node (Raspberry Pi + Picamera2 + BH1750/Relay):** Thu thập hình ảnh góc rộng (`1640×1232` xuống `640×480`), nén tiền xử lý (`320×240`) và truyền bất đồng bộ qua **WebSocket Pipelining**, theo dõi đa đối tượng theo quán tính (Centroid + Velocity Prediction), tự động điều khiển đèn trợ sáng theo ngưỡng Lux, ghi hình H.264 phân đoạn ngầm, thu thập Telemetry phần cứng/mạng từng phút và cung cấp Web Dashboard phân quyền.
* **Cloud Inference Node (FastAPI + YOLOv8n):** Nhận luồng ảnh nhị phân qua đường hầm mạng lai **OpenVPN + Tailscale Direct UDP**, chạy suy luận nhận diện người (`person`, `imgsz=320`), trả về tọa độ bounding box với độ trễ thấp và cung cấp giao diện giám sát riêng trên Cloud.

---

## 1. Tính năng cốt lõi của hệ thống

### 1.1. Nhận diện & Kiểm đếm người ra/vào thông minh
* **Suy luận AI tốc độ cao:** Sử dụng `YOLOv8n` (`classes=[0]`, `imgsz=320`) kết hợp **WebSocket Pipelining** (`MAX_IN_FLIGHT = 2`), đạt tốc độ thực tế **16–25+ FPS**.
* **Theo dõi đa đối tượng theo quán tính:** Thuật toán ghép cặp tâm điểm kết hợp dự đoán vận tốc (`Centroid + Velocity Prediction`) giúp giữ vững ID ngay cả khi đối tượng bị che khuất tạm thời hoặc rớt 1–2 khung hình.
* **Tùy chỉnh linh hoạt trên giao diện:** Kéo thanh trượt điều chỉnh vị trí vạch phân cách (`line_x`), đảo chiều Trong/Ngoài (`swap_direction`), xoay ngược camera 180° (`flip_camera`), chỉnh tay tăng/giảm số đếm hoặc reset bộ đếm.

### 1.2. Tự động bù sáng thông minh (BH1750 + Relay)
* **Cảm biến & Chấp hành:** Đọc cường độ ánh sáng môi trường qua cảm biến I2C **BH1750** (Bus 3, địa chỉ `0x23`) và đóng/ngắt đèn trợ sáng qua **Relay** (`GPIO 27`).
* **Cơ chế trễ ngưỡng (Hysteresis):** Tự động bật đèn khi độ sáng `< 35 Lux` và tắt khi `> 45 Lux` trong khung giờ hoạt động **06:00–18:00** (ngưỡng Lux và chiều kích `Active-HIGH / Active-LOW` có thể chỉnh trực tiếp trên Web).
* **Khóa an toàn 7.5 giây:** Bắt buộc đèn duy trì trạng thái bật tối thiểu **7.5 giây** trước khi cho phép tắt (cả chế độ tự động lẫn thủ công) nhằm bảo vệ tuổi thọ đèn và chống nháy relay liên tục.

### 1.3. Ghi hình an ninh ngầm & Đóng gói chứng thực
* **Tàng hình hoàn toàn:** Luồng video công khai (`/video_feed`) không hiển thị ký hiệu ghi hình (`REC`) hay thông số kỹ thuật; toàn bộ chức năng điều khiển và kho lưu trữ chỉ mở khóa khi đăng nhập Admin.
* **Mã hóa H.264 phân đoạn:** Dùng `ffmpeg` (`libx264`, CRF 28, `640×480 @ 10 FPS`) cắt nhỏ thành từng đoạn video (`5 / 10 / 15 / 30 / 60 phút`) để chống hỏng dữ liệu khi mất điện đột ngột.
* **Watermark OSD & Chế độ video sạch:** Tự động in thanh thông tin thời gian thực (`YYYY-MM-DD HH:MM:SS | LAB-CAM-01` và trạng thái `AI: OK (FPS | ms)`) lên video lưu trữ; cho phép chuyển đổi giữa **Ghi kèm khung AI** (phục vụ debug) và **Video sạch** (nhận diện rõ khuôn mặt/đồ vật).
* **Chốt sổ & Nén ZIP lúc 00:00:** Tự động tổng kết số liệu ngày cũ, xuất báo cáo CSV (Traffic + Telemetry) và đóng gói toàn bộ video trong ngày thành file `.zip` kèm mã băm toàn vẹn **`SHA-256`**. Tự động xoay vòng xóa bản lưu cũ vượt quá **7 ngày** hoặc **18 GB**.

### 1.4. Giám sát Telemetry đồng bộ 24 giờ gần nhất
* **Thu thập dữ liệu từng phút:** Ghi nhận định kỳ mỗi phút vào SQLite các chỉ số: `avg_fps`, `avg_e2e_ms`, độ sáng `Lux`, số lần bật đèn, `CPU (%)`, `RAM (%)`, nhiệt độ Pi (`°C`), số lần mất gói và tổng thời gian gián đoạn mạng.
* **4 biểu đồ đồng bộ trục thời gian & Crosshair:**
  1. **Tốc độ xử lý AI (FPS) & Độ trễ khứ hồi (E2E)**.
  2. **Cường độ ánh sáng (Lux) & Số lần bật đèn trợ sáng**.
  3. **Tài nguyên phần cứng Raspberry Pi (CPU, RAM, Nhiệt độ)**.
  4. **Số lần mất toàn bộ gói & Thời gian gián đoạn mạng**.
* **Trực quan hóa thông minh:** Hiển thị cửa sổ trượt **24 giờ gần nhất** với **dữ liệu mới nhất đặt ở đầu (bên trái)**; các khoảng thời gian thiết bị nghỉ hoặc thiếu bản ghi được tô **vùng nền xám** thay vì ép về `0`. Hỗ trợ **Modal phóng to chi tiết từng phút** (`1440` điểm đo) kèm thanh trượt giãn tỷ lệ (`px/phút`) và cuộn ngang đồng bộ.

### 1.5. Bảo mật, Phân quyền & Lưu trữ phân lớp
* **Bảo mật 2 lớp:** Trang công khai chỉ xem được camera và số đếm hiện tại; toàn bộ API quản trị được bảo vệ bằng phiên đăng nhập ký `HMAC-SHA256` (`HttpOnly` cookie), chống `CSRF` (`X-Requested-With`) và khóa tạm thời khi nhập sai mật khẩu quá 5 lần (Rate Limiting). Kết nối WebSocket tới Cloud xác thực qua `Bearer Token`.
* **Cơ sở dữ liệu SQLite WAL (`pi_history.db`):** Tách bạch 4 bảng: `traffic_logs` (lịch sử ra/vào), `audit_logs` (nhật ký thao tác Admin & mã SHA-256), `daily_summaries` (chốt sổ cuối ngày) và `telemetry_logs` (thông số phần cứng/mạng từng phút).
* **Nhật ký kỹ thuật xoay vòng (`logs/system.log`):** Ghi nhận sự cố mạng, ping chẩn đoán ICMP tự động khi rớt WebSocket và lỗi phần cứng (giới hạn `5 MB × 3 file`).

---

## 2. Kiến trúc hệ thống & Cấu trúc thư mục

```text
CRC-COUNTING_PEOPLE_RASPBERRY_CLOUD_PROJECT/
├── raspberry-pi/
│   ├── main.py                 # Khởi tạo FastAPI, quản lý vòng đời (lifespan) & Uvicorn (Port 8080)
│   ├── server.py               # Entry point tương thích ngược với systemd service
│   ├── config.py               # Nạp biến môi trường (.env), hằng số & RotatingFileHandler
│   ├── security.py             # Quản lý phiên HMAC-SHA256, chống CSRF & Brute-force
│   ├── state.py                # Trạng thái runtime, tích lũy FPS/E2E & lưu JSON nguyên tử
│   ├── database.py             # Quản lý SQLite WAL (traffic, audit, daily_summaries, telemetry 24h)
│   ├── tracker.py              # Thuật toán theo dõi quán tính & kiểm đếm ra/vào
│   ├── light_service.py        # Điều khiển cảm biến I2C BH1750, Relay an toàn 7.5s & Telemetry Pi
│   ├── recorder.py             # Ghi hình H.264 phân đoạn, OSD an ninh, nén ZIP + SHA-256
│   ├── camera_service.py       # Quản lý Picamera2, lịch nghỉ 18:00–06:00, chốt sổ 00:00 & MJPEG
│   ├── ws_client.py            # Client WebSocket Pipelining bất đồng bộ & theo dõi mất gói mạng
│   ├── routes.py               # Định nghĩa toàn bộ REST API (Auth, Control, Telemetry, Logs, CSV, ZIP)
│   ├── net_bench_client.py     # Công cụ đo độ trễ RTT và băng thông tối đa từ Pi tới Cloud
│   ├── templates/
│   │   └── dashboard.html      # Giao diện Web Dashboard (Public & Admin + 4 biểu đồ Telemetry)
│   ├── .env                    # Biến môi trường cục bộ (không commit lên Git)
│   ├── pi_counter_state.json   # Trạng thái bộ đếm & cấu hình gần nhất (tự sinh)
│   ├── pi_history.db           # Cơ sở dữ liệu SQLite (tự sinh)
│   ├── recordings/             # Thư mục lưu các đoạn video .mp4 tạm trong ngày (tự sinh)
│   ├── archives/               # Kho lưu trữ gói .zip (Video + CSV + Telemetry) tối đa 7 ngày / 18GB
│   └── logs/
│       └── system.log          # Nhật ký kỹ thuật & mạng xoay vòng (tự sinh)
├── cloud-server/
│   ├── web_server.py           # Server AI suy luận YOLOv8n, WebSocket Endpoint & Dashboard Cloud (Port 8000)
│   ├── net_bench_server.py     # Server giả lập nhận gói tin để đo thông lượng mạng thuần túy (Port 8001)
│   ├── logs/
│   │   └── cloud_ws.log        # Nhật ký chẩn đoán kết nối & thời gian xử lý YOLO trên Cloud
│   └── .env                    # Token xác thực WebSocket cục bộ (không commit lên Git)
├── .gitignore                  # Chặn file nhạy cảm (.env, .db, .log, .mp4, .zip, .pt)
└── README.md
```

---

## 3. Thông số kỹ thuật

| Thành phần | Thông số cấu hình | Ghi chú |
| :--- | :--- | :--- |
| **Camera Capture** | Sensor `1640×1232` → Main `640×480` (`BGR888`) | Góc rộng tối đa, hiển thị local mượt ~30 FPS |
| **Luồng gửi AI** | Resize `320×240`, JPEG Quality `55` (~8–12 KB/frame) | Khớp trực tiếp kích thước đầu vào của YOLOv8 |
| **Giao thức truyền** | Binary WebSocket (`!Id` header + JPEG payload) | Pipelining bất đồng bộ `MAX_IN_FLIGHT = 2` |
| **Hạ tầng mạng** | Hybrid OpenVPN Lab (`tun0`) + Tailscale Direct UDP | Ping nội bộ ~10–13 ms, chống treo TCP-over-TCP |
| **Model AI** | `YOLOv8n` (`classes=[0]`, `imgsz=320`) | Chỉ lọc class người (`person`) để tối ưu tốc độ |
| **Hiệu năng thực tế** | **16–25+ FPS** (E2E latency ~60–110 ms) | Tự động khôi phục kết nối khi rớt mạng/nguồn |
| **Đèn trợ sáng** | Cảm biến `BH1750` (I2C Bus 3, `0x23`) + `Relay` (`GPIO 27`) | Hoạt động `06:00–18:00`, `< 35 lx` bật / `> 45 lx` tắt (khóa `7.5s`) |
| **Ghi hình an ninh** | `640×480` @ `10 FPS`, H.264 (`libx264`, CRF 28) | Phân đoạn theo chu kỳ; ẩn hoàn toàn với khách |
| **Lịch vận hành** | Nghỉ camera/đèn `18:00–06:00` \| Chốt sổ & ZIP `00:00` | Lưu tối đa 7 ngày hoặc 18 GB (tự xóa bản cũ nhất) |

---

## 4. Hướng dẫn cài đặt và vận hành

### Bước 1: Cài đặt thư viện & công cụ hệ thống
* **Trên Raspberry Pi:**
  ```bash
  sudo apt update && sudo apt install -y ffmpeg python3-smbus i2c-tools
  pip install fastapi uvicorn websockets opencv-python-headless numpy python-dotenv smbus2 gpiozero psutil
  # Đảm bảo đã bật I2C (raspi-config) và cài sẵn python3-picamera2 trên Raspberry Pi OS
  ```
* **Trên Cloud Server:**
  ```bash
  pip install fastapi uvicorn websockets ultralytics opencv-python-headless numpy python-dotenv psutil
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

### Bước 3: Tối ưu kết nối mạng Edge–Cloud (Hybrid OpenVPN + Tailscale Direct UDP)
Để tránh hiện tượng Tailscale phải định tuyến vòng qua trạm trung chuyển quốc tế (DERP) khi Raspberry Pi nằm sau NAT của Wi-Fi trường:
1. Thiết lập dịch vụ **`openvpn-client@lab`** trên Cloud Server (`lab-cam-ai`) kết nối vào mạng nội bộ phòng Lab qua giao diện `tun0`, bổ sung các tham số chống chiếm default gateway và tối ưu MTU vào `/etc/openvpn/client/lab.conf`:
   ```text
   pull-filter ignore redirect-gateway
   tun-mtu 1280
   mssfix 1240
   route 172.31.0.0 255.255.240.0
   ```
2. Trỏ `CLOUD_IP` trên Raspberry Pi về IP Tailscale cố định của Cloud Server (`100.x.x.x`). Tailscale sẽ tự động phát hiện tuyến nội bộ qua `tun0` và thiết lập kết nối **`direct`** (UDP, MTU 1280).

### Bước 4: Khởi chạy dịch vụ tự động (`systemd`)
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

Kích hoạt dịch vụ:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pi-counter.service   # Trên Raspberry Pi
sudo systemctl enable --now cloud-ai.service     # Trên Cloud Server
```

### Bước 5: Đo kiểm thông lượng mạng (Benchmark tùy chọn)
* Chạy server đo tốc độ trên Cloud (Port `8001`):
  ```bash
  python3 cloud-server/net_bench_server.py
  ```
* Chạy client đo từ Raspberry Pi:
  ```bash
  python3 raspberry-pi/net_bench_client.py ws://<CLOUD_IP>:8001/bench
  ```

---

## 5. Các bài toán kỹ thuật đã giải quyết

1. **Nghẽn cổ chai mạng & TCP-over-TCP Stall:** Thay thế kiến trúc HTTP POST tuần tự bằng **Binary WebSocket Pipelining** (`320×240`), kết hợp định tuyến **OpenVPN + Tailscale Direct UDP** (MTU 1280) giúp loại bỏ hiện tượng treo bộ đệm TCP 35–42s khi nhiễu sóng Wi-Fi và nâng tốc độ từ 6–7 FPS lên **16–25+ FPS**.
2. **Treo tiến trình khi dừng dịch vụ (`Ctrl + C` / `systemd restart`):** Sử dụng `lifespan` của FastAPI kết hợp cờ `threading.Event()` và `start_new_session=True` cho tiến trình con `ffmpeg` để đóng file `.mp4` an toàn, giải phóng `Picamera2` và ngắt Relay đèn ngay lập tức.
3. **Tách biệt lịch phần cứng (18:00–06:00) và lịch chốt sổ + nén ZIP (00:00):** Camera và đèn tự động nghỉ lúc **18:00** để tiết kiệm điện nhưng giữ nguyên số liệu trong ngày cho tới **00:00** mới tổng kết vào `daily_summaries`, xuất CSV (Traffic + Telemetry) và đóng gói `.zip` kèm mã băm `SHA-256`.

---

## 6. Hướng phát triển tiếp theo

1. **Lọc khung hình thông minh tại Edge (Edge Motion Trigger):** Tích hợp phát hiện chuyển động siêu nhẹ (Background Subtraction / Frame Differencing) ngay trên Raspberry Pi để chỉ gửi frame lên Cloud và chỉ kích hoạt đèn trợ sáng khi thực sự có vật thể di chuyển trong vùng tối — giúp giảm tải CPU Cloud và tiết kiệm điện năng.
2. **Lưu đệm & Xử lý bù khi mất kết nối Cloud (Offline Resilience):** Tự động đánh dấu các phân đoạn video có chuyển động trong thời gian rớt mạng (`ws_connected == False`) và đẩy bù lên Cloud để suy luận lại khi đường truyền khôi phục.