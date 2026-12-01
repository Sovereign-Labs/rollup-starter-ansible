#!/usr/bin/env bash
# Smoke-test the API-key routes on a proxy_unlimited_domains host.
#
#   smoke-unlimited-domain.sh <host> <api_key> [public_host]
#
# Exits non-zero if any check fails. Sends only 3 unauthenticated requests so
# the failed-auth limiter (>10 per 5 s per IP -> 429) is never hit.
set -uo pipefail

if [[ $# -lt 2 ]]; then
    echo "usage: $0 <host> <api_key> [public_host]" >&2
    exit 2
fi
HOST=$1
KEY=$2
PUBLIC_HOST=${3:-}
BASE="https://$HOST"
failures=0

pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; failures=$((failures + 1)); }

# expect <status> <label> <curl args...>; leaves the body in $body.
# Labels never contain the key, so the output is safe to paste.
expect() {
    local want=$1 label=$2 out code
    shift 2
    out=$(curl -sS -m 15 -w $'\n%{http_code}' "$@") || { fail "$label: curl error"; body=""; return 1; }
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
for path in rollup/schema rollup/sync-status sequencer/ready; do
    expect 200 "GET /rpc/<key>/$path" "$BASE/rpc/$KEY/$path"
done

for path in "" /rpc; do
    if expect 200 "POST /rpc/<key>$path eth_blockNumber" "$BASE/rpc/$KEY$path" \
        -H 'Content-Type: application/json' --data "$eth_block_number"; then
        grep -q '"result"' <<<"$body" || fail "POST /rpc/<key>$path: no result field: ${body:0:200}"
    fi
done

expect 401 "GET /rpc/<bad_key>/ledger/slots/latest" "$BASE/rpc/BADKEY000/ledger/slots/latest"
expect 401 "GET /ledger/slots/latest (no key)" "$BASE/ledger/slots/latest"
expect 401 "GET /rpc/<key>/foo (unknown path)" "$BASE/rpc/$KEY/foo"

if [[ -n $PUBLIC_HOST ]]; then
    ours=$(slot_number "$ledger_body")
    if expect 200 "GET $PUBLIC_HOST/ledger/slots/latest" "https://$PUBLIC_HOST/ledger/slots/latest"; then
        theirs=$(slot_number "$body")
        if [[ -n $ours && -n $theirs ]] && (( ${ours} - ${theirs} <= 50 && ${theirs} - ${ours} <= 50 )); then
            pass "latest slot parity: $HOST=$ours $PUBLIC_HOST=$theirs"
        else
            fail "latest slot parity: $HOST=${ours:-?} $PUBLIC_HOST=${theirs:-?}"
        fi
    fi
fi

echo "$failures failure(s)"
(( failures == 0 ))
