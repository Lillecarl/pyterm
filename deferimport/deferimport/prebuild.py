"""
Write the rewrite of every module a program could load, when it is
installed, so that no start of it parses one.

A rewrite is keyed by the source's path, size and mtime, so the user's
cache misses after each new install of a program: the first start, and
the first after an upgrade, parse every module they load, on whatever
thread imports it. An installer that knows where the modules will stay
writes them once instead, and the program reads that cache through
`install(prebuilt=...)`.

Nothing is executed: each module is read, rewritten and compiled. The
installed finder decides which modules, and the cache holds what it
would write, under the same names.
"""

from __future__ import annotations

import os
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from . import hook, installed
from .policy import parse
from .rewrite import Proxies

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

__all__ = ["prebuild"]


class Module(NamedTuple):
    fullname: str
    path: str


def prebuild(out: os.PathLike | str, *, paths: Sequence[str] | None = None, workers: int | None = None) -> int:
    """
    Rewrite into `out` every source module under `paths` (`sys.path`)
    the installed finder covers, and answer how many. A module that does
    not parse is left out: importing it fails the same way.
    """
    finder = installed()
    if finder is None:
        raise RuntimeError("prebuild needs deferimport.install first: the finder says what to rewrite")
    if not finder.transform.rewrites:
        return 0
    # Here, so a cache that cannot be written fails the install: the
    # loader's own writes give up quietly.
    Path(out).mkdir(parents=True, exist_ok=True)
    modules = [module for module in _modules(sys.path if paths is None else paths) if finder.rewrites(module.fullname)]
    chunks = [modules[start::64] for start in range(64)]
    spec = finder.policy.spec()
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return sum(pool.map(_rewrite, [spec] * len(chunks), [str(out)] * len(chunks), chunks))


def _modules(entries: Sequence[str]) -> Iterator[Module]:
    "Each source module, by the name it is imported under, first on the path first."
    seen: set[str] = set()
    for entry in entries:
        root = Path(entry)
        if not entry or not root.is_dir():
            continue
        # A virtualenv links each package's directory in: follow links.
        sources = (
            Path(directory) / name
            for directory, _, names in os.walk(root, followlinks=True)
            for name in names
            if name.endswith(".py")
        )
        for path in sorted(sources):
            parts = path.relative_to(root).with_suffix("").parts
            if parts[-1] == "__init__":
                parts = parts[:-1]
            # A directory that is no package name, such as `site-packages`
            # under the standard library's, is another entry's to walk.
            if not parts or not all(part.isidentifier() for part in parts):
                continue
            fullname = ".".join(parts)
            if fullname not in seen:
                seen.add(fullname)
                yield Module(fullname, str(path))


def _rewrite(spec: str, out: str, modules: list[Module]) -> int:
    finder = hook.Finder(Proxies(), parse(spec), Path(out))
    written = 0
    for module in modules:
        try:
            hook._Loader(module.fullname, module.path, finder).get_code(module.fullname)
        except (SyntaxError, ValueError, UnicodeDecodeError):
            continue
        written += 1
    return written
