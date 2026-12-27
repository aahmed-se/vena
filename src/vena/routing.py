"""Resolve annotations once, while each route is registered."""

import inspect
import logging
import re
import types
from contextvars import copy_context
from dataclasses import dataclass, is_dataclass
from functools import partial
from typing import Annotated, Any, Union, get_args, get_origin, get_type_hints

from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import to_json

from .http import (
    Body,
    HTTPError,
    Request,
    Response,
    Wire,
    decode_path,
    parse_headers,
    parse_query,
    validate_status,
)

_LOG = logging.getLogger("vena")
_EMPTY = inspect.Signature.empty
_SERVER_ERROR: Wire = (500, b'{"detail":"Internal Server Error"}', b"", b"")
_CAPTURE = re.compile(r"{([A-Za-z_][A-Za-z0-9_]*)}")
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def error_reply(exc: Exception) -> Wire:
    if isinstance(exc, HTTPError):
        return exc.status_code, to_json({"detail": exc.detail}), b"", b""
    _LOG.exception("Unhandled exception in API handler")
    return _SERVER_ERROR


def _base(annotation):
    if get_origin(annotation) is Annotated:
        return _base(get_args(annotation)[0])
    if get_origin(annotation) in (Union, types.UnionType):
        real = [a for a in get_args(annotation) if a is not type(None)]
        if len(real) == 1:
            return _base(real[0])
    return annotation


def _is_model(annotation):
    base = _base(annotation)
    return is_dataclass(base) or (inspect.isclass(base) and issubclass(base, BaseModel))


@dataclass(slots=True)
class Param:
    name: str
    source: str
    adapter: TypeAdapter
    default: Any
    index: int = -1
    many: bool = False

    @property
    def required(self):
        return self.default is _EMPTY


def _validation(errors: list[dict]) -> Wire:
    return 422, to_json({"detail": errors}), b"", b""


def _bind(params, inject, captures, query, headers, body, method, path):
    values = {}
    errors = []
    fields = parse_query(query) if query else {}
    parsed_headers = parse_headers(headers) if inject or body else {}
    if inject:
        values[inject] = Request(method.decode(), decode_path(path), fields, parsed_headers, body)
    for p in params:
        try:
            if p.source == "path":
                value = p.adapter.validate_python(decode_path(captures[p.index]))
            elif p.source == "query" and p.name in fields:
                raw = fields[p.name]
                value = p.adapter.validate_python(raw if p.many else raw[-1])
            elif p.source == "body" and body:
                content_type = parsed_headers.get("content-type", "")
                mime = content_type.partition(";")[0].strip().lower()
                if mime and mime != "application/json" and not mime.endswith("+json"):
                    raise HTTPError(415, "Expected application/json")
                value = p.adapter.validate_json(body)
            elif not p.required:
                value = p.default
            else:
                errors.append(
                    {"loc": [p.source, p.name], "type": "missing", "msg": "Field required"}
                )
                continue
        except ValidationError as exc:
            for err in exc.errors(include_url=False, include_context=False, include_input=False):
                err["loc"] = [p.source, p.name, *err["loc"]]
                errors.append(err)
        else:
            values[p.name] = value
    return values, errors


def _encode(code, output, value) -> Wire:
    if isinstance(value, Response):
        return value._wire
    if code in (204, 205, 304):
        return code, b"", b"", b""
    if output is None:
        return code, to_json(value), b"", b""
    checked = output.validate_python(value)
    return code, output.dump_json(checked, by_alias=True), b"", b""


def _compile(fn, params, inject, encode, is_async):
    bind = partial(_bind, params, inject) if params or inject else None

    def sync(*args):
        try:
            if bind is None:
                return encode(fn())
            values, errors = bind(*args)
            return _validation(errors) if errors else encode(fn(**values))
        except Exception as exc:  # noqa: BLE001 - isolate application failures
            return error_reply(exc)

    async def asynchronous(*args):
        try:
            if bind is None:
                return encode(await fn())
            values, errors = bind(*args)
            return _validation(errors) if errors else encode(await fn(**values))
        except Exception as exc:  # noqa: BLE001 - isolate application failures
            return error_reply(exc)

    def isolated(*args):
        # Avoid sharing values set by an inline handler with the next request.
        return copy_context().run(sync, *args)

    return asynchronous if is_async else isolated


class Route:
    def __init__(self, method, path, fn, status_code):
        self.method = method.upper()
        self.path = path
        self.code = validate_status(status_code)
        self.summary = (inspect.getdoc(fn) or fn.__name__.replace("_", " ")).splitlines()[0]
        if self.method not in _METHODS:
            raise ValueError(f"Unsupported method {method!r}")
        if not path.startswith("/") or not path.isascii() or not path.isprintable():
            raise ValueError("A route must be an ASCII path starting with /")
        if any(c in path for c in " ?#*") or ".." in path.split("/"):
            raise ValueError(f"Invalid route {path!r}")
        names = _CAPTURE.findall(path)
        if len(set(names)) != len(names) or len(names) > 16:
            raise ValueError("A route may capture up to 16 distinct names")
        for segment in path.split("/"):
            if ("{" in segment or "}" in segment) and not _CAPTURE.fullmatch(segment):
                raise ValueError("Path parameters must occupy an entire segment")
        self.shape = _CAPTURE.sub("{}", path)
        self.is_async = inspect.iscoroutinefunction(fn)
        if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
            raise TypeError("Streaming handlers are not supported")
        signature = inspect.signature(fn)
        hints = get_type_hints(fn, include_extras=True)
        if missing := set(names) - set(signature.parameters):
            raise ValueError(f"Missing path parameters {sorted(missing)}")
        params = []
        inject = None
        body = False
        for name, p in signature.parameters.items():
            if p.kind not in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY):
                raise TypeError("Route parameters must be named")
            annotation = hints.get(name, str)
            default = p.default
            if annotation is Request:
                if inject or name in names:
                    raise ValueError("Use one Request parameter outside the path")
                inject = name
                continue
            if name in names:
                if default is not _EMPTY:
                    raise ValueError("Path parameters cannot have defaults")
                source = "path"
            elif isinstance(default, Body) or _is_model(annotation):
                if body:
                    raise ValueError("Only one JSON body parameter is allowed")
                if isinstance(default, Body):
                    default = _EMPTY
                body = True
                source = "body"
            else:
                source = "query"
            base = _base(annotation)
            params.append(
                Param(
                    name,
                    source,
                    TypeAdapter(annotation),
                    default,
                    names.index(name) if source == "path" else -1,
                    (get_origin(base) or base) in (list, set, tuple, frozenset),
                )
            )
        self.params = params
        # The bridge copies only the inputs needed by this signature.
        self.mode = 3 if inject else 2 if body else 1 if params else 0
        result = hints.get("return", _EMPTY)
        self.explicit_response = result is Response
        self.output = None if result in (_EMPTY, Response, Any) else TypeAdapter(result)
        self.handler = _compile(
            fn, params, inject, partial(_encode, self.code, self.output), self.is_async
        )

    def record(self) -> bytes:
        lane = "A" if self.is_async else "S"
        return f"{lane}{self.method} {self.path}\n".encode("ascii")
