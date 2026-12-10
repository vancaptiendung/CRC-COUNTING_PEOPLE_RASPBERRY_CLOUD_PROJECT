# Edge–Cloud AI People Counter & Stealth Security Recorder

Hệ thống giám sát, đếm người ra/vào phòng theo thời gian thực, tự động bù sáng thông minh và ghi hình an ninh ngầm dựa trên kiến trúc phân tán **Edge–Cloud**:
* **Edge Node (Raspberry Pi + Picamera2 + BH1750/Relay):** Thu thập hình ảnh góc rộng, xử lý tiền kỳ (`320×240`), truyền dữ liệu bất đồng bộ qua **WebSocket Pipelining**, theo dõi đa đối tượng theo quán tính (Centroid + Velocity Prediction), tự động điều khiển đèn trợ sáng theo ngưỡng Lux (`BH1750` + `Relay GPIO 27`), ghi hình an ninh H.264 phân đoạn ngầm, thu thập Telemetry phần cứng và lưu trữ SQLite phân lớp.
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
│   ├── database.py             # Lớp SQLiteHistoryManager (traffic_logs, audit_logs, daily_summaries, telemetry_logs)
│   ├── tracker.py              # Lớp PeopleCounter (thuật toán theo dõi quán tính & kiểm đếm)
│   ├── light_service.py        # Lớp LightAndTelemetryManager (Cảm biến I2C BH1750, Relay an toàn 7.5s & Telemetry Pi)
│   ├── recorder.py             # Lớp VideoRecorderManager (ghi H.264 phân đoạn, OSD an ninh, nén ZIP + SHA-256)
│   ├── camera_service.py       # Lớp CameraManager (Picamera2, lịch nghỉ 18:00–06:00, chốt sổ 00:00, MJPEG)
│   ├── ws_client.py            # Lớp CloudWSClient (WebSocket Pipelining bất đồng bộ)
│   ├── routes.py               # Định nghĩa các REST API (Auth, Admin Control, Đèn, Telemetry, Logs, CSV, ZIP)
│   ├── net_bench_client.py     # Công cụ đo độ trễ RTT và thông lượng tối đa WebSocket từ Pi tới Cloud
│   ├── templates/
│   │   └── dashboard.html      # Giao diện Web Dashboard tách biệt hoàn toàn khỏi logic Python
│   ├── .env                    # Biến môi trường cục bộ (không commit lên Git)
│   ├── pi_counter_state.json   # Trạng thái bộ đếm & cấu hình gần nhất (không commit)
│   ├── pi_history.db           # Cơ sở dữ liệu SQLite lưu lịch sử, Telemetry & chốt sổ ngày (không commit)
│   ├── recordings/             # Thư mục lưu các đoạn video .mp4 tạm trong ngày (không commit)
│   ├── archives/               # Thư mục lưu gói .zip (Video + Traffic CSV + Telemetry CSV) tối đa 7 ngày / 18GB
│   └── logs/
│       └── system.log          # Nhật ký kỹ thuật & mạng xoay vòng tối đa 5MB x 3 file (không commit)
├── cloud-server/
│   ├── web_server.py           # Server AI suy luận YOLOv8n & WebSocket Endpoint
│   ├── net_bench_server.py     # Server giả lập nhận gói tin để đo băng thông mạng thuần túy (Port 8001)
│   └── .env                    # Token xác thực WebSocket cục bộ (không commit lên Git)
├── .gitignore                  # Chặn các file nhạy cảm, DB, log, video, zip và trọng số model
└── README.md
```

---

## 2. Thông số kỹ thuật & Hiệu năng

| Thành phần | Thông số cấu hình | Ghi chú |
| :--- | :--- | :--- |
| **Camera Capture** | Sensor `1640×1232` -> Main `640×480` (`BGR888`) | Góc rộng tối đa, hiển thị local mượt ~30 FPS |
| **Luồng gửi AI** | Resize `320×240`, JPEG Quality `55` (~8–12 KB/frame) | Khớp trực tiếp với kích thước đầu vào của YOLO |
| **Giao thức truyền** | Binary WebSocket (`!Id` header + JPEG payload) | Pipelining tối đa `MAX_IN_FLIGHT = 2` frame |
| **Mạng kết nối** | Tailscale Mesh VPN (WireGuard P2P) | Xác thực qua header `Authorization: Bearer <WS_TOKEN>` |
| **Model AI** | `YOLOv8n` (`classes=[0]`, `imgsz=320`) | Chỉ lọc class người (`person`) để tối ưu tốc độ |
| **Tốc độ thực tế** | **18–25+ FPS** (E2E latency ~60–110 ms) | Cải thiện gấp 3–4 lần so với kiến trúc HTTP tuần tự ban đầu |
| **Đèn trợ sáng Auto** | Cảm biến `BH1750` (I2C Bus 3, `0x23`) + `Relay` (`GPIO 27`) | Hoạt động `06:00–18:00`, ngưỡng `< 35 lx` bật / `> 45 lx` tắt (khóa an toàn `7.5s`) |
| **Ghi hình An ninh** | `640×480` @ `10 FPS`, H.264 (`libx264`, CRF 28) | Phân đoạn mỗi `x` phút; ẩn hoàn toàn với người dùng thường |
| **Chứng thực & OSD** | Watermark ngày giờ + chỉ số AI + mã băm `SHA-256` | Hỗ trợ tùy chọn lưu kèm khung AI hoặc video gốc sạch |
| **Lịch vận hành** | Tắt camera/đèn `18:00` – Bật `06:00` \| Chốt sổ & ZIP `00:00` | Lưu tối đa 7 ngày hoặc 18GB (tự động xóa bản cũ nhất) |
| **Lưu trữ & Telemetry** | SQLite WAL (`pi_history.db`) + `RotatingFileHandler` | Lưu thêm mẫu mỗi phút: Lux, số lần bật đèn, CPU, RAM, nhiệt độ Pi |

---

## 3. Hướng dẫn cài đặt và vận hành

### Bước 1: Cài đặt thư viện và công cụ nén video
* **Trên Raspberry Pi:**
  ```bash
  sudo apt update && sudo apt install -y ffmpeg python3-smbus i2c-tools
  pip install fastapi uvicorn websockets opencv-python-headless numpy python-dotenv smbus2 gpiozero psutil
  # Đảm bảo đã bật I2C (raspi-config) và cài sẵn python3-picamera2 trên Raspberry Pi OS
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

### Bước 4: Kiểm tra thông lượng mạng (Tùy chọn Benchmark)
* Chạy server đo tốc độ trên Cloud: `python3 cloud-server/net_bench_server.py`
* Chạy client đo từ Raspberry Pi: `python3 raspberry-pi/net_bench_client.py ws://<CLOUD_IP>:8001/bench`

---

## 4. Các vấn đề thực tế đã gặp & Giải pháp khắc phục

### Vấn đề 1: Nghẽn cổ chai mạng qua Tailscale (chỉ đạt 6–7 FPS)
* **Nguyên nhân:** Kiến trúc HTTP POST tuần tự buộc Raspberry Pi phải chờ phản hồi của frame trước mới gửi frame tiếp theo, cộng thêm việc gửi ảnh `640×480` (~40 KB) trong khi YOLOv8 chỉ suy luận ở `imgsz=320`.
* **Giải pháp:** Chuyển sang **WebSocket Pipelining** bất đồng bộ với gói tin nhị phân (`MAX_IN_FLIGHT = 2`), resize ảnh xuống **`320×240`** (JPEG quality `55`) trước khi gửi và tách luồng vẽ video local khỏi luồng mạng AI.

### Vấn đề 2: Treo tiến trình khi dừng dịch vụ hoặc nhấn `Ctrl + C`
* **Nguyên nhân:** Các generator MJPEG (`/video_feed`), tiến trình `ffmpeg` và vòng lặp WebSocket chạy vô tận khiến Uvicorn đứng chờ đóng kết nối khi nhận tín hiệu dừng.
* **Giải pháp:** Sử dụng `lifespan` của FastAPI kết hợp cờ `threading.Event()` (`stop_event`) để chủ động ngắt toàn bộ luồng streaming, đóng `stdin` của `ffmpeg` an toàn và giải phóng `Picamera2` ngay lập tức.

### Vấn đề 3: Tách biệt lịch phần cứng (18:00–06:00) và lịch chốt sổ + nén ZIP (00:00)
* **Nguyên nhân:** Cần tắt camera vào ban đêm (`18:00`) để nghỉ ngơi nhưng vẫn giữ nguyên số liệu trong ngày cho tới hết ngày (`00:00`) mới tổng kết và đóng gói dữ liệu.
* **Giải pháp:** Đồng bộ múi giờ hệ thống sang `Asia/Ho_Chi_Minh`; tách riêng tác vụ tắt mắt camera lúc **18:00** (không reset bộ đếm) và tác vụ chuyển ngày lúc **00:00** để chốt sổ `daily_summaries`, reset bộ đếm về `0`, xuất file CSV (Traffic + Telemetry) và đóng gói toàn bộ video trong ngày thành file `.zip` kèm mã băm `SHA-256`.

### Vấn đề 4: Ghi hình an ninh tàng hình & Tối ưu thẻ nhớ 20GB trong 7 ngày
* **Nguyên nhân:** Video ghi thô dễ gây tràn thẻ nhớ SD, dễ hỏng file nếu mất điện đột ngột và không được để lộ trạng thái đang ghi hình cho người dùng thường trên trang công khai.
* **Giải pháp:**
  1. **Tàng hình hoàn toàn:** Luồng `/video_feed` công khai không hiển thị ký hiệu `REC` hay timestamp; toàn bộ nút bật/tắt ghi hình, chỉnh chu kỳ cắt file, bật/tắt khung AI và tải file `.zip` chỉ mở khóa khi đăng nhập Admin.
  2. **Chuẩn nén H.264 & Phân đoạn:** Mã hóa qua `ffmpeg` (`libx264`, CRF 28, `10 FPS`) giúp 1 tuần ghi hình chỉ chiếm ~10GB (theo lịch 12h/ngày), cắt file mỗi `x` phút để chống mất dữ liệu khi cúp điện và tự động xoay vòng xóa file cũ vượt quá `7 ngày` hoặc `18GB`.
  3. **Chứng thực & Debug AI:** Tự động in thanh watermark `YYYY-MM-DD HH:MM:SS | LAB-CAM-01` và chỉ số `AI: OK (FPS | ms)` lên video lưu trữ, hỗ trợ chuyển đổi linh hoạt giữa chế độ **Ghi kèm khung AI** (để debug tracker) và **Video sạch** (để nhận diện rõ mặt/đồ vật).

### Vấn đề 5: Tách bạch dữ liệu báo cáo, Telemetry phần cứng & Nhật ký kỹ thuật
* **Nguyên nhân:** Gộp chung sự kiện người ra/vào với lỗi rớt mạng và thao tác cấu hình vào cùng một bảng làm nhiễu báo cáo CSV và tăng tần suất ghi thẻ nhớ SD.
* **Giải pháp:** Phân tách thành 2 lớp chuẩn:
  1. **SQLite (`pi_history.db` — chế độ WAL):** Tách riêng 4 bảng `traffic_logs` (ra/vào/chỉnh tay), `audit_logs` (thao tác Admin, lịch vận hành & mã SHA-256 gói ZIP), `daily_summaries` (tổng kết 00:00) và `telemetry_logs` (mẫu mỗi phút về độ sáng Lux, số lần bật đèn, CPU, RAM, nhiệt độ Pi).
  2. **System Log (`logs/system.log`):** Dùng `RotatingFileHandler` (giới hạn 5MB × 3 file) ghi nhận lỗi kết nối WebSocket, nghẽn băng thông và sự cố phần cứng.

---

## 5. Tiến độ hiện tại, hạn chế tồn đọng & Hướng phát triển tiếp theo

### Trạng thái triển khai thực tế
* **Đã hoàn thiện module Đèn trợ sáng tự động (`light_service.py`):** Đã tích hợp cảm biến ánh sáng **BH1750** (giao tiếp I2C) và **Relay điều khiển đèn** (`GPIO 27`) kèm cơ chế trễ trễ ngưỡng sáng/tối (Hysteresis `< 35 lx` bật, `> 45 lx` tắt), giới hạn giờ hoạt động `06:00–18:00` và khóa an toàn tối thiểu `7.5s` chống nháy relay liên tục.
* **Hiệu quả bước đầu:** Hình ảnh thu được trong điều kiện thiếu sáng rõ nét hơn, giảm bớt hiện tượng mất dấu đối tượng khi phòng tắt đèn ban ngày. Tuy nhiên, **đây mới chỉ là giải pháp phần cứng bước đầu, chưa giải quyết triệt để toàn bộ các bài toán cốt lõi** dưới đây.

### Các vấn đề còn tồn đọng & Hướng giải pháp

1. **Hạn chế về chất lượng ảnh truyền tải & bật đèn chưa tối ưu theo ngữ cảnh:**
   * **Thực trạng:** Do phải nén ảnh xuống `320×240` để truyền qua mạng nên khi ánh sáng yếu hoặc ngược sáng, ảnh vẫn bị bệt chi tiết dẫn đến đếm sai. Ngoài ra, đèn hiện tại bật thuần túy theo ngưỡng tối (`Lux`) trong khung `06:00–18:00` chứ chưa kết hợp điều kiện phát hiện chuyển động, gây lãng phí điện khi phòng tối nhưng không có người.
   * **Hướng giải quyết:**
     * Kết hợp **phát hiện chuyển động (Motion Detection)** làm điều kiện kích hoạt đèn: chỉ bật đèn khi `Trời tối (Lux < ngưỡng)` **VÀ** `Có vật thể chuyển động` trong khung giờ hoạt động.
     * Nghiên cứu **Port Forwarding trực tiếp trên OpenStack** (hoặc tối ưu đường truyền LAN/Ethernet trực tiếp) để loại bỏ lớp trung gian Tailscale, tăng thông lượng mạng nhằm nâng độ phân giải gửi AI lên mức cao hơn (`416×416` hoặc `640×480`).

2. **Chưa có cơ chế lưu đệm & xử lý bù khi mất kết nối Cloud (Offline Resilience):**
   * **Thực trạng:** Khi mất điện thì hệ thống dừng hoàn toàn; còn khi đường truyền Internet/VPN tới Cloud bị gián đoạn, Raspberry Pi vẫn quay video nhưng không thể nhận tọa độ từ YOLO nên bỏ sót lượt người ra/vào trong khoảng thời gian rớt mạng.
   * **Hướng giải quyết:** Khi phát hiện `ws_connected == False`, tự động đánh dấu/lưu lại phân đoạn video có chuyển động trong lúc mất mạng và đẩy bù lên Cloud để suy luận lại khi có mạng trở lại. Để tránh làm nghẽn luồng xử lý thời gian thực khi đẩy bù, cần triển khai **Giải pháp 3** trước.

3. **Lọc khung hình thông minh tại Edge trước khi gửi lên Cloud (Edge Motion Trigger):**
   * **Thực trạng:** Hiện tại Raspberry Pi gửi liên tục toàn bộ khung hình lên Cloud kể cả khi khung hình tĩnh hoàn toàn (không có người), gây lãng phí băng thông và khiến CPU trên Cloud Server luôn duy trì ở mức `30–40%` một cách không cần thiết.
   * **Hướng giải quyết:** Tích hợp thuật toán phát hiện chuyển động siêu nhẹ ngay trên Raspberry Pi (như Background Subtraction / Frame Differencing bằng OpenCV) để **chỉ gửi frame lên Cloud khi phát hiện có vật thể di chuyển**. Cơ chế này đồng thời giải quyết được 4 bài toán:
     * **Giảm tải tài nguyên Cloud:** Tiết kiệm đáng kể CPU và băng thông mạng trong các khoảng thời gian phòng vắng người.
     * **Tạo khoảng trống xử lý bù (Backlog):** Tận dụng thời gian rảnh khi không có người để Cloud xử lý nốt các đoạn video tồn đọng do sự cố rớt mạng ở **Vấn đề 2**.
     * **Hỗ trợ hậu kiểm (Replay Debug):** Lưu lại mốc thời gian có chuyển động giúp đối chiếu nhanh trên video lưu trữ những thời điểm có người đi qua nhưng AI đếm thiếu.
     * **Tối ưu bật/tắt đèn trợ sáng:** Chỉ kích hoạt relay đèn khi thực sự có người/vật thể di chuyển trong vùng tối, giảm tối đa thời gian bật đèn thừa.