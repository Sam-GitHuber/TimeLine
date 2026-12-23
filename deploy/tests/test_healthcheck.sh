#!/usr/bin/env bash
# Tests for the disk alert in deploy/healthcheck.sh.
#
# Run it from anywhere:  ./deploy/tests/test_healthcheck.sh
# CI runs it in the "deploy-scripts" job (.github/workflows/main.yml).
#
# Runs the real script with a stub `df` and `curl` on PATH. The stub curl logs
# each URL and always reports the site as up.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/healthcheck-test.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT
FAILURES=0

cat >"$WORK/df" <<'EOF'
#!/usr/bin/env bash
[[ "$DF_USED" == none ]] && exit 1
echo "Filesystem 1024-blocks Used Available Capacity Mounted on"
echo "/dev/root 100 $DF_USED 0 $DF_USED% /"
EOF
cat >"$WORK/curl" <<'EOF'
#!/usr/bin/env bash
for last; do :; done
echo "$last" >>"$CURL_LOG"
[[ "$*" == *http_code* ]] && printf 200
exit 0
EOF
chmod +x "$WORK/df" "$WORK/curl"

# run <percent used> <disk ping url>; leaves the pinged URLs in $PINGS.
run() {
  printf 'PING_URL=https://ping/site\nDISK_PING_URL=%s\n' "$2" >"$WORK/env"
  : >"$WORK/log"
  DF_USED="$1" CURL_LOG="$WORK/log" PATH="$WORK:$PATH" \
    "$HERE/../healthcheck.sh" "$WORK/env" >"$WORK/out" 2>&1
  STATUS=$?
  PINGS="$(grep '^https://ping' "$WORK/log" | tr '\n' ' ')"
}

check() {
  if [[ "$2" == "$3" ]]; then
    echo "ok   $1"
  else
    echo "FAIL $1: expected '$3', got '$2'"
    FAILURES=$((FAILURES + 1))
  fi
}

run 69 https://ping/disk
check "below the limit reports healthy" "$PINGS" "https://ping/disk https://ping/site "
run 70 https://ping/disk
check "at the limit alerts, and the site is still checked" "$PINGS" "https://ping/disk/fail https://ping/site "
check "a full disk isn't a failed run" "$STATUS" 0
run 95 ""
check "with no disk check set up, only the site is reported" "$PINGS" "https://ping/site "
run none https://ping/disk
check "an unreadable disk sends no ping" "$PINGS" "https://ping/site "
check "and doesn't stop the site check" "$STATUS" 0

((FAILURES == 0)) || exit 1
