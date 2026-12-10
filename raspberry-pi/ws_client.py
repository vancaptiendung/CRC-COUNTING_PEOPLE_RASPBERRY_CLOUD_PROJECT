import json
import time
import asyncio
import subprocess
import threading
import psutil
import websockets
from config import CLOUD_IP, WS_URL, WS_TOKEN, DISPLAY_W, DISPLAY_H, SEND_W, SEND_H, MAX_IN_FLIGHT, sys_logger
from state import state
from tracker import counter
from camera_service import camera_manager

class CloudWSClient:
    def __init__(self):
        self.scale_x = DISPLAY_W / SEND_W
        self.scale_y = DISPLAY_H / SEND_H
        self._last_recv_ts = 0.0
        self._last_send_ts = 0.0
        self._last_frame_id = 0
        self._in_flight_count = 0

        # Bộ đếm thống kê mất toàn bộ gói / mất kết nối cho biểu đồ Telemetry
        self._net_lock = threading.Lock()
        self._minute_drop_count = 0
        self._minute_drop_sec = 0.0
        self._last_metric_ts = time.perf_counter()
        self._outage_active = False

    def start(self) -> None:
        threading.Thread(target=self._run_loop, daemon=True).start()

    def _run_loop(self) -> None:
        asyncio.run(self._ws_loop())

    def consume_minute_net_metrics(self) -> tuple[int, float]:
        """Lấy và reset bộ đếm sự cố mất gói/kết nối của phút vừa qua."""
        with self._net_lock:
            now = time.perf_counter()
            if self._outage_active:
                self._minute_drop_sec += max(0.0, now - self._last_metric_ts)
            self._last_metric_ts = now

            drops = self._minute_drop_count
            secs = round(self._minute_drop_sec, 1)
            self._minute_drop_count = 0
            self._minute_drop_sec = 0.0
            return drops, secs

    def _set_outage_state(self, is_outage: bool) -> None:
        with self._net_lock:
            now = time.perf_counter()
            if self._outage_active:
                self._minute_drop_sec += max(0.0, now - self._last_metric_ts)
            self._last_metric_ts = now

            if is_outage and not self._outage_active:
                self._minute_drop_count += 1
            self._outage_active = is_outage

    @staticmethod
    def _quick_icmp_ping(host: str) -> str:
        """Chạy 1 gói ping ICMP nhanh khi rớt WS để phân biệt đứt mạng/Tailscale hay treo app Cloud."""
        try:
            res = subprocess.run(
                ["ping", "-c", "1", "-W", "2", host],
                capture_output=True, text=True, timeout=3
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    if "time=" in line:
                        return f"ICMP OK ({line.split('time=')[-1].strip()})"
                return "ICMP OK"
            return "ICMP FAIL (Mất thông tuyến tới Cloud/Tailscale)"
        except Exception as e:
            return f"ICMP ERR ({e})"

    async def _ws_loop(self) -> None:
        disconnect_logged = False

        while not state.stop_event.is_set():
            try:
                async with websockets.connect(
                    WS_URL,
                    additional_headers={"Authorization": f"Bearer {WS_TOKEN}"},
                    ping_interval=15,
                    ping_timeout=25,
                    close_timeout=5,
                    max_size=2**20,
                    compression=None
                ) as ws:
                    state.ws_connected = True
                    self._set_outage_state(False)
                    now = time.perf_counter()
                    self._last_recv_ts = now
                    self._last_send_ts = now
                    self._in_flight_count = 0

                    if disconnect_logged:
                        sys_logger.info("Đã khôi phục kết nối WebSocket tới Cloud AI.")
                        disconnect_logged = False
                    else:
                        sys_logger.info(f"Kết nối WebSocket tới Cloud AI thành công ({WS_URL}).")

                    in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)
                    await asyncio.gather(
                        self._send_loop(ws, in_flight),
                        self._recv_loop(ws, in_flight),
                        self._diag_monitor()
                    )

            except Exception as e:
                state.ws_connected = False
                if camera_manager.active:
                    self._set_outage_state(True)
                if not state.stop_event.is_set():
                    if not disconnect_logged:
                        since_recv = round(time.perf_counter() - self._last_recv_ts, 1) if self._last_recv_ts else -1
                        since_send = round(time.perf_counter() - self._last_send_ts, 1) if self._last_send_ts else -1
                        cpu = psutil.cpu_percent()
                        ram = psutil.virtual_memory().percent
                        icmp_status = self._quick_icmp_ping(CLOUD_IP)

                        sys_logger.error(
                            f"Mất kết nối Cloud AI — {type(e).__name__}: {e} | "
                            f"Chẩn đoán: Gói nhận cuối cách đây {since_recv}s, Gửi cuối {since_send}s, "
                            f"InFlight={self._in_flight_count}/{MAX_IN_FLIGHT}, LastFrame=#{self._last_frame_id} | "
                            f"Pi CPU={cpu}%, RAM={ram}% | Mạng: {icmp_status}"
                        )
                        disconnect_logged = True
                    state.record_loss(1)
                    await asyncio.sleep(1.5)
            finally:
                state.ws_connected = False
                if camera_manager.active and not state.stop_event.is_set():
                    self._set_outage_state(True)
                else:
                    self._set_outage_state(False)

    async def _diag_monitor(self) -> None:
        """Theo dõi thời gian im lặng/mất toàn bộ gói khi camera đang bật."""
        warned = False
        while not state.stop_event.is_set():
            await asyncio.sleep(1.0)
            if not camera_manager.active:
                warned = False
                self._set_outage_state(False)
                continue

            silence = time.perf_counter() - self._last_recv_ts
            # Nếu quá 2.5s không nhận được gói nào dù camera đang chạy -> tính là mất gói toàn bộ
            if silence > 2.5:
                self._set_outage_state(True)
            else:
                self._set_outage_state(False)

            if silence > 8.0 and not warned:
                warned = True
                sys_logger.warning(
                    f"[WS-STALL] Không nhận phản hồi từ Cloud suốt {silence:.1f}s! "
                    f"(InFlight={self._in_flight_count}/{MAX_IN_FLIGHT}, QueueSize={camera_manager.upload_queue.qsize()}, "
                    f"Pi CPU={psutil.cpu_percent()}%)"
                )
            elif silence <= 2.5:
                warned = False

    async def _send_loop(self, ws, in_flight: asyncio.Semaphore) -> None:
        loop = asyncio.get_running_loop()
        while not state.stop_event.is_set():
            await in_flight.acquire()
            self._in_flight_count += 1
            packet = await loop.run_in_executor(None, camera_manager.upload_queue.get)
            if packet is None or state.stop_event.is_set():
                break
            self._last_send_ts = time.perf_counter()
            await ws.send(packet)

    async def _recv_loop(self, ws, in_flight: asyncio.Semaphore) -> None:
        while not state.stop_event.is_set():
            msg = await ws.recv()
            self._last_recv_ts = time.perf_counter()
            self._set_outage_state(False)
            self._in_flight_count = max(0, self._in_flight_count - 1)
            in_flight.release()

            if not camera_manager.active:
                continue

            data = json.loads(msg)
            self._last_frame_id = data.get("frame_id", self._last_frame_id)

            scaled_objects = [
                {
                    "x": int(obj["x"] * self.scale_x),
                    "y": int(obj["y"] * self.scale_y),
                    "w": int(obj["w"] * self.scale_x),
                    "h": int(obj["h"] * self.scale_y),
                }
                for obj in data.get("objects", [])
            ]

            cfg = state.get_config()
            active_boxes, _, _, _ = counter.update(scaled_objects, cfg["line_x"], cfg["swap_direction"])
            camera_manager.update_boxes(active_boxes)

            t_capture = data.get("t_capture", 0)
            if t_capture:
                e2e_ms = round((time.perf_counter() - t_capture) * 1000, 1)
                state.record_inference(e2e_ms)

ws_client = CloudWSClient()