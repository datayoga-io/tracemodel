"""`python -m tracemodel.store`: look after a log-backed store.

    verify <root> <name> [--examples N]   check the log, the index and the stored calculated values
    rebuild <root> <name>                  build the index again from the log and swap it in
    compact <root> <name>                  seal the tail into a segment and merge segments now
    convert <root> <name> <definition.json> <values.jsonl> [--message M] [--author A]
                                           load a model file and its values file as one commit
    config <root> <name> [--compact-after-commits N ...]   show or set the store's thresholds
    health <root> <name>                   where the index stands against the log

Exit status: 0 ok; 1 a problem found (verify finds one, the index is not current, the log or index is damaged or of
another version, a convert target is not empty); 2 a usage error or anything else that stopped the command (unknown
model, bad name, busy store, a file that cannot be read). Expected errors print one line to stderr, never a traceback.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from ..errors import TraceModelError
from ..lockfile import StoreBusy
from ..log import LogError
from . import UnknownModel, admin, compact
from . import index as ix
from .log_store import ModelNameError, log_path, model_dir

OK, PROBLEM, USAGE = 0, 1, 2


def _out(text: str) -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(f"error: {text}", file=sys.stderr, flush=True)


def _existing(root: str, name: str) -> Path:
    path = model_dir(root, name)
    if not log_path(path).is_file():
        raise UnknownModel(f"{name} (no model of that name under {root})")
    return path


def cmd_verify(a: argparse.Namespace) -> int:
    report = admin.verify(a.root, a.name, examples=a.examples, memory_mb=a.memory_mb)
    _out(str(report))
    return OK if report.ok else PROBLEM


def cmd_rebuild(a: argparse.Namespace) -> int:
    done = admin.rebuild(a.root, a.name)
    _out(f"rebuilt {a.name}: {done.commits} commits, index covers the log to byte {done.offset}"
         + (f", removed {len(done.removed)} stale files" if done.removed else ""))
    return OK


def cmd_compact(a: argparse.Namespace) -> int:
    path = _existing(a.root, a.name)
    report = ix.check_health(path)
    if report.state in (ix.Health.NotIndexed, ix.Health.Stale):
        report.require_current()
    done = compact.compact(path)
    if not done.ran:
        _out("nothing to do (or another process is compacting)")
    else:
        _out("compacted" + (f": segment {done.segment}" if done.segment else "") + (f", merged into {done.merged}" if done.merged else ""))
    return OK


def cmd_convert(a: argparse.Namespace) -> int:
    cells = admin.convert(a.root, a.name, a.definition, a.values, a.message, author=a.author)
    _out(f"loaded {cells} cells into {a.name} as one commit")
    return OK


def cmd_config(a: argparse.Namespace) -> int:
    path = _existing(a.root, a.name)
    changes = {k: v for k, v in vars(a).items() if k in ix.DEFAULT_CONFIG and v is not None}
    try:
        config = compact.set_config(path, **changes) if changes else compact.read_config(path)
    except ValueError as e:
        raise _Usage(str(e)) from None
    _out(json.dumps(config.to_data(), indent=1))
    return OK


def cmd_health(a: argparse.Namespace) -> int:
    report = ix.check_health(_existing(a.root, a.name))
    _out(f"{report.state.value}" + (f": {report.reason}" if report.reason else ""))
    return OK if report.state is ix.Health.Current else PROBLEM


class _Usage(Exception):
    pass


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tracemodel.store", description="Look after a log-backed model store.",
                                epilog="Exit status: 0 ok, 1 a problem found, 2 usage or other error.")
    sub = p.add_subparsers(dest="command", required=True, metavar="command")

    def model(name: str, help_: str, **kw: object) -> argparse.ArgumentParser:
        s = sub.add_parser(name, help=help_, description=kw.pop("description", help_), **kw)  # type: ignore[arg-type]
        s.add_argument("root", help="the store directory")
        s.add_argument("name", help="the model's name")
        return s

    s = model("verify", "check the log, the index and the stored calculated values",
              description="Check every record of the log (chain id and structure; the first damaged record and its byte "
              "offset are reported), the index against the log's end, and the stored calculated values against a fresh "
              "build of the log in a temporary directory, as of every branch head. Exits 1 when anything is wrong.")
    s.add_argument("--examples", type=int, default=admin.DEFAULT_EXAMPLES, metavar="N",
                   help="show at most N divergent rows of each kind (the total is always given); default %(default)s")
    s.add_argument("--memory-mb", type=int, default=admin.DEFAULT_MEMORY_MB, metavar="MB",
                   help="DuckDB's memory limit for the comparison, which spills to disk beyond it; default %(default)s")
    s.set_defaults(run=cmd_verify)

    s = model("rebuild", "build the index again from the log and swap it in",
              description="Build the index from the log into a staging index and swap it in atomically; the old index "
              "stays readable until then and after a failure. It is the cure for a Stale index (the engine version "
              "changed) and a missing one. There is no separate --calc mode: a rebuild calculates every derived row, "
              "because the build calculates from the log.")
    s.set_defaults(run=cmd_rebuild)

    s = model("compact", "seal the tail into a segment and merge segments now")
    s.set_defaults(run=cmd_compact)

    s = model("convert", "load a model definition and a values file as one commit",
              description="Load a definition file (as Model.save writes it) and a values file (as Model.to_jsonl writes "
              "it, read as a stream) into the model as one commit. The model is made if it does not exist and must be "
              "empty otherwise.")
    s.add_argument("definition", help="the definition file (Model.save)")
    s.add_argument("values", help="the values file (Model.to_jsonl)")
    s.add_argument("--message", "-m", default=None, help="the commit's message (default: Load <name>)")
    s.add_argument("--author", "-a", default="convert", help="the commit's author; default %(default)s")
    s.set_defaults(run=cmd_convert)

    s = model("config", "show or set the store's compaction thresholds")
    for field_, default in ix.DEFAULT_CONFIG.items():
        s.add_argument("--" + field_.replace("_", "-"), dest=field_, type=int, default=None, metavar="N",
                       help=f"default {default}")
    s.set_defaults(run=cmd_config)

    s = model("health", "where the index stands against the log")
    s.set_defaults(run=cmd_health)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)   # a usage error exits 2 by itself
    try:
        return int(args.run(args))
    except _Usage as e:
        _err(str(e))
        return USAGE
    except UnknownModel as e:
        _err(f"unknown model: {e.args[0] if e.args else ''}")
        return USAGE
    except ModelNameError as e:
        _err(str(e))
        return USAGE
    except StoreBusy as e:
        _err(str(e))
        return USAGE
    except (ix.IndexProblem, LogError) as e:
        _err(f"{type(e).__name__}: {e}")
        return PROBLEM
    except TraceModelError as e:
        _err(f"{type(e).__name__}: {e}")
        return USAGE
    except (OSError, ValueError) as e:
        _err(f"{type(e).__name__}: {e}")
        return USAGE
    except KeyboardInterrupt:
        _err("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
