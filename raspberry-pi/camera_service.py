import time
import struct
import datetime
import threading
import queue
import cv2
import numpy as np
from picamera2 import Picamera2
from config import DISPLAY_W, DISPLAY_H, SEND_W, SEND_H, sys_logger
from state import state
from tracker import counter
from database import db
from recorder import recorder
from light_service import light_manager


class CameraManager:
    def __init__(self):
        self.picam2 = Picamera2()
        cam_config = self.picam2.create_video_configuration(
            main={"size": (DISPLAY_W, DISPLAY_H), "format": "BGR888"},
            sensor={"output_size": (1640, 1232)}
        )
        self.picam2.configure(cam_config)

        self.active = False
        self.manual_override_period = None
        self._cam_lock = threading.Lock()
        self._last_tracked_date = datetime.datetime.now().strftime("%Y-%m-%d")
        self._last_light_window = light_manager.is_light_active_hours()

        self.standby_bytes = self._build_standby_frame()
        self.latest_frame = self.standby_bytes
        self._frame_lock = threading.Lock()
        self.new_frame_event = threading.Event()

        self.latest_boxes = []
        self._boxes_lock = threading.Lock()

        self.upload_queue = queue.Queue(maxsize=1)
        self._frame_id = 0

    @staticmethod
    def is_sleep_hours() -> bool:
        hour = datetime.datetime.now().hour
        return hour >= 18 or hour < 6

    @staticmethod
    def _build_standby_frame() -> bytes:
        img = np.zeros((DISPLAY_H, DISPLAY_W, 3), dtype=np.uint8)
        img[:] = (19, 26, 42)
        cv2.putText(img, "CAMERA DANG TAT (NGHI 18:00 - 06:00)", (95, 225),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.72, (56, 189, 248), 2)
        cv2.putText(img, "Tu dong bat lai luc 06:00 sang", (165, 265),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.58, (148, 163, 184), 1)
        _, buf = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        return buf.tobytes()

    def update_boxes(self, boxes: list) -> None:
        with self._boxes_lock:
            self.latest_boxes.clear()
            self.latest_boxes.extend(boxes)

    def clear_boxes(self) -> None:
        with self._boxes_lock:
            self.latest_boxes.clear()

    def set_power(self, turn_on: bool, reset_on_off: bool = False, actor: str = "SYSTEM", reason: str = "") -> None:
        with self._cam_lock:
            if turn_on and not self.active:
                try:
                    self.picam2.start()
                    time.sleep(1.0)
                    self.active = True
                    msg = reason or "Bật camera hoạt động"
                    sys_logger.info(msg)
                    db.log_audit(actor, msg)
                except Exception as e:
                    sys_logger.error(f"Lỗi phần cứng khi bật camera: {e}")
            elif not turn_on and self.active:
                self.active = False
                recorder.stop_recording()
                try:
                    self.picam2.stop()
                except Exception as e:
                    sys_logger.error(f"Lỗi khi dừng camera: {e}")
                self.clear_boxes()
                with self._frame_lock:
                    self.latest_frame = self.standby_bytes
                self.new_frame_event.set()

                msg = reason or "Tắt camera"
                sys_logger.info(msg)
                db.log_audit(actor, msg)

                if reset_on_off:
                    c_in, c_out, c_room = counter.get_counts()
                    db.archive_day(c_in, c_out, c_room)
                    counter.reset_counts(actor=actor, reason="Chốt sổ & reset bộ đếm về 0")
            elif not turn_on and not self.active:
                recorder.stop_recording()
                with self._frame_lock:
                    self.latest_frame = self.standby_bytes
                self.new_frame_event.set()
                if reset_on_off:
                    c_in, c_out, c_room = counter.get_counts()
                    if c_in > 0 or c_out > 0 or c_room > 0:
                        db.archive_day(c_in, c_out, c_room)
                        counter.reset_counts(actor=actor, reason="Chốt sổ & reset dữ liệu tồn")

    def start_workers(self) -> None:
        cfg = state.get_config()
        if cfg["auto_schedule"] and self.is_sleep_hours():
            sys_logger.info("Dịch vụ khởi động trong khung giờ nghỉ (18:00–06:00).")
            self.set_power(False, reset_on_off=False, actor="SYSTEM", reason="Khởi động trong giờ nghỉ -> Giữ camera tắt")
        else:
            self.set_power(True, actor="SYSTEM", reason="Dịch vụ khởi động & bật camera")

        threading.Thread(target=self._capture_loop, daemon=True).start()
        threading.Thread(target=self._schedule_and_stats_loop, daemon=True).start()

    def stop(self) -> None:
        self.new_frame_event.set()
        recorder.stop_recording()
        light_manager.stop()
        try:
            self.upload_queue.put_nowait(None)
        except Exception:
            pass
        try:
            if self.active:
                self.picam2.stop()
        except Exception:
            pass

    def _schedule_and_stats_loop(self) -> None:
        last_sec_tick = -1

        while not state.stop_event.is_set():
            # 1. Cập nhật cảm biến ánh sáng & điều khiển đèn mỗi 0.25s để bật tức thì
            light_manager.step_control()

            cur_sec = int(time.time())
            if cur_sec != last_sec_tick:
                last_sec_tick = cur_sec

                # 2. Ghi mẫu Telemetry mỗi phút (Lux, số lần bật đèn, CPU, RAM, nhiệt độ Pi)
                light_manager.sample_minute_telemetry()

                # 3. Cập nhật biểu đồ FPS / Frame bỏ qua mỗi giây
                now_str = time.strftime("%H:%M:%S", time.localtime())
                with state.stats_lock:
                    cur_lost = state.lost_frames_in_sec
                    cur_fps = state.processed_fps
                    state.stats_history.append({
                        "time": now_str,
                        "lost": cur_lost,
                        "fps": cur_fps
                    })
                    state.lost_frames_in_sec = 0
                    state.processed_fps = 0

                if self.active:
                    state.record_second_fps(cur_fps)

                # 4. Chốt sổ log, reset bộ đếm và nén ZIP vào 00:00 sáng
                today_str = datetime.datetime.now().strftime("%Y-%m-%d")
                if today_str != self._last_tracked_date:
                    yesterday_str = self._last_tracked_date
                    self._last_tracked_date = today_str

                    c_in, c_out, c_room = counter.get_counts()
                    db.archive_day(c_in, c_out, c_room, target_date=yesterday_str)
                    counter.reset_counts(
                        actor="SCHEDULE",
                        reason=f"Chốt sổ & reset bộ đếm lúc 00:00 (ngày {yesterday_str})"
                    )
                    threading.Thread(
                        target=recorder.archive_and_cleanup,
                        args=(yesterday_str,),
                        daemon=True
                    ).start()

                # 5. Reset cờ ghi đè thủ công của đèn khi chuyển giao 06:00 / 18:00
                cur_light_window = light_manager.is_light_active_hours()
                if cur_light_window != self._last_light_window:
                    self._last_light_window = cur_light_window
                    light_manager.manual_override = False

                # 6. Lịch bật/tắt phần cứng camera 18:00 - 06:00
                cfg = state.get_config()
                current_sleep = self.is_sleep_hours()
                if self.manual_override_period is not None and self.manual_override_period != current_sleep:
                    self.manual_override_period = None

                if cfg["auto_schedule"] and self.manual_override_period is None:
                    if current_sleep and self.active:
                        self.set_power(False, reset_on_off=False, actor="SCHEDULE", reason="Tự động tắt camera theo lịch 18:00")
                    elif not current_sleep and not self.active:
                        self.set_power(True, actor="SCHEDULE", reason="Tự động bật camera theo lịch 06:00")

            state.stop_event.wait(0.25)

    def _capture_loop(self) -> None:
        while not state.stop_event.is_set():
            if not self.active:
                recorder.stop_recording()
                state.stop_event.wait(0.5)
                continue

            try:
                t_capture = time.perf_counter()
                frame = self.picam2.capture_array("main")
                frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)

                cfg = state.get_config()
                if cfg["flip_camera"]:
                    frame = cv2.flip(frame, -1)

                small_frame = cv2.resize(frame, (SEND_W, SEND_H), interpolation=cv2.INTER_AREA)
                _, img_encoded = cv2.imencode('.jpg', small_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 55])

                self._frame_id += 1
                header = struct.pack("!Id", self._frame_id, t_capture)
                packet = header + img_encoded.tobytes()

                if self.upload_queue.full():
                    try:
                        self.upload_queue.get_nowait()
                        state.record_loss(1)
                    except queue.Empty:
                        pass
                self.upload_queue.put(packet)

                need_rec = recorder.should_capture()
                use_overlay = cfg.get("record_overlay", True)
                clean_frame = frame.copy() if (need_rec and not use_overlay) else None

                self._draw_overlay(frame, cfg["line_x"], cfg["swap_direction"])

                if need_rec and self.active:
                    recorder.write_frame(frame if use_overlay else clean_frame)

                _, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 72])
                with self._frame_lock:
                    self.latest_frame = buffer.tobytes()
                self.new_frame_event.set()

                time.sleep(0.025)
            except Exception as e:
                if not state.stop_event.is_set() and self.active:
                    sys_logger.error(f"Lỗi luồng chụp camera: {e}")
                time.sleep(0.1)

    def _draw_overlay(self, frame: np.ndarray, line_x: int, swap_dir: bool) -> None:
        cv2.line(frame, (line_x, 0), (line_x, DISPLAY_H), (0, 230, 118), 2)
        left_label = "OUTSIDE" if swap_dir else "INSIDE"
        right_label = "INSIDE" if swap_dir else "OUTSIDE"
        cv2.putText(frame, f"<-- {left_label}", (max(10, line_x - 125), 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 230, 118), 2)
        cv2.putText(frame, f"{right_label} -->", (min(DISPLAY_W - 135, line_x + 12), 28),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 230, 118), 2)

        with self._boxes_lock:
            boxes_snapshot = list(self.latest_boxes)
        for obj_id, x, y, w, h, cx, cy in boxes_snapshot:
            cv2.rectangle(frame, (x, y), (x + w, y + h), (56, 189, 248), 2)
            cv2.circle(frame, (cx, cy), 4, (244, 63, 94), -1)
            cv2.putText(frame, f"ID:{obj_id}", (x, max(y - 8, 15)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.55, (56, 189, 248), 2)

        c_in, c_out, c_room = counter.get_counts()
        info_text = f"IN: {c_in}   |   OUT: {c_out}   |   IN ROOM: {c_room}"
        cv2.rectangle(frame, (0, DISPLAY_H - 34), (DISPLAY_W, DISPLAY_H), (15, 23, 42), -1)
        cv2.putText(frame, info_text, (16, DISPLAY_H - 11),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (226, 232, 240), 2)

    def generate_mjpeg(self):
        while not state.stop_event.is_set():
            self.new_frame_event.wait(timeout=0.1)
            if state.stop_event.is_set():
                break
            self.new_frame_event.clear()
            with self._frame_lock:
                frame_bytes = self.latest_frame
            if frame_bytes:
                yield (b'--frame\r\n'
                       b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n')


camera_manager = CameraManager()