"""Verified loopback throughput. Install the bench extra and run this file."""

import argparse
import asyncio
import json
import os
import platform
import re
import signal
import socket
import statistics
import sys
import time
from importlib.metadata import version

import uvloop
from pydantic import BaseModel


class Item(BaseModel):
    id: int
    name: str


async def worker(engine: str, listener: socket.socket):
    # Inline nonblocking work on each server's request loop. FastAPI sends
    # ordinary def handlers to a thread pool, so give it async def instead.
    if engine == "vena":
        from vena import Vena

        app = Vena(docs=False)
    else:
        from fastapi import FastAPI

        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def hello():
        return {"message": "hello"}

    def read(item_id: int, name: str) -> Item:
        return Item(id=item_id, name=name)

    def create(item: Item) -> Item:
        return item

    async def hello_async():
        return {"message": "hello"}

    async def read_async(item_id: int, name: str) -> Item:
        return Item(id=item_id, name=name)

    async def create_async(item: Item) -> Item:
        return item

    @app.get("/yield")
    async def yield_once():
        await asyncio.sleep(0)
        return {"message": "hello"}

    app.get("/json")(hello if engine == "vena" else hello_async)
    app.get("/items/{item_id}")(read if engine == "vena" else read_async)
    app.post("/items")(create if engine == "vena" else create_async)
    if engine == "vena":
        stop = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stop.set)
        await app.serve(listener, shutdown=stop)
    else:
        import uvicorn

        config = uvicorn.Config(
            app,
            loop="uvloop",
            http="httptools",
            access_log=False,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
            server_header=False,
            ws="none",
        )
        await uvicorn.Server(config).serve(sockets=[listener])


HELLO = b'{"message":"hello"}'
ITEM = b'{"id":42,"name":"mint"}'
CASES = {
    "json": ("GET /json", b"", HELLO),
    "typed": ("GET /items/42?name=mint", b"", ITEM),
    "post": ("POST /items", ITEM, ITEM),
    "yield": ("GET /yield", b"", HELLO),
}
LENGTH = re.compile(rb"\r\ncontent-length: *(\d+)\r\n", re.IGNORECASE)


def request(case):
    target, body, expected = CASES[case]
    head = f"{target} HTTP/1.1\r\nHost: localhost\r\n"
    if body:
        head += f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
    return head.encode() + b"\r\n" + body, expected


async def measure(port, case, clients, duration):
    packet, expected = request(case)
    samples = []
    started = asyncio.Event()
    connections = await asyncio.gather(
        *(asyncio.open_connection("127.0.0.1", port) for _ in range(clients))
    )

    async def client(reader, writer):
        await started.wait()
        while (t := time.perf_counter()) < end:
            writer.write(packet)
            head = await reader.readuntil(b"\r\n\r\n")
            match = LENGTH.search(head)
            if not head.startswith(b"HTTP/1.1 200 ") or not match:
                raise RuntimeError(f"Unexpected response: {head!r}")
            body = await reader.readexactly(int(match[1]))
            if body != expected:
                raise RuntimeError(f"Unexpected payload: {body!r}")
            samples.append((time.perf_counter() - t) * 1000)

    tasks = [asyncio.create_task(client(*pair)) for pair in connections]
    try:
        start = time.perf_counter()
        end = start + duration
        started.set()
        async with asyncio.timeout(duration + 5):
            await asyncio.gather(*tasks)
        elapsed = time.perf_counter() - start
    finally:
        for _, writer in connections:
            writer.close()
        await asyncio.gather(*(w.wait_closed() for _, w in connections))
    samples.sort()
    return {
        "rps": round(len(samples) / elapsed),
        "p50_ms": round(statistics.median(samples), 3),
        "p95_ms": round(samples[int(0.95 * len(samples))], 3),
        "verified": len(samples),
    }


async def trial(engine, args):
    with socket.create_server(("127.0.0.1", 0), backlog=512) as listener:
        port = listener.getsockname()[1]
        fd = listener.fileno()
        process = await asyncio.create_subprocess_exec(
            sys.executable, __file__, "--worker", engine, "--fd", str(fd), pass_fds=(fd,)
        )
    try:
        await measure(port, "json", 1, 0.01)  # wait for server startup before warmup
        results = {}
        for name in CASES:
            await measure(port, name, args.clients, args.warmup)
            result = await measure(port, name, args.clients, args.seconds)
            print(engine, name, result, file=sys.stderr, flush=True)
            results[name] = result
        return results
    finally:
        if process.returncode is None:
            process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise


async def main(args):
    results = {"vena": [], "fastapi": []}
    for i in range(args.rounds):
        order = list(results)
        if i % 2:
            order.reverse()
        for engine in order:
            results[engine].append(await trial(engine, args))
    summary = {
        name: {
            engine: {
                metric: statistics.median(run[name][metric] for run in runs)
                for metric in ("rps", "p50_ms", "p95_ms")
            }
            for engine, runs in results.items()
        }
        for name in CASES
    }
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "os": platform.system(),
                "arch": platform.machine(),
                "cpu_count": os.cpu_count(),
                "versions": {
                    p: version(p) for p in ("fastapi", "uvicorn", "httptools", "uvloop", "pydantic")
                },
                "clients": args.clients,
                "seconds": args.seconds,
                "warmup": args.warmup,
                "median": summary,
                "trials": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seconds", type=float, default=2)
    parser.add_argument("--warmup", type=float, default=0.5)
    parser.add_argument("--clients", type=int, default=32)
    parser.add_argument("--worker", choices=("vena", "fastapi"), help=argparse.SUPPRESS)
    parser.add_argument("--fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        with socket.socket(fileno=args.fd) as listener:
            uvloop.run(worker(args.worker, listener))
    else:
        uvloop.run(main(args))
