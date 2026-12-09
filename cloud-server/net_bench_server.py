import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect

app = FastAPI()

@app.websocket("/bench")
async def bench_endpoint(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            # Nhận gói tin nhị phân giả lập frame ảnh từ Pi
            data = await websocket.receive_bytes()
            # Phản hồi lại ngay lập tức (16 bytes giả lập JSON tọa độ)
            await websocket.send_bytes(b'{"objects": []}')
    except WebSocketDisconnect:
        pass

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8001, log_level="warning")