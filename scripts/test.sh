#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

# Focused local test runs may intentionally reuse the installed app's bundled
# Python. Never let those imports write __pycache__ files into the signed app
# bundle, because any post-signing file invalidates the macOS code signature.
export PYTHONDONTWRITEBYTECODE=1

# Keep the shared desktop UI contract in the same gate as the Python Core.
# This check is intentionally dependency-free: CI and checkout-only test runs
# should still catch route/protocol drift before installing the RN toolchain.
if command -v node >/dev/null 2>&1 && [[ -f rn/scripts/check-contract.mjs ]]; then
  node rn/scripts/check-contract.mjs
fi

# The Antigravity bridge is in-repo source; when a build has produced it, run
# the managed catalog/streaming contract against that exact output.
if command -v node >/dev/null 2>&1 \
  && [[ -f young_router/adapters/antigravity-proxy/dist/standaloneService.js ]]; then
  node tests/test_antigravity_native_picker.mjs
fi

TEST_COMMAND=()
if [[ -n "${LITELLM_TEST_PYTHON:-}" ]]; then
  TEST_COMMAND=("$LITELLM_TEST_PYTHON")
  # Keep focused Core and integration tests on the selected runtime too.
  export PYTHON="$LITELLM_TEST_PYTHON"
elif [[ -x "${YOUNG_ROUTER_BUNDLED_TEST_PYTHON:-/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}" ]] \
  && "${YOUNG_ROUTER_BUNDLED_TEST_PYTHON:-/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}" -c 'import yaml, litellm' >/dev/null 2>&1; then
  TEST_COMMAND=("${YOUNG_ROUTER_BUNDLED_TEST_PYTHON:-/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}")
  # The bundled runtime's ``bin/python`` is a launcher: it puts the runtime's
  # own ``site-packages`` on PYTHONPATH before it execs the real interpreter,
  # so a probe that launches ``sys.executable`` (that launcher's child) has no
  # LiteLLM, uvicorn, or httpx.  Name the interpreter this run selected, the
  # way an explicitly supplied ``LITELLM_TEST_PYTHON`` already is, so the
  # probes in tests/test_sitecustomize.py and the relocated-callback test in
  # tests/test_core_operations.py launch through the same launcher.
  export LITELLM_TEST_PYTHON="${YOUNG_ROUTER_BUNDLED_TEST_PYTHON:-/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}"
elif command -v uv >/dev/null 2>&1; then
  TEST_COMMAND=(
    uv run --no-project --python 3.12
    --with "litellm[proxy]==$(tr -d '[:space:]' < LITELLM_VERSION)"
    --with "fastapi==0.140.3"
    --with PyYAML
    python
  )
else
  echo "A supported Python 3.11+ test runtime is required. Install uv or set LITELLM_TEST_PYTHON." >&2
  exit 1
fi

if ! "${TEST_COMMAND[@]}" - <<'PY' >/dev/null 2>&1
import sys
raise SystemExit(0 if sys.version_info >= (3, 11) else 1)
PY
then
  echo "Young Router tests require Python 3.11+; set LITELLM_TEST_PYTHON to a supported interpreter." >&2
  exit 1
fi

if (($# == 0)); then
  # The whole suite, spread over the cores.  One interpreter for 100+ modules is
  # minutes of wall clock that nothing in the suite requires: the modules are
  # discovered independently, so they can run independently.  ``-v`` is kept for
  # a single-shard run and replaced by one line per shard here, because
  # interleaved verbose output from eight processes is not a report.
  #
  # YOUNG_ROUTER_TEST_SHARDS=1 restores the serial run, which is what to use when
  # comparing against a stored log or bisecting an order-dependent failure.
  shards="${YOUNG_ROUTER_TEST_SHARDS:-0}"
  # The interpreter is a command, not always one word: the uv fallback above is
  # ``uv run ... python``.  Handing the driver only its first word ran
  # ``uv -m unittest`` in every shard, so a checkout with neither the installed
  # app nor LITELLM_TEST_PYTHON failed the whole suite without running a test.
  interpreter=()
  for word in "${TEST_COMMAND[@]}"; do
    interpreter+=("--python-arg=$word")
  done
  exec env PYTHONDONTWRITEBYTECODE=1 python3 scripts/test_shards.py \
    "${interpreter[@]}" \
    --shards "$shards" \
    -- tests/test*.py
fi

targets=()
for target in "$@"; do
  if [[ "$target" == *"::"* ]]; then
    printf 'error: pytest-style selectors are not supported; use unittest module paths\n' >&2
    exit 2
  fi
  case "$target" in
    tests/*.py)
      target="${target#tests/}"
      target="${target%.py}"
      ;;
    *.py)
      target="${target%.py}"
      ;;
  esac
  target="${target//\//.}"
  targets+=("$target")
done

exec env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=.:tests "${TEST_COMMAND[@]}" -m unittest "${targets[@]}" -v
