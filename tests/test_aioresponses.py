"""The aioresponses drop-in must keep aioresponses' API and pass its test suite.

aioresponses' source and tests are fetched from GitHub at pinned commits; its
source is only parsed, never installed or imported. A commit never changes, so
each file is downloaded once and kept in the pytest cache.
"""

import ast
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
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

# Tests of theirs that fail on purpose: the drop-in does what real aiohttp does.
EXPECTED_FAILURES = {
    "AIOResponsesTestCase.test_callback_coroutine": "wants the response within one loop step; a real round trip takes longer",
    "AIOResponsesTestCase.test_custom_response_class": "response_class isn't supported",
    "AIOResponsesTestCase.test_request_with_non_deepcopyable_parameter": "the generator body is really sent, and aiohttp rejects it",
    "AIOResponsesTestCase.test_returned_response_raw_headers": "a real server adds Content-Length, Date and Server",
    "AIOResponseRedirectTest.test_post_redirect_followed": "aiohttp keeps POST on a 307, as HTTP requires",
    "AIOResponseRedirectTest.test_redirect_missing_mocked_match": "the error names the redirect target, the URL that wasn't mocked",
    "AIOResponseRedirectTest.test_request_info": "request_info has aiohttp's real default headers",
    "AIOResponseRedirectTest.test_request_info_with_original_request_headers": "request_info has aiohttp's real default headers",
    "test_async_generator_body_exception": "async generator bodies aren't supported yet",
}

# Tests of theirs that call httpbin.org for real.
SKIPPED = [
    "AIOResponsesTestCase::test_address_as_instance_of_url_combined_with_pass_through",
    "AIOResponsesTestCase::test_pass_through_with_origin_params",
    "AIOResponsesTestCase::test_pass_through_unmatched_requests",
]

SUITE_FILES = [
    "__init__.py",
    "base.py",
    "test_aioresponses.py",
    "test_async_generator_body.py",
    "test_compat.py",
]

# stands in for the aioresponses package their tests import
STUB = {
    "__init__.py": "from aresponses.aioresponses import *  # noqa: F403\n",
    "compat.py": """\
from aiohttp import __version__
from packaging.version import Version
from yarl import URL

from aresponses.aioresponses import merge_params, normalize_url

AIOHTTP_VERSION = Version(__version__)
""",
}


def _fetch(pytestconfig: pytest.Config, commit: str, path: str) -> Path:
    assert pytestconfig.cache is not None
    cached = pytestconfig.cache.mkdir("aioresponses-source") / (
        f"{commit}-{path.replace('/', '-')}"
    )
    if not cached.exists():
        url = (
            f"https://raw.githubusercontent.com/pnuckowski/aioresponses/{commit}/{path}"
        )
        with urllib.request.urlopen(url, timeout=30) as r:
            cached.write_bytes(r.read())
    return cached


@pytest.mark.parametrize(
    "commit", AIORESPONSES_COMMITS.values(), ids=AIORESPONSES_COMMITS.keys()
)
def test_matches_aioresponses_api(pytestconfig, commit):
    def fetch(name: str) -> ast.Module:
        return ast.parse(
            _fetch(pytestconfig, commit, f"aioresponses/{name}").read_text()
        )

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


@pytest.mark.parametrize(
    "commit", AIORESPONSES_COMMITS.values(), ids=AIORESPONSES_COMMITS.keys()
)
def test_passes_aioresponses_suite(pytestconfig, tmp_path, commit):
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "tests").mkdir()
    for name in SUITE_FILES:
        source = _fetch(pytestconfig, commit, f"tests/{name}")
        (tmp_path / "tests" / name).write_bytes(source.read_bytes())
    (tmp_path / "aioresponses").mkdir()
    for name, source in STUB.items():
        (tmp_path / "aioresponses" / name).write_text(source)

    deselect = [f"--deselect=tests/test_aioresponses.py::{t}" for t in SKIPPED]
    subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-p", "no:randomly",
         "-p", "no:cacheprovider", "-q", "--junitxml=results.xml", *deselect],
        cwd=tmp_path, capture_output=True, timeout=300, check=False,
    )  # fmt: skip

    cases = ET.parse(tmp_path / "results.xml").iter("testcase")
    failed, passed = set(), 0
    for case in cases:
        if case.find("failure") is not None or case.find("error") is not None:
            cls = case.get("classname", "").rpartition(".")[2]
            name = case.get("name", "")
            failed.add(f"{cls}.{name}" if cls[:1].isupper() else name)
        elif case.find("skipped") is None:
            passed += 1
    assert failed == EXPECTED_FAILURES.keys()
    assert passed > 50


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
