import os
import time
import asyncio
import datetime
from fastapi import APIRouter, Request, Response, HTTPException, Depends, Query
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse, FileResponse
from pydantic import BaseModel
from config import COOKIE_NAME, SESSION_TTL, DISPLAY_W, TEMPLATE_FILE, ARCHIVE_DIR, sys_logger
from security import security, require_admin
from state import state
from tracker import counter
from camera_service import camera_manager
from database import db
from recorder import recorder
from light_service import light_manager

router = APIRouter()


class LoginRequest(BaseModel):
    password: str


class SettingsUpdate(BaseModel):
    flip_camera: bool | None = None
    swap_direction: bool | None = None
    line_x: int | None = None
    auto_schedule: bool | None = None
    record_enabled: bool | None = None
    record_overlay: bool | None = None
    record_segment_mins: int | None = None
    light_auto_mode: bool | None = None
    light_dark_lux: float | None = None
    light_bright_lux: float | None = None
    relay_active_low: bool | None = None


class CameraPowerUpdate(BaseModel):
    turn_on: bool


class ManualCountUpdate(BaseModel):
    target: str
    delta: int


class LightPowerUpdate(BaseModel):
    turn_on: bool


@router.post("/api/login")
async def login(data: LoginRequest, request: Request, response: Response):
    client_ip = request.client.host if request.client else "unknown"
    security.check_rate_limit(client_ip)

    if security.verify_password(data.password):
        security.clear_failure(client_ip)
        response.set_cookie(
            key=COOKIE_NAME,
            value=security.create_session_token(),
            httponly=True,
            samesite="lax",
            max_age=SESSION_TTL
        )
        sys_logger.info(f"Admin đăng nhập thành công từ IP {client_ip}")
        db.log_audit("ADMIN", f"Đăng nhập quản trị thành công (IP: {client_ip})")
        return {"status": "ok"}

    security.record_failure(client_ip)
    sys_logger.warning(f"Đăng nhập quản trị thất bại từ IP {client_ip}")
    await asyncio.sleep(1.0)
    raise HTTPException(status_code=401, detail="Sai mật khẩu quản trị!")


@router.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME)
    return {"status": "ok"}


@router.post("/api/camera_power", dependencies=[Depends(require_admin)])
async def toggle_camera_power(data: CameraPowerUpdate):
    camera_manager.manual_override_period = camera_manager.is_sleep_hours()
    action_text = "BẬT camera thủ công" if data.turn_on else "TẮT camera thủ công"
    camera_manager.set_power(data.turn_on, reset_on_off=False, actor="ADMIN", reason=action_text)
    return {"camera_active": camera_manager.active}


@router.post("/api/settings", dependencies=[Depends(require_admin)])
async def update_settings(data: SettingsUpdate):
    changes = []
    stop_rec_now = False
    new_relay_polarity = None

    with state.settings_lock:
        if data.flip_camera is not None and data.flip_camera != state.config["flip_camera"]:
            state.config["flip_camera"] = data.flip_camera
            counter.clear_tracks()
            changes.append(f"Xoay 180° -> {'BẬT' if data.flip_camera else 'TẮT'}")
        if data.swap_direction is not None and data.swap_direction != state.config["swap_direction"]:
            state.config["swap_direction"] = data.swap_direction
            counter.clear_tracks()
            changes.append("Đảo hướng Trong/Ngoài")
        if data.line_x is not None:
            new_x = max(40, min(DISPLAY_W - 40, data.line_x))
            if new_x != state.config["line_x"]:
                state.config["line_x"] = new_x
                changes.append(f"Vạch X -> {new_x}px")
        if data.auto_schedule is not None and data.auto_schedule != state.config["auto_schedule"]:
            state.config["auto_schedule"] = data.auto_schedule
            camera_manager.manual_override_period = None
            changes.append(f"Lịch nghỉ 18h-6h -> {'BẬT' if data.auto_schedule else 'TẮT'}")
        if data.record_enabled is not None and data.record_enabled != state.config["record_enabled"]:
            state.config["record_enabled"] = data.record_enabled
            if not data.record_enabled:
                stop_rec_now = True
            changes.append(f"Ghi hình ngầm -> {'BẬT' if data.record_enabled else 'TẮT'}")
        if data.record_overlay is not None and data.record_overlay != state.config["record_overlay"]:
            state.config["record_overlay"] = data.record_overlay
            changes.append(f"Ghi kèm khung AI -> {'BẬT' if data.record_overlay else 'TẮT (Video sạch)'}")
        if data.record_segment_mins is not None:
            mins = max(1, min(120, int(data.record_segment_mins)))
            if mins != state.config["record_segment_mins"]:
                state.config["record_segment_mins"] = mins
                changes.append(f"Chu kỳ lưu video -> {mins} phút")

        # Cấu hình Đèn trợ sáng BH1750 & Relay
        if data.light_auto_mode is not None:
            state.config["light_auto_mode"] = data.light_auto_mode
            if data.light_auto_mode:
                light_manager.manual_override = False
            changes.append(f"Đèn tự động -> {'BẬT' if data.light_auto_mode else 'TẮT'}")
        if data.light_dark_lux is not None:
            dark_val = max(0.0, min(500.0, float(data.light_dark_lux)))
            state.config["light_dark_lux"] = dark_val
            if state.config["light_bright_lux"] <= dark_val:
                state.config["light_bright_lux"] = dark_val + 5.0
            changes.append(f"Ngưỡng BẬT đèn -> < {dark_val} lx")
        if data.light_bright_lux is not None:
            bright_val = max(state.config["light_dark_lux"] + 5.0, min(600.0, float(data.light_bright_lux)))
            state.config["light_bright_lux"] = bright_val
            changes.append(f"Ngưỡng TẮT đèn -> > {bright_val} lx")
        if data.relay_active_low is not None and data.relay_active_low != state.config["relay_active_low"]:
            state.config["relay_active_low"] = data.relay_active_low
            new_relay_polarity = data.relay_active_low
            changes.append(f"Chiều kích Relay -> {'Active-LOW' if data.relay_active_low else 'Active-HIGH'}")

        cfg = dict(state.config)

    if new_relay_polarity is not None:
        light_manager.set_relay_polarity(new_relay_polarity)

    if stop_rec_now:
        recorder.stop_recording()

    if changes:
        state.persist(counter.get_counts())
        db.log_audit("ADMIN", "Chỉnh cấu hình: " + ", ".join(changes))
    return cfg


@router.post("/api/manual_count", dependencies=[Depends(require_admin)])
async def manual_count(data: ManualCountUpdate):
    if data.target in ("in", "out"):
        counter.adjust_manual(data.target, data.delta)
    c_in, c_out, c_room = counter.get_counts()
    return {"in": c_in, "out": c_out, "room": c_room}


@router.post("/api/reset_counts", dependencies=[Depends(require_admin)])
async def reset_counts():
    counter.reset_counts(actor="ADMIN", reason="Nhấn Reset thủ công toàn bộ số đếm về 0")
    camera_manager.clear_boxes()
    return {"status": "ok"}


@router.get("/api/history")
async def get_history(request: Request, date: str = Query(default="")):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    target_date = date.strip() or today_str
    result = db.query_day(target_date)

    if result["summary"] is None and target_date == today_str:
        c_in, c_out, c_room = counter.get_counts()
        result["summary"] = {
            "log_date": today_str,
            "total_in": c_in,
            "total_out": c_out,
            "remaining_room": c_room,
            "disconnect_count": db.count_disconnects(today_str),
            "archived_at": "Đang theo dõi (Chốt sổ & ZIP lúc 00:00)"
        }

    return {"date": target_date, **result}


@router.get("/api/system_log")
async def get_system_log(request: Request, lines: int = Query(default=80, le=300)):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"lines": db.tail_system_log(lines)}


@router.get("/api/history/export")
async def export_traffic_csv(request: Request, date: str = Query(default="")):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")

    target_date = date.strip() or datetime.datetime.now().strftime("%Y-%m-%d")
    csv_content = db.export_csv(target_date)
    filename = f"lab_traffic_{target_date}.csv"

    return PlainTextResponse(
        content=csv_content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@router.get("/api/archives")
async def get_archives(request: Request):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return {"archives": recorder.list_archives()}


@router.get("/api/archives/download/{filename}")
async def download_archive(filename: str, request: Request):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    safe_name = os.path.basename(filename)
    fpath = os.path.join(ARCHIVE_DIR, safe_name)
    if not safe_name.endswith(".zip") or not os.path.exists(fpath):
        raise HTTPException(status_code=404, detail="Không tìm thấy file")
    return FileResponse(fpath, media_type="application/zip", filename=safe_name)


@router.get("/api/dashboard_data")
async def get_dashboard_data(request: Request):
    admin = security.is_admin(request)
    c_in, c_out, c_room = counter.get_counts()
    cfg = state.get_config()

    payload = {
        "is_admin": admin,
        "in": c_in,
        "out": c_out,
        "room": c_room,
        "camera_active": camera_manager.active,
        "server_time": time.strftime("%H:%M:%S"),
        "swap_direction": cfg["swap_direction"]
    }

    if admin:
        with state.stats_lock:
            hist = list(state.stats_history)
            e2e = state.latest_e2e_ms
            fps = hist[-1]["fps"] if hist else 0
        payload.update({
            "fps": fps,
            "e2e_ms": e2e,
            "ws_connected": state.ws_connected,
            "config": cfg,
            "history": hist,
            "light": light_manager.get_status()
        })

    return payload


@router.get("/video_feed")
async def video_feed():
    return StreamingResponse(
        camera_manager.generate_mjpeg(),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )


@router.post("/api/light_power", dependencies=[Depends(require_admin)])
async def toggle_light_power(data: LightPowerUpdate):
    light_manager.manual_override = True
    ok, msg = light_manager.set_light(
        data.turn_on,
        actor="ADMIN",
        reason="Admin bật đèn thủ công" if data.turn_on else "Admin tắt đèn thủ công"
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg, "light": light_manager.get_status()}


@router.get("/api/telemetry")
async def get_telemetry(request: Request, date: str = Query(default="")):
    if not security.is_admin(request):
        raise HTTPException(status_code=401, detail="Unauthorized")
    target_date = date.strip() or datetime.datetime.now().strftime("%Y-%m-%d")
    return db.query_telemetry(target_date)


@router.get("/", response_class=HTMLResponse)
async def index():
    with open(TEMPLATE_FILE, "r", encoding="utf-8") as f:
        return f.read()