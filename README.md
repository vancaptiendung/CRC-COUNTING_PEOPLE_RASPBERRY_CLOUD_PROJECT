# Edge–Cloud AI People Counter & Stealth Security Recorder

Hệ thống giám sát, đếm người ra/vào phòng theo thời gian thực và ghi hình an ninh ngầm dựa trên kiến trúc phân tán **Edge–Cloud**:
* **Edge Node (Raspberry Pi + Picamera2):** Thu thập hình ảnh góc rộng, xử lý tiền kỳ (`320×240`), truyền dữ liệu bất đồng bộ qua **WebSocket Pipelining**, theo dõi đa đối tượng theo quán tính (Centroid + Velocity Prediction), ghi hình an ninh H.264 phân đoạn ẩn hoàn toàn với khách, lưu trữ SQLite phân lớp và cung cấp Web Dashboard phân quyền.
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
│   ├── recorder.py             # Lớp VideoRecorderManager (ghi H.264 phân đoạn, OSD an ninh, nén ZIP + SHA-256)
│   ├── camera_service.py       # Lớp CameraManager (Picamera2, lịch nghỉ 18:00–06:00, chốt sổ 00:00, MJPEG)
│   ├── ws_client.py            # Lớp CloudWSClient (WebSocket Pipelining bất đồng bộ)
│   ├── routes.py               # Định nghĩa các REST API (Auth, Admin Control, Logs, Export CSV, ZIP Archives)
│   ├── templates/
│   │   └── dashboard.html      # Giao diện Web Dashboard tách biệt hoàn toàn khỏi logic Python
│   ├── .env                    # Biến môi trường cục bộ (không commit lên Git)
│   ├── pi_counter_state.json   # Trạng thái bộ đếm & cấu hình gần nhất (không commit)
│   ├── pi_history.db           # Cơ sở dữ liệu SQLite lưu lịch sử & chốt sổ ngày (không commit)
│   ├── recordings/             # Thư mục lưu các đoạn video .mp4 tạm trong ngày (không commit)
│   ├── archives/               # Thư mục lưu gói .zip (Video + CSV) xoay vòng tối đa 7 ngày / 18GB (không commit)
│   └── logs/
│       └── system.log          # Nhật ký kỹ thuật & mạng xoay vòng tối đa 5MB x 3 file (không commit)
├── cloud-server/
│   ├── web_server.py           # Server AI suy luận YOLOv8n & WebSocket Endpoint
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
| **Ghi hình An ninh** | `640×480` @ `10 FPS`, H.264 (`libx264`, CRF 28) | Phân đoạn mỗi `x` phút; ẩn hoàn toàn với người dùng thường |
| **Chứng thực & OSD** | Watermark ngày giờ + chỉ số AI + mã băm `SHA-256` | Hỗ trợ tùy chọn lưu kèm khung AI hoặc video gốc sạch |
| **Lịch vận hành** | Tắt camera `18:00` – Bật `06:00` \| Chốt sổ & ZIP `00:00` | Lưu tối đa 7 ngày hoặc 18GB (tự động xóa bản cũ nhất) |
| **Lưu trữ & Logging** | SQLite WAL (`pi_history.db`) + `RotatingFileHandler` | Tách biệt dữ liệu báo cáo CSV và log kỹ thuật hệ thống |

---

## 3. Hướng dẫn cài đặt và vận hành

### Bước 1: Cài đặt thư viện và công cụ nén video
* **Trên Raspberry Pi:**
  ```bash
  sudo apt update && sudo apt install -y ffmpeg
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
* **Nguyên nhân:** Các generator MJPEG (`/video_feed`), tiến trình `ffmpeg` và vòng lặp WebSocket chạy vô tận khiến Uvicorn đứng chờ đóng kết nối khi nhận tín hiệu dừng.
* **Giải pháp:** Sử dụng `lifespan` của FastAPI kết hợp cờ `threading.Event()` (`stop_event`) để chủ động ngắt toàn bộ luồng streaming, đóng `stdin` của `ffmpeg` an toàn và giải phóng `Picamera2` ngay lập tức.

### Vấn đề 3: Tách biệt lịch phần cứng (18:00–06:00) và lịch chốt sổ + nén ZIP (00:00)
* **Nguyên nhân:** Cần tắt camera vào ban đêm (`18:00`) để nghỉ ngơi nhưng vẫn giữ nguyên số liệu trong ngày cho tới hết ngày (`00:00`) mới tổng kết và đóng gói dữ liệu.
* **Giải pháp:** Đồng bộ múi giờ hệ thống sang `Asia/Ho_Chi_Minh`; tách riêng tác vụ tắt mắt camera lúc **18:00** (không reset bộ đếm) và tác vụ chuyển ngày lúc **00:00** để chốt sổ `daily_summaries`, reset bộ đếm về `0`, xuất file CSV và đóng gói toàn bộ video trong ngày thành file `.zip` kèm mã băm `SHA-256`.

### Vấn đề 4: Ghi hình an ninh tàng hình & Tối ưu thẻ nhớ 20GB trong 7 ngày
* **Nguyên nhân:** Video ghi thô dễ gây tràn thẻ nhớ SD, dễ hỏng file nếu mất điện đột ngột và không được để lộ trạng thái đang ghi hình cho người dùng thường trên trang công khai.
* **Giải pháp:**
  1. **Tàng hình hoàn toàn:** Luồng `/video_feed` công khai không hiển thị ký hiệu `REC` hay timestamp; toàn bộ nút bật/tắt ghi hình, chỉnh chu kỳ cắt file, bật/tắt khung AI và tải file `.zip` chỉ mở khóa khi đăng nhập Admin.
  2. **Chuẩn nén H.264 & Phân đoạn:** Mã hóa qua `ffmpeg` (`libx264`, CRF 28, `10 FPS`) giúp 1 tuần ghi hình chỉ chiếm ~10GB (theo lịch 12h/ngày), cắt file mỗi `x` phút để chống mất dữ liệu khi cúp điện và tự động xoay vòng xóa file cũ vượt quá `7 ngày` hoặc `18GB`.
  3. **Chứng thực & Debug AI:** Tự động in thanh watermark `YYYY-MM-DD HH:MM:SS | LAB-CAM-01` và chỉ số `AI: OK (FPS | ms)` lên video lưu trữ, hỗ trợ chuyển đổi linh hoạt giữa chế độ **Ghi kèm khung AI** (để debug tracker) và **Video sạch** (để nhận diện rõ mặt/đồ vật).

### Vấn đề 5: Tách bạch dữ liệu báo cáo & Nhật ký kỹ thuật hệ thống
* **Nguyên nhân:** Gộp chung sự kiện người ra/vào với lỗi rớt mạng và thao tác cấu hình vào cùng một bảng làm nhiễu báo cáo CSV và tăng tần suất ghi thẻ nhớ SD.
* **Giải pháp:** Phân tách thành 2 lớp chuẩn:
  1. **SQLite (`pi_history.db` — chế độ WAL):** Tách riêng 3 bảng `traffic_logs` (ra/vào/chỉnh tay), `audit_logs` (thao tác Admin, lịch vận hành & mã SHA-256 gói ZIP) và `daily_summaries` (tổng kết 00:00), hỗ trợ tra cứu theo ngày và xuất CSV sạch.
  2. **System Log (`logs/system.log`):** Dùng `RotatingFileHandler` (giới hạn 5MB × 3 file) ghi nhận lỗi kết nối WebSocket, nghẽn băng thông và sự cố phần cứng.

## 5. Các vấn đề và hướng giải pháp hiện tại:
1. Camera hoạt động không tốt trong môi trường thiếu sáng, do khi chuyển qua tới cloud thì phải ép ảnh xuống 320×240 nên nếu khoogn đủ ánh sáng có thể đếm sai. đặt biệt là khi tắt đèn thì không thể đếm.
  - Điều này liên quan tới 2 điều: nghẽn cổ chai, do phải ép ảnh xuống nên không thể đếm và camera ras khoogn thể chụp trong tối.
  - giải pháp 1: lắp cảm biến đèn , khi đủ tối và đạt đủ điều kiện như đang trong giờ hoạt động thì sẽ bật đèn tạm thời, có thể thêm các điều kiện để tránh phải bật đèn vào buối tối.
  - giải pháp 2: tăng thông lượng lên, qua đó có thể tăng độ phân giải, hoặc ít nhất là tăng fps. Đang nghiên cứu port forwarding trên openstack để có thể truy cập trực tiếp từ ras tới cloud mà không thông qua tailscale. hoặc sử dụng 1 phwuong pháp nào đó tăng tốc độ mạng lên tối đa (sài dây mạng trực tiếp chẳng hạn).

2. Chưa làm được hệ thống backup khi hệ thống gặp lỗi:
  - Khi cúp điện thì chưa giải quyết được, nhưng do kếu nối tới cloud, nên nếu mạng gặp trục trặc thì tự nhiên sẽ không đếm được.
  - giải pháp khả thi hiện tại: khi phát hiện ngắt kết nối thì sẽ tự động lưu lại đoạn video đó rồi khi có mạng thì gửi lên sau, vấn đề là như vậy thì sẽ bị nghẹt tiếp, video cũ chưa xử lý xong mà đã phải xử lý ảnh mới. nên phải giải quyết vấn đề 3 trước.

3. Không hẵn là 1 vấn đề, mà là 1 đề xuất, thay vì gửi toàn bộ ảnh lên lúc stream, thì chỉ gửi ảnh khi phát hiện vật thể, sử dụng 1 thư viện nhận diện hình ảnh nhẹ, khi phát hiện có vật chuyển động thì sẽ lập tức gửi lên cloud, nó giải quyết được hẳn 4 vấn đề:
  - Tiêu hao tài nguyên CPU của cloud khi không cần thiết, khi cloud ai xử lý ảnh, mặc dù ảnh không có gì thì vẫn phải xử lý, khiên cho cpu luôn ở mức 30-40%.
  - Giải quyết được vấn đề 2, đó là do thời gian không xủ lý có thể xử lý những video còn tồn động lại do các vấn đề mạng.
  - Do xem được lúc nào có vật thể, sẽ dễ xác định hơn trong lúc xem lại replay, bình thường khi có người vào mà hệ thống không đếm thì khi xem lại video sẽ không thể xác định thời điểm bị lỗi, thông qua sơ đồ phát hiện vật thể có thể dễ dàng xác định điểm lỗi.
  - Giải quyết được vấn đề do giải pháp lắp đèn ở vấn đề 1, khi phát hiện vật thể mới bật đèn sẽ giúp giảm thiểu tối đa thời gian bật đèn.