import os
import time
import shutil
import zipfile
import datetime
import threading
import subprocess
import cv2
from config import (
    DISPLAY_W, DISPLAY_H, RECORD_DIR, ARCHIVE_DIR,
    MAX_ARCHIVE_DAYS, MAX_STORAGE_GB, sys_logger
)
from state import state
from database import db

class VideoRecorderManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._process = None
        self._cv_writer = None
        self._segment_start_ts = 0.0
        self._current_date = ""
        self._last_write_ts = 0.0
        self.target_fps = 10.0
        self.segment_max_time = 60 # minus

    def _open_new_segment(self) -> None:
        now = datetime.datetime.now()
        date_str = now.strftime("%Y-%m-%d")
        day_dir = os.path.join(RECORD_DIR, date_str)
        os.makedirs(day_dir, exist_ok=True)

        filename = f"rec_{now.strftime('%H-%M-%S')}.mp4"
        filepath = os.path.join(day_dir, filename)

        if shutil.which("ffmpeg"):
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "rawvideo", "-vcodec", "rawvideo",
                "-s", f"{DISPLAY_W}x{DISPLAY_H}", "-pix_fmt", "bgr24",
                "-r", str(int(self.target_fps)), "-i", "-",
                "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
                "-pix_fmt", "yuv420p", "-movflags", "+frag_keyframe+empty_moov",
                filepath
            ]
            self._process = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        else:
            fourcc = cv2.VideoWriter_fourcc(*"mp4v")
            self._cv_writer = cv2.VideoWriter(filepath, fourcc, self.target_fps, (DISPLAY_W, DISPLAY_H))

        self._segment_start_ts = time.time()
        self._current_date = date_str
        sys_logger.info(f"[REC] Bắt đầu đoạn ghi mới: {date_str}/{filename}")

    def _close_current_segment(self) -> None:
        if self._process is not None:
            try:
                if self._process.stdin:
                    self._process.stdin.close()
                self._process.wait(timeout=5)
            except Exception as e:
                sys_logger.error(f"[REC] Lỗi đóng ffmpeg: {e}")
                self._process.kill()
            finally:
                self._process = None

        if self._cv_writer is not None:
            try:
                self._cv_writer.release()
            except Exception:
                pass
            finally:
                self._cv_writer = None

    def write_frame(self, frame) -> None:
        cfg = state.get_config()
        if not cfg.get("record_enabled", True):
            self.stop_recording()
            return

        now = time.time()
        if now - self._last_write_ts < (1.0 / self.target_fps):
            return
        self._last_write_ts = now

        segment_seconds = max(1, int(cfg.get("record_segment_mins", self.segment_max_time))) * 60
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")

        with self._lock:
            is_open = (self._process is not None) or (self._cv_writer is not None)
            need_rotate = is_open and (
                (now - self._segment_start_ts >= segment_seconds)
                or (self._current_date != today_str)
            )
            if need_rotate:
                self._close_current_segment()
                is_open = False

            if not is_open:
                self._open_new_segment()

            try:
                if self._process is not None and self._process.stdin:
                    self._process.stdin.write(frame.tobytes())
                elif self._cv_writer is not None:
                    self._cv_writer.write(frame)
            except Exception as e:
                sys_logger.error(f"[REC] Lỗi ghi frame: {e}")
                self._close_current_segment()

    def stop_recording(self) -> None:
        with self._lock:
            if self._process is not None or self._cv_writer is not None:
                self._close_current_segment()
                sys_logger.info("[REC] Đã dừng ghi hình và lưu đoạn video.")

    def archive_and_cleanup(self, target_date: str) -> None:
        with self._lock:
            if self._current_date == target_date:
                self._close_current_segment()

        day_dir = os.path.join(RECORD_DIR, target_date)
        zip_path = os.path.join(ARCHIVE_DIR, f"lab_record_{target_date}.zip")

        try:
            os.makedirs(day_dir, exist_ok=True)
            csv_path = os.path.join(day_dir, f"lab_traffic_{target_date}.csv")
            with open(csv_path, "w", encoding="utf-8") as f:
                f.write(db.export_csv(target_date))

            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for root, _, files in os.walk(day_dir):
                    for file in sorted(files):
                        full_path = os.path.join(root, file)
                        zf.write(full_path, arcname=file)

            shutil.rmtree(day_dir, ignore_errors=True)
            size_mb = round(os.path.getsize(zip_path) / (1024 * 1024), 1)
            sys_logger.info(f"[ARCHIVE] Đã nén dữ liệu ngày {target_date} -> {os.path.basename(zip_path)} ({size_mb} MB)")
            db.log_audit("SYSTEM", f"Đóng gói ZIP ngày {target_date} ({size_mb} MB)")
        except Exception as e:
            sys_logger.error(f"[ARCHIVE] Lỗi nén ZIP ngày {target_date}: {e}")

        self._enforce_retention()

    def _enforce_retention(self) -> None:
        try:
            files = sorted([
                os.path.join(ARCHIVE_DIR, f)
                for f in os.listdir(ARCHIVE_DIR)
                if f.endswith(".zip")
            ])
            while len(files) > MAX_ARCHIVE_DAYS:
                oldest = files.pop(0)
                os.remove(oldest)
                sys_logger.info(f"[ARCHIVE] Xóa bản lưu cũ quá {MAX_ARCHIVE_DAYS} ngày: {os.path.basename(oldest)}")

            while files:
                total_gb = sum(os.path.getsize(f) for f in files) / (1024 ** 3)
                if total_gb <= MAX_STORAGE_GB:
                    break
                oldest = files.pop(0)
                os.remove(oldest)
                sys_logger.warning(f"[ARCHIVE] Vượt ngưỡng {MAX_STORAGE_GB}GB, xóa bớt: {os.path.basename(oldest)}")
        except Exception as e:
            sys_logger.error(f"[ARCHIVE] Lỗi dọn dẹp dung lượng: {e}")

    def list_archives(self) -> list[dict]:
        items = []
        if not os.path.exists(ARCHIVE_DIR):
            return items
        for fname in sorted(os.listdir(ARCHIVE_DIR), reverse=True):
            if fname.endswith(".zip"):
                fpath = os.path.join(ARCHIVE_DIR, fname)
                items.append({
                    "filename": fname,
                    "size_mb": round(os.path.getsize(fpath) / (1024 * 1024), 1),
                    "created_at": datetime.datetime.fromtimestamp(os.path.getmtime(fpath)).strftime("%Y-%m-%d %H:%M")
                })
        return items

recorder = VideoRecorderManager()