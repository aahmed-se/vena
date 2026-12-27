"""Use real TCP on ephemeral loopback ports, including the native parser and router."""

import asyncio
import json
import socket
import unittest
from contextlib import asynccontextmanager

from pydantic import BaseModel

from vena import HTTPError, Request, Response, Vena


class Item(BaseModel):
    title: str


@asynccontextmanager
async def server(app, **options):
    stop = asyncio.Event()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        task = asyncio.create_task(app.serve(listener, shutdown=stop, drain_ms=250, **options))
        try:
            yield listener.getsockname()[1]
        finally:
            stop.set()
            await asyncio.wait_for(task, timeout=3)


async def read_response(reader, *, head=False):
    async with asyncio.timeout(3):
        status = int((await reader.readline()).split()[1])
        fields = {}
        while (line := await reader.readline()) not in (b"\r\n", b""):
            name, _, value = line.decode("latin1").partition(":")
            fields[name.lower()] = value.strip()
        size = int(fields.get("content-length", 0))
        return status, fields, b"" if head else await reader.readexactly(size)


async def send(port, data):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(data)
        await writer.drain()
        return await read_response(reader, head=data.startswith(b"HEAD "))
    finally:
        writer.close()
        await writer.wait_closed()


def get(port, path):
    return send(port, f"GET {path} HTTP/1.1\r\nHost: test\r\n\r\n".encode())


class ReactorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = Vena(title="A <test>")

        @self.app.get("/items/{key}")
        def read(key: int, enabled: bool = True):
            return [key, enabled]

        @self.app.get("/items/latest")
        def latest():
            return Response.text("ok", headers={"X-Example": "yes"})

        @self.app.post("/items", status_code=201)
        async def create(item: Item) -> Item:
            await asyncio.sleep(0)
            return item

        @self.app.get("/bytes")
        def raw(req: Request):
            return Response(b"\xff\x00" + req.headers["host"].encode())

        @self.app.delete("/items/{key}", status_code=204)
        def delete(key: int):
            if key == 0:
                raise HTTPError(404, "missing")

    async def test_routing(self):
        async with server(self.app) as port:
            self.assertEqual((await get(port, "/items/23?enabled=0"))[2], b"[23,false]")
            code, headers, data = await get(port, "/items/latest")
            self.assertEqual((code, headers["x-example"], data), (200, "yes", b"ok"))
            self.assertEqual((await get(port, "/items/bad"))[0], 422)
            self.assertEqual((await get(port, "/missing"))[0], 404)
            status, headers, _ = await get(port, "/items")
            self.assertEqual(status, 405)
            self.assertIn("POST", headers["allow"])
            self.assertEqual((await get(port, "/bytes"))[2], b"\xff\x00test")

    async def test_head_and_no_content(self):
        async with server(self.app) as port:
            status, headers, _ = await send(port, b"HEAD /items/latest HTTP/1.1\r\nHost: x\r\n\r\n")
            self.assertEqual((status, headers["content-length"]), (200, "2"))
            self.assertEqual(
                (await send(port, b"DELETE /items/1 HTTP/1.1\r\nHost: x\r\n\r\n"))[0], 204
            )
            self.assertEqual(
                (await send(port, b"DELETE /items/0 HTTP/1.1\r\nHost: x\r\n\r\n"))[0], 404
            )

    async def test_docs(self):
        async with server(self.app) as port:
            self.assertEqual(json.loads((await get(port, "/openapi.json"))[2]), self.app.openapi())
            self.assertIn(b"A &lt;test&gt;", (await get(port, "/docs"))[2])
        async with server(Vena(docs=False)) as port:
            self.assertEqual((await get(port, "/docs"))[0], 404)

    async def test_keep_alive_and_chunked_request(self):
        async with server(self.app) as port:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(
                    b"POST /items HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n"
                    b'Content-Type: application/json\r\n\r\n9\r\n{"title":\r\n4\r\n"a"}\r\n0\r\n\r\n'
                )
                status, _, data = await read_response(reader)
                self.assertEqual((status, data), (201, b'{"title":"a"}'))
                writer.write(
                    b"GET /items/1 HTTP/1.1\r\nHost: x\r\n\r\n"
                    b"GET /items/2 HTTP/1.1\r\nHost: x\r\n\r\n"
                )
                self.assertEqual((await read_response(reader))[2], b"[1,true]")
                self.assertEqual((await read_response(reader))[2], b"[2,true]")
            finally:
                writer.close()
                await writer.wait_closed()

    async def test_size_limit_and_invalid_body(self):
        async with server(self.app, max_body=16) as port:
            head = b"POST /items HTTP/1.1\r\nHost: x\r\nContent-Length: "
            self.assertEqual((await send(port, head + b"50\r\n\r\n"))[0], 413)
            self.assertEqual((await send(port, head + b"1\r\n\r\n{"))[0], 422)

    async def test_overload_keeps_reactor_responsive(self):
        started = asyncio.Event()
        release = asyncio.Event()

        @self.app.get("/wait")
        async def wait():
            started.set()
            await release.wait()
            return 1

        async with server(self.app, max_concurrency=1) as port:
            first = asyncio.create_task(get(port, "/wait"))
            await asyncio.wait_for(started.wait(), 1)
            self.assertEqual((await get(port, "/wait"))[0], 503)
            self.assertEqual((await get(port, "/items/3"))[0], 200)
            release.set()
            self.assertEqual((await first)[2], b"1")

    async def test_deadline(self):
        @self.app.get("/slow")
        async def slow():
            await asyncio.sleep(10)

        async with server(self.app, async_timeout=0.03) as port:
            self.assertEqual((await get(port, "/slow"))[0], 504)

    async def test_concurrent_replies(self):
        @self.app.get("/delay/{n}")
        async def delay(n: int):
            await asyncio.sleep((n % 5) * 0.005)
            return n

        async with server(self.app) as port:
            replies = await asyncio.gather(*(get(port, f"/delay/{n}") for n in range(32)))
            self.assertEqual([json.loads(r[2]) for r in replies], list(range(32)))

    async def test_shutdown_with_pending_reply(self):
        stop = asyncio.Event()
        started = asyncio.Event()
        release = asyncio.Event()

        @self.app.get("/active")
        async def active():
            started.set()
            await release.wait()
            return 42

        with socket.create_server(("127.0.0.1", 0)) as listener:
            task = asyncio.create_task(self.app.serve(listener, shutdown=stop, drain_ms=500))
            request = asyncio.create_task(get(listener.getsockname()[1], "/active"))
            try:
                await asyncio.wait_for(started.wait(), 1)
                stop.set()
                await asyncio.sleep(0.02)
                release.set()
                self.assertEqual((await request)[2], b"42")
            finally:
                stop.set()
                release.set()
                await asyncio.wait_for(task, 2)

    async def test_no_cross_request_context(self):
        from contextvars import ContextVar

        seen = ContextVar("seen", default=0)

        @self.app.get("/context")
        def example():
            previous = seen.get()
            seen.set(previous + 1)
            return previous

        async with server(self.app) as port:
            self.assertEqual((await get(port, "/context"))[2], b"0")
            self.assertEqual((await get(port, "/context"))[2], b"0")

    async def test_blood_route_error_propagates(self):
        self.app.get("/items/{alias}/other")(lambda alias: alias)
        with (
            socket.create_server(("127.0.0.1", 0)) as listener,
            self.assertRaisesRegex(RuntimeError, "AmbiguousParam"),
        ):
            await asyncio.wait_for(self.app.serve(listener), 1)

    async def test_disconnect_does_not_redirect_reply(self):
        accepted = asyncio.Event()
        release = asyncio.Event()

        @self.app.get("/held/{n}")
        async def held(n: int):
            accepted.set()
            await release.wait()
            return n

        async with server(self.app, max_connections=2) as port:
            _, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /held/999 HTTP/1.1\r\nHost: x\r\n\r\n")
            await asyncio.wait_for(accepted.wait(), 1)
            writer.close()
            await writer.wait_closed()
            accepted.clear()
            second = asyncio.create_task(get(port, "/held/42"))
            await asyncio.wait_for(accepted.wait(), 1)
            release.set()
            self.assertEqual((await second)[2], b"42")
            self.assertEqual((await get(port, "/items/1"))[2], b"[1,true]")
