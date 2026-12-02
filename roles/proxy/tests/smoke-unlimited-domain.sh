#!/usr/bin/env bash
# Smoke-test the API-key routes on a proxy_unlimited_domains host.
#
#   PROXY_API_KEY=<api_key> smoke-unlimited-domain.sh <host|base_url> [public_host|base_url]
#
# A bare host means https://<host>; pass a full base URL (http://host[:port])
# for a proxy that is still HTTP-only. The key is read from the environment and
# handed to curl on stdin, so it never appears in a process argument list.
#
# Exits non-zero if any check fails. Sends only 2 unauthenticated requests so
# the failed-auth limiter (>10 per 5 s per IP -> 429) is never hit.
set -uo pipefail

if [[ $# -lt 1 || -z ${PROXY_API_KEY:-} ]]; then
    echo "usage: PROXY_API_KEY=<api_key> $0 <host|base_url> [public_host|base_url]" >&2
    exit 2
fi

base_url() {
    local url=$1
    [[ $url == *://* ]] || url="https://$url"
    echo "${url%/}"
}

KEY=$PROXY_API_KEY
BASE=$(base_url "$1")
PUBLIC_BASE=${2:+$(base_url "$2")}
failures=0

pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; failures=$((failures + 1)); }

# expect <status> <label> <url> [curl args...]; leaves the body in $body.
# Labels never contain the key, so the output is safe to paste.
expect() {
    local want=$1 label=$2 url=$3 out code
    shift 3
    out=$(curl -sS -m 15 -w $'\n%{http_code}' "$@" --config - <<<"url = \"$url\"") \
        || { fail "$label: curl error"; body=""; return 1; }
    code=${out##*$'\n'}
    body=${out%$'\n'*}
    if [[ $code == "$want" ]]; then
        pass "$label -> $code"
    else
        fail "$label -> $code (want $want): ${body:0:200}"
        return 1
    fi
}

slot_number() { grep -o '"number":[0-9]*' <<<"$1" | head -1 | cut -d: -f2; }

eth_block_number='{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}'

expect 200 "GET /rpc/<key>/ledger/slots/latest" "$BASE/rpc/$KEY/ledger/slots/latest"
ledger_body=$body
# healthcheck is outside the rpc/ledger/rollup/sequencer/modules families;
# the trailing slash checks that it does not change the route.
for path in rollup/schema rollup/sync-status sequencer/ready sequencer/ready/ healthcheck; do
    expect 200 "GET /rpc/<key>/$path" "$BASE/rpc/$KEY/$path"
done

for path in "" / /rpc /rpc/; do
    if expect 200 "POST /rpc/<key>$path eth_blockNumber" "$BASE/rpc/$KEY$path" \
        -H 'Content-Type: application/json' --data "$eth_block_number"; then
        grep -q '"result"' <<<"$body" || fail "POST /rpc/<key>$path: no result field: ${body:0:200}"
    fi
done

# A path the rollup does not serve is answered by the rollup, not the proxy.
expect 404 "GET /rpc/<key>/no-such-route" "$BASE/rpc/$KEY/no-such-route"

expect 401 "GET /rpc/<bad_key>/ledger/slots/latest" "$BASE/rpc/BADKEY000/ledger/slots/latest"
expect 401 "GET /ledger/slots/latest (no key)" "$BASE/ledger/slots/latest"

if [[ -n $PUBLIC_BASE ]]; then
    ours=$(slot_number "$ledger_body")
    if expect 200 "GET $PUBLIC_BASE/ledger/slots/latest" "$PUBLIC_BASE/ledger/slots/latest"; then
        theirs=$(slot_number "$body")
        if [[ -n $ours && -n $theirs ]] && (( ${ours} - ${theirs} <= 50 && ${theirs} - ${ours} <= 50 )); then
            pass "latest slot parity: $BASE=$ours $PUBLIC_BASE=$theirs"
        else
            fail "latest slot parity: $BASE=${ours:-?} $PUBLIC_BASE=${theirs:-?}"
        fi
    fi
fi

echo "$failures failure(s)"
(( failures == 0 ))
