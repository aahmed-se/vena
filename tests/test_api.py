import json
import unittest
from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, Field

from vena import Body, HTTPError, Request, Response, Vena


class Item(BaseModel):
    title: str
    qty: int = Field(gt=0)


@dataclass
class Pair:
    x: int
    y: int


def invoke(fn, captures=(), query=b"", headers=b"", body=b""):
    return fn(captures, query, headers, body, b"POST", b"/test")


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.app = Vena()

    def test_function_preserved_and_path_order(self):
        @self.app.get("/org/{name}/{part}")
        def example(part: int, name: str, flag: bool = True):
            return name, part, flag

        self.assertEqual(example(5, "a"), ("a", 5, True))
        reply = invoke(self.app._compile()[1][0], (b"caf%C3%A9", b"42"), b"flag=false")
        self.assertEqual(json.loads(reply[1]), ["café", 42, False])

    def test_query_types(self):
        @self.app.get("/")
        def tags(tags: list[str], n: Annotated[int, Field(gt=1)] = 2):
            return [tags, n]

        fn = self.app._compile()[1][0]
        self.assertEqual(json.loads(invoke(fn, query=b"tags=a+b&tags=c")[1]), [["a b", "c"], 2])
        self.assertEqual(invoke(fn, query=b"tags=a&n=1")[0], 422)
        self.assertEqual(invoke(fn, query=b"tags=%FF")[0], 400)

    def test_request_and_response(self):
        @self.app.post("/test")
        def echo(req: Request) -> Response:
            self.assertEqual(req.method, "POST")
            self.assertEqual(req.path, "/test")
            self.assertEqual(req.query, {"q": [""]})
            self.assertEqual(req.json(), {"a": 1})
            return Response.text(req.headers["x-name"], headers={"X-Trace": "abc"})

        wire = invoke(self.app._compile()[1][0], (), b"q=", b"X-Name: user\r\n", b'{"a":1}')
        self.assertEqual(wire, (200, b"user", b"text/plain; charset=utf-8", b"X-Trace: abc\r\n"))

    def test_model_and_error_location(self):
        @self.app.post("/items/{key}", status_code=201)
        def create(key: int, item: Item) -> Item:
            return item

        fn = self.app._compile()[1][0]
        valid = b'{"title":"abc","qty":4}'
        self.assertEqual(invoke(fn, (b"2",), body=valid)[:2], (201, valid))
        self.assertEqual(
            invoke(fn, (b"2",), headers=b"Content-Type: text/plain", body=valid)[0], 415
        )
        bad = invoke(fn, (b"xyz",), body=b'{"title":"secret","qty":0}')
        self.assertEqual(bad[0], 422)
        self.assertNotIn(b"secret", bad[1])
        self.assertEqual(
            [e["loc"] for e in json.loads(bad[1])["detail"]],
            [["path", "key"], ["body", "item", "qty"]],
        )

    def test_explicit_body_and_dataclass(self):
        @self.app.post("/numbers")
        def total(nums: list[int] = Body()):
            return sum(nums)

        @self.app.post("/pair")
        def product(p: Pair):
            return p.x * p.y

        a, b = self.app._compile()[1][:2]
        self.assertEqual(invoke(a, body=b"[2,3]")[1], b"5")
        self.assertEqual(invoke(b, body=b'{"x":2,"y":4}')[1], b"8")

    def test_schema(self):
        @self.app.put("/a/{id}")
        def save(id: int, item: Item, flag: bool = False) -> Item:
            return item

        doc = self.app.openapi()
        op = doc["paths"]["/a/{id}"]["put"]
        self.assertEqual(op["parameters"][0]["in"], "path")
        self.assertFalse(op["parameters"][1]["schema"]["default"])
        self.assertIn("Item", doc["components"]["schemas"])
        self.assertEqual(
            op["requestBody"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/Item",
        )
        self.assertIn("200", op["responses"])

    def test_errors(self):
        @self.app.get("/teapot")
        def teapot():
            raise HTTPError(418, "tea")

        @self.app.get("/bug")
        def bug() -> int:
            return "private value"

        a, b = self.app._compile()[1][:2]
        self.assertEqual(invoke(a)[0], 418)
        with self.assertLogs("vena", "ERROR"):
            out = invoke(b)
        self.assertEqual(out[0], 500)
        self.assertNotIn(b"private", out[1])

    def test_registration_failures(self):
        self.app.get("/a/{id}")(lambda id: id)
        for path in ("/a/{other}", "noslash", "/q?y", "/x\n", "/{x}/{x}", "/docs"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.app.get(path)(lambda other: other)
        with self.assertRaises(ValueError):
            self.app.get("/bad/{x}")(lambda: 0)
        with self.assertRaises(ValueError):
            self.app.post("/bad")(lambda a=Body(), b=Body(): 0)

    def test_response_framing(self):
        for key, value in (
            ("x", "a\r\nb"),
            ("X\n", "hi"),
            ("Content-Length", "5"),
            ("transfer-encoding", "chunked"),
            ("Connection", "close"),
        ):
            with self.assertRaises(ValueError):
                Response("ok", headers={key: value})
        with self.assertRaises(ValueError):
            Response("body", status_code=204)
        with self.assertRaises(ValueError):
            Response("ok", media_type="text/plain\r\nX: injected")
