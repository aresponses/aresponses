"""The aioresponses drop-in must keep aioresponses' public API.

Compares syntax trees. aioresponses' source is fetched from GitHub at pinned
commits and parsed, never installed or imported. A commit never changes, so
each file is downloaded once and kept in the pytest cache.
"""

import ast
import urllib.request
from pathlib import Path

import pytest

import aresponses.aioresponses as dropin

# aioresponses commits whose public API the drop-in must match. Add new releases here.
AIORESPONSES_COMMITS = {
    "0.7.9": "f95f26bdf226b0c8329e7d4e96b623a3dc33ab22",
}

# Deliberate differences: (class, member) -> why
ALLOWED = {
    ("aioresponses", "__init__"): "explicit keyword args instead of popping **kwargs",
    ("aioresponses", "patcher"): "there is no unittest.mock patcher",
    ("aioresponses", "match"): "matching happens in the server",
    ("CallbackResult", "response_class"): "responses are real; response_class raises",
}


@pytest.mark.parametrize(
    "commit", AIORESPONSES_COMMITS.values(), ids=AIORESPONSES_COMMITS.keys()
)
def test_matches_aioresponses_api(pytestconfig, commit):
    def fetch(name: str) -> ast.Module:
        assert pytestconfig.cache is not None
        path = pytestconfig.cache.mkdir("aioresponses-source") / f"{commit}-{name}"
        if not path.exists():
            url = f"https://raw.githubusercontent.com/pnuckowski/aioresponses/{commit}/aioresponses/{name}"
            with urllib.request.urlopen(url, timeout=30) as r:
                path.write_bytes(r.read())
        return ast.parse(path.read_text())

    theirs_module, theirs_core = fetch("__init__.py"), fetch("core.py")
    ours_module = ast.parse(Path(dropin.__file__).read_text())
    theirs, ours = _classes(theirs_core), _classes(ours_module)

    problems = [
        f"missing export: {name}"
        for name in sorted(_exports(theirs_module) - _exports(ours_module))
    ]
    for cls_name in sorted(_exports(theirs_module) & theirs.keys() & ours.keys()):
        mine = _members(ours[cls_name])
        for member, sig in _members(theirs[cls_name]).items():
            if (cls_name, member) in ALLOWED:
                continue
            if member not in mine:
                problems.append(f"{cls_name}.{member} missing (theirs: {sig})")
            elif mine[member] != sig:
                problems.append(
                    f"{cls_name}.{member} differs\n  theirs: {sig}\n  ours:   {mine[member]}"
                )
    assert not problems, "\n".join(problems)


def _exports(module: ast.Module) -> set[str]:
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return set(ast.literal_eval(node.value))
    return set()


def _classes(module: ast.Module) -> dict[str, ast.ClassDef]:
    return {n.name: n for n in module.body if isinstance(n, ast.ClassDef)}


def _members(cls: ast.ClassDef) -> dict[str, str]:
    """Public methods (by signature) and attributes of a class."""
    found: dict[str, str] = {}
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found[node.target.id] = "attribute"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = _signature(node)
            if node.name == "__init__":  # self.x = ... attributes
                for sub in ast.walk(node):
                    targets = sub.targets if isinstance(sub, ast.Assign) else []
                    if isinstance(sub, ast.AnnAssign):
                        targets = [sub.target]
                    for t in targets:
                        if (
                            isinstance(t, ast.Attribute)
                            and isinstance(t.value, ast.Name)
                            and t.value.id == "self"
                        ):
                            found.setdefault(t.attr, "attribute")
    dunders = {"__init__", "__enter__", "__exit__", "__call__"}
    return {
        name: sig
        for name, sig in found.items()
        if not name.startswith("_") or name in dunders
    }


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Parameter names, kinds and defaults; annotations are ignored."""
    a = fn.args

    def param(arg: ast.arg, default: ast.expr | None) -> str:
        return arg.arg + (f"={ast.unparse(default)}" if default else "")

    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    params = [param(p, d) for p, d in zip(positional, defaults, strict=True)]
    if a.posonlyargs:
        params.insert(len(a.posonlyargs), "/")
    if a.vararg:
        params.append(f"*{a.vararg.arg}")
    elif a.kwonlyargs:
        params.append("*")
    params += [param(p, d) for p, d in zip(a.kwonlyargs, a.kw_defaults, strict=True)]
    if a.kwarg:
        params.append(f"**{a.kwarg.arg}")
    prefix = "async " if isinstance(fn, ast.AsyncFunctionDef) else ""
    return f"{prefix}{fn.name}({', '.join(params)})"
