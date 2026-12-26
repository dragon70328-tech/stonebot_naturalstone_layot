from __future__ import annotations

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(prog="naturestone", description="天然石材审图与排板系统")
    sub = parser.add_subparsers(dest="command")
    serve = sub.add_parser("serve", help="启动本地 Web 服务")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    if args.command == "serve":
        uvicorn.run("naturestone.api:app", host=args.host, port=args.port, reload=args.reload)
    else:
        parser.print_help()

