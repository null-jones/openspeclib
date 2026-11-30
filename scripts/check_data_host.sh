#!/usr/bin/env bash
# Check that a data host serves an OpenSpecLib release the way the viewer reads it.
#
# The viewer's DuckDB-WASM reads collection files with HTTP Range requests: a
# HEAD request (`Range: bytes=0-`) for the file size, then byte ranges. Hosts
# that drop Content-Length from HEAD, or answer Range requests from a gzip copy,
# break that (see viewer/src/lib/data/remote.ts). This script asks the host the
# way browsers do and fails on any such answer.
#
# Usage:
#   scripts/check_data_host.sh BASE_URL VERSION [ORIGIN]
#
#   BASE_URL  the data host, e.g. https://data.elliej.dev (files at BASE_URL/v<VERSION>/<file>)
#   VERSION   the release, e.g. 0.2.0
#   ORIGIN    optional: the viewer's origin, e.g. https://elliej.dev; checks CORS for it
#
# Requirements: curl.

set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 ]]; then
    sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
    exit 2
fi

BASE="${1%/}/v$2"
ORIGIN="${3:-}"
failures=0

fail() {
    echo "  FAIL: $*"
    failures=$((failures + 1))
}

# Lower-case header names and drop carriage returns.
normalize() {
    tr -d '\r' | awk '{ i = index($0, ":"); if (i > 0) $0 = tolower(substr($0, 1, i)) substr($0, i + 1); print }'
}

# Response headers of a request.
headers() {
    curl -sS --max-time 60 -o /dev/null -D - "$@" | normalize
}

header() {
    # header NAME <<< "$headers": the value of NAME, or empty.
    sed -nE "s/^$1: *(.*)$/\1/p" | tail -1
}

status() {
    sed -nE 's/^HTTP\/[0-9.]+ ([0-9]{3}).*/\1/p' | tail -1
}

# details HEADERS URL: what answered a failed request, to tell an R2 error from a
# Cloudflare security rule (cf-mitigated, or a block page) and find it by cf-ray
# in the dashboard (Security -> Events).
details() {
    grep -E '^(server|cf-ray|cf-mitigated|cf-cache-status|content-type|x-amz-[a-z-]+):' <<<"$1" | sed 's/^/        /'
    local body
    body="$(curl -sS --max-time 60 -H 'Range: bytes=0-511' "$2" 2>&1 | head -c 512 | tr -s '\r\n\t ' ' ' |
        sed -E 's/<[^>]*>/ /g; s/ +/ /g' | cut -c1-300)"
    [[ -n "$body" ]] && echo "        GET body: $body"
    if grep -q '^cf-mitigated:' <<<"$1" || [[ "$body" == *"Just a moment"* ]]; then
        challenged=1
    fi
    return 0
}

challenged=0

origin_args=()
[[ -n "$ORIGIN" ]] && origin_args=(-H "Origin: $ORIGIN")
# "${origin_args[@]}" fails under set -u in bash 3.2 when empty.
with_origin() {
    "$@" ${origin_args[@]+"${origin_args[@]}"}
}

echo "==> $BASE/checksums.txt"
echo "    from $(curl -sS --max-time 10 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null | sed -n 's/^ip=//p') (this machine's public IP)"
if ! checksums="$(curl -sSf --compressed --max-time 60 "$BASE/checksums.txt")"; then
    echo "  FAIL: checksums.txt is missing; is release $2 uploaded?"
    exit 1
fi
files=()
while IFS= read -r f; do files+=("$f"); done < <(awk '{ sub(/^\*/, "", $2); print $2 }' <<<"$checksums" | grep '\.parquet$' || true)
if [[ ${#files[@]} -eq 0 ]]; then
    echo "  FAIL: checksums.txt lists no .parquet files"
    exit 1
fi

for file in "${files[@]}"; do
    url="$BASE/$file"
    echo "==> $url"
    before=$failures

    # 1. DuckDB's size check, as Chrome sends it (Chrome asks for no compression with a Range header).
    h="$(with_origin headers -I -H 'Accept-Encoding: identity' -H 'Range: bytes=0-' "$url")"
    code="$(status <<<"$h")"
    length="$(header content-length <<<"$h")"
    if [[ "$code" != 200 && "$code" != 206 ]]; then
        fail "HEAD answered $code"
        details "$h" "$url"
        continue
    fi
    if [[ -z "$length" || "$length" -le 0 ]]; then
        fail "HEAD has no Content-Length (DuckDB cannot learn the file size)"
        continue
    fi
    if [[ -n "$(header content-encoding <<<"$h")" ]]; then
        fail "HEAD is content-encoded: $(header content-encoding <<<"$h")"
    fi

    # 2. The last 4 bytes, as Firefox and Safari send it (they accept gzip with a Range header).
    tmp="$(mktemp)"
    h="$(with_origin curl -sS --max-time 60 -o "$tmp" -D - -H 'Accept-Encoding: gzip, deflate, br, zstd' \
        -H 'Range: bytes=-4' "$url" | normalize)"
    magic="$(head -c 4 "$tmp")"
    bytes="$(wc -c <"$tmp" | tr -d ' ')"
    rm -f "$tmp"
    code="$(status <<<"$h")"
    [[ "$code" == 206 ]] || fail "Range request answered $code, not 206"
    [[ -z "$(header content-encoding <<<"$h")" ]] || fail "Range response is content-encoded: $(header content-encoding <<<"$h")"
    [[ "$bytes" == 4 && "$magic" == PAR1 ]] || fail "last 4 bytes are not the Parquet magic PAR1 ($bytes bytes received)"
    total="$(header content-range <<<"$h" | sed -nE 's/.*\/([0-9]+)$/\1/p')"
    [[ "$total" == "$length" ]] || fail "Content-Range total ($total) differs from the HEAD Content-Length ($length)"

    # 3. CORS for the viewer's origin.
    if [[ -n "$ORIGIN" ]]; then
        allow="$(header access-control-allow-origin <<<"$h")"
        [[ "$allow" == "$ORIGIN" || "$allow" == '*' ]] || fail "no Access-Control-Allow-Origin for $ORIGIN (got '${allow}')"
        pre="$(headers -X OPTIONS -H "Origin: $ORIGIN" -H 'Access-Control-Request-Method: GET' \
            -H 'Access-Control-Request-Headers: range' "$url")"
        allowed="$(header access-control-allow-headers <<<"$pre" | tr '[:upper:]' '[:lower:]')"
        [[ "$allowed" == *range* || "$allowed" == '*' ]] || fail "the CORS preflight does not allow the Range header"
    fi

    [[ $failures -eq $before ]] && echo "  ok: $length bytes, Range reads work"
done

if [[ $challenged -eq 1 ]]; then
    cat <<'HINT'

Cloudflare challenged these requests (cf-mitigated / "Just a moment..."). The viewer's
fetch and DuckDB requests, and any script, cannot solve a challenge, so the data host
must never issue one. Look up the cf-ray in the Cloudflare dashboard (Security -> Events)
to see which feature did. Bot Fight Mode cannot be skipped on the Free plan: turn it off
(Security -> Bots). Otherwise add a WAF custom rule that skips security for the data host.
See docs/publishing.md, "R2 data host", step 4.
HINT
fi

if [[ $failures -gt 0 ]]; then
    echo "$failures problem(s) found"
    exit 1
fi
echo "All ${#files[@]} collection files are readable with Range requests."
