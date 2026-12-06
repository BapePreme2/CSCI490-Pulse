# Pulse architecture

How the pieces of Pulse fit together, what happens to a metric from the
moment an agent reads it to the moment an alert email goes out, and why it
was built this way. Each section links to the README that covers its part
in full detail; this page is the map.

- [The system at a glance](#the-system-at-a-glance)
- [Components](#components)
- [Flow 1: a metric's path into Postgres](#flow-1-a-metrics-path-into-postgres)
- [Flow 2: from stored samples to a notification](#flow-2-from-stored-samples-to-a-notification)
- [The alert state machine](#the-alert-state-machine)
- [Data model](#data-model)
- [What the agent reports](#what-the-agent-reports)
- [Design decisions](#design-decisions)
- [Security model](#security-model)
- [Known limits](#known-limits)
- [Technology](#technology)

## The system at a glance

```mermaid
flowchart LR
  subgraph hosts["Monitored hosts"]
    A1["pulse-agent<br/>host 1"]
    A2["pulse-agent<br/>host 2"]
    AN["pulse-agent<br/>host N"]
  end

  subgraph api["Ingest API: one uvicorn process"]
    AUTH["API-key middleware"]
    W["POST /metrics<br/>validate and write"]
    R["Dashboard endpoints<br/>/hosts /rules /alerts"]
    EV["Rule evaluator<br/>background thread"]
    NT["Notifier<br/>one thread per channel"]
  end

  DB[("PostgreSQL")]
  DASH["Dashboard<br/>React, in the browser"]
  SMTP["SMTP server"]
  SLACK["Slack incoming webhook"]

  A1 -->|"HTTPS, Bearer key"| AUTH
  A2 -->|"HTTPS, Bearer key"| AUTH
  AN -->|"HTTPS, Bearer key"| AUTH
  AUTH --> W
  W -->|"one transaction per batch"| DB
  DASH -->|"REST, polls every 5s"| R
  R --> DB
  EV -->|"every 10s"| DB
  EV -->|"after commit"| NT
  NT --> SMTP
  NT --> SLACK
```

Three programs and a database:

1. **The agent** runs on every machine being monitored. Every 10 seconds it
   reads CPU, load, memory, disk, network, and listening-port data from the
   operating system and pushes it to the API. It needs no inbound ports.
2. **The ingest API** receives those batches and writes them to Postgres. The
   same process serves the dashboard's read and rule-management endpoints,
   runs the alert rules against the stored data every 10 seconds, and sends
   email and Slack notifications when an alert fires or resolves.
3. **The dashboard** is a single-page React app that runs in the browser and
   calls the API directly: a fleet overview, a page per host with live tiles
   and history charts, the alert history, and the alert-rule editor.
4. **PostgreSQL** holds everything: hosts, samples, rules, and alerts,
   including the alert state machine's state. Nothing important lives only
   in a process's memory, so restarting the API loses nothing.

## Components

| Component | Code | What it does | Detail |
| --- | --- | --- | --- |
| Agent | `agent/pulse_agent/` | Collectors read the OS through `psutil`; `MetricBuffer` batches and retries; `HttpSender` posts to the API | [`agent/README.md`](../agent/README.md), [`agent/DEPLOY.md`](../agent/DEPLOY.md) |
| Ingest API | `ingest/pulse_ingest/app.py`, `auth.py`, `schemas.py` | FastAPI app: API-key check, request validation, every endpoint | [`ingest/README.md`](../ingest/README.md) |
| Storage layer | `ingest/pulse_ingest/store.py`, `migrations/` | Every SQL query, the write path, the connection pool (1-10 connections) | [Write path](../ingest/README.md#write-path), [Database schema](../ingest/README.md#database-schema) |
| Rule evaluator | `ingest/pulse_ingest/alerts.py` (`RuleEvaluator`, `evaluate`) | Background thread: reads each rule's sliding windows and decides which series are breaching | [Rule evaluation](../ingest/README.md#rule-evaluation) |
| Alert tracker | `ingest/pulse_ingest/alerts.py` (`AlertTracker`, `plan_transitions`) | The state machine: opens, fires, and resolves alerts in Postgres | [Alerts](../ingest/README.md#alerts-state-machine) |
| Anomaly detection | `ingest/pulse_ingest/anomaly.py` | Rolling mean and standard deviation per series, used by anomaly rules and chart markers | [Anomaly baseline](../ingest/README.md#anomaly-baseline-anom-01) |
| Notifier | `ingest/pulse_ingest/notify.py` | Formats and sends email (SMTP) and Slack (webhook) messages, each from its own thread | [Notifications](../ingest/README.md#notifications-notify-01-notify-02) |
| Dashboard | `dashboard/src/` | Fleet, host, alerts, and rules pages; API client; plain-SVG charts | [`dashboard/README.md`](../dashboard/README.md) |
| Scripts | `scripts/` | Dev database, one-command demo, test fleet, smoke test | [Setup](setup.md), [Run-book](runbook.md) |

## Flow 1: a metric's path into Postgres

```mermaid
sequenceDiagram
  participant C as Collectors
  participant B as MetricBuffer
  participant S as HttpSender
  participant API as Ingest API
  participant PG as Postgres

  loop every interval_seconds (default 10s)
    C->>B: metrics, each tagged host + environment
    B->>S: flush, unless still backing off
    S->>API: POST /metrics, up to 1000 metrics per request
    API->>API: check Bearer key, else 401
    API->>API: validate the whole batch, else 422
    API->>PG: one transaction: upsert host, upsert metric names, insert samples
    PG-->>API: committed
    API-->>S: 202 accepted, stored, new_host
    S-->>B: delivered, clear the buffer
  end
```

1. **Collect.** Each collector returns `Metric` objects (name, value, unit,
   tags, timestamp). Rates such as disk throughput and network bytes are
   computed from the difference between two readings of the kernel's
   cumulative counters, so they appear from the second cycle on.
2. **Label.** `PulseAgent.collect_once()` adds the `host` tag and the
   optional `environment` tag to every metric, last, so a configured tag can
   never override them.
3. **Buffer and send.** `MetricBuffer` holds everything not yet delivered.
   A failed send (network error, timeout, `5xx`, `401`) keeps the metrics
   and retries with exponential backoff from 1s up to 60s. A `400`/`413`/
   `422` drops the batch, since resending it can never succeed and would
   block everything behind it. If the API stays down long enough to fill
   the buffer (100 collection cycles by default, about 16 minutes), the
   oldest cycle is dropped for each new one so the agent's memory stays
   bounded.
4. **Authenticate.** Middleware checks the `Authorization: Bearer` key
   against `PULSE_API_KEYS` before the body is even read, in constant time,
   and rejects every request if no keys are configured.
5. **Validate.** Pydantic checks the batch (1-5000 metrics, finite values,
   at most 20 string tags, no unknown fields). One bad metric rejects the
   whole request with a `422` that points at it.
6. **Write.** One transaction upserts the host row (its first batch
   registers it; every batch refreshes `last_seen_at`), upserts the
   distinct `(name, unit)` pairs, and inserts the samples with
   `ON CONFLICT DO NOTHING` against the samples' natural key. A batch the
   agent resends after a lost response is stored once.

## Flow 2: from stored samples to a notification

```mermaid
sequenceDiagram
  participant EV as RuleEvaluator
  participant PG as Postgres
  participant T as AlertTracker
  participant N as Notifier
  participant OUT as SMTP and Slack

  loop every PULSE_ALERT_INTERVAL_SECONDS (default 10s)
    EV->>PG: rule_series(): every enabled rule's matching series and sliding window
    PG-->>EV: windows of recent samples
    EV->>EV: evaluate(): breaching? sustained? since when?
    EV->>T: evaluations
    T->>PG: load open alerts
    T->>T: plan_transitions(), a pure function
    T->>PG: apply every change in one transaction
    T->>N: fired and resolved changes, only after commit
    N-)OUT: send on the channel's own thread, retry after 5s and 30s
  end
```

1. **Match and fetch.** One query finds every series (host + tag set) each
   enabled rule watches, filtered by the rule's `host` and `tag_filter`, and
   returns that series' samples from `duration_seconds + 30s` before its
   latest sample. Only series that reported in the last 30 seconds are
   included, so a host that went dark isn't judged forever on its last
   value. Host-down rules are the exception: a second query returns every
   host they watch with its silence, the seconds since the API last heard
   from it, as a one-point series.
2. **Evaluate.** For each series, `evaluate()` walks back from the latest
   sample to find the current breaching run. The run ends at a sample back
   within the threshold, or at a gap of more than 30s. The breach is
   *sustained* once the run spans `duration_seconds`, measured in sample
   timestamps. An anomaly rule first turns each sample into its distance
   from the series' baseline, in standard deviations, and then applies
   exactly the same logic.
3. **Transition.** `plan_transitions()` compares the evaluations with the
   alerts already open and returns the changes, following the state machine
   below. It touches no database, so every transition is unit-tested on its
   own.
4. **Persist, then announce.** `AlertTracker` writes the changes in one
   transaction and only then hands each `fired` or `resolved` change to the
   notifier, so nothing is announced that didn't make it into the database.
   The notifier sends from one thread per channel, so a slow mail server
   never delays rule evaluation or the Slack message.

## The alert state machine

Each (rule, series) pair is in one of these states. "OK" has no row; the
other three are the `state` column of `alerts`.

```mermaid
stateDiagram-v2
  direction LR
  OK --> Pending: latest sample breaches
  OK --> Firing: breach already held for the duration
  Pending --> Firing: breach held for duration_seconds
  Pending --> OK: recovers first, row deleted
  Firing --> Resolved: recovered, or no longer evaluated
  Resolved --> OK
```

- An email and a Slack message go out on entering **Firing** and on entering
  **Resolved**, and at no other time.
- A pending alert that recovers never fired, so it is deleted rather than
  resolved. Every resolved row is an alert that really fired, which is
  exactly what the alert history page lists.
- `resolve_reason` is `recovered` when the value came back within the
  threshold (for a host-down rule, when the host reported again), and `not_evaluated` when the series stopped being evaluated:
  the host went quiet, or the rule was disabled, edited, or deleted. Pulse
  never reports a host that went dark as having recovered.
- For 90 seconds after the API starts, or after the database comes back, an
  enabled rule's alert that wasn't evaluated is held instead of resolved.
  Agents are still delivering their buffered data then, and without the hold
  every API restart re-fired every alert. Found running the MVP against a
  test fleet ([`docs/ops-03-stability-run.md`](ops-03-stability-run.md)).

The full transition table is in
[`ingest/README.md`](../ingest/README.md#alerts-state-machine).

## Data model

```mermaid
erDiagram
  hosts ||--o{ metric_values : reports
  metrics ||--o{ metric_values : defines
  hosts |o--o{ alert_rules : "scopes, null means fleet-wide"
  alert_rules |o--o{ alerts : raises
  hosts ||--o{ alerts : "fires on"

  hosts {
    bigint id PK
    text hostname UK
    timestamptz first_seen_at
    timestamptz last_seen_at
  }
  metrics {
    bigint id PK
    text name
    text unit
  }
  metric_values {
    bigint host_id FK
    bigint metric_id FK
    timestamptz ts
    float8 value
    jsonb tags
  }
  alert_rules {
    bigint id PK
    text name
    text kind
    text metric_name
    text operator
    float8 threshold
    int duration_seconds
    int baseline_seconds
    bigint host_id FK
    jsonb tag_filter
    bool enabled
  }
  alerts {
    bigint id PK
    bigint rule_id FK
    bigint host_id FK
    jsonb tags
    text state
    timestamptz pending_since
    timestamptz fired_at
    timestamptz resolved_at
    text resolve_reason
  }
```

(`alerts` also keeps a copy of its rule's name and condition, and the last
value and baseline it was evaluated against; columns left out above for
space.)

- **`metric_values` is the time series.** One row per sample. Its unique
  index on `(host_id, metric_id, ts, tags)` is both the index every
  host + metric + time-range query uses and the guard that makes resends
  harmless. There is no surrogate key. A second index, on `(metric_id, ts)`,
  serves the rule evaluator, which reads one metric's recent samples across
  every host.
- **Tags are JSONB.** A metric fans out into series by its tags (`core`,
  `mount`, `device`, `interface`, `window`, `port`, ...), so a new kind of
  series needs no schema change. The `host` tag is dropped before storing,
  since `host_id` already says it.
- **Deletes are deliberate.** Deleting a host cascades to its samples, its
  alerts, and its host-specific rules. Deleting a rule sets its alerts'
  `rule_id` to null instead, so the alert history survives.
- **The database checks the rules too.** Operators, finite thresholds,
  duration ranges, anomaly-rule sign rules, and each alert state's required
  timestamps are `CHECK` constraints, and a partial unique index allows at
  most one open alert per rule and series. A bad row can't get in by any
  path, API or not.
- **Migrations** are numbered SQL files in `ingest/migrations/`, applied in
  order by `python -m pulse_ingest.migrate`, each in its own transaction.

## What the agent reports

Every metric also carries the agent's `environment` tag (if set) and any
configured `tags`.

| Metric | Unit | Series per host |
| --- | --- | --- |
| `cpu.usage` | percent | one overall (no `core` tag), plus one per `core` |
| `load.avg` | load | `window` = `1m`, `5m`, `15m` |
| `memory.total`, `.used`, `.free`, `.available`, `.swap_used`, `.swap_free` | MB | one each |
| `disk.usage` | percent | one per `mount` (with its `device`) |
| `disk.free` | GB | one per `mount` |
| `disk.read_throughput`, `disk.write_throughput` | MB/s | one per block `device` |
| `disk.read_iops`, `disk.write_iops` | ops/s | one per block `device` |
| `network.bytes_sent`, `network.bytes_recv` | MB/s | one per `interface` |
| `network.packets_sent`, `network.packets_recv` | pkts/s | one per `interface` |
| `network.errors`, `network.drops` | errors/s, drops/s | one per `interface` |
| `network.listening_port` | bool (always 1) | one per listening socket: `protocol`, `address`, `port`, `process`, and `exposed` if it is |
| `network.listening_ports` | count | one |
| `network.exposed_services` | count | one: sensitive ports reachable from other machines |

The semester plan's metrics catalog lists everything Pulse *could*
collect; this table is what it collects today. A host sends about 50 to 90
series per report: 50 from each test-fleet container, about 90 from the
development machine (more cores, disks, and listening ports).

## Design decisions

**Push, not pull.** Agents send to the API, rather than the API scraping
each host the way Prometheus does. A monitored host needs no open inbound
port and no firewall change, only outbound HTTPS, and a host behind NAT or
on a laptop works the same as a server. The cost is that the API learns a
host is gone only by noticing silence, which is what the 30-second offline
threshold is for.

**Idempotent ingestion.** The agent retries until a batch is acknowledged,
so the API will sometimes see the same batch twice (for example, when the
response is lost after the write committed). The natural-key index with
`ON CONFLICT DO NOTHING` makes that harmless, which let the agent's retry
logic stay simple: resend anything not confirmed.

**Postgres for time series.** One database the project already needed for
hosts, rules, and alerts, with JSONB for tags and transactions that cover a
whole batch or a whole evaluation cycle. A dedicated time-series database
(TimescaleDB, InfluxDB) would compress and downsample better at large
scale. At this project's scale two indexes answer every query the dashboard
and evaluator make, in time that doesn't grow with history: the OPS-06 load
test ([results](ops-06-load-test.md)) measured one API process keeping up
with 1,500 hosts and the dashboard's polled queries at 2 to 12 ms over 15.5
million samples. Storage is where it costs: about 270 MB per host per day.

**Sustained duration from sample timestamps.** "CPU > 80% for 5 minutes" is
measured with the samples' own timestamps in the stored history, not by
counting evaluation cycles in memory. So it doesn't depend on how often the
evaluator runs, and an API restart in the middle of a breach doesn't reset
it.

**State in the database, decisions in a pure function.** Open alerts are
rows, so a restart resumes instead of re-firing everything (which would
mean duplicate notifications). The decision of what changes is
`plan_transitions()`, which takes the open alerts and this cycle's
evaluations and returns changes without touching I/O, so the state machine
is tested exhaustively with plain data.

**Not evaluated is not recovered.** If a firing series disappears, the
honest answer is "we don't know," not "it recovered." The resolve reason
carries that through to the email, the Slack message, and the dashboard,
which all say plainly that a `not_evaluated` alert did not recover.

**Anomaly baselines freeze when an alert opens.** A rolling baseline
absorbs a sustained spike within minutes, after which the spike no longer
looks unusual. An anomaly alert therefore keeps the baseline from before the
anomaly began and resolves only once the value returns to that normal.
Testing against a real CPU spike showed the problem: without this, an alert
"recovered" after 5 seconds with the CPU still at 98.6%.

**Ports as numbers.** Listening ports are sent as ordinary numeric series
(value 1 per socket, details in tags, plus a count), so the security checks
needed no new endpoint, table, or schema change, and an ordinary threshold
rule (`network.exposed_services > 0`) alerts on an exposed service.

**One process, by design.** The evaluator runs inside the API process
rather than as a separate service, which keeps deployment to a single
`uvicorn` command. The trade-off is that only one API process may run (see
[Known limits](#known-limits)).

## Security model

| Boundary | Protection |
| --- | --- |
| Agent → API | Bearer API key on every `POST /metrics`, from `PULSE_API_KEYS` (comma-separated, so keys rotate without downtime). Checked before the body is parsed, in constant time; fails closed with no keys configured. The agent warns if its endpoint is plain `http://` to a non-local host. |
| Agent config | Holds the API key: `chmod 600`, owned by the agent's own unprivileged system user. `config.yaml` is gitignored. |
| Server secrets | In the Compose stack (OPS-08), the database password, API keys, password hash, and session secret live only in `.env` (gitignored, `chmod 600`), and Compose refuses to start without them rather than falling back to defaults. Postgres and the API listen only on the stack's own Docker network. |
| Browser → proxy | In the container images (OPS-07), Caddy serves the dashboard and the API on one origin, so there's no CORS and the session cookie is first-party. With a domain set it serves HTTPS with a certificate it renews itself. It replaces any `X-Forwarded-*` headers a client sends, and sets `Content-Security-Policy` (same-origin only), `X-Frame-Options: DENY`, and `nosniff`. The API's port isn't published; only the proxy reaches it. |
| Dashboard → API | One admin account (SEC-03/SEC-04). The password is stored only as an scrypt hash; signing in sets an HttpOnly, SameSite=Lax session cookie holding an HMAC-signed, expiring token (12 h by default), which every dashboard and rule endpoint requires, along with `/docs` and any unknown path (an allowlist names the few public paths). Failed sign-ins are limited to 5 per address per 15 minutes. The cookie is `Secure` whenever the request came over HTTPS. Changing the password or `PULSE_SESSION_SECRET` signs everyone out, and Sign out revokes the token. With no password configured, sign-in is off and these endpoints are open (logged as a warning at startup), for local development only. CORS (`PULSE_CORS_ORIGINS`) controls which browser origins may read responses; it is not access control. |
| API → Slack | The webhook URL is a secret: never logged (only its host is), and names in messages are escaped so a rule called `<!channel>` can't ping a whole channel. |
| API → SMTP | STARTTLS by default, or implicit TLS (`none` only for a local test server); credentials from environment variables only. |
| Agent on the host | Runs as an unprivileged user with read-only access to system metrics. Root only adds the process names on other users' listening ports. |

## Known limits

- **One API process.** Each process runs its own evaluator, so
  `uvicorn --workers 4` would evaluate every rule four times and could send
  a notification twice. Scaling out would mean moving the evaluator into its
  own single process.
- **One account.** Dashboard sign-in has a single admin user, configured
  by environment variables: no per-user accounts, roles, or audit trail of
  who changed a rule.
- **Retention, but no downsampling.** Samples are kept at full resolution
  until the nightly prune deletes them (STORE-04; 7 days by default, about
  2 GB per host at 90 series every 10 seconds). There's no long-term,
  lower-resolution history: a year of hourly averages would need a rollup
  table. Long chart ranges also send every sample (4.3 MB for 24 hours of
  one host's CPU).
- **Capacity.** One API process keeps up with about 1,500 hosts reporting
  every 10 seconds, limited by its own Python CPU, and a rule-evaluation
  pass over 500 hosts takes 1.9 s with the load test's rule set
  ([OPS-06](ops-06-load-test.md)). Beyond that the API needs more
  processes, which first needs the evaluator moved into its own.
- **Hosts are only removed by hand.** A host that is switched off for good
  stays in the fleet list as offline until someone deletes it in SQL (see
  the run-book). A host-down rule stops watching it after 7 days of
  silence, closing any alert still firing on it.
- **Notifications are best effort.** Queued in memory, retried twice, and
  lost if the process dies before sending. One recipient list and one
  Slack channel for every rule.
- **Containers report the machine's CPU and memory.** `psutil` reads
  `/proc`, which containers share with their host. Disk and network are
  per-container. Run the agent on each real machine.

## Technology

| Layer | Choices |
| --- | --- |
| Agent | Python 3.10+, `psutil`, `requests`, PyYAML; packaged as a wheel, run under systemd or in Docker |
| API | Python 3.10+, FastAPI, Pydantic 2, uvicorn, psycopg 3 with `psycopg_pool` |
| Database | PostgreSQL 16 (Docker for development) |
| Dashboard | React 18, TypeScript, Vite 5, React Router 7; charts are hand-written SVG, no chart library |
| Tests | pytest (unit, Postgres integration, and real-process round trips), Vitest + Testing Library, an end-to-end smoke script |
