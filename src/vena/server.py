"""One Python event loop and one native reactor thread per listener."""

import asyncio
import errno
import math
import socket
from contextlib import closing

from . import _native

_TIMEOUT = (504, b'{"detail":"Handler timed out"}', b"", b"")
_CANCELLED = (503, b'{"detail":"Handler cancelled"}', b"", b"")


async def serve(
    listener: socket.socket,
    spec: bytes,
    handlers: tuple,
    modes: bytes,
    *,
    shutdown: asyncio.Event | None = None,
    max_connections: int = 1024,
    max_body: int = 1 << 20,
    max_concurrency: int = 256,
    async_timeout: float = 30,
    drain_ms: int = 3000,
):
    for value, low, high, name in (
        (max_connections, 1, 65536, "max_connections"),
        (max_body, 0, 1 << 30, "max_body"),
        (max_concurrency, 1, 65536, "max_concurrency"),
        (drain_ms, 0, 3600000, "drain_ms"),
    ):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name} must be an integer in [{low}, {high}]")
    if not math.isfinite(async_timeout) or async_timeout <= 0:
        raise ValueError("async_timeout must be positive and finite")
    if (
        listener.family not in (socket.AF_INET, socket.AF_INET6)
        or listener.type != socket.SOCK_STREAM
    ):
        raise ValueError("Expected a listening TCP socket")
    try:
        if not listener.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN):
            raise ValueError("Expected a listening TCP socket")
    except OSError as exc:
        # Some Darwin kernels define SO_ACCEPTCONN but do not implement the query.
        if exc.errno != errno.ENOPROTOOPT:
            raise

    loop = asyncio.get_running_loop()
    jobs = set()
    done = []
    stopping = False
    listener.setblocking(False)
    read, write = socket.socketpair()
    with closing(read), closing(write):
        read.setblocking(False)
        write.setblocking(False)

        async def finish(key, coro):
            try:
                async with asyncio.timeout(async_timeout):
                    reply = await coro
            except TimeoutError:
                reply = _TIMEOUT
            except asyncio.CancelledError:
                reply = _CANCELLED
            if not stopping:
                done.append((key, reply))
                # A full socket is already readable, and one wake drains the list.
                try:
                    write.send(b".")
                except BlockingIOError:
                    pass

        def start(key, coro):
            if stopping:
                coro.close()
                return
            task = loop.create_task(finish(key, coro))
            jobs.add(task)
            task.add_done_callback(jobs.discard)

        def submit(key, coro):
            loop.call_soon_threadsafe(start, key, coro)

        native = loop.create_task(
            asyncio.to_thread(
                _native.run,
                listener.fileno(),
                read.fileno(),
                spec,
                handlers,
                modes,
                submit,
                done,
                max_connections,
                max_body,
                max_concurrency,
                drain_ms,
            )
        )
        watch = loop.create_task(shutdown.wait()) if shutdown else None
        try:
            if watch:
                await asyncio.wait((native, watch), return_when=asyncio.FIRST_COMPLETED)
            else:
                await asyncio.shield(native)
        finally:
            if watch:
                watch.cancel()
            try:
                if not native.done():
                    await loop.sock_sendall(write, b"s")
                # Keep the sockets and callback targets alive through Blood's drain.
                await asyncio.shield(native)
            finally:
                stopping = True
                for task in jobs:
                    task.cancel()
                if jobs:
                    await asyncio.gather(*jobs, return_exceptions=True)
