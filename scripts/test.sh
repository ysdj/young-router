#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

# Explicitly selected runtimes may live inside a signed app bundle.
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

# A runtime-only bundle cannot collect the standalone pytest functions.
# Never let a stale installed app verify a newer LITELLM_VERSION lock: the
# suite would pass on the old router while the release ships the new one.
LITELLM_VERSION="$(tr -d '[:space:]' < LITELLM_VERSION)"
bundled_python="${YOUNG_ROUTER_BUNDLED_TEST_PYTHON:-/Applications/Young Router.app/Contents/Resources/Core/runtime/bin/python}"
if [[ -z "${LITELLM_TEST_PYTHON:-}" && -x "$bundled_python" ]] \
  && "$bundled_python" -c 'import sys; from importlib.metadata import version; import pytest, yaml, litellm; raise SystemExit(0 if version("litellm") == sys.argv[1] else 1)' "$LITELLM_VERSION" >/dev/null 2>&1; then
  LITELLM_TEST_PYTHON="$bundled_python"
fi
if [[ -n "${LITELLM_TEST_PYTHON:-}" ]]; then
  TEST_COMMAND=("$LITELLM_TEST_PYTHON")
  export LITELLM_TEST_PYTHON
  export PYTHON="$LITELLM_TEST_PYTHON"
elif command -v uv >/dev/null 2>&1; then
  TEST_COMMAND=(
    uv run --no-project --python 3.12
    --with "litellm[proxy]==$LITELLM_VERSION"
    --with-requirements scripts/runtime/proxy-requirements.txt
    --with "fastapi==0.140.3"
    --with PyYAML --with Pillow --with pytest
    python
  )
else
  echo "A supported Python 3.11+ test runtime is required. Install uv or set LITELLM_TEST_PYTHON." >&2
  exit 1
fi

if ! "${TEST_COMMAND[@]}" - <<'PY'
import sys
import pytest
raise SystemExit(0 if sys.version_info >= (3, 11) else 1)
PY
then
  echo "Young Router tests require Python 3.11+ with pytest. Set LITELLM_TEST_PYTHON to a supported interpreter." >&2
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
  # Pass every word of the uv command through to each shard.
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
  # Accept pytest node IDs and the module.Class.method paths used by callers.
  case "$target" in
    *.py|*.py::*) [[ -f "${target%%::*}" ]] || target="tests/$target" ;;
    *)
      target="${target#tests.}"
      module="${target%%.*}"
      selector="${target#"$module"}"
      target="tests/$module.py${selector//./::}" ;;
  esac
  targets+=("$target")
done

exec env PYTHONPATH=.:tests "${TEST_COMMAND[@]}" -m pytest -p no:cacheprovider -v "${targets[@]}"
