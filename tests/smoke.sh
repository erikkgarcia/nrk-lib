#!/usr/bin/env bash
# Smoke test for a built nrk-lib image: starts it, checks the basics, stops it.
# Usage: tests/smoke.sh <image>   (e.g. tests/smoke.sh nrk-lib:test)
# Used by GitHub Actions before an image is published; also runs locally.
set -u
IMAGE="${1:?usage: tests/smoke.sh <image>}"
NAME="nrk-lib-smoke-$$"
PORT="${SMOKE_PORT:-18097}"
PW="smoke-test-password"
B="http://127.0.0.1:$PORT"
WORK="$(mktemp -d)"
FAILS=0

cleanup() { docker rm -f "$NAME" >/dev/null 2>&1; rm -rf "$WORK"; }
trap cleanup EXIT

ok()   { echo "  ok    $1"; }
fail() { echo "  FAIL  $1"; FAILS=$((FAILS + 1)); }
check() {  # check <description> <expected> <actual>
  if [ "$2" = "$3" ]; then ok "$1"; else fail "$1 (expected $2, got $3)"; fi
}
code() { curl -s -o /dev/null -w '%{http_code}' -m 20 "$@"; }

mkdir -p "$WORK/config" "$WORK/shows" "$WORK/movies"
chmod 777 "$WORK"/*   # the container runs as uid 1000

echo "Starting $IMAGE"
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:8097" \
  -e PASSWORD="$PW" -e SHOWS_NAME="Test shows" \
  -v "$WORK/config:/config" -v "$WORK/shows:/shows" -v "$WORK/movies:/movies" \
  "$IMAGE" >/dev/null || { echo "could not start container"; exit 1; }

for _ in $(seq 1 30); do
  [ "$(code "$B/api/health")" = 200 ] && break
  sleep 1
done

echo "Checks:"
check "health answers"                     200 "$(code "$B/api/health")"
check "runs as a normal user (uid 1000)"   1000 "$(docker exec "$NAME" id -u)"
docker exec "$NAME" yt-dlp --version >/dev/null 2>&1 && ok "yt-dlp works" || fail "yt-dlp works"
docker exec "$NAME" ffmpeg -version >/dev/null 2>&1 && ok "ffmpeg works" || fail "ffmpeg works"
check "page without password is refused"   401 "$(code "$B/")"
check "page with wrong password is refused" 401 "$(code -u x:wrong "$B/")"
check "page with password loads"           200 "$(code -u "x:$PW" "$B/")"
check "icon is public"                     200 "$(code "$B/icon.svg")"
check "phone icon is public"               200 "$(code "$B/apple-touch-icon.png")"

STATUS="$(curl -s -m 20 -u "x:$PW" "$B/api/status")"
LIBS="$(echo "$STATUS" | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin)["libraries"])))' 2>/dev/null)"
check "only mounted libraries are offered" "movies,shows" "$LIBS"
NAMEV="$(echo "$STATUS" | python3 -c 'import json,sys; print(json.load(sys.stdin)["libraries"]["shows"])' 2>/dev/null)"
check "library name setting works"         "Test shows" "$NAMEV"

J=(-u "x:$PW" -d '{}')
check "command as plain text is blocked"   403 "$(code "${J[@]}" -H 'Content-Type: text/plain' "$B/api/jobs/clear")"
check "command from another site is blocked" 403 "$(code "${J[@]}" -H 'Content-Type: application/json' -H 'Origin: http://evil.example' "$B/api/jobs/clear")"
check "command from own page is allowed"   200 "$(code "${J[@]}" -H 'Content-Type: application/json' -H "Origin: $B" "$B/api/jobs/clear")"
check "command without password is refused" 401 "$(code -d '{}' -H 'Content-Type: application/json' "$B/api/jobs/clear")"
check "bad request size is rejected"       400 "$(code -u "x:$PW" -X POST -H 'Content-Type: application/json' -H 'Content-Length: -1' "$B/api/jobs/clear")"

# NRK itself: only a warning, so an NRK outage can't block a fix from being published.
HITS="$(curl -s -m 30 -u "x:$PW" "$B/api/search?q=bluey" | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("results", [])))' 2>/dev/null)"
if [ "${HITS:-0}" -gt 0 ]; then ok "NRK search answers ($HITS results)"; else echo "  WARN  NRK search gave no results (NRK down or blocked?)"; fi

if [ "$FAILS" -gt 0 ]; then
  echo "$FAILS check(s) failed. Container log:"
  docker logs "$NAME" 2>&1 | tail -20
  exit 1
fi
echo "All checks passed."
