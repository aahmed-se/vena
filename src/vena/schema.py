"""Generate docs from the same adapters that parse requests and serialize responses."""

from html import escape
from http import HTTPStatus

from pydantic import TypeAdapter
from pydantic_core import to_jsonable_python


def openapi(title, version, routes):
    inputs = []
    for route in routes:
        inputs.extend((id(p), "validation", p.adapter) for p in route.params)
        if route.output:
            inputs.append((id(route), "serialization", route.output))
    schemas, shared = TypeAdapter.json_schemas(inputs, ref_template="#/components/schemas/{model}")
    paths = {}
    for route in routes:
        code = route.code
        response = {"description": HTTPStatus(code).phrase if code in HTTPStatus else "Response"}
        if code not in (204, 205, 304) and route.method != "HEAD" and not route.explicit_response:
            schema = schemas.get((id(route), "serialization"), {})
            response["content"] = {"application/json": {"schema": schema}}
        op = {"summary": route.summary, "responses": {str(code): response}}
        if route.params:
            op["responses"]["422"] = {"description": "Request validation failed"}
        for p in route.params:
            schema = schemas[id(p), "validation"].copy()
            if p.source == "body":
                op["requestBody"] = {
                    "required": p.required,
                    "content": {"application/json": {"schema": schema}},
                }
            else:
                if not p.required:
                    schema["default"] = to_jsonable_python(p.default)
                op.setdefault("parameters", []).append(
                    {"name": p.name, "in": p.source, "required": p.required, "schema": schema}
                )
        paths.setdefault(route.path, {})[route.method.lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {"title": title, "version": version},
        "paths": paths,
        "components": {"schemas": shared.get("$defs", {})},
    }


def docs_page(spec):
    """A self-contained reference, with no third-party scripts or network calls."""
    import json

    title = escape(spec["info"]["title"])
    version = escape(spec["info"]["version"])

    def show(value):
        return f"<pre>{escape(json.dumps(value, indent=2, ensure_ascii=False))}</pre>"

    rows = []
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            rows.append(
                f"<details><summary><b>{method.upper()}</b><code>{escape(path)}</code>"
                f"<span>{escape(op['summary'])}</span></summary>{show(op)}</details>"
            )
    models = spec["components"]["schemas"]
    if models:
        rows.append("<h2>Models</h2>")
        for name, model in models.items():
            rows.append(f"<details><summary>{escape(name)}</summary>{show(model)}</details>")
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} · Vena</title>
<style>
body{{margin:6vh auto;width:min(90%,56rem);font:16px/1.6 system-ui;color:#20242d}}
header,summary{{display:flex;align-items:center;gap:1rem;flex-wrap:wrap}}
header{{border-bottom:2px solid;padding-bottom:1rem;margin-bottom:2rem}}
h1{{font-size:2rem;letter-spacing:-.04em;margin:0}} a{{margin-left:auto;color:#9d1d48}}
h2{{margin-top:2rem}}details{{border-bottom:1px solid #d6dae2}}
summary{{padding:1rem 0;cursor:pointer}}summary:before{{content:"+"}}details[open]>summary:before{{content:"−"}}
summary:hover,b{{color:#9d1d48}}b{{width:5rem;font-size:.82rem}}span{{color:#5c6170}}
pre{{overflow:auto;background:#f5f6fa;padding:1rem;border-radius:.4rem}}
</style><header><h1>{title}</h1><span>v{version}</span>
<a href="/openapi.json">OpenAPI JSON ↗</a></header><main>{"".join(rows)}</main></html>"""
