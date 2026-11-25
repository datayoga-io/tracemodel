"""`python -m studio [repo]` or `tracemodel-studio [repo]`: serve the grid on a repo, or on the sample model."""

from __future__ import annotations

import argparse

import uvicorn

from .app import create_app, open_duck_studio, open_studio, sample_studio


def main() -> None:
    parser = argparse.ArgumentParser(prog="tracemodel-studio", description="A grid over a tracemodel repo, or the sample model.")
    parser.add_argument("repo", nargs="?", help="a repo directory (made if it is missing); the sample model when left out")
    parser.add_argument("--duckdb", metavar="FILE", help="a DuckDB file of models to open, read-only (see --import)")
    parser.add_argument("--model", help="the model of the DuckDB file to open first (the first in the file by default)")
    parser.add_argument("--import", dest="imports", metavar="DIR", nargs="+", default=[],
                        help="first add these folders (each holding model.json and values.jsonl) to the DuckDB file, as models named for the folders")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--author", default="you", help="who commits the changes made in the grid")
    args = parser.parse_args()
    if args.imports and not args.duckdb:
        parser.error("--import needs --duckdb FILE: the file to add the models to")
    if args.duckdb:
        if args.repo:
            parser.error("give a repo or a --duckdb file, not both")
        try:
            from .duckstore import DuckStore
        except ImportError:
            parser.error("--duckdb needs the duckdb package: pip install 'tracemodel-studio[duck]'")
        if args.imports:
            writer = DuckStore(args.duckdb, write=True)
            for folder in args.imports:
                print(f"added {writer.import_run(folder)}", flush=True)
            writer.close()
        try:
            store = DuckStore(args.duckdb)
        except (FileNotFoundError, ValueError) as e:
            parser.error(str(e))
        models = store.models()
        if not models:
            parser.error(f"{args.duckdb} holds no models yet: add some with --import DIR")
        name = args.model or models[0]["name"]
        if name not in {m["name"] for m in models}:
            parser.error(f"no model {name!r} in the file; it has: {', '.join(m['name'] for m in models)}")
        uvicorn.run(create_app(open_duck_studio(store, name, args.author), store, args.author), host=args.host, port=args.port)
        return
    uvicorn.run(create_app(open_studio(args.repo, args.author) if args.repo else sample_studio(args.author)), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
