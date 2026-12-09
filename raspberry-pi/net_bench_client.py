import sys
import time
import asyncio
import statistics
import websockets

PAYLOAD_SIZE_KB = 10   # Giả lập 1 ảnh JPEG 320x240 quality 55 (~10 KB)
TOTAL_PACKETS = 200    # Số gói gửi thử nghiệm
MAX_IN_FLIGHT = 2      # Giống hằng số MAX_IN_FLIGHT trong config.py

async def run_benchmark(ws_url: str):
    dummy_frame = b"\x00" * (PAYLOAD_SIZE_KB * 1024)
    print(f"Đang kết nối tới: {ws_url} ...")

    async with websockets.connect(ws_url, max_size=2**20, compression=None) as ws:
        # 1. Đo độ trễ khứ hồi (RTT) từng gói tuần tự
        rtts = []
        for _ in range(50):
            t0 = time.perf_counter()
            await ws.send(dummy_frame)
            await ws.recv()
            rtts.append((time.perf_counter() - t0) * 1000)

        avg_rtt = statistics.mean(rtts)
        min_rtt = min(rtts)
        max_rtt = max(rtts)
        p95_rtt = sorted(rtts)[int(len(rtts) * 0.95)]

        # 2. Đo băng thông tối đa theo cơ chế Pipelining (MAX_IN_FLIGHT = 2)
        sem = asyncio.Semaphore(MAX_IN_FLIGHT)
        t_start = time.perf_counter()

        async def sender():
            for _ in range(TOTAL_PACKETS):
                await sem.acquire()
                await ws.send(dummy_frame)

        async def receiver():
            for _ in range(TOTAL_PACKETS):
                await ws.recv()
                sem.release()

        await asyncio.gather(sender(), receiver())
        elapsed = time.perf_counter() - t_start
        fps = TOTAL_PACKETS / elapsed
        mbps = (TOTAL_PACKETS * PAYLOAD_SIZE_KB * 8) / (elapsed * 1000)

        print("\n================ KẾT QUẢ ĐO TỐC ĐỘ ================")
        print(f"Đích kiểm tra   : {ws_url}")
        print(f"Kích thước gói  : {PAYLOAD_SIZE_KB} KB (giả lập 320x240)")
        print(f"Độ trễ RTT TB   : {avg_rtt:.1f} ms (Min: {min_rtt:.1f} | P95: {p95_rtt:.1f} | Max: {max_rtt:.1f})")
        print(f"Tốc độ tối đa   : {fps:.1f} FPS (~{mbps:.2f} Mbps)")
        print("===================================================\n")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Cách dùng: python3 net_bench_client.py <WS_URL>")
        print("Ví dụ   : python3 net_bench_client.py ws://100.x.x.x:8001/bench")
        sys.exit(1)
    asyncio.run(run_benchmark(sys.argv[1]))