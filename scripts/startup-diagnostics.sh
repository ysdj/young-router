# Shared by the full installer and dev-loop restart. The last launch may
# have failed; only bytes written by the replacement can explain this one.
startup_log_begin() {
  local root="${YOUNG_ROUTER_MACOS_PREVIEW_PROFILE_ROOT:-${YOUNG_ROUTER_HOME:-${LITELLM_RUNTIME_ROOT:-$HOME/.young-router}}}"
  STARTUP_LOG="$root/server.log"
  STARTUP_OFFSET=0
  if [[ -f "$STARTUP_LOG" ]]; then
    STARTUP_OFFSET="$(wc -c < "$STARTUP_LOG" || echo 0)"
  fi
  NEXT_STARTUP_CHECK=$((SECONDS + 1))
}

startup_log_check() {
  if [[ "$1" == poll ]]; then
    (( SECONDS >= NEXT_STARTUP_CHECK )) || return 1
    NEXT_STARTUP_CHECK=$((SECONDS + 1))
  fi
  python3 -I "$(dirname "$APP_PROCESSES")/../young_router/startup_diagnostics.py" \
    "$STARTUP_LOG" "$STARTUP_OFFSET" "$1"
}
