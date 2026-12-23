"""Check that aresponses.aioresponses has the same public API as aioresponses.

Downloads the aioresponses wheel from PyPI and compares the two by parsing
source into ASTs. aioresponses is never installed or imported.

    uv run -- python scripts/check_aioresponses_api.py [--version 0.7.9]
"""

import argparse
import ast
import io
import json
import sys
import urllib.request
import zipfile
from pathlib import Path

OURS = Path(__file__).parent.parent / "aresponses" / "aioresponses.py"

# Deliberate differences: (class, member) -> why
ALLOWED = {
    ("aioresponses", "__init__"): "explicit keyword args instead of popping **kwargs",
    ("aioresponses", "patcher"): "there is no unittest.mock patcher",
    ("aioresponses", "match"): "matching happens in the server",
    ("CallbackResult", "response_class"): "responses are real; response_class raises",
}


def fetch_theirs(version: str | None) -> dict[str, str]:
    """Source files of the aioresponses wheel, by file name."""
    url = f"https://pypi.org/pypi/aioresponses/{version + '/' if version else ''}json"
    with urllib.request.urlopen(url) as r:
        release = json.load(r)
    wheel = next(u for u in release["urls"] if u["packagetype"] == "bdist_wheel")
    with urllib.request.urlopen(wheel["url"]) as r:
        archive = zipfile.ZipFile(io.BytesIO(r.read()))
    print(f"aioresponses {release['info']['version']}")
    return {
        Path(name).name: archive.read(name).decode()
        for name in archive.namelist()
        if name.startswith("aioresponses/") and name.endswith(".py")
    }


def exports(module: ast.Module) -> set[str]:
    for node in module.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets
        ):
            return set(ast.literal_eval(node.value))
    return set()


def signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Parameter names, kinds and defaults; annotations are ignored."""
    a = fn.args
    positional = a.posonlyargs + a.args
    defaults = [None] * (len(positional) - len(a.defaults)) + list(a.defaults)
    params = [
        p.arg + (f"={ast.unparse(d)}" if d else "")
        for p, d in zip(positional, defaults, strict=True)
    ]
    if a.posonlyargs:
        params.insert(len(a.posonlyargs), "/")
    if a.vararg:
        params.append(f"*{a.vararg.arg}")
    elif a.kwonlyargs:
        params.append("*")
    params += [
        p.arg + (f"={ast.unparse(d)}" if d else "")
        for p, d in zip(a.kwonlyargs, a.kw_defaults, strict=True)
    ]
    if a.kwarg:
        params.append(f"**{a.kwarg.arg}")
    prefix = "async " if isinstance(fn, ast.AsyncFunctionDef) else ""
    return f"{prefix}{fn.name}({', '.join(params)})"


def public(name: str) -> bool:
    return not name.startswith("_") or name in {
        "__init__",
        "__enter__",
        "__exit__",
        "__call__",
    }


def members(cls: ast.ClassDef) -> dict[str, str]:
    """Public methods (by signature) and attributes of a class."""
    found: dict[str, str] = {}
    for node in cls.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            found[node.target.id] = "attribute"
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found[node.name] = signature(node)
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
    return {name: sig for name, sig in found.items() if public(name)}


def classes(module: ast.Module) -> dict[str, ast.ClassDef]:
    return {n.name: n for n in module.body if isinstance(n, ast.ClassDef)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--version", help="aioresponses version (default: latest)")
    args = parser.parse_args()

    theirs_src = fetch_theirs(args.version)
    theirs_init = ast.parse(theirs_src["__init__.py"])
    theirs = classes(ast.parse(theirs_src["core.py"]))
    ours_module = ast.parse(OURS.read_text())
    ours = classes(ours_module)

    problems = []
    for name in sorted(exports(theirs_init) - exports(ours_module)):
        problems.append(f"missing export: {name}")

    for cls_name in sorted(exports(theirs_init) & theirs.keys()):
        if cls_name not in ours:
            continue
        mine = members(ours[cls_name])
        for member, sig in members(theirs[cls_name]).items():
            if (cls_name, member) in ALLOWED:
                continue
            if member not in mine:
                problems.append(f"{cls_name}.{member} missing (theirs: {sig})")
            elif mine[member] != sig:
                problems.append(
                    f"{cls_name}.{member} differs\n    theirs: {sig}\n    ours:   {mine[member]}"
                )

    for (cls_name, member), why in ALLOWED.items():
        print(f"allowed: {cls_name}.{member} - {why}")
    for problem in problems:
        print(problem)
    print("API matches" if not problems else f"{len(problems)} difference(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
