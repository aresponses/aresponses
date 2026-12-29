# aresponses

Pytest fixture / context manager that mocks `aiohttp` client requests by running a real
`aiohttp` server in-process and monkeypatching `TCPConnector._create_connection` (each
connection is a socket pair, one end served by the mock, so nothing listens on a port),
`ClientRequest.is_ssl` and `ClientRequest.__init__` so every request lands on it.
All logic is in `aresponses/main.py`.

### Quick Commands
 - `make init` create the environment and install dependencies
 - `make help` see available commands
 - `make af` format code
 - `make lint` run linter
 - `make typecheck` run type checker
 - `make test` run tests
 - `make check` run all checks (format, lint, typecheck, test)
 - `make compat` run other projects' test suites against this checkout, in Docker (by hand, before releases; see `tools/compat/README.md`)
 - `gh release create X.Y.Z --target master --generate-notes` release; CI publishes to PyPI

### Code Conventions

- Always run `make check` after making changes.
- Keep the README examples in sync with `tests/test_examples.py`.
- Supported floors (Python 3.11, aiohttp 3.9, pytest-asyncio 0.23) are tested by the
  `test-minimum-versions` CI job. Raise them in `pyproject.toml` and CI together.

#### Testing
- Use **pytest** (no test classes).
- Always set `match=` in `pytest.raises`.
- Prefer `monkeypatch` over other mocks.
- Mirror the source-tree layout in `tests/`.
- Don't depend on third-party hosts; use a local `aiohttp.test_utils.TestServer`.
  The deliberate exceptions are `test_passthrough` (example.com) and
  `test_matches_aioresponses_api` (aioresponses source from GitHub at pinned
  commits, parsed but never run, cached).

#### Exceptions
- Catch only specific exceptions—never blanket `except:` blocks.
- Don't raise bare `Exception`.

#### Python
- Manage env/deps with **uv** (`uv add|remove`, `uv run -- …`).
- No logging config or side-effects at import time.
