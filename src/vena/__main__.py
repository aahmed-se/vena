import argparse
import importlib
import sys
from pathlib import Path

from . import Vena


def main():
    parser = argparse.ArgumentParser(description="Serve a Vena application")
    parser.add_argument("app", help="import target, for example examples.todo:app")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    module, sep, name = args.app.partition(":")
    if not sep or not name or not module:
        parser.error("expected module:app")
    sys.path.insert(0, str(Path.cwd()))
    app = getattr(importlib.import_module(module), name)
    if not isinstance(app, Vena):
        parser.error("target must be a Vena instance")
    app.run(host=args.host, port=args.port)


if __name__ == "__main__":
    main()
