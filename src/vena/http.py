"""Public HTTP types and the single response format consumed by the native bridge."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote_to_bytes

from pydantic_core import to_json

type Wire = tuple[int, bytes, bytes, bytes]

_HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9a-zA-Z-]+")
_BAD_ESCAPE = re.compile(rb"%(?![a-fA-F0-9]{2})")
_RESERVED = {
    "connection",
    "content-length",
    "content-type",
    "date",
    "keep-alive",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "proxy-connection",
    "te",
}


class HTTPError(Exception):
    """Raise inside a handler to send a JSON error response."""

    def __init__(self, status_code: int, detail: str):
        if type(status_code) is not int or not 400 <= status_code <= 599:
            raise ValueError("HTTPError requires an error status code")
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class Body:
    """Use as a parameter default to require an explicit JSON body of any type."""


def decode_path(value: bytes) -> str:
    if _BAD_ESCAPE.search(value):
        raise HTTPError(400, "Malformed URL escape")
    try:
        return unquote_to_bytes(value).decode() if b"%" in value else value.decode()
    except UnicodeError:
        raise HTTPError(400, "Expected UTF-8 in the URL") from None


def parse_query(raw: bytes) -> dict[str, list[str]]:
    if _BAD_ESCAPE.search(raw):
        raise HTTPError(400, "Malformed URL escape")
    try:
        return parse_qs(raw.decode(), keep_blank_values=True, errors="strict", max_num_fields=256)
    except ValueError:
        raise HTTPError(400, "Invalid or excessive query parameters") from None


def parse_headers(raw: bytes) -> dict[str, str]:
    values = {}
    for line in raw.decode("latin1").split("\r\n"):
        if line:
            key, _, value = line.partition(":")
            values[key.lower()] = value.strip(" \t")
    return values


@dataclass(slots=True)
class Request:
    method: str
    path: str
    query: dict[str, list[str]]
    headers: dict[str, str]
    body: bytes

    def json(self):
        try:
            return json.loads(self.body)
        except ValueError, RecursionError:
            raise HTTPError(400, "Invalid JSON") from None


def validate_status(code: int) -> int:
    if type(code) is not int or not 200 <= code <= 599:
        raise ValueError("Expected a final HTTP status between 200 and 599")
    return code


def _field(value: str) -> bytes:
    if not value or not value.isascii() or not value.isprintable():
        raise ValueError("Expected a non-empty printable ASCII header value")
    return value.encode("ascii")


class Response:
    """An explicit, reusable reply. The server controls HTTP framing."""

    __slots__ = ("_wire",)

    def __init__(
        self,
        body: bytes | str = b"",
        *,
        status_code: int = 200,
        media_type: str = "application/octet-stream",
        headers: Mapping[str, str] | None = None,
    ):
        code = validate_status(status_code)
        if isinstance(body, str):
            body = body.encode()
        if type(body) is not bytes:
            raise TypeError("Response body must be bytes or str")
        if code in (204, 205, 304) and body:
            raise ValueError("This status does not allow a response body")
        lines = bytearray()
        for name, value in (headers or {}).items():
            if not _HEADER.fullmatch(name) or name.lower() in _RESERVED:
                raise ValueError(f"Invalid or reserved header {name!r}")
            lines.extend(name.encode("ascii") + b": " + _field(value) + b"\r\n")
        self._wire: Wire = (code, body, _field(media_type), bytes(lines))

    @classmethod
    def text(cls, value: str, **kwargs):
        return cls(value, media_type="text/plain; charset=utf-8", **kwargs)

    @classmethod
    def json(cls, value, **kwargs):
        return cls(to_json(value), media_type="application/json", **kwargs)
