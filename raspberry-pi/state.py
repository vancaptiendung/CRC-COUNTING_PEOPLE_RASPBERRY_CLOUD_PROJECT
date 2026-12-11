import os
import json
import threading
from collections import deque
from config import DISPLAY_W, STATE_FILE, sys_logger

class RuntimeState:
    def __init__(self):
        self.stop_event = threading.Event()
        self.settings_lock = threading.Lock()
        self.stats_lock = threading.Lock()

        saved = self._load_file()
        self.config = {
            "flip_camera": saved["flip_camera"],
            "swap_direction": saved["swap_direction"],
            "line_x": saved["line_x"],
            "auto_schedule": saved["auto_schedule"],
            "record_enabled": saved["record_enabled"],
            "record_overlay": saved["record_overlay"],
            "record_segment_mins": saved["record_segment_mins"],
            "light_auto_mode": saved["light_auto_mode"],
            "light_dark_lux": saved["light_dark_lux"],
            "light_bright_lux": saved["light_bright_lux"],
            "relay_active_low": saved["relay_active_low"],
        }
        self.init_counts = (saved["total_in"], saved["total_out"], saved["in_room"])

        self.lost_frames_in_sec = 0
        self.processed_fps = 0
        self.latest_e2e_ms = 0.0
        self.stats_history = deque(maxlen=60)
        self.ws_connected = False
        
        self.lost_frames_in_sec = 0
        self.processed_fps = 0
        self.latest_e2e_ms = 0.0
        self.stats_history = deque(maxlen=60)
        self.ws_connected = False

        self._minute_fps_sum = 0
        self._minute_fps_samples = 0
        self._minute_e2e_sum = 0.0
        self._minute_e2e_samples = 0

    @staticmethod
    def _load_file() -> dict:
        default = {
            "flip_camera": True,
            "swap_direction": False,
            "line_x": DISPLAY_W // 2,
            "auto_schedule": True,
            "record_enabled": True,
            "record_overlay": True,
            "record_segment_mins": 15,
            "total_in": 0,
            "total_out": 0,
            "in_room": 0,
            "light_auto_mode": True,
            "light_dark_lux": 35.0,
            "light_bright_lux": 45.0,
            "relay_active_low": False
        }
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, "r", encoding="utf-8") as f:
                    default.update(json.load(f))
            except Exception as e:
                sys_logger.warning(f"Không thể đọc file trạng thái cũ: {e}")
        return default

    def get_config(self) -> dict:
        with self.settings_lock:
            return dict(self.config)

    def persist(self, counts: tuple[int, int, int]) -> None:
        try:
            cfg = self.get_config()
            data = {
                **cfg,
                "total_in": counts[0],
                "total_out": counts[1],
                "in_room": counts[2],
            }
            tmp_file = STATE_FILE + ".tmp"
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp_file, STATE_FILE)
        except Exception as e:
            sys_logger.error(f"Lỗi lưu trạng thái xuống JSON: {e}")

    def record_loss(self, count: int = 1) -> None:
        with self.stats_lock:
            self.lost_frames_in_sec += count

    def record_inference(self, e2e_ms: float) -> None:
        with self.stats_lock:
            self.processed_fps += 1
            self.latest_e2e_ms = e2e_ms
            self._minute_e2e_sum += e2e_ms
            self._minute_e2e_samples += 1

    def record_second_fps(self, fps: int) -> None:
        with self.stats_lock:
            self._minute_fps_sum += fps
            self._minute_fps_samples += 1

    def consume_minute_ai_metrics(self) -> tuple[float | None, float | None]:
        """Lấy FPS trung bình và E2E trung bình trong phút vừa qua (trả về None nếu không có mẫu)."""
        with self.stats_lock:
            avg_fps = (
                round(self._minute_fps_sum / self._minute_fps_samples, 1)
                if self._minute_fps_samples > 0 else None
            )
            avg_e2e = (
                round(self._minute_e2e_sum / self._minute_e2e_samples, 1)
                if self._minute_e2e_samples > 0 else None
            )
            self._minute_fps_sum = 0
            self._minute_fps_samples = 0
            self._minute_e2e_sum = 0.0
            self._minute_e2e_samples = 0
            return avg_fps, avg_e2e

state = RuntimeState()