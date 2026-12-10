# Observability migration: Telegraf + InfluxDB → Celestia infrastructure

This document assesses moving Sovereign rollup metrics off the Sovereign
observability stack (`*.sov-obs.xyz`) onto Celestia-managed infrastructure
(`celestiaorg/infrastructure`). It compares two scenarios:

- **Scenario A** — refactor the application so it is natively compatible with
  the Prometheus stack, and replace Telegraf with Grafana Alloy.
- **Scenario B** — keep Telegraf and the InfluxDB data model, and host InfluxDB
  on Celestia infrastructure.

Logs (Loki) and traces (OTLP) are already compatible with Celestia's backends
and are covered only where they interact with the metrics decision.

## Summary

| | Scenario A: Prometheus-native | Scenario B: InfluxDB on Celestia |
|---|---|---|
| Application changes | Large: every metric in `sov-metrics` is redesigned | None |
| Collector changes (this repo) | Replace Telegraf with Alloy | Change the InfluxDB URL and token |
| Celestia infra changes | Routing, labels, capacity review | New InfluxDB service to build and operate |
| Dashboards / alerts | Rewrite everything in PromQL | Unchanged (or moved as-is) |
| Data fidelity | Better than today once done | Same as today |
| Time to first value | Long | Short |
| Long-term fit with Celestia | Native — same stack as the rest of the fleet | A second time-series technology to maintain |
| Main risk | Size of the refactor and the rewrite | Flux has no future in InfluxDB 3; operating a one-off service |

**Recommendation:** use Scenario B as the landing zone to decommission
`sov-obs.xyz` quickly with no loss of data or alerting, and treat Scenario A as
the long-term target, executed incrementally per metric family. Do **not**
rely on the interim "Telegraf → Prometheus remote_write" conversion for
alerting: it silently loses data for event-style metrics (see
[Why a direct conversion is not enough](#why-a-direct-conversion-is-not-enough)).

---

## 1. Current state

### 1.1 Pipeline

```text
rollup / node-discovery ──influx line protocol (UDP/TCP :8094)──┐
host inputs (cpu, disk, procstat, …) ───────────────────────────┤
rollup HTTP checks, gas balance (inputs.http*) ─────────────────┼─► Telegraf ──► InfluxDB 2.x (sov-obs.xyz)
hyperlane agents (/metrics scraped by inputs.prometheus) ───────┤                  │
nginx VTS / stub_status (proxy hosts) ──────────────────────────┘                  ▼
                                                                         Grafana (Flux) + Grafana-managed alerts → PagerDuty
rollup OTLP logs/traces ──► Alloy ──► Loki / Tempo (sov-obs.xyz)
```

### 1.2 Metric producers

**Application (`sovereign-sdk`, crate `sov-metrics`).** A home-grown InfluxDB
line-protocol tracker, not a metrics library:

- ~70 distinct measurements (`sov_rollup_*`, `sov_celestia_adapter_*`,
  `sov_nomt_*`, `sov_sequencer_*`, `sov_proxy_*`, `sov_prover_*`, `sov_evm_*`,
  …) implemented as 74 `Metric` types, emitted from ~40 source files.
- Most metrics are **events**: one point per transaction, batch, slot, HTTP
  request, blob submission, etc., stamped with a nanosecond wall-clock
  timestamp at creation (`SubmittableMetric::now`).
- Points flow through a bounded in-process channel to a publisher that sends
  UDP/TCP datagrams to Telegraf. The queue drops on overflow and reports
  `sov_rollup_dropped_metrics`.
- RPC metrics are already **pre-aggregated in process** (`rpc_aggregator.rs`):
  one point per `(method, transport)` per window, plus capped individual points
  for slow calls. This was introduced because per-request points overwhelmed
  the pipeline — the same pressure Prometheus applies by design.
- Some fields are strings (`blob_iid`, `last_known_state`,
  `slowest_deserialization_key`, zkVM call metadata). Tags are kept bounded on
  purpose (comments in the code explicitly avoid cardinality explosions).
- zkVM guest metrics are produced in `influx_db_nonnative.rs` (non-native
  code path) and relayed by the host.
- `node-discovery` (proxy) reuses the same tracker and pushes `sov_proxy_*`.

**Telegraf inputs configured by this repo:**

| Input | Role | Purpose |
|---|---|---|
| `socket_listener` (UDP+TCP :8094) | common | Application line protocol |
| `cpu`, `mem`, `disk`, `diskio`, `system`, `swap`, `kernel`, `interrupts`, `processes`, `linux_sysctl_fs`, `mdstat`, `net`, `netstat` | common | Host metrics |
| `filecount` (recursive over `rollup_storage_dir`) | common | Storage growth |
| `procstat` (`pattern = "rollup"`, all fields) | common | Rollup process metrics |
| `internal` | common | Telegraf self-monitoring |
| `http_response` (`/sequencer/ready`, every 2s) | rollup | Readiness probe |
| `http` JSON (`sov_gas_balance`) | rollup | Sequencer gas-token balance |
| `prometheus` (validator / relayer `/metrics`) | hyperlane | Hyperlane agents (already Prometheus-native) |
| `nginx_vts`, `nginx` | proxy | Per-vhost / upstream / status metrics |
| `outputs.opentelemetry` (optional) | common | Extra OTLP/HTTP destination (relay chain) |

### 1.3 Consumers

From the `sov-observability` Grafana export:

- **Dashboards:** 16 of 18 production dashboards query InfluxDB —
  **289 Flux queries** and 15 InfluxQL queries. The repo dashboards also use
  Loki (25 references) and Tempo (9 references).
- **Alerts:** 20 Grafana-managed alert rules; **17 queries are Flux on
  InfluxDB**, 5 on Loki. They cover rollup health (tx success rate, in-flight
  blobs, Celestia balance, blob counts, NOMT occupancy, cluster service,
  snapshots), host disk (including a predictive disk-fill rule) and Hyperlane
  (agent liveness, relayer balance). Notifications go to PagerDuty.
- Alerts and dashboards are edited in the Grafana UI and exported, not
  provisioned from code.

## 2. Target: Celestia observability infrastructure

From `celestiaorg/infrastructure` (`ansible/monitoring`, `ansible/common`):

- **One stack per network** (corto, mocha, mainnet): Prometheus, Loki,
  Alertmanager, Grafana, OTEL Collector gateway, behind Caddy.
  Hostnames: `{prometheus,loki,otel,otel-grpc,grafana}.celestia-mocha.com` and
  `*.lunaroasis.net` for mainnet.
- **Prometheus 2.51.0**, `--web.enable-remote-write-receiver`, **no
  out-of-order window configured**. Retention 30d / 50 GB (mainnet 90d /
  200 GB). Shared by the whole Celestia fleet.
- **Ingest auth:** Caddy basic auth on write paths (`/api/v1/write`,
  `/loki/api/v1/push`, OTLP paths), user `telemetry`; a separate `reader`
  credential for reads. Eden has its own write user (`eden`) — the precedent
  for a dedicated Sovereign user.
- **Traces:** OTEL gateway → **Jaeger** (no Tempo).
- **Agents:** Alloy 1.5 scraping node_exporter and app `/metrics`, pushing via
  remote_write; journal logs to Loki.
- **Alerting:** Prometheus rule files in git
  (`ansible/monitoring/alert-rules/*.yml`), validated in CI with
  `promtool check rules` and `promtool test rules`; Alertmanager routes by
  `network` / `service` labels to Slack and PagerDuty (Eden is routed by
  `network=~"eden-(mocha|mainnet)"`).
- **Dashboards:** Grafana 12.4, provisioned from files and **read-only in the
  UI**.
- **Fleet-wide rules apply to every node_exporter series** without a service
  filter (`NodeDown`, `HighCpuUsage`, `HighDiskUsage`, `HighMemoryUsage`, …).
- **Precedent:** Celestia already ingests one Sovereign component, the
  Celestia adapter evaluator: `evaluator → UDP influx → Telegraf sidecar
  (outputs.prometheus_client) → Alloy scrape → Prometheus`. Their alert file
  documents the consequences: all `sov_celestia_adapter_*` series are
  last-value gauges, `rate()` / `histogram_quantile()` do not apply, liveness
  relies on `changes() == 0`, and there is no real `up` for the process.

## 3. Data-model differences that drive the impact

| Aspect | InfluxDB (today) | Prometheus (Celestia) |
|---|---|---|
| Unit of data | Point: measurement + tags + many typed fields | Sample: one float per series |
| Event data | Each event stored as its own point | Expected to be pre-aggregated (counters, histograms) |
| Timestamp precision | Nanoseconds | Milliseconds |
| Field types | float, int, bool, **string** | float only (strings dropped) |
| Late / old data | Accepted at any timestamp | Rejected if older than the series' last sample or outside the head window (~1h+) |
| Duplicate timestamp | Overwrites (ns collisions are rare) | Rejected or overwritten (ms collisions are common under load) |
| Liveness | Query last point | `up` per scrape target; 5-minute staleness |
| Counters / latency | `count()`, `mean()`, `percentile()` over raw points | `rate()`, `increase()`, `histogram_quantile()` over typed metrics |
| Query language | Flux / InfluxQL | PromQL |
| Cardinality cost | High-cardinality tags hurt, but per-database | Every label combination is a series in a **shared** TSDB |

## 4. Why a direct conversion is not enough

Pushing today's line protocol through Telegraf's
`prometheusremotewrite` serializer (the interim duplication that runs both
stacks in parallel) works for host metrics and periodic
gauges, but not for event metrics. Verified against Telegraf 1.40 and
Prometheus 2.51 source:

1. **Silent loss of events.** Timestamps are truncated to milliseconds. Two
   events with the same labels in the same millisecond collapse into one
   ("later value wins"). Out-of-order samples within a batch are dropped with
   only a trace log. Request, transaction and batch counts are undercounted
   under load.
2. **Batch poisoning.** Prometheus rejects the *entire* remote-write request
   (rollback, HTTP 400) if one sample is older than what it already stored.
   Event timestamps are taken before the multi-producer channel, so arrival
   order is not guaranteed. Telegraf retries 400s by default, so the output
   stalls until its buffer (50,000 metrics) overflows. After an outage longer
   than about an hour, buffered data is rejected as too old.
   Mitigation: `non_retryable_statuscodes = [400]` (drops the batch instead).
3. **String fields are dropped.**
4. **Metric names change** to `<measurement>_<field>`, every value becomes an
   untyped gauge, and Prometheus functions built for counters and histograms
   do not apply.

The adapter-evaluator precedent uses `outputs.prometheus_client` (scraped),
which avoids batch poisoning but keeps only the *last* value per series per
scrape — an even stronger form of the event-loss problem.

---

## 5. Scenario A — Refactor for the Prometheus stack

### 5.1 Target architecture

```text
rollup / node-discovery ── /metrics (pull) or OTLP metrics (push) ──┐
host (prometheus.exporter.unix = node_exporter) ────────────────────┤
process (prometheus.exporter.process) ──────────────────────────────┼─► Alloy ──remote_write──► Celestia Prometheus
probes (prometheus.exporter.blackbox) ──────────────────────────────┤      │
hyperlane /metrics, nginx VTS /format/prometheus ───────────────────┘      ├──► Celestia Loki (logs)
rollup OTLP logs/traces ───────────────────────────────────────────────────┴──► Celestia OTEL gateway → Jaeger
```

### 5.2 Application changes (`sovereign-sdk`)

This is the bulk of the work. Every `Metric` type is redesigned around
Prometheus types instead of being translated mechanically.

**Library choice**

| Option | Notes |
|---|---|
| OpenTelemetry metrics SDK (OTLP push) | The rollup already depends on `opentelemetry` 0.31 for traces and logs (`sov-modules-rollup-blueprint/.../telemetry.rs`). One SDK and one export path for all signals; Alloy receives OTLP on `127.0.0.1:4317` today. Use explicit-bucket histograms: exponential histograms become Prometheus native histograms, which are not enabled on Celestia's Prometheus. |
| `metrics` facade + `metrics-exporter-prometheus` | Lightweight, idiomatic in Rust, exposes `/metrics` for pull. Gives a real `up` signal per process. |
| `prometheus` crate | Mature, explicit registries; more boilerplate. |

Pull (`/metrics`) gives `up` and staleness for free; push (OTLP) avoids
opening a port and matches the existing trace/log path. Either is fine — pick
one and use it everywhere.

**Redesign rules**

| Today | Prometheus-native |
|---|---|
| One point per event with a duration field | Histogram (`_bucket`, `_sum`, `_count`) per bounded label set |
| One point per event used for counting | Counter (`_total`) |
| Periodic snapshot (queue depth, heights, balances, tokio runtime) | Gauge |
| Outcome as a field or tag | Bounded label (`outcome="success"`) on the counter / histogram |
| String fields (`blob_iid`, `last_known_state`, call metadata) | Drop, convert to a bounded label, or move to structured logs / trace attributes |
| Per-call slow-RPC points | Logs or trace exemplars; keep the histogram for latency |
| Units in names (`_us`) | Base units (`_seconds`, `_bytes`) per Prometheus conventions |

Other application work:

- Replace the UDP/TCP publisher, its queue, and `sov_rollup_dropped_metrics`.
  The RPC aggregator becomes unnecessary once RPC latency is a histogram.
- Decide how zkVM guest metrics (`influx_db_nonnative.rs`) reach the
  exporter.
- `node-discovery` and the Celestia adapter evaluator share `sov-metrics`, so
  they migrate with it. The evaluator's Telegraf sidecar on Celestia
  infrastructure can then be removed, and its alert rules simplified.
- Keep the line-protocol path behind a feature flag during the transition so
  the old stack keeps working while dashboards are rebuilt.

### 5.3 Collector changes (this repo)

Telegraf is replaced by Alloy, which is already installed by the common role
for logs and traces.

| Telegraf input | Alloy replacement | Notes |
|---|---|---|
| `socket_listener` | `prometheus.scrape` of the rollup `/metrics`, or `otelcol.receiver.otlp` → `otelcol.exporter.prometheus` | `otelcol.receiver.influxdb` exists (GA) but accepts the InfluxDB HTTP write API, not the UDP/TCP socket — not a drop-in |
| Host inputs (`cpu`, `mem`, `disk`, `net`, `mdstat`, …) | `prometheus.exporter.unix` (embedded node_exporter) | Metric names change to `node_*`. Celestia fleet rules will start evaluating Sovereign hosts (see 5.5) |
| `procstat` | `prometheus.exporter.process` | |
| `filecount` | node_exporter textfile collector or drop | Recursive per-directory series are a cardinality risk |
| `http_response` (`/sequencer/ready`) | `prometheus.exporter.blackbox` | |
| `http` JSON gas balance | Expose the balance as a gauge from the rollup | No generic JSON-to-metric component in Alloy |
| Hyperlane `inputs.prometheus` | `prometheus.scrape` | Already Prometheus-native: simpler than today |
| `nginx_vts` / `nginx` | `prometheus.scrape` of VTS `/format/prometheus`; stub_status via an nginx exporter | |
| `outputs.opentelemetry` (relay chain) | `otelcol.exporter.otlphttp` | Re-implement the optional extra destination in Alloy |
| `internal` | Alloy's own `/metrics` | |

The common, rollup, hyperlane and proxy roles all change. The Telegraf
installation and the InfluxData apt repository can then be removed.

### 5.4 Dashboards and alerts

- **Rewrite** 16 dashboards (~300 queries) and 20 alert rules in PromQL.
  Queries change in nature, not just syntax: Flux `count()` / `mean()` /
  `percentile()` over raw points become `increase()`, `rate()` and
  `histogram_quantile()` over typed metrics.
- **Where they live** — a decision to take:
  - *In `celestiaorg/infrastructure`*: rules-as-code with `promtool` tests,
    provisioned dashboards, Alertmanager routing. Consistent with the fleet,
    but every change goes through Celestia's repository and review.
  - *In a Sovereign Grafana* pointing at Celestia Prometheus with the
    `reader` credential: Sovereign keeps UI-driven workflows and Grafana-managed
    alerts, at the cost of a second Grafana to operate.
- **Liveness alerts** move from "no recent points" to `up == 0` (pull) or
  `absent_over_time()` (push).
- **Traces:** the 9 Tempo panels must move to Jaeger, or be dropped.

### 5.5 Labels, routing and multi-tenancy

- Add `network` and `service` labels to every Sovereign series (for example
  `service="sovereign"`, `network="sovereign-<deployment>"`), following the
  Eden pattern. Celestia dashboards and routing depend on them.
- **Alertmanager:** add a route for Sovereign labels to Sovereign's PagerDuty
  and Slack, placed before the default route. Otherwise Sovereign alerts page
  Celestia on-call.
- **Fleet rules:** once Sovereign hosts emit `node_*` metrics, Celestia's
  `common-alerts.yml` rules (CPU, memory, disk, `NodeDown`) evaluate them too.
  Either exclude Sovereign labels from those rules or route them to Sovereign.
- **Credentials:** request a dedicated write user instead of the shared
  `telemetry` credential, so access can be rotated and revoked independently.
  Data is readable by any holder of the network's `reader` credential.

### 5.6 Capacity

- Sovereign series land in Celestia's per-network Prometheus (50 GB / 30d,
  mainnet 200 GB / 90d) that also serves Celestia production alerting. A
  cardinality spike from Sovereign degrades Celestia monitoring.
- Measure the active-series count per Sovereign host before cut-over. The
  interim duplication on the current branch allows this today, for example
  `count by (host) ({host=~"<sovereign hosts>"})` through the `reader`
  credential.
- Review label bounds for `path`, `call_message`, `sequencer`, `method`,
  `directory` (filecount) and the per-CPU / per-IRQ host inputs.
- Retention drops to 30 days on mocha (90 on mainnet). Confirm the current
  InfluxDB retention and whether any analysis relies on longer history.

### 5.7 Which network?

Celestia stacks are per Celestia network. Sovereign deployments on mocha and
mainnet map naturally. Deployments on `mock_da` (devnets, soak tests,
benchmarks) have no natural home — decide whether they go to the mocha stack,
Celestia's dev stack (7d / 10 GB), or nowhere.

### 5.8 Plan

1. Agree on library, naming conventions, label policy, network mapping and
   alert ownership with the Celestia infra team.
2. Add a Prometheus exporter to `sov-metrics` alongside line protocol (feature
   flag). Migrate metric families by priority: those used by alerts first
   (tx success, in-flight blobs, Celestia balance, blob counts, NOMT
   occupancy, slot/batch processing), then dashboards, then the rest.
3. Ship Alloy collection (host, process, probes, app) in this repo, in
   parallel with Telegraf.
4. Rebuild alerts with `promtool` tests; run both alerting paths in parallel
   and compare firing history.
5. Rebuild dashboards.
6. Switch off line protocol, Telegraf and InfluxDB.

### 5.9 Assessment

**Benefits**

- One stack, one query language and one alerting system with the Celestia
  fleet; cross-correlation with Celestia node metrics in PromQL.
- Correct semantics: counters and histograms survive restarts, outages and
  load without losing events; `up` gives real liveness.
- Removes the custom UDP publisher, its drop counter and the RPC aggregator.
- Alerts become code with tests and review.
- No new service for Celestia to operate.

**Costs and risks**

- The largest change: ~70 measurements, ~40 source files, 16 dashboards,
  20 alerts, four Ansible roles.
- Loss of per-event detail and string fields; the investigations that rely on
  raw points must move to logs or traces.
- Shared-tenancy risks (cardinality, routing, read access) on Celestia's
  production monitoring.
- Shorter retention.
- A long dual-run period during which both stacks must be fed.

---

## 6. Scenario B — Host InfluxDB on Celestia infrastructure

### 6.1 Target architecture

```text
(unchanged producers) ──► Telegraf ──influxdb_v2──► InfluxDB on Celestia infra (behind Caddy, token auth)
                                                         │
                                                         ▼
                                     Grafana (Sovereign's, or Celestia's) + alerts → PagerDuty
rollup OTLP logs/traces ──► Alloy ──► Celestia Loki / OTEL gateway  (already wired)
```

### 6.2 Changes

**Application:** none.

**This repo:** point `influxdb_remote_url`, `influxdb_org`, `influxdb_bucket`
and `influxdb_token` at the new instance. The Celestia Prometheus output added
on the current branch can be removed.

**Celestia infrastructure (new work):**

- An `influxdb` role: InfluxDB 2.7 (to keep Flux), on the monitoring hosts or a
  dedicated host. Disk sizing from current `sov-obs.xyz` usage.
- Caddy vhost (`influx.<domain>`) with TLS; InfluxDB tokens for write and read,
  stored in 1Password like other credentials.
- Buckets and retention policies per environment.
- Backups (`influx backup`) and restore runbook.
- Monitoring of InfluxDB itself (it exposes `/metrics` — scrape it with Alloy
  into Celestia Prometheus) and alerts on disk, ingest errors, liveness.
- Decide whether one instance serves all networks (simplest; Sovereign data is
  not split by Celestia network today) or one per network.

**Historical data:** either migrate with `influx backup` / `influx restore`
from `sov-obs.xyz`, or start fresh and keep the old instance read-only until
its retention expires.

### 6.3 Grafana and alerting options

| Option | What changes | Trade-off |
|---|---|---|
| **B1 — keep Sovereign Grafana** | Datasource URL and token only | Dashboards and the 20 alerts keep working unchanged. Sovereign still operates a Grafana (or uses Grafana Cloud). Fastest path |
| **B2 — move to Celestia Grafana** | Add an InfluxDB datasource per Grafana; import dashboards as provisioned files | Dashboards become read-only code. Grafana-managed alerts are not the Celestia pattern (Prometheus rules + Alertmanager), so the 17 Flux alerts need a separate home or a rewrite |

Logs and traces are unaffected: Loki-based alerts (5) and panels move to
Celestia Loki as already configured; Tempo panels still need Jaeger.

### 6.4 Assessment

**Benefits**

- No application change, no loss of data fidelity, no dashboard or alert
  rewrite. Can be done in days rather than months.
- Isolated from Celestia's Prometheus: no cardinality or routing risk to the
  Celestia fleet.
- Keeps nanosecond precision, string fields and per-event analysis.

**Costs and risks**

- **Technology dead end.** Flux is in maintenance mode and is not supported by
  InfluxDB 3; 289 dashboard queries and 17 alert queries are Flux. Staying on
  InfluxDB 2.x postpones the rewrite rather than avoiding it.
- Celestia takes on a second time-series technology (install, upgrades,
  backups, capacity, on-call) used by a single tenant.
- No cross-querying with Celestia metrics; two alerting systems remain.
- Single-node InfluxDB OSS has no high availability.
- The application keeps its custom UDP pipeline and its known limits
  (queue drops, no real `up`).

---

## 7. Comparison

| Criterion | A — Prometheus-native | B — InfluxDB on Celestia |
|---|---|---|
| `sovereign-sdk` effort | Large | None |
| This repo effort | Medium (Telegraf → Alloy, four roles) | Small (variables) |
| Celestia infra effort | Small–medium (routing, labels, write user, capacity) | Medium (new service + ops) |
| Dashboards / alerts | Full rewrite | None (B1) or partial (B2) |
| Time to decommission `sov-obs.xyz` | Long | Short |
| Data fidelity | High (typed metrics) | High (raw events) |
| Per-event / string detail | Moved to logs / traces | Kept |
| Retention | 30d (90d mainnet), shared | Chosen per bucket |
| Impact radius on Celestia monitoring | Shared TSDB and routing | Isolated |
| Operational burden on Celestia | Low incremental | New service |
| Long-term sustainability | High | Low (Flux end-of-line) |

## 8. Recommendation

1. **Short term — Scenario B1.** Stand up InfluxDB 2.7 on Celestia
   infrastructure, migrate or freeze historical data, repoint Telegraf and
   the Sovereign Grafana datasource, and keep logs and traces on Celestia Loki
   and the OTEL gateway (already done on the current branch). This removes
   `sov-obs.xyz` metrics without losing alerting.
2. **Long term — Scenario A, incrementally.** Add a Prometheus/OTel exporter to
   `sov-metrics`, migrate alert-critical metric families first, and move each
   alert to Celestia's rules-as-code as soon as its metric exists. Decommission
   InfluxDB when the last Flux query is gone.
3. **Interim duplication** (current branch) is useful to observe Sovereign data
   in Celestia Prometheus and size cardinality, but must not back alerts. Add
   `non_retryable_statuscodes = [400]` to the remote-write output if it stays
   longer than a few days.

## 9. Decisions and open questions

- Who owns Sovereign alert rules and dashboards: Celestia's repository, or a
  Sovereign Grafana?
- Alertmanager routing and PagerDuty service for Sovereign alerts.
- Label policy (`network`, `service`) and mapping of `mock_da` deployments.
- Dedicated Sovereign write credential(s).
- Required retention for Sovereign metrics; current `sov-obs.xyz` retention and
  disk usage (needed to size Scenario B).
- Whether historical InfluxDB data must be migrated.
- Metrics library for `sov-metrics` (OTel SDK vs `metrics` facade).
- Fate of Tempo-based dashboards (Jaeger replacement or drop).

## Appendix: sources

| Fact | Source |
|---|---|
| Telegraf inputs and outputs | `roles/*/templates/telegraf*.conf.j2` (this repo) |
| Application metrics model | `sovereign-sdk/crates/full-node/sov-metrics/src/influxdb/{tracker,publisher,rpc_aggregator}.rs` |
| Existing OTel dependency | `sovereign-sdk/crates/module-system/sov-modules-rollup-blueprint/Cargo.toml`, `src/native_only/telemetry.rs` |
| Dashboards, alerts, datasources | `sov-observability/grafana-export/{dashboards,alerting,datasources}` |
| Celestia stack, versions, retention | `celestiaorg/infrastructure`: `ansible/monitoring/README.md`, `ansible/common/roles/prometheus/defaults/main.yml`, `ansible/monitoring/group_vars/monitoring_mainnet.yml` |
| Ingest auth | `ansible/common/inventory/hosts.{mocha-monitoring,mainnet}`, `ansible/common/roles/caddy/templates/Caddyfile.j2` |
| Alert CI and routing | `.github/workflows/alert-rules-check.yml`, `ansible/common/roles/alertmanager/templates/alertmanager.yml.j2`, `ansible/monitoring/alert-rules/common-alerts.yml` |
| Adapter-evaluator precedent | `ansible/monitoring/alert-rules/adapter-evaluator-mainnet-alerts.yml`, `ansible/common/roles/sovereign-adapter-evaluator/templates/telegraf.conf.j2` |
| Remote-write conversion behaviour | Telegraf v1.40.0 `plugins/serializers/prometheusremotewrite/prometheusremotewrite.go`; Prometheus v2.51.0 `storage/remote/write_handler.go` |
| Alloy components | Grafana Alloy docs: `otelcol.receiver.influxdb`, `prometheus.exporter.unix` |
