# Vena

Vena is a Python 3.15+ API framework built around [Blood](https://blood-lang.org/)'s
HTTP/1.1 reactor. Write annotated Python functions. Blood matches the route,
handles the socket and sends the reply. Python uses Pydantic v2 to validate inputs,
serialize results and generate OpenAPI 3.1.

This is an experimental first release for local development. It has its own HTTP
server and runs without ASGI or Uvicorn.

## Vena vs FastAPI

<a href="https://raw.githubusercontent.com/aahmed-se/vena/main/benchmarks/vena-vs-fastapi.mp4">
  <picture>
    <source media="(prefers-reduced-motion: reduce)" srcset="benchmarks/cover.jpg">
    <img src="benchmarks/preview.webp" alt="Vena vs FastAPI. Throughput and p95 latency across four HTTP workloads. Click to download the video with sound." width="960">
  </picture>
</a>

[Download the 30-second video with sound (1080p MP4)](https://raw.githubusercontent.com/aahmed-se/vena/main/benchmarks/vena-vs-fastapi.mp4) · [Method and results](benchmarks/README.md) · [Raw measurements](benchmarks/results.json)

In four HTTP/1.1 loopback tests on Apple Silicon, Vena handled **2.78× to 4.51×**
as many requests per second as FastAPI with Uvicorn and httptools. Both used
CPython 3.15.3 and uvloop. The video shows medians from three rounds with 32
keep-alive clients. These short tests measure the full server stacks on one
machine. Applications that wait on databases or external services may perform
differently.

## Run the example

Install [Blood 0.0.24](https://github.com/anomalyco/blood/releases/tag/v0.0.24),
a C compiler and [uv](https://docs.astral.sh/uv/). Then run the example from
a fresh checkout. The first run compiles the native extension.

```sh
git clone https://github.com/aahmed-se/vena.git
cd vena
uv run --python 3.15 vena examples.todo:app
```

Prefer pip? See [Build from source](#build-from-source) below.

Open [the API reference](http://127.0.0.1:8000/docs) or try creating a task in
another terminal. The example stores tasks in memory until the process exits.

```sh
curl -i http://127.0.0.1:8000/tasks -H 'Content-Type: application/json' \
  -d '{"title":"Try Vena"}'
curl 'http://127.0.0.1:8000/tasks?done=false'
curl http://127.0.0.1:8000/tasks/1
```

## Build from source

Use CPython 3.15 or newer, its development headers, a C compiler, and
[Blood 0.0.24](https://github.com/anomalyco/blood/releases/tag/v0.0.24)
on PATH. The project pins that toolchain and five transitive or direct Blood
packages. The first build fetches any missing packages. The wheel includes the
native extension so it can run without a Blood installation.

```sh
python3.15 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
vena examples.todo:app --port 8000
```

Reinstall after editing Blood or C. An editable installation picks up Python
edits on server restart. The native bridge uses POSIX sockets and CPython's C
API. Testing so far covers macOS arm64 with CPython 3.15.3. Linux and later
CPython releases still need verification. Windows is unsupported.

## Write an API

Save as `main.py` and run `vena main:app`. Calling `app.run()` from a Python
entry point also works.

```python
import asyncio

from pydantic import BaseModel, Field
from vena import Vena

app = Vena(title="Inventory", version="1.0.0")


class Item(BaseModel):
    name: str
    count: int = Field(ge=0)


@app.get("/items/{item_id}")
def get_item(item_id: int, detailed: bool = False):
    return {"id": item_id, "detailed": detailed}


@app.post("/items", status_code=201)
def add_item(item: Item) -> Item:
    return item


@app.get("/wait")
async def wait():
    await asyncio.sleep(0.01)
    return {"ready": True}
```

- Use `get`, `post`, `put`, `patch`, `delete`, `head` or `options`. GET routes
  also respond to HEAD. Use one capture per path segment. Blood requires the
  same capture name where routes share a parameter position.
- A matching parameter name takes its value from the path. Other scalar
  parameters come from the query string. Annotate repeated query parameters
  with `list[T]`. A scalar receives the last value. Defaults make parameters
  optional.
- A Pydantic model or dataclass reads the JSON body. Use
  `numbers: list[int] = Body()` for an explicit JSON body of another type.
  Only one body parameter is supported. Import `Body` from `vena`.
- Annotate a parameter with `vena.Request` to read the method, decoded path,
  query lists, lowercase headers, body bytes or `request.json()`. The header
  mapping retains the last occurrence of each name.
- A return annotation validates and serializes JSON output. An explicit
  `vena.Response` takes precedence. Use `Response.text("hi")`,
  `Response.json(data, headers={"X-Trace": "..."})` or
  `Response(data, media_type="image/png")` for custom replies.
- Raise `vena.HTTPError(404, "No such item")` for a client-facing error.
  Validation errors return 422 and include field locations. Unexpected handler
  exceptions are logged and return a generic 500.
- The built-in reference at `/docs` renders locally without third-party scripts.
  Download the schema at `/openapi.json` or call `app.openapi()`. Pass
  `docs=False` to disable both endpoints.

## Execution and limits

The [reactor](native/reactor.blood) compiles a Blood router at startup and runs
`http.Reactor.wait` and `dispatch_exchange_sockets` on one native thread.
The [CPython bridge](native/bridge.c) releases the GIL during the wait. It uses
the route index to call a precompiled Python adapter in the same process.
Routes with zero parameters skip request materialization.

**Keep synchronous handlers short.** They execute inline on the reactor thread.
A blocking call there stalls every socket on that listener. Async routes use
Blood's worker lane to schedule coroutines on the Python event loop. An async
handler can use `await asyncio.to_thread(...)` for blocking I/O. The event loop
signals completions over a socket pair. The payload stays in memory, and a
connection slot and generation identify the destination. Protect mutable
state shared by sync and async handlers.

Both `app.run(...)` and `await app.serve(listener, ...)` accept these limits.

| Option | Default | Effect |
| --- | ---: | --- |
| `max_connections` | 1,024 | Pause accepts when all slots are occupied |
| `max_body` | 1,048,576 bytes | Return 413 for larger request bodies |
| `max_concurrency` | 256 | Return 503 when all async slots are busy |
| `async_timeout` | 30 seconds | Cancel a timed-out coroutine and return 504 |
| `drain_ms` | 3,000 ms | Allow outstanding requests to finish on shutdown |

`app.serve` takes a listening TCP socket, puts it into nonblocking mode and
leaves ownership with the caller. Pass `shutdown=asyncio.Event()` and set
that event to stop. The CLI listens on 127.0.0.1 by default and drains on
Ctrl-C or SIGTERM. Async cancellation is cooperative. Disconnecting a client
does not automatically cancel work already in progress. Blood's worker lane
limits an async reply to 16 MiB including framing.

Vena buffers bodies and serves cleartext HTTP/1.1. TLS, HTTP/2, WebSockets,
streaming, dependency injection, ASGI middleware and process management are
outside this release. The Blood toolchain is early pre-alpha. Keep this build
off public networks.

## Test and benchmark

From the activated development environment, run the following commands.

```sh
(cd native && blood check && blood lint && blood test)
python -m unittest discover -s tests -v
python -m pip install -e '.[bench]'
python benchmarks/compare.py
```

The benchmark runs Vena and FastAPI in separate server processes, one at a
time, with the same load generator. [Results and method](benchmarks/README.md)
include request rates, latency and the limitations of the comparison.
The native dependency's license and notices are under [licenses/blood](licenses/blood).
