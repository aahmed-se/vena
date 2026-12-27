# HTTP benchmark

These are local microbenchmarks of Vena 0.1.0 and FastAPI 0.168.5. The test
measures the complete request path over loopback, including the servers,
validation, serialization and the load generator. The figures cannot isolate
the impact of the reactor alone.

| Workload | Vena req/s | FastAPI req/s | Vena p95 | FastAPI p95 | Throughput ratio |
| --- | ---: | ---: | ---: | ---: | ---: |
| GET returning small JSON | 104,938 | 24,341 | 0.497 ms | 1.771 ms | 4.31× |
| GET with typed path, query and result | 81,517 | 19,404 | 0.698 ms | 2.102 ms | 4.20× |
| POST with a validated JSON model | 85,721 | 18,988 | 0.668 ms | 2.132 ms | 4.51× |
| Async GET with one event loop yield | 67,197 | 24,140 | 0.733 ms | 1.544 ms | 2.78× |

## Method

- Apple Silicon, macOS 27.2.1, 12 logical CPUs, CPython 3.15.3 and Pydantic
  2.14.4. Vena used a release build of Blood 0.0.24.
- One server process at a time, one separate load process on the same machine.
  Both servers used uvloop 0.24.0 for asyncio. FastAPI used Uvicorn 0.58.0 and
  httptools 0.9.0 with proxy headers, access logs and the server header disabled.
  Vena used its own Blood reactor thread for HTTP alongside the asyncio loop.
- For non-waiting handlers Vena used inline `def` and FastAPI used `async def`
  to keep both on their request loops and avoid FastAPI's thread-pool hop.
  The last workload used identical `async def` code and `await asyncio.sleep(0)`.
  Each JSON object was created per request.
- Each round used 32 persistent HTTP/1.1 connections with one outstanding
  request per connection. Each workload warmed up for 0.5 seconds and ran for
  2 seconds. Server order alternated across three rounds. Each column shows
  the median of that metric across rounds. The client checked status and
  exact body bytes on every reply, including 2,590,918 measured responses.
- These are short closed-loop measurements. The results depend on machine load,
  client capacity, worker counts and payloads. They do not predict performance
  with database calls, remote I/O, TLS, large bodies or production traffic.

## Reproduce

Install the benchmark extra and run from the repository root. The script emits
JSON on stdout and progress on stderr. Use the versions in the saved results
for a like-for-like comparison.

```sh
python -m pip install -e '.[bench]'
python benchmarks/compare.py --clients 32 --rounds 3 --warmup 0.5 --seconds 2 > local.json
```

[All measurements](results.json) · [Runner and handlers](compare.py)
