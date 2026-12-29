# Compatibility check

Runs real projects' test suites against this checkout, to catch changes that break
people who use aresponses, or the `aresponses.aioresponses` drop-in. Run it by hand
before a release that changes behavior. It is not part of `make check` or CI.

```bash
make compat                                          # short lists, both kinds (~1 hour)
python3 -I tools/compat/compat.py run                # all aresponses users (a few hours)
python3 -I tools/compat/compat.py run --dropin       # all aioresponses projects listed
python3 -I tools/compat/compat.py run --only owner/name
python3 -I tools/compat/compat.py clean              # delete what it left in Docker
```

Needs Docker with about 12 GB free, and `uv`. The first run of a project installs it
(with network); later runs reuse that image. Results go to `tools/compat/.work/`; each
run prints a summary table and writes it to `summary.md` there.

## What it compares

- **aresponses users** (`projects.json`): each project's tests on its own aresponses
  version, on the latest release from PyPI, and on a wheel built from this checkout.
  A test that passes on the release but fails on the checkout is a regression.
- **aioresponses users** (`--dropin`, `projects-dropin.json`): each project's tests on
  the real aioresponses, then with a shim (`dropin-shim/`) that makes
  `import aioresponses` load the drop-in. The projects' code isn't edited.

Tests whose outcome differs are rerun to rule out flaky ones. Some differences are
expected; the drop-in's are listed in the main README. Projects marked `"short"`
are the ones that have broken before or have the largest suites.

## Safety

The projects are other people's code, so they're treated as hostile:

- They run only inside Docker containers: non-root, no capabilities, resource limits,
  nothing from the host mounted. Files go in and out with `docker cp`.
- Tests run with no network. Only the install step has network.
- Every container and image carries the `arcompat=1` label, and cleanup touches
  nothing else.
- Don't read, import, or run a project's files on the host.

## Adding a project

Add `{"repo": "owner/name", "commit": "<sha>"}` to the list. Optional keys:
`"install"` (a shell command replacing the default dependency install),
`"python"` (a version or list to try), `"test_args"` (extra pytest arguments) and
`"short": true`.
