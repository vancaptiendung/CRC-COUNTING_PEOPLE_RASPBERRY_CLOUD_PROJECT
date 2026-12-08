import os
import sys
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from config import sys_logger
from state import state
from camera_service import camera_manager
from ws_client import ws_client
from routes import router


@asynccontextmanager
async def lifespan(app: FastAPI):
    camera_manager.start_workers()
    ws_client.start()
    yield
    sys_logger.info("Nhận tín hiệu dừng dịch vụ (Shutdown)...")
    state.stop_event.set()
    camera_manager.stop()


app = FastAPI(title="Edge AI People Counter", lifespan=lifespan)
app.include_router(router)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)
