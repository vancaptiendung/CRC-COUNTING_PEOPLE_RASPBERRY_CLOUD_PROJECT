import os
import csv
import io
import sqlite3
import datetime
import threading
from collections import deque
from config import DB_FILE, SYSTEM_LOG_FILE, sys_logger

class SQLiteHistoryManager:
    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS traffic_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    log_date TEXT NOT NULL,
                    log_time TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    in_count INTEGER NOT NULL,
                    out_count INTEGER NOT NULL,
                    room_count INTEGER NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_traffic_date ON traffic_logs(log_date);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    log_date TEXT NOT NULL,
                    log_time TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    action TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_date ON audit_logs(log_date);")

            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_summaries (
                    log_date TEXT PRIMARY KEY,
                    total_in INTEGER NOT NULL,
                    total_out INTEGER NOT NULL,
                    remaining_room INTEGER NOT NULL,
                    disconnect_count INTEGER NOT NULL,
                    archived_at TEXT NOT NULL
                )
            """)

            conn.execute("""
                CREATE TABLE IF NOT EXISTS telemetry_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    log_date TEXT NOT NULL,
                    hour_num INTEGER NOT NULL,
                    minute_str TEXT NOT NULL,
                    lux REAL NOT NULL,
                    light_on_count INTEGER NOT NULL,
                    cpu_pct REAL NOT NULL,
                    ram_pct REAL NOT NULL,
                    temp_c REAL NOT NULL,
                    net_drop_count INTEGER NOT NULL DEFAULT 0,
                    net_drop_sec REAL NOT NULL DEFAULT 0.0
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_telemetry_date ON telemetry_logs(log_date);")

            # Tự động nâng cấp schema nếu DB cũ chưa có 2 cột mạng
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(telemetry_logs)").fetchall()]
            if "net_drop_count" not in cols:
                conn.execute("ALTER TABLE telemetry_logs ADD COLUMN net_drop_count INTEGER NOT NULL DEFAULT 0;")
            if "net_drop_sec" not in cols:
                conn.execute("ALTER TABLE telemetry_logs ADD COLUMN net_drop_sec REAL NOT NULL DEFAULT 0.0;")

            conn.commit()
            conn.close()

    def log_traffic(self, event_type: str, detail: str, c_in: int, c_out: int, c_room: int) -> None:
        try:
            now = datetime.datetime.now()
            with self._lock:
                conn = self._connect()
                conn.execute(
                    "INSERT INTO traffic_logs (log_date, log_time, event_type, detail, in_count, out_count, room_count) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"), event_type, detail, c_in, c_out, c_room)
                )
                conn.commit()
                conn.close()
        except Exception as e:
            sys_logger.error(f"Lỗi ghi traffic_logs: {e}")

    def log_audit(self, actor: str, action: str) -> None:
        try:
            now = datetime.datetime.now()
            with self._lock:
                conn = self._connect()
                conn.execute(
                    "INSERT INTO audit_logs (log_date, log_time, actor, action) VALUES (?, ?, ?, ?)",
                    (now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S"), actor, action)
                )
                conn.commit()
                conn.close()
        except Exception as e:
            sys_logger.error(f"Lỗi ghi audit_logs: {e}")

    @staticmethod
    def count_disconnects(target_date: str) -> int:
        count = 0
        try:
            if os.path.exists(SYSTEM_LOG_FILE):
                with open(SYSTEM_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        if line.startswith(target_date) and "Mất kết nối Cloud AI" in line:
                            count += 1
        except Exception:
            pass
        return count

    def archive_day(self, c_in: int, c_out: int, c_room: int, target_date: str | None = None) -> None:
        try:
            now = datetime.datetime.now()
            target_date = target_date or now.strftime("%Y-%m-%d")
            archived_at = now.strftime("%Y-%m-%d %H:%M:%S")
            disc_count = self.count_disconnects(target_date)

            with self._lock:
                conn = self._connect()
                conn.execute("""
                    INSERT INTO daily_summaries (log_date, total_in, total_out, remaining_room, disconnect_count, archived_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(log_date) DO UPDATE SET
                        total_in = excluded.total_in,
                        total_out = excluded.total_out,
                        remaining_room = excluded.remaining_room,
                        disconnect_count = excluded.disconnect_count,
                        archived_at = excluded.archived_at
                """, (target_date, c_in, c_out, c_room, disc_count, archived_at))
                conn.commit()
                conn.close()
            sys_logger.info(f"Đã chốt sổ ngày {target_date}: IN={c_in}, OUT={c_out}, ROOM={c_room}, Mất mạng={disc_count}")
        except Exception as e:
            sys_logger.error(f"Lỗi chốt sổ cuối ngày: {e}")

    def query_day(self, target_date: str) -> dict:
        with self._lock:
            conn = self._connect()
            sum_row = conn.execute(
                "SELECT * FROM daily_summaries WHERE log_date = ?", (target_date,)
            ).fetchone()
            traffic_rows = conn.execute(
                "SELECT id, log_time, event_type, detail, in_count, out_count, room_count FROM traffic_logs WHERE log_date = ? ORDER BY id DESC LIMIT 500",
                (target_date,)
            ).fetchall()
            audit_rows = conn.execute(
                "SELECT id, log_time, actor, action FROM audit_logs WHERE log_date = ? ORDER BY id DESC LIMIT 300",
                (target_date,)
            ).fetchall()
            conn.close()

        return {
            "summary": dict(sum_row) if sum_row else None,
            "traffic": [dict(r) for r in traffic_rows],
            "audit": [dict(r) for r in audit_rows]
        }

    def export_csv(self, target_date: str) -> str:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                "SELECT log_date, log_time, event_type, detail, in_count, out_count, room_count FROM traffic_logs WHERE log_date = ? ORDER BY id ASC",
                (target_date,)
            ).fetchall()
            sum_row = conn.execute(
                "SELECT total_in, total_out, remaining_room, disconnect_count, archived_at FROM daily_summaries WHERE log_date = ?",
                (target_date,)
            ).fetchone()
            conn.close()

        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)

        if sum_row:
            writer.writerow(["BAO CAO TONG KET NGAY", target_date])
            writer.writerow(["Tong Vao (IN)", "Tong Ra (OUT)", "Con Trong Phong", "So Lan Mat Ket Noi", "Thoi Diem Chot So"])
            writer.writerow(list(sum_row))
            writer.writerow([])

        writer.writerow(["Ngay", "Gio", "Loai Su Kien", "Mo Ta", "Tong Vao", "Tong Ra", "Trong Phong"])
        for r in rows:
            writer.writerow(list(r))
        return output.getvalue()

    @staticmethod
    def tail_system_log(lines: int = 80) -> list[str]:
        try:
            if os.path.exists(SYSTEM_LOG_FILE):
                with open(SYSTEM_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
                    return [line.rstrip("\r\n") for line in deque(f, maxlen=lines)]
        except Exception as e:
            return [f"Không đọc được file log: {e}"]
        return []

    def log_telemetry(self, log_date: str, hour_num: int, minute_str: str,
                      lux: float, light_on_count: int, cpu_pct: float, ram_pct: float, temp_c: float,
                      net_drop_count: int = 0, net_drop_sec: float = 0.0) -> None:
        try:
            with self._lock:
                conn = self._connect()
                conn.execute(
                    """INSERT INTO telemetry_logs
                       (log_date, hour_num, minute_str, lux, light_on_count, cpu_pct, ram_pct, temp_c, net_drop_count, net_drop_sec)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (log_date, hour_num, minute_str, lux, light_on_count, cpu_pct, ram_pct, temp_c, net_drop_count, net_drop_sec)
                )
                conn.commit()
                conn.close()
        except Exception as e:
            sys_logger.error(f"Lỗi ghi telemetry_logs: {e}")

    def query_telemetry(self, target_date: str) -> dict:
        with self._lock:
            conn = self._connect()
            minute_rows = conn.execute(
                """SELECT hour_num, minute_str, lux, light_on_count, cpu_pct, ram_pct, temp_c,
                          COALESCE(net_drop_count, 0) AS net_drop_count,
                          COALESCE(net_drop_sec, 0.0) AS net_drop_sec
                   FROM telemetry_logs WHERE log_date = ? ORDER BY id ASC""",
                (target_date,)
            ).fetchall()

            hourly_rows = conn.execute(
                """SELECT hour_num,
                          ROUND(AVG(lux), 1) AS avg_lux,
                          SUM(light_on_count) AS total_on,
                          ROUND(AVG(cpu_pct), 1) AS avg_cpu,
                          ROUND(AVG(ram_pct), 1) AS avg_ram,
                          ROUND(AVG(temp_c), 1) AS avg_temp,
                          SUM(COALESCE(net_drop_count, 0)) AS total_net_drops,
                          ROUND(SUM(COALESCE(net_drop_sec, 0.0)), 1) AS total_net_drop_sec
                   FROM telemetry_logs WHERE log_date = ?
                   GROUP BY hour_num ORDER BY hour_num ASC""",
                (target_date,)
            ).fetchall()
            conn.close()

        hourly_map = {r["hour_num"]: dict(r) for r in hourly_rows}
        hourly_24 = []
        for h in range(24):
            if h in hourly_map:
                hourly_24.append(hourly_map[h])
            else:
                hourly_24.append({
                    "hour_num": h, "avg_lux": 0, "total_on": 0,
                    "avg_cpu": 0, "avg_ram": 0, "avg_temp": 0,
                    "total_net_drops": 0, "total_net_drop_sec": 0.0
                })

        return {
            "date": target_date,
            "hourly": hourly_24,
            "minutes": [dict(r) for r in minute_rows]
        }

    def export_telemetry_csv(self, target_date: str) -> str:
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                """SELECT log_date, minute_str, lux, light_on_count, cpu_pct, ram_pct, temp_c,
                          COALESCE(net_drop_count, 0), COALESCE(net_drop_sec, 0.0)
                   FROM telemetry_logs WHERE log_date = ? ORDER BY id ASC""",
                (target_date,)
            ).fetchall()
            conn.close()

        output = io.StringIO()
        output.write("\ufeff")
        writer = csv.writer(output)
        writer.writerow([
            "Ngay", "Phut", "Do Sang (Lux)", "So Lan Bat Den",
            "CPU (%)", "RAM (%)", "Nhiet Do Pi (C)",
            "So Lan Mat Goi/Ket Noi", "Thoi Gian Mat Goi (s)"
        ])
        for r in rows:
            writer.writerow(list(r))
        return output.getvalue()

db = SQLiteHistoryManager()