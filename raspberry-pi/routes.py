import time
import asyncio
import datetime
from fastapi import APIRouter, Request, Response, HTTPException, Depends, Query
from fastapi.responses import HTMLResponse, StreamingResponse, PlainTextResponse
from pydantic import BaseModel
from config import COOKIE_NAME, SESSION_TTL, DISPLAY_W, TEMPLATE_FILE, sys_logger
from security import security, require_admin
from state import state
from tracker import counter
from camera_service import camera_manager
from database import db

router = APIRouter()


class LoginRequest(BaseModel):
    password: str


class SettingsUpdate(BaseModel):
    flip_camera: bool | None = None
    swap_direction: bool | None = None
    line_x: int | None = None
    auto_schedule: bool | None = None


class CameraPowerUpdate(BaseModel):
    turn_on: bool


class ManualCountUpdate(BaseModel):
    target: str
    delta: int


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
    camera_manager.set_power(data.turn_on, reset_on_off=(not data.turn_on), actor="ADMIN", reason=action_text)
    return {"camera_active": camera_manager.active}


@router.post("/api/settings", dependencies=[Depends(require_admin)])
async def update_settings(data: SettingsUpdate):
    changes = []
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
        cfg = dict(state.config)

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
            "archived_at": "Đang theo dõi (Chốt sổ lúc 18:00)"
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
            "history": hist
        })

    return payload


@router.get("/video_feed")
async def video_feed():
    return StreamingResponse(
        camera_manager.generate_mjpeg(),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )


@router.get("/", response_class=HTMLResponse)
async def index():
    with open(TEMPLATE_FILE, "r", encoding="utf-8") as f:
        return f.read()
