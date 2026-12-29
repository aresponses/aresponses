#!/bin/bash
# Runs inside the container, without network. $1 = variant name; a wheel for it may be in ~/wheels.
set -uo pipefail
cd ~/src
mkdir -p ~/out
if ls ~/wheels/*.whl >/dev/null 2>&1; then
  uv pip install -q -p .venv --no-deps --reinstall --offline ~/wheels/*.whl || { echo 4 > ~/out/exit.txt; exit 4; }
fi
.venv/bin/python -c "import importlib.metadata as m; print(m.version('aresponses'))" > ~/out/version.txt
export ARCOMPAT_OUT=~/out/results.json PYTHONPATH=~/harness${PYTHONPATH:+:$PYTHONPATH}
timeout "${ARCOMPAT_TIMEOUT:-1500}" .venv/bin/python -m pytest -p arcompat_plugin -p no:cacheprovider \
  -p no:randomly --continue-on-collection-errors ${ARCOMPAT_TEST_ARGS:-} > ~/out/pytest.log 2>&1
echo $? > ~/out/exit.txt
