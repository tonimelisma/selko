#!/usr/bin/env bash
# Check a running Selko against the health invariants in assert-health.sh.
#
# Usage:
#   ./scripts/check-health.sh <base-url>
#
# scripts/image-check.sh runs it against the container it starts, so the image
# is held to production's invariants before it ships. To read production's own
# health, sign in to the server as CLAUDE.md (Production) says.
set -uo pipefail

BASE_URL="${1:?usage: scripts/check-health.sh <base-url>}"
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CURL=(curl -fsS --max-time 30)
failures=0

fetch() {
    local path="$1"
    "${CURL[@]}" "${BASE_URL}${path}" 2>/dev/null
}

check() {
    local surface="$1" path="$2"
    local body
    if ! body="$(fetch "$path")"; then
        echo "FAIL  ${surface}: could not reach ${BASE_URL}${path}"
        failures=$((failures + 1))
        return
    fi
    if printf '%s\n' "$body" | "$PROJECT_ROOT/scripts/assert-health.sh" "$surface" >/dev/null 2>&1; then
        echo "OK    ${surface}"
    else
        echo "FAIL  ${surface}"
        printf '%s\n' "$body" | "$PROJECT_ROOT/scripts/assert-health.sh" "$surface" 2>&1 | sed 's/^/      /'
        failures=$((failures + 1))
    fi
}

echo "Checking ${BASE_URL}"
check root       /health
check work-state /health/ingestion
check ingestion  /health/ingestion
check egress     /health/egress

echo
if [ "$failures" -gt 0 ]; then
    echo "${failures} health invariant(s) failed at ${BASE_URL}"
    exit 1
fi
echo "All health invariants hold at ${BASE_URL}"
