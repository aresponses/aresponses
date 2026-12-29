#!/bin/bash
# Runs inside the container, with network. Installs the project's test deps into ~/src/.venv.
set -uo pipefail
cd ~/src
log() { echo "arcompat: $*"; }
if [ -n "${ARCOMPAT_INSTALL:-}" ]; then
  log "custom install"; bash -c "$ARCOMPAT_INSTALL" || { log "custom install failed"; exit 3; }
elif [ -f uv.lock ]; then
  log "uv.lock"; uv sync --frozen --all-extras --all-groups || uv sync --all-extras --all-groups || { log "uv sync failed"; exit 3; }
elif [ -f poetry.lock ]; then
  log "poetry.lock"; poetry config virtualenvs.in-project true
  poetry install --all-extras --all-groups || poetry install --all-extras --with dev,test || poetry install \
    || { log "poetry install failed"; exit 3; }
else
  uv venv -q .venv
  for r in requirements*test*.txt requirements*dev*.txt test-requirements*.txt test_requirements*.txt \
           requirements/test*.txt requirements/dev*.txt tests/requirements*.txt requirements.txt; do
    [ -f "$r" ] && { log "requirements $r"; uv pip install -p .venv -r "$r" || true; }
  done
  if [ -f pyproject.toml ] || [ -f setup.py ] || [ -f setup.cfg ]; then
    log "editable install"; uv pip install -p .venv -e . || true
    for extra in test tests testing dev; do uv pip install -p .venv -e ".[$extra]" 2>/dev/null || true; done
    for group in test tests testing dev; do uv pip install -p .venv --group "$group" 2>/dev/null || true; done
  fi
fi
PY=.venv/bin/python
[ -x "$PY" ] || { log "no .venv was created"; exit 3; }
$PY -c "import pytest" 2>/dev/null || uv pip install -p .venv pytest
$PY -c "import aresponses" 2>/dev/null || { log "aresponses not in deps, adding it"; uv pip install -p .venv aresponses pytest-asyncio; }
$PY -c "import importlib.metadata as m; print('arcompat: aresponses', m.version('aresponses'))"
# keep the snapshot image small
uv cache clean -q 2>/dev/null; chmod -R u+w ~/.cache 2>/dev/null; rm -rf ~/.cache 2>/dev/null
true
