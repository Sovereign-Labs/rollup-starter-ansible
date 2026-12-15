# proxy role

OpenResty-based reverse proxy in front of a Sovereign rollup. Replaces the
proxy / observability / node-discovery surface of
[`ubuntu-evm-starter-script`](https://github.com/Sovereign-Labs/ubuntu-evm-starter-script).

## What it does

- Installs the apt-package OpenResty.
- Renders nginx config under `/usr/local/openresty/nginx/conf/`.
- Optionally obtains a Let's Encrypt cert via certbot (webroot challenge),
  with optional S3 backup of `/etc/letsencrypt/` (as a tarball) for
  zero-downtime replacement.
- Optionally builds dynamic `.so` modules (VTS metrics, GeoIP2 country blocking).
- Optionally builds and runs the `node-discovery` Rust service for automatic
  backend updates on Postgres topology changes.
- Telegraf input + optional Alloy log export + hourly-checked, size-capped (1G) logrotate.

## Routing

Implemented in `templates/conf.d/backend-select.lua.j2` (required from
`proxy-location.conf` and `secure-rpc-locations.conf`):

| Request | Target |
|---|---|
| `POST /sequencer/txs` | leader |
| `GET /sequencer/ready` | leader |
| WebSocket upgrades on `proxy_unlimited_domains` | leader |
| `POST /rpc` (or `POST /`, rewritten to `/rpc`) with `eth_sendRawTransaction*` | leader |
| Everything else, including WebSocket upgrades on `proxy_public_domains` | follower → leader |

Public WebSockets go to a follower so anonymous clients cannot send unrouted
reads to the leader over a socket. The follower rejects transaction
submissions, so public clients must submit transactions over HTTP. Subscriptions
may also lag slightly behind the leader's transaction responses. API-key
WebSockets stay on the leader, so trusted clients can submit over the socket and
get consistent subscriptions.

Trailing slashes are ignored when matching the table (`POST /sequencer/txs/`
goes to the leader too).

On `proxy_unlimited_domains`, `/rpc/<api_key>/<path>` is served exactly like
`/<path>` on a public domain, minus the rate limits: the prefix is stripped,
the table above is applied, and the rest of the URL is forwarded as the client
sent it. A bare `/rpc/<api_key>` is `/rpc`, like `/` on a public domain.
`roles/proxy/tests/smoke-unlimited-domain.sh` checks this against a live host.
The path segment after `/rpc/` is redacted in the access log and in logs
shipped by Alloy, but nginx writes the raw request line into the on-disk
`error.log` (upstream errors, buffered bodies), so that file can contain keys.

## Backend unavailable

With `proxy_node_discovery_enabled: true`, the proxy uses only addresses
advertised by node discovery. Before the first update or when the list is
empty, rollup requests fail immediately. With only followers available,
reads continue to work and requests requiring the leader fail.

Every such request gets HTTP 503 with `X-Sov-Error-Code: backend_unavailable`
and one of two fixed JSON bodies:

| Request | Body |
|---|---|
| JSON-RPC over HTTP (`POST /rpc`, `POST /`) | `{"jsonrpc":"2.0","id":null,"error":{"code":-32002,"message":"Backend unavailable","data":{"code":"backend_unavailable"}}}` ([EIP-1474 resource unavailable](https://eips.ethereum.org/EIPS/eip-1474#error-codes)) |
| REST and WebSocket handshakes | `{"status":503,"message":"Backend unavailable","details":{"code":"backend_unavailable"}}` |

The proxy does not parse the request to build the error. A batch gets the
single object above rather than an array, and `id` is always `null`, so match
on the status and header, not on the request ID. Clients treat the 503 as a
failed HTTP request, which most retry by default; some (jsonrpsee) discard the
body of a non-2xx response and report only the status.

The error means the proxy had no eligible address and did not forward the
request. A stale address can still produce a gateway error until discovery
withdraws it. Responses from a selected node, including HTTP 503, pass through
unchanged, without the header. Check the header before inferring an outage.

### Health

`/health` answers 200 `healthy`. On a new host with node discovery enabled it
answers 503 until node-discovery has read the cluster state from Postgres
once, and the role waits for that before finishing, so a failed play means the
proxy never became able to discover nodes. An empty cluster counts as a
successful read: `/health` reports that discovery works, not that a leader
exists.

The read needs the sequencer's tables, which the rollup creates when it first
starts. On a brand-new cluster the proxy can reach the wait (2 minutes) before
any node has started. The play then fails although nothing is wrong. The proxy
still turns healthy by itself once a node is up, but the tasks after the wait
have not run, so rerun the play or replace the host.

The signal is the `discovery_pending` key that the role's stub
`backends.generated.lua` sets in the `backend_cache` shared dict.
node-discovery's output removes every key it does not own, so the first update
clears it. A host that already has discovery output from an earlier run is
healthy immediately.

Run `python3 roles/proxy/tests/test_backend_unavailable.py` with Docker,
Jinja2 and PyYAML to exercise the proxy against local stub nodes.

## Domains

Two peer lists; each hostname appears in exactly one. Either may be empty;
at least one must be non-empty when `proxy_ssl_enabled` is true.

| Variable | Rate-limited? | API key required? |
|---|---|---|
| `proxy_public_domains` | yes | no |
| `proxy_unlimited_domains` | no (host-exempt) | yes — `/rpc/<api_key>[/<path>]`; other paths 401 |

A **single** multi-SAN Let's Encrypt cert covers
`proxy_public_domains + proxy_unlimited_domains`, stored under
`/etc/letsencrypt/live/<first-domain>/`. The role asserts:

- `proxy_unlimited_domains` and `proxy_api_keys` are both empty or both non-empty.
- The two lists do not overlap (nginx would silently drop one server block).
- `proxy_sealed_blocks_only_api_keys` is a subset of `proxy_api_keys`.

Requests made with a key in `proxy_sealed_blocks_only_api_keys` get the
`x-sov-sealed-blocks-only: true` header, so the rollup's EVM RPC serves them
only sealed blocks (no synthetic blocks for the in-progress batch). Use it for
indexers such as Blockscout, which would otherwise see a reorg on every
transaction. For WebSocket clients the header is set on the upgrade request and
applies to the whole connection.

### Pitfalls

- **List order picks the cert directory.** Reordering renames it on the next
  certbot run, so the next replacement re-issues via certbot once. The S3 backup
  is a single fixed-key tarball, so nothing is orphaned — the restored bundle's
  directory name just no longer matches and is rebuilt.
- **Restored certs use a small boot margin.** A replacement may not be able to
  complete HTTP-01 until after traffic shifts, so restored backups are accepted
  when they are valid for `proxy_cert_restore_min_valid_days` (default: 1), while
  newly issued or locally renewable certs still use the normal
  `proxy_cert_expiry_threshold_days` freshness gate (default: 30).
- **`proxy_unlimited_domains` is rate-exempt by `Host`** — valid API-key
  traffic is unmetered; failed-auth attempts remain per-IP throttled.
- **Only-unlimited deployments expose no anonymous endpoint.** With
  `proxy_public_domains` empty, no `server_name _;` catch-all is rendered, so
  raw-IP / unmatched-`Host` requests fall through to the secure server and get
  401 — the backend is never reachable without an API key.

## Key variables

See `defaults/main.yaml` and `vars/runtime_vars.yaml.template` for the full list.

- `proxy_rollup_leader_ip` and `rollup_http_port` — required for static routing only.
- `proxy_rollup_follower_ip` — optional for static routing, defaults to the leader.
- `proxy_cloudflare_real_ip` — trust `CF-Connecting-IP` from CF edge CIDRs.
- `proxy_rate_limit_*` — global rate limit knobs.
- `proxy_rate_limit_exempt_ips` — client IPs / CIDRs exempt from the proxy rate
  and connection limits. Requests from them, and requests on
  `proxy_unlimited_domains`, also carry `X-Sov-Rate-Limit-Exempt: true` to the
  rollup node, which gives them its exempt API limits (SDK versions with
  `runner.http_config.api_limits`). The proxy strips the header from all other
  requests.
- `proxy_websocket_conn_limit` — max concurrent public WebSockets per client IP
  (default 10; applied only when `proxy_rate_limit_enabled`).
- `proxy_http_conn_limit` — max concurrent public non-WebSocket requests per
  client IP (default 100; applied only when `proxy_rate_limit_enabled`).
- `proxy_cert_s3_bucket` + `proxy_cert_s3_region` — optional S3 cert backup
  (tarball at the bucket root, key `proxy_cert_s3_key`).
- `proxy_require_https_ready` — when SSL is on, fail the play if no valid cert
  came up (defaults to `proxy_ssl_enabled`) rather than silently serving HTTP.
  Set `false` for the first bootstrap run (DNS not yet pointed at the host).
- `proxy_node_discovery_enabled` — opt in to dynamic backends (Rust service).
- `proxy_vts_enabled` — opt in to per-vhost / per-upstream metrics (~5–10 min
  source build on first deploy).
- `proxy_geoip_enabled` — opt in to GeoIP2 country blocking; requires
  MaxMind credentials and `proxy_geoip_blocked_countries`. Cities listed in
  `proxy_geoip_allowed_cities` (GeoNames IDs) are exempt from the country block.

## Required collections

```sh
ansible-galaxy collection install -r requirements.yml
```

`community.crypto` is used for cert SAN validation. `community.postgresql` is
required by the rollup role when it provisions PostgreSQL locally.
