import os
import time
import datetime
import threading
import psutil
import smbus2
from gpiozero import OutputDevice
from config import sys_logger
from state import state
from database import db

class BH1750Sensor:
    POWER_ON = 0x01
    CONT_H_RES_MODE = 0x10

    def __init__(self, bus_id: int = 3, address: int = 0x23):
        self.bus = smbus2.SMBus(bus_id)
        self.address = address
        self.bus.write_byte(self.address, self.POWER_ON)
        time.sleep(0.01)
        self.bus.write_byte(self.address, self.CONT_H_RES_MODE)
        time.sleep(0.15)

    def read_lux(self) -> float:
        data = self.bus.read_i2c_block_data(self.address, self.CONT_H_RES_MODE, 2)
        raw = (data[0] << 8) | data[1]
        return round(raw / 1.2, 1)

    def close(self) -> None:
        try:
            self.bus.close()
        except Exception:
            pass

class LightAndTelemetryManager:
    MIN_ON_SECONDS = 7.5  # Quy tắc an toàn cứng: bật ít nhất 7.5s mới được tắt

    def __init__(self, bus_id: int = 3, i2c_address: int = 0x23, relay_pin: int = 27):
        self.bus_id = bus_id
        self.i2c_address = i2c_address
        self.relay_pin = relay_pin

        self.sensor = None
        self.sensor_ok = False
        self._init_sensor()

        cfg = state.get_config()
        active_low = cfg.get("relay_active_low", False)
        self.relay = OutputDevice(relay_pin, active_high=not active_low, initial_value=False)

        self.light_on = False
        self.manual_override = False  # True khi Admin tự bấm bật/tắt thủ công
        self.current_lux = 0.0
        self._last_turned_on_ts = 0.0

        # Bộ đếm sự kiện bật đèn trong từng phút để ghi Telemetry
        self._minute_on_events = 0
        self._last_logged_minute = ""
        self._lock = threading.Lock()

        # Khởi tạo baseline CPU cho psutil
        psutil.cpu_percent(interval=None)

    def _init_sensor(self) -> None:
        try:
            if self.sensor:
                self.sensor.close()
            self.sensor = BH1750Sensor(bus_id=self.bus_id, address=self.i2c_address)
            self.sensor_ok = True
        except Exception as e:
            self.sensor = None
            self.sensor_ok = False
            sys_logger.error(f"[LIGHT] Không kết nối được cảm biến BH1750 (Bus {self.bus_id}): {e}")

    @staticmethod
    def is_light_active_hours() -> bool:
        """Chỉ tự động bật đèn từ 06:00 sáng tới 18:00 tối."""
        hour = datetime.datetime.now().hour
        return 6 <= hour < 18

    @staticmethod
    def read_pi_metrics() -> tuple[float, float, float]:
        """Đọc CPU (%), RAM (%) và Nhiệt độ CPU (°C) của Raspberry Pi."""
        cpu_pct = round(psutil.cpu_percent(interval=None), 1)
        ram_pct = round(psutil.virtual_memory().percent, 1)
        temp_c = 0.0
        try:
            with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
                temp_c = round(int(f.read().strip()) / 1000.0, 1)
        except Exception:
            pass
        return cpu_pct, ram_pct, temp_c

    def set_relay_polarity(self, active_low: bool) -> None:
        with self._lock:
            was_on = self.light_on
            try:
                self.relay.close()
            except Exception:
                pass
            self.relay = OutputDevice(self.relay_pin, active_high=not active_low, initial_value=was_on)

    def set_light(self, turn_on: bool, actor: str = "SYSTEM", reason: str = "", force: bool = False) -> tuple[bool, str]:
        """
        Điều khiển bật/tắt đèn kèm quy tắc an toàn bắt buộc 7.5s.
        Trả về (thành_công, thông_báo).
        """
        with self._lock:
            now = time.time()
            if turn_on:
                if self.light_on:
                    return True, "Đèn đang bật sẵn"
                self.relay.on()
                self.light_on = True
                self._last_turned_on_ts = now
                self._minute_on_events += 1
                msg = reason or "Bật đèn trợ sáng"
                sys_logger.info(f"[LIGHT] BẬT ĐÈN ({actor}): {msg}")
                db.log_audit(actor, f"BẬT đèn trợ sáng: {msg}")
                return True, "Đã bật đèn"
            else:
                if not self.light_on:
                    return True, "Đèn đang tắt sẵn"
                elapsed = now - self._last_turned_on_ts
                if not force and elapsed < self.MIN_ON_SECONDS:
                    remain = round(self.MIN_ON_SECONDS - elapsed, 1)
                    return False, f"Quy tắc an toàn 7.5s: Vui lòng đợi thêm {remain}s trước khi tắt đèn!"
                self.relay.off()
                self.light_on = False
                msg = reason or f"Tắt đèn trợ sáng (sau {elapsed:.1f}s)"
                sys_logger.info(f"[LIGHT] TẮT ĐÈN ({actor}): {msg}")
                db.log_audit(actor, f"TẮT đèn trợ sáng: {msg}")
                return True, "Đã tắt đèn"

    def step_control(self) -> None:
        """Chu kỳ kiểm tra cảm biến & điều khiển tự động (chạy mỗi ~0.3s)."""
        if self.sensor is None:
            self._init_sensor()

        if self.sensor is not None:
            try:
                self.current_lux = self.sensor.read_lux()
                self.sensor_ok = True
            except Exception:
                self.sensor_ok = False
                self.sensor = None

        cfg = state.get_config()
        if not cfg.get("light_auto_mode", True) or self.manual_override:
            return

        # Ngoài khung giờ 06:00 - 18:00 -> tự động tắt (vẫn tuân thủ an toàn 7.5s)
        if not self.is_light_active_hours():
            if self.light_on:
                self.set_light(False, actor="SCHEDULE", reason="Ngoài khung giờ 06:00–18:00")
            return

        if not self.sensor_ok:
            return

        dark_th = float(cfg.get("light_dark_lux", 35.0))
        bright_th = float(cfg.get("light_bright_lux", 45.0))

        if not self.light_on and self.current_lux < dark_th:
            self.set_light(True, actor="AUTO", reason=f"Độ sáng {self.current_lux} lx < {dark_th} lx")
        elif self.light_on and self.current_lux > bright_th:
            self.set_light(False, actor="AUTO", reason=f"Độ sáng {self.current_lux} lx > {bright_th} lx")

    def sample_minute_telemetry(self) -> None:
        """Ghi mẫu thống kê mỗi phút vào SQLite."""
        now = datetime.datetime.now()
        minute_key = now.strftime("%Y-%m-%d %H:%M")
        if minute_key == self._last_logged_minute:
            return
        self._last_logged_minute = minute_key

        with self._lock:
            on_count = self._minute_on_events
            self._minute_on_events = 0
            lux_val = self.current_lux if self.sensor_ok else 0.0

        from ws_client import ws_client
        net_drops, net_drop_sec = ws_client.consume_minute_net_metrics()
        avg_fps, avg_e2e_ms = state.consume_minute_ai_metrics()
        cpu_pct, ram_pct, temp_c = self.read_pi_metrics()

        db.log_telemetry(
            log_date=now.strftime("%Y-%m-%d"),
            hour_num=now.hour,
            minute_str=now.strftime("%H:%M"),
            lux=lux_val,
            light_on_count=on_count,
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            temp_c=temp_c,
            net_drop_count=net_drops,
            net_drop_sec=net_drop_sec,
            avg_fps=avg_fps,
            avg_e2e_ms=avg_e2e_ms,
            ts=int(now.timestamp())
        )

    def get_status(self) -> dict:
        remain_lock = 0.0
        if self.light_on:
            remain_lock = max(0.0, round(self.MIN_ON_SECONDS - (time.time() - self._last_turned_on_ts), 1))
        cpu_pct, ram_pct, temp_c = self.read_pi_metrics()
        return {
            "lux": self.current_lux,
            "sensor_ok": self.sensor_ok,
            "light_on": self.light_on,
            "manual_override": self.manual_override,
            "remain_lock_sec": remain_lock,
            "cpu_pct": cpu_pct,
            "ram_pct": ram_pct,
            "temp_c": temp_c,
        }

    def stop(self) -> None:
        self.set_light(False, actor="SYSTEM", reason="Dừng dịch vụ -> Ngắt an toàn Relay", force=True)
        if self.sensor:
            self.sensor.close()
        try:
            self.relay.close()
        except Exception:
            pass

light_manager = LightAndTelemetryManager(bus_id=3, i2c_address=0x23, relay_pin=27)