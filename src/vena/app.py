import asyncio
import signal
import socket
import sys
from functools import partialmethod
from threading import current_thread, main_thread

from pydantic_core import to_json

from .http import Response
from .routing import Route
from .schema import docs_page, openapi
from .server import serve


class Vena:
    """A collection of typed routes served by Blood's native HTTP reactor."""

    def __init__(self, *, title: str = "Vena API", version: str = "0.1.0", docs: bool = True):
        self.title = title
        self.version = version
        self.docs = docs
        self._routes: list[Route] = []

    def route(self, method: str, path: str, *, status_code: int = 200):
        def register(fn):
            route = Route(method, path, fn, status_code)
            if self.docs and path in ("/openapi.json", "/docs"):
                raise ValueError("This path is reserved while docs are enabled")
            for other in self._routes:
                if other.method == route.method and other.shape == route.shape:
                    raise ValueError(f"Duplicate route {route.method} {path}")
            self._routes.append(route)
            return fn

        return register

    get = partialmethod(route, "GET")
    post = partialmethod(route, "POST")
    put = partialmethod(route, "PUT")
    patch = partialmethod(route, "PATCH")
    delete = partialmethod(route, "DELETE")
    head = partialmethod(route, "HEAD")
    options = partialmethod(route, "OPTIONS")

    def openapi(self) -> dict:
        return openapi(self.title, self.version, self._routes)

    def _compile(self):
        spec = b"".join(route.record() for route in self._routes)
        handlers = tuple(route.handler for route in self._routes)
        modes = bytes(route.mode for route in self._routes)
        if self.docs:
            schema = self.openapi()
            document = (200, to_json(schema), b"", b"")
            page = Response(docs_page(schema), media_type="text/html; charset=utf-8")._wire
            spec += b"SGET /openapi.json\nSGET /docs\n"
            handlers += (lambda *_: document, lambda *_: page)
            modes += bytes(2)
        return spec, handlers, modes

    async def serve(self, listener: socket.socket, **options):
        """Serve an existing TCP listener until cancelled or its shutdown event is set."""
        await serve(listener, *self._compile(), **options)

    def run(self, host: str = "127.0.0.1", port: int = 8000, **options):
        """Bind a TCP socket and run until Ctrl-C or SIGTERM."""

        async def main(listener):
            shutdown = asyncio.Event()
            loop = asyncio.get_running_loop()
            if current_thread() is main_thread():
                loop.add_signal_handler(signal.SIGTERM, shutdown.set)
            address, bound = listener.getsockname()[:2]
            print(f"Vena serving http://{address}:{bound}", file=sys.stderr, flush=True)
            await self.serve(listener, shutdown=shutdown, **options)

        with socket.create_server((host, port), backlog=1024) as listener:
            try:
                asyncio.run(main(listener))
            except KeyboardInterrupt:
                pass
