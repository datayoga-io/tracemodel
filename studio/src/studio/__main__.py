"""`python -m studio [repo]` or `tracemodel-studio [repo]`: serve the grid on a repo, on a SQLite store of models, or on the sample model."""

from __future__ import annotations

import argparse

import uvicorn

from .app import create_app, open_store_studio, open_studio, sample_studio


def main() -> None:
    parser = argparse.ArgumentParser(prog="tracemodel-studio", description="A grid over a tracemodel repo, a store of models, or the sample model.")
    parser.add_argument("repo", nargs="?", help="a repo directory (made if it is missing); the sample model when left out")
    parser.add_argument("--sqlite", metavar="FILE", help="a SQLite store of models to open, read-only (see --import)")
    parser.add_argument("--model", help="the model of the store to open first (the first in the store by default)")
    parser.add_argument("--import", dest="imports", metavar="DIR", nargs="+", default=[],
                        help="first add these folders (each holding model.json and values.jsonl) to the store, as models named for the folders")
    parser.add_argument("--no-log", action="store_true",
                        help="with --import, make a new store without its JSONL log (the file is then the only record); by default the log is kept")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--author", default="you", help="who commits the changes made in the grid")
    args = parser.parse_args()
    if args.imports and not args.sqlite:
        parser.error("--import needs --sqlite FILE: the store to add the models to")
    if args.no_log and not args.imports:
        parser.error("--no-log goes with --import: it says how a new store is made")
    if args.sqlite:
        if args.repo:
            parser.error("give a repo or a --sqlite store, not both")
        from tracemodel.store.sqlite import SqliteStore

        if args.imports:
            with SqliteStore(args.sqlite, write=True, keep_log=False if args.no_log else None) as writer:
                for folder in args.imports:
                    print(f"added {writer.import_run(folder)}", flush=True)
        try:
            store = SqliteStore(args.sqlite)
        except (FileNotFoundError, ValueError) as e:
            parser.error(str(e))
        models = store.models()
        if not models:
            parser.error(f"{args.sqlite} holds no models yet: add some with --import DIR")
        name = args.model or models[0]["name"]
        if name not in {m["name"] for m in models}:
            parser.error(f"no model {name!r} in the store; it has: {', '.join(m['name'] for m in models)}")
        uvicorn.run(create_app(open_store_studio(store, name, args.author), store, args.author), host=args.host, port=args.port)
        return
    uvicorn.run(create_app(open_studio(args.repo, args.author) if args.repo else sample_studio(args.author)), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
