import json
import time
import asyncio
import threading
import websockets
from config import WS_URL, WS_TOKEN, DISPLAY_W, DISPLAY_H, SEND_W, SEND_H, MAX_IN_FLIGHT, sys_logger
from state import state
from tracker import counter
from camera_service import camera_manager


class CloudWSClient:
    def __init__(self):
        self.scale_x = DISPLAY_W / SEND_W
        self.scale_y = DISPLAY_H / SEND_H

    def start(self) -> None:
        threading.Thread(target=self._run_loop, daemon=True).start()

    def _run_loop(self) -> None:
        asyncio.run(self._ws_loop())

    async def _ws_loop(self) -> None:
        disconnect_logged = False

        while not state.stop_event.is_set():
            try:
                async with websockets.connect(
                    WS_URL,
                    additional_headers={"Authorization": f"Bearer {WS_TOKEN}"},
                    ping_interval=10,
                    ping_timeout=10,
                    max_size=2**20,
                    compression=None
                ) as ws:
                    state.ws_connected = True
                    if disconnect_logged:
                        sys_logger.info("Đã khôi phục kết nối WebSocket tới Cloud AI.")
                        disconnect_logged = False
                    else:
                        sys_logger.info("Kết nối WebSocket tới Cloud AI thành công.")

                    in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)
                    await asyncio.gather(
                        self._send_loop(ws, in_flight),
                        self._recv_loop(ws, in_flight)
                    )

            except Exception as e:
                state.ws_connected = False
                if not state.stop_event.is_set():
                    if not disconnect_logged:
                        sys_logger.error(f"Mất kết nối Cloud AI — không gửi được ảnh ({type(e).__name__}: {e})")
                        disconnect_logged = True
                    state.record_loss(1)
                    await asyncio.sleep(1.5)
            finally:
                state.ws_connected = False

    async def _send_loop(self, ws, in_flight: asyncio.Semaphore) -> None:
        loop = asyncio.get_running_loop()
        while not state.stop_event.is_set():
            await in_flight.acquire()
            packet = await loop.run_in_executor(None, camera_manager.upload_queue.get)
            if packet is None or state.stop_event.is_set():
                break
            await ws.send(packet)

    async def _recv_loop(self, ws, in_flight: asyncio.Semaphore) -> None:
        while not state.stop_event.is_set():
            msg = await ws.recv()
            in_flight.release()
            if not camera_manager.active:
                continue

            data = json.loads(msg)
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
