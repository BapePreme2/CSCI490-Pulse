# Pulse Ingest

Ingestion API and storage layer. Agents `POST` batches of metrics; the API
validates them and writes them to Postgres.

## Setup

```bash
scripts/dev-db.sh up                 # from the repo root: starts Postgres in Docker
cd ingest
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pulse_ingest.migrate       # applies migrations/*.sql
pytest                               # integration tests need the DB running
```

If the Docker container has stopped (e.g. after a reboot), `scripts/dev-db.sh
up` starts it again; the integration tests skip themselves when Postgres is
unreachable.

`tests/test_round_trip.py` is the end-to-end test: it launches the real API
and the real agent CLI as separate processes against a throwaway database. It
needs the agent installed too (`cd ../agent && python3 -m venv .venv && pip
install -e .`) and skips itself if `agent/.venv` is missing. It checks that:

- metrics from a running agent arrive in Postgres with sensible values,
  recent timestamps, and the configured tags;
- metrics the agent collects while the API is down are delivered after the
  API starts (the agent's retry buffer, across real processes);
- a wrong API key stores nothing while the agent keeps retrying;
- a rule fires from live agent data, and the API emails the fire and then
  the resolve to a throwaway local SMTP server, and posts both to a local
  stand-in for a Slack webhook. Notification settings in your own shell
  (`PULSE_SMTP_*`, `PULSE_ALERT_EMAIL_*`, `PULSE_SLACK_WEBHOOK_URL`) are
  ignored, so the tests never email a real inbox or post to a real channel.

For a quick check that a whole stack works, outside pytest, there's also
the [smoke test](#smoke-test-ops-02).

The database URL defaults to `postgresql://pulse:pulse@localhost:5432/pulse`
(dev-only credentials); override it with `PULSE_DATABASE_URL`.

## Run the API

```bash
cd ingest && source .venv/bin/activate
export PULSE_API_KEYS="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uvicorn pulse_ingest.app:app --reload      # http://127.0.0.1:8000
curl http://127.0.0.1:8000/health          # {"status":"ok","version":"0.1.0"}
```

FastAPI's interactive docs are served at `/docs`. `GET /health` is a liveness
check only; it does not touch the database.

## Authentication

Agent requests (`POST /metrics`) must send `Authorization: Bearer <key>`,
where `<key>` is the `api_key` from the agent's config. Valid keys come from
the `PULSE_API_KEYS` environment variable (comma-separated, so keys can be
rotated by listing the old and new one together).

```bash
curl -X POST http://127.0.0.1:8000/metrics \
  -H "Authorization: Bearer $PULSE_API_KEYS" \
  -H "Content-Type: application/json" \
  -d '{"host":"web-1","metrics":[{"name":"cpu.usage","value":42.5,"unit":"percent","timestamp":1789419042.5}]}'
```

- Missing, malformed, or wrong keys get `401` with `WWW-Authenticate: Bearer`.
- The check runs as middleware before the body is read, so unauthenticated
  requests never get their payload parsed.
- Keys are compared in constant time.
- It fails closed: with no keys configured, every agent request is rejected
  (a warning is logged at startup).
- `/health` needs no key so load balancers and uptime checks can reach it.

## Container image

`ingest/Dockerfile` builds the API as an image (OPS-07):

```bash
docker build -t pulse-ingest ingest                     # from the repo root
docker run --rm -e PULSE_DATABASE_URL=... pulse-ingest python -m pulse_ingest.migrate
docker run -d -e PULSE_DATABASE_URL=... -e PULSE_API_KEYS=... \
  -e PULSE_ADMIN_PASSWORD_HASH=... -e PULSE_SESSION_SECRET=... pulse-ingest
```

- `python:3.12-slim`, the package and its migrations only (`.dockerignore`
  keeps out virtualenvs and local files), running as an unprivileged `pulse`
  user. All configuration is environment variables; nothing secret is baked
  in.
- It runs one uvicorn process on port 8000, because the rule evaluator runs
  inside it and two processes would each notify. The same image runs the
  migrations.
- A Docker `HEALTHCHECK` polls `/health` every 10 seconds.
- `--proxy-headers` with `FORWARDED_ALLOW_IPS=*` trusts `X-Forwarded-For`
  and `X-Forwarded-Proto`, so the sign-in rate limit sees each client's own
  address and the cookie gets `Secure` behind HTTPS. That's only safe while
  the proxy is the sole way in. The Compose stack (`docker-compose.yml`)
  never publishes port 8000; anywhere else, set `FORWARDED_ALLOW_IPS` to
  the proxy's address.
- The dashboard image (`dashboard/Dockerfile`) is the proxy in front of it:
  `/api/*` reaches this API with the prefix stripped. FastAPI's `/docs`
  page assumes it's served at the root, so use it against the API directly,
  not through the proxy.

`scripts/image-test.sh` builds both images and checks them together.
`docker-compose.yml` at the repository root runs them with Postgres and the
migrations as one stack (OPS-08); see [docs/deploy.md](../docs/deploy.md).

## Dashboard sign-in

People sign in to the dashboard with one admin account; agents never do
(they keep using API keys).

```bash
python -m pulse_ingest.auth hash-password      # asks twice, prints scrypt$16384$8$1$...
export PULSE_ADMIN_PASSWORD_HASH='scrypt$16384$8$1$...'
export PULSE_SESSION_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

- **`POST /auth/login`** `{"username": "admin", "password": "..."}` returns
  `200 {"username": "admin", "expires_at": <epoch seconds>}` and sets the
  `pulse_session` cookie. Wrong credentials get `401 "Wrong username or
  password"` (the same message for a wrong username or a wrong password),
  and `503` means no password is configured.
- **`GET /auth/session`** returns the same body while the cookie is valid,
  else `401`. With sign-in off (no password configured) it returns
  `200 {"username": null, "expires_at": null}`, which tells the dashboard to
  skip its sign-in page.
- **`POST /auth/logout`** revokes the session and clears the cookie (`204`).

How it works:

- The password is stored only as an scrypt hash (memory-hard, salted, its
  cost parameters inside the hash). `PULSE_ADMIN_PASSWORD` takes a plain
  password instead and hashes it at startup, which is handy for local demos.
  Every check takes the full scrypt time, so the response time doesn't
  reveal whether the username was right.
- The session is a signed token (`v1.<claims>.<HMAC-SHA256>`) carrying the
  username, issue time, expiry (`PULSE_SESSION_TTL_HOURS`, default 12), and a
  random ID. It lives in an `HttpOnly`, `SameSite=Lax` cookie, so the
  dashboard's JavaScript never sees it and other sites can't make the browser
  send it on a cross-site `POST`.
- Checking a session needs no database. The signing key is derived from
  `PULSE_SESSION_SECRET` *and* the password hash, so changing the password
  signs everyone out; changing the secret does too. Without a secret, each
  start picks a random one, so a restart signs everyone out.
- Signing out revokes the token's ID in memory until it would have expired,
  so a copied cookie stops working too. The API runs as one process, so one
  revocation list covers every request.

### Sessions required (SEC-04)

With a password configured, every path needs a valid session except
`/health`, the three `/auth/*` endpoints, and `/metrics` (which takes the
agent API key instead). That's an allowlist, so the dashboard and rule
endpoints, FastAPI's `/docs` and `/openapi.json`, and any path that doesn't
exist all answer `401 {"detail": "Sign in required"}` without a session. The
check runs in the same middleware as the API-key check, before any handler
runs or any body is read. A session doesn't stand in for an API key or the
other way round.

With no password configured, sign-in is off: these endpoints are open, as
before sign-in existed, and the API logs a warning at startup saying so.
That's meant for development machines (and the test suite); a server should
always have `PULSE_ADMIN_PASSWORD_HASH`.

**Rate limiting.** Each client address gets `PULSE_LOGIN_MAX_FAILURES`
(default 5) failed sign-ins per `PULSE_LOGIN_WINDOW_MINUTES` (default 15).
After that, every attempt from it, even with the right password, gets `429`
with `Retry-After` (seconds until the oldest failure leaves the window),
before the password is checked, so a locked-out client can't keep the API
busy running scrypt either. A successful sign-in clears the address's count;
malformed requests (`422`) don't count. The counts live in memory (a restart
clears them), capped at 10,000 addresses.

**Cookie flags.** `HttpOnly` and `SameSite=Lax` always. `Secure` follows
`PULSE_COOKIE_SECURE`: `auto` (default) sets it when the sign-in request came
over HTTPS, `true` always, `false` never. Sign-out clears the cookie with the
same flags.

**Behind a reverse proxy**, run uvicorn with `--proxy-headers
--forwarded-allow-ips=<the proxy's address>`. Otherwise every request seems
to come from the proxy, so one person's failed sign-ins lock everyone out,
and `auto` can't tell the browser used HTTPS.

**CSRF.** A cross-site page can't make the browser send the cookie on a
`POST`, `PUT`, or `DELETE` (`SameSite=Lax`), and the JSON endpoints only
accept `Content-Type: application/json`, which a plain HTML form can't send.

## CORS (for the browser-based dashboard)

The dashboard runs on its own origin (`http://localhost:5173` in dev) and
calls this API directly from the browser, so the API must send CORS headers
or the browser silently blocks the dashboard's JavaScript from reading the
response -- the request still succeeds server-side, but `fetch()` in the
browser sees it as a network failure either way.

Allowed methods are `GET`, `POST`, `PUT`, and `DELETE` (the last two for
editing and deleting alert rules). Credentials are allowed, so the browser
sends the session cookie with the dashboard's requests.

Allowed origins come from `PULSE_CORS_ORIGINS` (comma-separated), defaulting
to `http://localhost:5173`. Set it to the dashboard's real URL(s) in any
other environment.

`CORSMiddleware` is added *after* the API-key middleware in the code so that,
per Starlette's `add_middleware` (which inserts at the front of the
middleware list), it ends up outermost -- able to answer a browser's
preflight `OPTIONS` request directly, and to attach the CORS header to every
response, including `401`/`404`/`503` ones, so the dashboard's error states
render correctly too.

## Payload schema (`POST /metrics`)

Defined in `pulse_ingest/schemas.py` (`MetricBatch`, `MetricIn`). One request
is one agent flush; each metric matches the agent's `Metric.to_dict()`.

```json
{
  "host": "web-1",
  "metrics": [
    {
      "name": "cpu.usage",
      "value": 42.5,
      "unit": "percent",
      "tags": {"core": "0", "environment": "dev"},
      "timestamp": 1789419042.579
    }
  ]
}
```

Rules: 1-5000 metrics per batch (matches the agent's default buffer cap),
`value` must be finite, `timestamp` is Unix epoch seconds, at most 20 tags of
string key/value, and unknown fields are rejected.

Responses:

- `202 {"accepted": N, "stored": M}` when the whole batch is valid and
  written. `accepted` is the number of metrics received; `stored` is how many
  were new, so a resent batch reports `stored: 0`.
- `422` with FastAPI's field-level `detail` (e.g. `["body", "metrics", 1,
  "value"]` points at the bad metric) when any part of it is invalid. A batch
  is all-or-nothing: one bad metric rejects the request.
- `503` when the database is unreachable. Agents should treat this as
  retryable (unlike `422`, which will never succeed on retry).

## Read endpoints (for the dashboard)

None of these endpoints take an API key, since the dashboard is not an
agent. With sign-in on, they need a session cookie instead (see [Dashboard
sign-in](#dashboard-sign-in)); without one they answer `401 "Sign in
required"`.

**`GET /hosts`** -- every known host for the fleet overview page, with:

- `status`: `"online"` if the host reported within the last
  `STALE_AFTER_SECONDS` (30s, a fixed constant in `store.py`), `"offline"`
  otherwise. Deliberately a generous fixed threshold rather than one
  derived per-host from each agent's own interval, to stay simple; it
  comfortably covers the packaged agent's default 10s `interval_seconds`
  while still flipping to offline within a demo-able amount of time if an
  agent is killed.
- Two "key metrics": the overall `cpu.usage` (the reading with no `core`
  tag -- not a requirement of zero tags altogether, since an agent's other
  configured tags, e.g. `environment`, land on every metric it reports) and
  a `memory_percent` derived from `memory.used`/`memory.total` (which never
  fan out, so any reading counts regardless of its tags). Either is `null`
  if that host has no such data yet. Each is that host's newest matching
  sample, found by walking the natural-key index backwards from its newest
  entry, so the query costs the same with a day of history as with a year
  (OPS-06: the first version sorted every sample of these metrics ever
  stored, 683 ms on every fleet-page poll with 15.5 million samples).

```json
{
  "hosts": [
    {"hostname": "web-1", "first_seen_at": 1789415000.0, "last_seen_at": 1789419042.0,
     "status": "online", "cpu_usage": 42.5, "memory_percent": 61.2}
  ]
}
```

**A real bug this caught:** the first version of this query required tags
to be *exactly* `{}` to count as the "overall" cpu.usage/memory reading.
That's the same bug class DASH-04 hit on the frontend, just in SQL this
time: this project's own demo agent config sets `tags: {environment:
demo}`, which lands on every metric including the overall one, so the
exact-match filter never matched anything and `cpu_usage`/`memory_percent`
were silently `null` for any realistically configured agent. No test
caught it, since every fixture used bare, tag-free metrics. Found only by
running the real agent against the real API and noticing the fleet page
showed dashes it shouldn't have. Fixed by checking for the absence of the
`core` tag specifically (`NOT (v.tags ? 'core')`) instead of zero tags.

**`GET /hosts/{host}`** -- one host's own summary, the same shape as one
entry of `GET /hosts` above (hostname, first/last seen, `status`,
`cpu_usage`, `memory_percent`). `404` if the host is unknown. Implemented
as a thin filter over `list_hosts()` rather than a second copy of its
query, so the two can't drift out of sync the way the bug above could have
recurred if duplicated.

**`GET /hosts/{host}/metrics/latest`** -- the most recent value of every
series (metric + tags) the host is still reporting: every series with a
sample in the 10 minutes (`LATEST_WINDOW_SECONDS`) before the host's own
newest sample. A series that stopped longer ago than that, like a port
that closed or a disk that was unmounted, is left out. The window is
measured from the host's newest sample, not from now, so a host that went
offline still shows the values it last reported, and an agent with a wrong
clock still shows up. (OPS-06: without the window, the query looked at
every sample the host had ever sent, 1.45 s per host-page poll with a
day's history.)

```bash
curl http://127.0.0.1:8000/hosts/web-1/metrics/latest
```

```json
{
  "host": "web-1",
  "metrics": [
    {"name": "cpu.usage", "unit": "percent", "tags": {"core": "0"}, "value": 12.5, "timestamp": 1789419042.0},
    {"name": "cpu.usage", "unit": "percent", "tags": {"core": "1"}, "value": 30.0, "timestamp": 1789419042.0}
  ]
}
```

`404` if the host has never reported. `200` with `"metrics": []` if it has
but currently has no samples.

**`GET /hosts/{host}/metrics/{name}`** -- every sample for one metric name
in a time range, grouped into one series per distinct tag set (so a
multi-core or multi-disk metric renders as separate chart lines without
extra client-side work).

```bash
curl "http://127.0.0.1:8000/hosts/web-1/metrics/cpu.usage?start=1789415000&end=1789419042"
```

```json
{
  "host": "web-1", "name": "cpu.usage", "start": 1789415000, "end": 1789419042,
  "series": [
    {"unit": "percent", "tags": {"core": "0"}, "points": [{"timestamp": 1789419042.0, "value": 12.5}]}
  ]
}
```

`start`/`end` are optional Unix-epoch-seconds query params; they default to
the last hour and are capped at a 30-day span (`400` if exceeded, or if
`start >= end`). `404` if the host is unknown; `200` with `"series": []` if
the host exists but has no data for that metric name. Both endpoints return
`503` if the database is unreachable.

## Write path

`pulse_ingest/store.py` (`PostgresMetricStore`) writes each batch in a single
transaction, so it is stored completely or not at all:

1. Upsert the host (`hosts.last_seen_at` is refreshed on every write, which
   later powers offline-host detection).
2. Upsert the batch's distinct `(name, unit)` pairs into `metrics`, in sorted
   order so concurrent batches can't deadlock on shared rows.
3. Insert all samples in one statement, their columns passed as arrays
   (`INSERT ... SELECT FROM unnest(...)`), with `ON CONFLICT DO NOTHING`
   on the unique sample key from the schema. That makes agent retries
   idempotent, and one statement per batch replaced one per sample
   (OPS-06).

The agent already tags every metric with `host`; since `host_id` identifies
it, that tag is dropped before storing. Connections come from a pool
(`psycopg_pool`) that the app opens on startup. Run the migrations before
starting the API.

## Host self-registration

A host needs no separate setup step: its first-ever `POST /metrics` creates
its `hosts` row (step 1 of the write path above). Whether that write was a
brand-new host or an existing one checking in again is detected with the
standard Postgres `xmax = 0` idiom on the upsert's `RETURNING` clause --
`xmax` is left at 0 for a row the command just inserted, and set to the
current transaction for one the `ON CONFLICT DO UPDATE` branch touched
instead.

That result is surfaced two ways: the response gains a `new_host` field
(`202 {"accepted": N, "stored": M, "new_host": true|false}`), and the
server logs `New host registered: <hostname>` at INFO level the first
time. That log line needs the app to actually configure a logging handler
-- a plain `uvicorn module:app` entrypoint has no `__main__` of its own to
do that, and without it every `logger.info()` call in this app is silently
dropped (the root logger's default level is WARNING with no handler at
all). `pulse_ingest/app.py` calls `logging.basicConfig()` at import time to
fix that; it's a no-op if something else already configured the root
logger.

## Database schema

`migrations/001_initial_schema.sql`:

| Table | Purpose |
| --- | --- |
| `hosts` | One row per reporting hostname, with first/last seen times |
| `metrics` | Metric definitions `(name, unit)`, stored once |
| `metric_values` | Append-only samples: `host_id`, `metric_id`, `ts`, `value`, `tags` (JSONB) |

`metric_values` has no surrogate key. Its unique index on
`(host_id, metric_id, ts, tags)` is both the query index (host + metric +
time range) and a dedupe guard, so a batch the agent retries after a lost
response can be written with `ON CONFLICT DO NOTHING` without duplicating
data. That index already leads with `host_id`, so per-host sample queries
scale fine as hosts are added without any extra index.

`migrations/006_index_metric_values_metric_ts.sql` (OPS-06) adds
`metric_values_metric_ts_idx` on `(metric_id, ts)`: the rule evaluator's
access pattern, one metric's recent samples across every host. The
natural-key index leads with `host_id`, so it can't serve a fleet-wide rule,
and without this index the evaluator read all of `metric_values` every 10
seconds (3.2 s with 15.5 million samples, growing with every sample stored).

`migrations/002_index_hosts_last_seen.sql` adds `hosts_last_seen_at_idx`
on `hosts (last_seen_at DESC)`, the one genuinely new access pattern
multi-host support introduces: listing hosts most-recently-active first
(`list_hosts()`, Week 6) and detecting stale/offline hosts by
`last_seen_at` (FLEET-04, later in Week 6).

## Alert rules

A rule reads as "`metric_name` `operator` `threshold` for
`duration_seconds`", e.g. `cpu.usage > 80` for 300 seconds. It is stored in
`alert_rules` (`migrations/003_alert_rules.sql`) and validated on the way in
by `AlertRuleIn` (`pulse_ingest/schemas.py`).

```json
{
  "name": "High overall CPU",
  "metric_name": "cpu.usage",
  "operator": ">",
  "threshold": 80,
  "duration_seconds": 300,
  "host": null,
  "tag_filter": {"core": null},
  "enabled": true
}
```

| Field | Meaning |
| --- | --- |
| `metric_name` | A metric name as the agent reports it. Not checked against `metrics`, so a rule can exist before any host reports that metric. |
| `operator` | One of `>`, `>=`, `<`, `<=`. No `==`: exact equality on sampled floats is almost never what a rule means. |
| `threshold` | Compared against the stored value in the metric's own unit (`percent` for `cpu.usage`, `GB` for `disk.free`). Must be finite. |
| `duration_seconds` | How long the condition must hold before the rule fires. `0` fires on the first breaching sample. 0-86400. |
| `host` | A hostname, or `null` for fleet-wide. Stored as `host_id`, so deleting a host deletes its own rules but not fleet-wide ones. |
| `tag_filter` | Narrows which series the rule watches (see below). Defaults to `{}`, every series of that metric. |
| `kind` | `threshold` (the default, everything in this section), `anomaly` (see [Anomaly rules](#anomaly-rules-anom-02)), or `host_down` (see [Host-down rules](#host-down-rules-alert-06)). |
| `baseline_seconds` | Anomaly rules only: the baseline window, 60-86400, default 3600. Must be absent for threshold rules. |

**Each series is evaluated on its own.** A rule watches every series
(host + tag set) that matches it, and each one can be OK or firing
independently. `cpu.usage > 80` fleet-wide with no filter therefore watches
every host's overall CPU *and* every one of its per-core series.

**`tag_filter`:** a string value requires that tag to equal it
(`{"mount": "/"}` watches only the root disk), and `null` requires the tag
to be **absent**. `{"core": null}` is how a rule targets overall CPU only.
That's the same distinction FLEET-03 and DASH-04 each got wrong once: the
overall reading is the one *without* a `core` tag, not the one with no tags
at all, since `environment` lands on every metric. An exact-match or
"contains" filter couldn't express it. A filter on `host` is rejected,
because the write path strips that tag before storing, so the filter could
never match. The `host` field does that job instead.

In SQL, a series' `tags` match a rule when
`tags @> jsonb_strip_nulls(tag_filter)` and `tags` has none of the keys
whose filter value is `null` (`tests/test_migrate.py` checks this
expression against Postgres).

The database repeats the important checks as constraints (operator set,
finite threshold, duration range, `tag_filter` is a JSON object), so a bad
row can't get in through some path other than the API.

## Rule evaluation

While the API is running, a background thread (`RuleEvaluator` in
`pulse_ingest/alerts.py`) evaluates every enabled rule every
`PULSE_ALERT_INTERVAL_SECONDS` (default 10, the agent's default reporting
interval). Each cycle:

1. One query (`rule_series()` in `store.py`) fetches every series each
   enabled rule matches (by the rule's `host` and `tag_filter`, as described
   above), with that series' **sliding window**: its samples from
   `duration_seconds` + 30s before its latest sample, up to that sample.
2. Each window is evaluated (`evaluate()` in `alerts.py`) into an
   `Evaluation` with three facts: `breaching` (the latest sample is past the
   threshold), `sustained` (it has stayed past it for the rule's full
   `duration_seconds`), and `breaching_since` (when the current run began).
3. The evaluations go to the alert state machine (`AlertTracker`, see
   [Alerts](#alerts-state-machine) below), which opens, fires, and resolves
   alerts in Postgres.

**Sustained duration (ALERT-03).** Walking back from the latest sample, a
series' current run is the unbroken stretch of samples that all breach. It
ends at a sample back within the threshold, or at a gap of more than 30s
between samples (`STALE_AFTER_SECONDS`, the same silence that marks a host
offline): with no data across the gap there's no evidence the breach held
through it. The breach is **sustained** once
`latest sample time - run start >= duration_seconds`. So with the agent's
10s interval, a 300s rule needs 31 breaching samples in a row, and a single
dip resets it. `duration_seconds = 0` is sustained on the first breaching
sample.

The window reaches 30s further back than the duration so that a run which
started right at the window's edge still shows up as one (any run long
enough to count has a sample in that extra 30s, since its samples are at
most 30s apart). The duration is measured in sample timestamps (the agent's
clock), not in evaluation cycles, so it doesn't depend on how often the
evaluator runs, and it survives an API restart because the history lives in
Postgres, not in memory.

One consequence: an agent configured with `interval_seconds` above 30
leaves gaps that break every run, so rules with a non-zero duration would
never be sustained. That's the same limit that would show such a host as
offline between reports.

**Only recent series count.** A series is evaluated only if its latest
sample is within the last 30s. Without that, a host that died mid-spike
would be judged on its last value forever. A series with no recent sample is
left out of the cycle entirely, so it is neither breaching nor OK. Silence
itself is what [host-down rules](#host-down-rules-alert-06) watch.

Operational notes:

- If the database is unreachable, the cycle logs a one-line warning and the
  loop retries on the next interval. Any other error is logged with a
  traceback; neither stops the thread.
- The evaluator only starts when the app owns its Postgres store, i.e. a
  real `uvicorn` run, not API tests that inject a fake store.
- Run **one** API process. Each process runs its own evaluator, so
  `uvicorn --workers 4` would evaluate every rule four times. The unique
  index on open alerts stops duplicate alert rows, but two evaluators can
  still both load the same pending alert and both fire it, so the
  transition would be logged and notified twice.
- Shutdown interrupts the wait between cycles, so stopping the API doesn't
  hang for up to a full interval.
- A cycle that takes longer than the interval logs
  `Alert evaluation took 12.3s, longer than its 10s interval; rules are
  being checked less often`. The next cycle still waits a full interval
  after it, so rules are then checked every cycle-time-plus-interval. See
  `docs/ops-06-load-test.md` for what drives the cycle time.
- The store's connections run with Postgres's JIT compiler off. It
  compiled the evaluator's query every cycle, about 150 ms each time, for
  no speedup.

To try it, create a rule on the dashboard's **Alert rules** page (or with
`POST /rules`, below) and watch the API log and the `alerts` table.

## Rule endpoints (ALERT-05)

The dashboard's **Alert rules** page uses these. Bodies are the `AlertRuleIn`
shape from [Alert rules](#alert-rules) above; responses add `id`,
`created_at`, and `updated_at` (epoch seconds), with `host` as a hostname or
`null`.

| Method | Path | Result |
| --- | --- | --- |
| `GET` | `/rules` | `200 {"rules": [...]}`, oldest first |
| `GET` | `/rules/{id}` | `200` the rule, or `404` |
| `POST` | `/rules` | `201` the created rule |
| `PUT` | `/rules/{id}` | `200` the rule, replaced entirely (there's no partial update), or `404` |
| `DELETE` | `/rules/{id}` | `204`, or `404`. Alerts it raised are kept (see below). |

- Invalid bodies get FastAPI's usual `422` with field-level `detail`. A
  `host` that has never reported is a `422` too, reported at
  `["body", "host"]` like any other bad field, so a form can show it next to
  the host picker.
- A database outage is a `503`, as elsewhere.
- Changes are picked up on the evaluator's next cycle; nothing needs
  restarting.
- Like the other dashboard endpoints, they need a signed-in session when
  dashboard sign-in is on ([Sessions required](#sessions-required-sec-04)),
  and are open to anyone who can reach the API when it's off.

```bash
curl -X POST http://127.0.0.1:8000/rules -H "Content-Type: application/json" \
  -d '{"name": "High overall CPU", "metric_name": "cpu.usage", "operator": ">",
       "threshold": 90, "duration_seconds": 300, "tag_filter": {"core": null}}'
```

## Alerts (state machine)

Each (rule, series) pair moves through **OK → Pending → Firing →
Resolved**, stored in the `alerts` table (`migrations/004_alerts.sql`) by
`AlertTracker` in `pulse_ingest/alerts.py`. The decisions themselves are a
pure function, `plan_transitions(open_alerts, evaluations, now)`, so every
transition is unit-tested without a database.

| Open alert | This cycle's evaluation | Result |
| --- | --- | --- |
| none | breaching, not sustained | new alert, **pending** |
| none | sustained (e.g. `duration_seconds` = 0) | new alert, straight to **firing** |
| pending | still breaching | stays pending; `pending_since` follows the current run |
| pending | sustained | **firing**, `fired_at` = now |
| pending | not breaching, or not evaluated | **deleted** (cancelled before firing) |
| firing | still breaching (sustained or not) | stays firing |
| firing | not breaching | **resolved**, `resolve_reason = 'recovered'` |
| firing | not evaluated | **resolved**, `resolve_reason = 'not_evaluated'` |

The API log shows each transition:

```
INFO    Alert 12 pending, fires if sustained for 300s: #1 'High CPU' on web-1: cpu.usage{core=0} = 93.5 percent (> 80)
WARNING Alert 12 FIRING: #1 'High CPU' on web-1: cpu.usage{core=0} = 95 percent (> 80)
INFO    Alert 12 resolved (recovered) after 420s firing: #1 'High CPU' on web-1: cpu.usage{core=0} = 41 percent (> 80)
```

Design decisions:

- **State lives in Postgres, not memory.** An API restart picks up the open
  alerts where they were instead of re-firing everything (which would mean
  duplicate notifications). A partial unique index
  allows at most one open alert per rule and series, and each cycle's
  changes are written in one transaction.
- **A restart doesn't count as the hosts going quiet.** While the API is
  down (or can't reach the database), agents keep collecting and retry with
  backoff of up to 60s, so for a while after it comes back every series'
  latest sample can be over 30s old. Without a guard, the first cycle would
  resolve each firing alert as `not_evaluated`, emailing "this is NOT a
  recovery" for every one, and fire a fresh alert seconds later when the
  buffered data landed. So for `CATCH_UP_SECONDS` (90s: the agents' longest
  backoff, plus a reporting interval, plus margin) after the evaluator
  starts or the database comes back, an **enabled** rule's alert that
  isn't evaluated is held as it is. Alerts of a disabled or deleted rule
  close immediately as usual, since that's an answer, not a data gap. The
  cost: a host that really did die while the API was down is reported up
  to 90s later than it otherwise would be. Found running the MVP against a
  test fleet (OPS-03), where a 20s API restart did exactly this.
- **A pending alert that recovers is deleted, not resolved.** It never
  fired, so it isn't history. Every resolved row is an alert that actually
  fired, which is what the alert history page (DASH-09) lists.
- **Once firing, it stays firing while the latest sample breaches,** even if
  the run restarted after a dip between cycles. `duration_seconds` only
  gates pending → firing (the same as Prometheus's `for:`), so an alert
  can't flap between resolved and firing on a noisy series.
- **"Not evaluated" is not "recovered."** If a firing series disappears
  from the evaluation (the host stopped reporting, or the rule was disabled,
  edited to no longer match, or deleted), the alert resolves with
  `not_evaluated`. Claiming the CPU recovered when the host simply went
  dark would be wrong; the reason lets a notification say which it was.
- **Deleting a rule keeps its alerts.** `alerts.rule_id` is
  `ON DELETE SET NULL`, and each alert keeps a copy of the rule's name and
  condition, refreshed on every cycle while it's open, so the history reads
  correctly after the rule is edited or deleted. Open alerts whose rule was
  deleted resolve (or cancel) on the next cycle. Deleting a host deletes its
  alerts along with its samples.
- **Times:** `pending_since` is the start of the breaching run (sample
  time, the agent's clock); `fired_at` and `resolved_at` are when the
  evaluator decided (the API server's clock).
- **A new rule judges existing history.** The sliding window reads stored
  samples, so if the condition has already held for `duration_seconds`
  when a rule is created (or enabled), it fires on its first cycle with no
  pending step. `memory.used > 1 for 4s` on a host that has reported for a
  minute fires within a second of being saved. That's the condition being
  true, not a shortcut.

## Notifications (NOTIFY-01, NOTIFY-02)

When an alert **fires** or **resolves**, the API emails it, posts it to
Slack, or both (`pulse_ingest/notify.py`). Pending and cancelled alerts
send nothing, since they never fired. Each channel is configured on its
own; with neither, notifications are off.

### Email

Email is off unless configured with these environment variables:

| Variable | Meaning |
| --- | --- |
| `PULSE_SMTP_HOST` | SMTP server, e.g. `smtp.gmail.com` (required) |
| `PULSE_ALERT_EMAIL_FROM` | Sender, e.g. `Pulse <alerts@example.com>` (required) |
| `PULSE_ALERT_EMAIL_TO` | Recipients, comma-separated (required) |
| `PULSE_SMTP_SECURITY` | `starttls` (default), `ssl`, or `none` |
| `PULSE_SMTP_PORT` | Defaults to 587 / 465 / 25 to match the security mode |
| `PULSE_SMTP_USERNAME`, `PULSE_SMTP_PASSWORD` | Login, if the server needs one (both or neither) |

Setting any of them without all three required ones stops the API at
startup with a message naming what's missing, rather than running with
alerts that silently go nowhere. The startup log says whether email is on, and to whom.
For Gmail, use `smtp.gmail.com` with an
[app password](https://support.google.com/accounts/answer/185833), not
the account password.

To try it locally without a real mail account, run a console mail server
that prints every message it receives (`aiosmtpd` comes with the dev
dependencies):

```bash
python -m aiosmtpd -n -l 127.0.0.1:1025      # in one terminal
PULSE_SMTP_HOST=127.0.0.1 PULSE_SMTP_PORT=1025 PULSE_SMTP_SECURITY=none \
PULSE_ALERT_EMAIL_FROM=pulse@localhost PULSE_ALERT_EMAIL_TO=me@localhost \
uvicorn pulse_ingest.app:app                  # in another
```

A firing email looks like this:

```
Subject: [Pulse] FIRING: Root disk on web-1 (mount=/)

Root disk is FIRING on web-1.

  Series:          disk.usage{mount=/}
  Value:           93.1 percent
  Condition:       disk.usage > 90 for 5m
  Breaching since: 2026-10-19 21:15:02 UTC
  Fired at:        2026-10-19 21:20:04 UTC

Alert #2, rule #4.
```

The resolve email adds `Resolved at` and `Firing for`. Its subject depends
on why the alert closed:

- `[Pulse] RESOLVED: ...` when the value came back within the threshold
  (`recovered`), or for a host-down rule when the host reported again.
- `[Pulse] RESOLVED (no longer evaluated): ...` when Pulse stopped
  evaluating it (`not_evaluated`). The email says plainly that this is
  **not** a recovery: the host may have stopped reporting, which can be
  worse than the original alert. Disabling or deleting the rule, or
  editing it so it no longer matches the series, closes its alerts the
  same way.

### Slack

Set `PULSE_SLACK_WEBHOOK_URL` to a Slack
[incoming webhook](https://api.slack.com/messaging/webhooks) URL and every
fire and resolve is posted to that webhook's channel. To get one: at
<https://api.slack.com/apps>, **Create New App** (from scratch), turn on
**Incoming Webhooks**, click **Add New Webhook to Workspace**, pick the
channel, and copy the `https://hooks.slack.com/services/...` URL. To try
it, use a test channel in a workspace you own (a free one works) and create
a rule that is always true, like `memory.total > 0`.

Each message is the email's subject line, then the email's details in an
attachment whose color bar shows what happened: red for firing, green for
recovered, amber for no longer evaluated (with the same "NOT because the
value recovered" explanation as the email). In Slack it reads like this:

```
[Pulse] FIRING: Root disk on web-1 (mount=/)
┃ Root disk is FIRING on web-1.
┃ Series                     Value
┃ disk.usage{mount=/}        93.1 percent
┃ Condition                  Breaching since
┃ disk.usage > 90 for 5m     2026-10-19 21:15:02 UTC
┃ Fired at
┃ 2026-10-19 21:20:04 UTC
┃ Alert #2, rule #4.
```

- **The URL is the secret.** Anyone who has it can post to the channel,
  so treat it like a password. Pulse never logs it: the startup log shows
  only its host, and the errors a failed post logs (Slack's reason, like
  `no_service` for a deleted webhook) don't include it. An `http://` URL
  logs a warning, since it would cross the network unencrypted, and
  anything that isn't an `http(s)://` URL with a host stops the API at
  startup.
- **Names can't ping anyone.** Rule names, hostnames, and tags are
  escaped (`&`, `<`, `>`), so a rule named `<!channel>` shows up as text
  instead of notifying the whole channel, and nothing in them can turn
  into a link.
- **Long values are cut.** Slack rejects the whole message if one field is
  over 2,000 characters, which a series with many long tags can reach, so
  such a field is cut short with `…` instead.

### Delivery

- **Off the evaluation thread.** `AlertTracker` hands each change to a
  `Notifier` only after the change is committed, and the `Notifier` sends
  from one thread per channel. A slow or unreachable mail server or webhook
  never delays rule evaluation or the other channel (Slack messages don't
  wait while email retries), and nothing is announced that didn't make it
  into the database.
- **Retried, then logged.** A failed send is retried after 5s and again
  after 30s, then logged at ERROR as given up. Each successful send is
  logged at INFO.
- **Best effort, in memory.** Queued notifications are lost if the process
  dies before sending them, and each channel's queue drops new ones past
  1,000 (logged at ERROR). On a normal shutdown, the API sends what's
  queued first, for up to 10s.
- One email (to every recipient) and one Slack message per transition.
  There are no per-rule recipients or channels, and no batching.

## Alert history (DASH-09)

**`GET /alerts`** lists the alerts that fired, for the dashboard's
**Alerts** page. No API key, like the other dashboard endpoints.

| Query param | Meaning |
| --- | --- |
| `host` | Only this host's alerts. An unknown host just matches nothing (`200`, empty). |
| `state` | `firing` or `resolved`; omitted means both. Anything else is a `422`. |
| `limit` | How many to return, 1-1000 (default 100). |

```json
{
  "alerts": [
    {"id": 2, "rule_id": 4, "rule_name": "Root disk", "host": "web-1",
     "metric_name": "disk.usage", "unit": "percent", "tags": {"mount": "/"},
     "operator": ">", "threshold": 90.0, "duration_seconds": 300,
     "state": "resolved", "pending_since": 1792890902.0, "fired_at": 1792891204.0,
     "resolved_at": 1792891629.0, "resolve_reason": "recovered",
     "last_value": 71.5, "last_evaluated_at": 1792891629.0}
  ],
  "has_more": false,
  "firing_count": 1
}
```

- **Only alerts that fired.** Pending alerts haven't, and one that recovers
  before firing is deleted (see [Alerts](#alerts-state-machine)), so every
  entry is `firing` or `resolved`.
- **Still-firing first,** then newest `fired_at` first. Alerts that fire in
  the same evaluation cycle share `fired_at` exactly, so `id` breaks the tie
  and the order never shuffles between requests.
- **`has_more`** says more alerts match than `limit` let through (the query
  fetches one extra row to find out). The dashboard's "Show more" asks again
  with a bigger `limit` rather than paging with an offset, so alerts that
  fire in the meantime can't shift a page and show something twice.
- **`firing_count`** is how many alerts are firing right now on the
  requested host (or fleet-wide without `host`), ignoring `state` and
  `limit`. It's the metrics catalog's "Alerts currently firing" number, and
  it lets a page filtered to resolved alerts still say what's on fire.
- `rule_name`, the condition, and `tags` are the alert's own copies, so
  entries still read correctly after the rule is edited or deleted
  (`rule_id` is then `null`).
- Duration isn't a field: it's `resolved_at - fired_at`, or now minus
  `fired_at` while still firing, which the dashboard computes so it keeps
  ticking between polls.

## Anomaly baseline (ANOM-01)

Threshold rules need someone to know what "too high" is. Anomaly detection
instead asks whether a value is unusual *for that series*, which starts with
a baseline of what's normal: a rolling mean and standard deviation per
series (`rolling_baseline()` in `pulse_ingest/anomaly.py`).

The baseline at a sample taken at time `t` is the mean and sample standard
deviation (n - 1) of the same series' samples in `[t - window, t)`:

- **The sample itself is left out.** Otherwise a spike would pull its own
  baseline toward it and hide part of how far it deviates. It does count
  toward every baseline after it, for as long as it's in their window.
- **No baseline until the window holds 30 samples** (`MIN_BASELINE_SAMPLES`,
  five minutes at the agent's default 10s interval). `mean` and `stddev` are
  `null` until then, because a standard deviation of three samples says
  nothing about what's normal. That applies at a host's first report and
  again after any gap longer than the window, since the window is then empty.
- **Each series on its own,** like rules: every core, mount, and interface
  gets its own baseline.
- **One pass, numerically steady.** Each sample enters and leaves the window
  once, keeping a running mean and sum of squared deviations (Welford's
  method, with removal). Keeping `sum(x)` and `sum(x²)` would be simpler but
  cancels badly on large steady values like memory in MB.
  `tests/test_anomaly.py` checks the result against recomputing each window
  from scratch, including on values around 10⁹. A constant series gets a
  standard deviation of exactly 0.

**`GET /hosts/{host}/metrics/{name}/baseline`** returns each sample in the
range with its baseline, one series per tag set like the history endpoint.
No API key, like the other dashboard endpoints.

```bash
curl "http://127.0.0.1:8000/hosts/web-1/metrics/cpu.usage/baseline?window=3600"
```

```json
{
  "host": "web-1", "name": "cpu.usage", "start": 1789415442, "end": 1789419042,
  "window_seconds": 3600, "min_samples": 30,
  "series": [
    {"unit": "percent", "tags": {"core": "0"}, "points": [
      {"timestamp": 1789419042.0, "value": 91.5, "samples": 360, "mean": 22.4, "stddev": 6.1}
    ]}
  ]
}
```

- `start`/`end` work the same as in the history endpoint (last hour by
  default, at most 30 days, `400` otherwise).
- `window` is in seconds, 60-86400 (default 3600), `422` outside that. The
  query reaches one window before `start`, so the first sample in the range
  already has a full window behind it.
- `404` for an unknown host, `503` if the database is unreachable. A series
  with samples only before `start` is left out.

Anomaly rules (below) and the dashboard's anomaly markers (DASH-10, further
below) use the same baseline.

## Anomaly rules (ANOM-02)

A threshold rule needs someone to know what "too high" is for every host and
series. An anomaly rule instead fires when a value is unusual *for that
series*: more than N standard deviations (σ) from its own baseline. One
fleet-wide rule covers a host that idles at 5% CPU and one that runs at 90%.

```json
{"name": "CPU spike", "metric_name": "cpu.usage", "kind": "anomaly",
 "operator": ">", "threshold": 3, "baseline_seconds": 3600,
 "duration_seconds": 60, "tag_filter": {"core": null}}
```

reads as `cpu.usage > baseline + 3σ (1h window) for 1m`. It's the same rule
shape with two more fields (`migrations/005_anomaly_rules.sql`), and the
threshold now means a number of σ:

- **Direction comes from the operator.** `>`/`>=` need a positive threshold
  ("3σ above"), `<`/`<=` a negative one (`<` with `-3` is "3σ below"). The
  other way round (`> baseline - 2σ`) would be true nearly all the time, so
  the API and the database both reject it. To catch both directions, make
  two rules.
- **The same machinery as threshold rules.** The evaluator turns each sample
  into its deviation (`(value - mean) / σ`) and then applies the operator,
  threshold, sustained-duration walk, and alert state machine exactly as for
  a threshold rule's raw value. Notifications and the alert history say
  which kind it was, and show the baseline it was compared against:

```
  Value:           99.7 percent
  Condition:       cpu.usage > baseline + 3σ (1m window) for 3s
  Baseline:        0.973333 ± 0.563431 percent
  Deviation:       +175.2σ
```

**Which baseline.** The samples that have to be unusual for the rule to fire
must not count toward what's usual, or a lasting jump drags the baseline up
behind it. With a rolling baseline per sample, a jump stops looking unusual
after roughly `baseline_seconds / N²` (about 7 minutes for 1h at 3σ, about 7
seconds for 1m), which can be shorter than the rule's duration, so the rule
would never fire. Two rules prevent that:

- A series with no open alert is judged against the `baseline_seconds`
  **before** the last `duration_seconds`. With duration 0 that's exactly
  the ANOM-01 baseline of the latest sample.
- **An open alert keeps the baseline it opened with** (stored on the alert,
  so it survives an API restart). A firing alert resolves as `recovered`
  only once the value is back within Nσ of what was normal *before the
  anomaly began*. Running this against a real CPU spike found the problem:
  before this rule, an alert on a 20-second spike to 100% "recovered" after
  5 seconds, with the CPU still at 98.6%, because the spike had already
  pulled the moving baseline up to 11 ± 29%.

A consequence of the second rule: a change that's permanent (more RAM, a
deploy with a higher steady CPU) keeps its alert firing until the value
comes back. Disabling the rule resolves the alert (as no longer evaluated),
and once enabled again the rule judges against the new level.

**Too little spread.** A series that barely moves (`disk.usage`,
`memory.total`) has a standard deviation at or near 0, so any wobble would
be "100σ away". Deviations are measured in at least 1% of the baseline mean
(`MIN_RELATIVE_SPREAD` in `pulse_ingest/anomaly.py`): with a baseline of
50% disk use, a 3σ rule needs at least a 1.5-point change. A baseline that
was constantly 0 (`network.errors` on a healthy host) has no spread at all,
so any non-zero value is infinitely far off and breaches. That's a real
change worth flagging.

**No baseline, no verdict.** A series whose baseline window holds fewer than
30 samples (a host's first five minutes at the default 10s interval) isn't
evaluated at all, the same as a series that stopped reporting: there's
nothing to judge it against, so it is neither breaching nor OK.

**Cost.** Each cycle fetches `duration_seconds + baseline_seconds + 30s` of
samples per matching series instead of `duration_seconds + 30s`, so an
anomaly rule with a 1h baseline reads about 400 samples per series every 10
seconds. That's fine at this project's scale; at 24h it's about 8,700, and a
fleet-wide rule on a per-core metric multiplies that by every core of every
host.

## Host-down rules (ALERT-06)

Every other rule judges samples a host sends, so none of them can notice a
host that sends nothing: when a host goes quiet its series simply stop being
evaluated, and an alert already firing on it closes as not evaluated. A
host-down rule fires on the silence itself.

```json
{"name": "Host down", "kind": "host_down", "threshold": 120}
```

fires once a host has been silent for 2 minutes, on every host (fleet-wide)
or only the one named in `host`.

- **The value is the silence.** Each cycle the evaluator works out, for
  every host a host-down rule watches, the whole seconds since the API last
  heard from it (`hosts.last_seen_at`, the timestamp that marks a host
  offline), and calls that `host.silence` (`host_down_series()` in
  `store.py`). So the rule above is stored as `host.silence >= 120`, and its
  alerts carry the silence as their value, in `seconds`, through the same
  state machine and history as any other alert.
- **Only `name`, `threshold`, `host`, and `enabled` are yours to set.** The
  API fills in `metric_name` `host.silence`, `operator` `>=`,
  `duration_seconds` 0 and no `tag_filter`, and rejects any other value for
  them. Sending them back unchanged, as the dashboard does when editing a
  rule, is fine. `migrations/007_host_down_rules.sql` enforces the same in
  the database.
- **Threshold 30-86400 seconds.** 30 is the silence that marks a host
  offline (`STALE_AFTER_SECONDS`); anything shorter would catch healthy
  hosts between reports. There's no separate duration because the
  threshold already is one: the alert fires as soon as it's crossed, with no
  pending stage, and its "breaching since" is the host's last report.
- **Resolves as recovered** on the first cycle after the host reports again.
- **Notifications talk about the host, not a value** (ALERT-07). In place
  of the series, value, and "breaching since", a host-down email or Slack
  message says how long the host has been silent and when it went silent
  (its last report), and the condition reads `no report for 2m`. From a
  live run with a 30-second rule, stopping the agent and starting it again
  41 seconds after its last report:

  ```
  Host down is FIRING: live-test-host has not reported for 31s.

    Silent for:  31s
    Condition:   no report for 30s
    Went silent: 2026-11-30 12:22:31 UTC
    Fired at:    2026-11-30 12:23:02 UTC
  ```

  ```
  Host down on live-test-host has RESOLVED: the host is reporting again,
  after 41s without a report.
  ```

  The recovery's silence ends at the report that ended it, not at the
  check that noticed it: that check's value is the time since the report,
  so it's subtracted (`_silence()` in `notify.py`). A host-down alert closed
  as not evaluated says it is **not** because the host came back: the host
  was retired (below) or removed, or the rule was disabled, edited so it no
  longer covers the host, or deleted.
- **Measured by the API server's clock**, by when reports arrive, so unlike
  the host's other rules this one works even if the host's own clock is
  wrong.
- **Not while catching up.** For the first 90 seconds after the API starts
  or the database comes back (`CATCH_UP_SECONDS`), host-down rules aren't
  evaluated, since every host looks silent while the API itself couldn't
  take reports. Their open alerts are held meanwhile, like other enabled
  rules' alerts, rather than resolved.
- **Retired after a week.** A host silent for more than 7 days
  (`RETIRED_AFTER_SECONDS` in `store.py`) is no longer watched, and an alert
  still firing on it closes as not evaluated. Hosts are only removed by
  hand (a SQL delete, see the run-book), so without a cut-off every machine
  switched off for good and never removed would keep an alert firing
  forever.

## Anomaly markers (DASH-10)

The dashboard marks unusual samples on its history charts. Which ones is
decided here, with the same baseline, spread floor, and deviation as anomaly
rules (`find_anomalies()` in `pulse_ingest/anomaly.py`), so a marker and a
rule's σ mean the same thing.

**`GET /hosts/{host}/metrics/{name}/anomalies`** returns, per series, each
run of consecutive samples at least `sigma` from their rolling baseline, in
the same direction:

```bash
curl "http://127.0.0.1:8000/hosts/live-host/metrics/cpu.usage/anomalies?start=1793626240&end=1793626245"
```

A real response (one core, numbers rounded) from a run with the agent at a
1s interval and every core busy-looped for 15 seconds:

```json
{
  "host": "live-host", "name": "cpu.usage", "start": 1793626240, "end": 1793626245,
  "window_seconds": 3600, "min_samples": 30, "sigma": 3.0,
  "series": [
    {"unit": "percent", "tags": {"core": "1", "environment": "demo"}, "anomalies": [
      {"start": 1793626242.1, "end": 1793626244.1, "direction": "above", "points": [
        {"timestamp": 1793626242.1, "value": 36.3, "mean": 1.15, "spread": 2.73, "deviation": 12.9},
        {"timestamp": 1793626243.1, "value": 100.0, "mean": 1.53, "spread": 4.57, "deviation": 21.53},
        {"timestamp": 1793626244.1, "value": 100.0, "mean": 2.6, "spread": 11.23, "deviation": 8.67}
      ]}
    ]}
  ]
}
```

Each sample's `spread` grows as the spike enters the baselines after it.
The host had only about 90 seconds of history, so after 11 samples the
spike had pulled its own baseline up enough to stop counting, 4 seconds
before the load stopped.

- `start`, `end`, and `window` work as in the baseline endpoint. `sigma` is
  more than 0 and at most 100 (default 3, a new anomaly rule's default),
  `422` otherwise.
- **Both directions.** A run is `above` or `below`; a sample past `sigma`
  the other way starts a new run. (A rule picks one side with its
  operator.)
- **Each sample against its own rolling baseline**, the window before it.
  The verdict on a sample never depends on which range is on screen. A
  lasting change is marked until it has pulled the baseline up behind it
  (36 samples, 6 minutes, for a jump after a steady hour at 3σ in
  `tests/test_anomaly.py`). That's the difference from a rule's open alert,
  which keeps its opening baseline and stays firing.
- `spread` is what the deviation was measured in (the baseline's standard
  deviation, at least 1% of its mean). `deviation` is `null` against a
  baseline that was constantly 0, where any change is infinitely far off
  (JSON has no infinity); `direction` still says which way.
- Only series with at least one run are listed. A sample with no baseline
  yet (fewer than 30 samples in its window) is never marked.

## Retention (STORE-04)

The API deletes metric samples older than `PULSE_RETENTION_DAYS` (default
7) once a night, at `PULSE_PRUNE_TIME` (default `03:00`, in the API's time
zone: the machine's, or `TZ`). Without it the database only grows: about
270 MB per host per day at 90 series every 10 seconds (OPS-06).

- **Why 7 days:** it's the dashboard's longest chart range, so every range
  it offers stays full. It keeps a host to about 2 GB, so a few hosts fit on
  a small VM's 25 GB disk next to the system and the images. Pruning runs
  once a night, so up to one extra day is stored before it does.
- **The minimum is 2 days.** A rule looks back at most its duration plus
  its baseline, up to 24 hours each; less would cut into what rules
  evaluate. `0` turns pruning off and keeps everything. Anything else stops
  the API at startup with a message.
- **Only samples go.** Hosts, rules, and the alert history stay. A host
  that has been silent for longer than the retention keeps its row on the
  fleet page, without readings.
- **How:** a `Pruner` thread inside the API process (`pulse_ingest/retention.py`),
  like the rule evaluator. It deletes one metric at a time, oldest first,
  10,000 rows per transaction, reading each batch from
  `metric_values_metric_ts_idx` (`store.prune_samples`). Ingestion and rule
  evaluation carry on between batches, and no transaction holds a night's
  deletions. Then `VACUUM (ANALYZE) metric_values` makes the freed space
  reusable for new samples, which keeps the table from growing past the
  retention. On a scratch database with two days of one host's samples
  (1.56 million rows), pruning the older day (777,510 rows) took 0.7 s and
  the vacuum 0.6 s.
- Nothing is pruned at startup, so an API restarted in the evening doesn't
  start deleting while it's in use. If Postgres is down at the prune time,
  the night is skipped (`Sample pruning skipped, database unavailable`) and
  the next night deletes both days' share. Shutting the API down mid-prune
  stops it after the current batch.
- Startup logs the setting: `Sample pruning on: keeping 7 days of samples,
  pruned nightly at 03:00 (next 2026-12-07 03:00 PST)`, and each run logs
  `Pruned 777510 sample(s) older than 7 days (before 2026-11-30 03:00 PST)
  in 1.3s`.

To prune now, or only count what would go. `--days N` overrides the
setting; here, against three days of one host's samples:

```
$ python -m pulse_ingest.retention --days 2 --dry-run
Would delete 777,690 sample(s) older than 2 days (before 2026-12-04 13:58 PST).
$ python -m pulse_ingest.retention --days 2
Deleted 777,690 sample(s) older than 2 days (before 2026-12-04 13:58 PST) in 1.3s.
```

It reads `PULSE_DATABASE_URL` and `PULSE_RETENTION_DAYS` like the API. In
the Compose stack: `docker compose exec api python -m pulse_ingest.retention`.

## Smoke test (OPS-02)

One command that checks the whole pipeline end to end, for before a demo or
after changing anything that touches it:

```bash
scripts/smoke-test.sh            # from the repo root
```

It starts the real API and the real agent as separate processes against a
scratch database, with local stand-ins for the mail server and the Slack
webhook, and drives them only the way a deployment would: through the
agent's config file, the REST API, and real SMTP and webhook deliveries.
Each check prints a line; the exit code is 0 if all pass, 1 if one fails
(it stops there and prints the tail of the API and agent logs), and 2 if the
agent isn't installed.

```
Pulse smoke test: agent -> API -> Postgres -> alert -> email + Slack
  ok      0.1s  scratch database pulse_smoke_9e7a658e created, 4 migrations applied
  ok      0.0s  local SMTP server on :34255, Slack webhook stand-in on :38113
  ok      0.3s  API healthy on :36043 (email and Slack notifications on)
  ok      0.0s  GET /hosts refused without a session (401); signed in through POST /auth/login
  ok      0.3s  agent reporting as smoke-host: online, 19 series stored
  ok      0.0s  rule #1 created through POST /rules: memory.total > 0 for 3s on smoke-host
  ok      3.3s  alert #1 firing 3.3s later, listed by GET /alerts
  ok      0.0s  firing email and Slack message delivered: '[Pulse] FIRING: Smoke test on smoke-host (environment=smoke)'
  ok      0.5s  threshold raised through PUT /rules; alert #1 resolved (recovered) after 0.5s
  ok      0.0s  resolved email and Slack message delivered: '[Pulse] RESOLVED: Smoke test on smoke-host (environment=smoke)'
  ok      2.0s  exactly one email and one Slack message per transition
  ok      0.0s  rule deleted; alert #1 stays in the history
PASS: 12 checks in 6.9s
```

How it differs from `tests/test_round_trip.py`, which covers similar
ground inside pytest:

- **Only public interfaces.** The rule is created, edited, and deleted with
  `POST`/`PUT`/`DELETE /rules`, and every result is read back through
  `GET /hosts` and `GET /alerts`, never with SQL. If the dashboard could
  see it, the smoke test checks it the same way.
- **A real recovery.** It resolves the alert by raising the rule's threshold
  out of reach, so the value is genuinely back within it (`recovered`). The
  round-trip test resolves by disabling the rule (`not_evaluated`), so
  between them both paths get exercised end to end.
- **Exactly once.** After the resolve it waits a few more evaluation cycles
  and checks that exactly two emails and two Slack messages went out: none
  for the pending step, and no duplicates.
- **History survives.** Deleting the rule leaves the alert listed by
  `GET /alerts` with `rule_id: null`.

It never touches a real inbox, channel, or database: `PULSE_*` settings
from your shell are ignored, the API gets its own random key, and the
scratch database is dropped afterwards even when a check fails.
`--timeout SECONDS` (default 30) sets how long each step may take, and
`--agent PATH` runs a different `pulse-agent`. `tests/test_smoke.py` runs
it as part of the test suite, including that a failure names the check,
prints the logs, and still cleans up.

## Load test (OPS-06)

How many hosts one API process and Postgres keep up with, and which queries
slow down as history piles up:

```bash
scripts/load-test.sh                  # a quick run, about three minutes
scripts/load-test.sh --history-hosts 20 --history-hours 24 --hosts 100,250,500,1000,2000,4000
```

`pulse_ingest/loadtest.py` seeds a scratch database with history (90
series per host every 10 seconds, inserted in time order the way live
ingestion writes it), starts the real API, times every endpoint the
dashboard polls and one rule-evaluation pass against that history, then
ramps up simulated agents POSTing real batches through the API until it
stops keeping up. The results, what they found, and what changed because
of them are in [`docs/ops-06-load-test.md`](../docs/ops-06-load-test.md).
`--skip-ingest` stops after the queries, and `--keep` keeps the database
for a closer look.

## Migrations

`python -m pulse_ingest.migrate` applies each un-applied `migrations/*.sql`
file in filename order. Each runs in its own transaction with its
`schema_migrations` bookkeeping row, so a failing migration leaves nothing
half-applied. To add one, create the next numbered file, e.g.
`002_add_something.sql`.

## Task mapping (Week 4)

| Task | File(s) |
| --- | --- |
| INGEST-01 payload schema | `pulse_ingest/schemas.py`, `tests/test_schemas.py` |
| INGEST-02 API scaffold + health check | `pulse_ingest/app.py`, `tests/test_health.py` |
| INGEST-03 `POST /metrics` + validation | `pulse_ingest/app.py`, `tests/test_ingest.py` |
| INGEST-04 API-key auth middleware | `pulse_ingest/auth.py`, `pulse_ingest/app.py`, `tests/test_auth.py` |
| STORE-03 batched write path | `pulse_ingest/store.py`, `pulse_ingest/app.py`, `tests/test_store.py` |
| INGEST-05 agent → API → Postgres round trip | `tests/test_round_trip.py` |
| STORE-01 Postgres schema | `migrations/001_initial_schema.sql` |
| STORE-02 migrations | `pulse_ingest/migrate.py`, `tests/test_migrate.py`, `scripts/dev-db.sh` |

## Task mapping (Week 5)

| Task | File(s) |
| --- | --- |
| DASH-02 latest-values endpoint | `pulse_ingest/store.py` (`get_latest`), `pulse_ingest/app.py`, `tests/test_queries.py`, `tests/test_dashboard_endpoints.py` |
| DASH-03 historical-values endpoint | `pulse_ingest/store.py` (`get_history`), `pulse_ingest/app.py`, `tests/test_queries.py`, `tests/test_dashboard_endpoints.py` |

## Task mapping (Week 6)

| Task | File(s) |
| --- | --- |
| FLEET-01 index/query cleanly across many hosts | `migrations/002_index_hosts_last_seen.sql`, `pulse_ingest/store.py` (`list_hosts`), `tests/test_queries.py`, `tests/test_migrate.py` |
| FLEET-02 host self-registration | `pulse_ingest/store.py` (`WriteResult.new_host`), `pulse_ingest/app.py`, `tests/test_store.py`, `tests/test_ingest.py`, `tests/fakes.py` |
| FLEET-03 fleet overview endpoint | `pulse_ingest/store.py` (`list_hosts` key metrics), `pulse_ingest/app.py` (`GET /hosts`), `tests/test_queries.py`, `tests/test_dashboard_endpoints.py` |
| FLEET-04 heartbeat/stale detection | `pulse_ingest/store.py` (`STALE_AFTER_SECONDS`, `HostSummary.status`), `tests/test_queries.py`, `tests/test_dashboard_endpoints.py` |
| FLEET-05 per-host detail endpoint | `pulse_ingest/store.py` (`get_host_summary`), `pulse_ingest/app.py` (`GET /hosts/{host}`), `tests/test_queries.py`, `tests/test_dashboard_endpoints.py` |

## Task mapping (Week 7)

| Task | File(s) |
| --- | --- |
| ALERT-01 alert rule schema | `migrations/003_alert_rules.sql`, `pulse_ingest/schemas.py` (`AlertRuleIn`), `tests/test_schemas.py`, `tests/test_migrate.py` |
| ALERT-02 rule evaluation loop | `pulse_ingest/alerts.py`, `pulse_ingest/store.py` (`rule_series`), `pulse_ingest/app.py` (lifespan), `tests/test_alerts.py`, `tests/test_alert_queries.py`, `tests/test_round_trip.py` |
| ALERT-03 sustained duration via sliding window | `pulse_ingest/alerts.py` (`evaluate`), `pulse_ingest/store.py` (`rule_series` window), `tests/test_alerts.py`, `tests/test_alert_queries.py`, `tests/test_round_trip.py` |
| ALERT-04 alert state machine | `migrations/004_alerts.sql`, `pulse_ingest/alerts.py` (`plan_transitions`, `AlertTracker`), `pulse_ingest/store.py` (`open_alerts`, `apply_alert_changes`), `tests/test_alerts.py`, `tests/test_alert_store.py`, `tests/test_migrate.py`, `tests/test_round_trip.py` |
| ALERT-05 rule management (API side) | `pulse_ingest/app.py` (`/rules` endpoints), `pulse_ingest/store.py` (`list_rules` .. `delete_rule`, `UnknownHostError`), `tests/test_rule_endpoints.py`, `tests/test_rule_store.py`, `tests/fakes.py`; UI in `dashboard/` |
| NOTIFY-01 email on fire and resolve | `pulse_ingest/notify.py`, `pulse_ingest/alerts.py` (`AlertTracker` hook), `pulse_ingest/app.py` (lifespan), `tests/test_notify.py`, `tests/test_alerts.py`, `tests/test_round_trip.py`, `tests/conftest.py` (`smtp_sink`) |

## Task mapping (Week 8)

| Task | File(s) |
| --- | --- |
| NOTIFY-02 Slack on fire and resolve | `pulse_ingest/notify.py` (`SlackConfig`, `build_slack_message`, `SlackChannel`, one `Notifier` thread per channel), `pulse_ingest/app.py` (`_notifier`), `tests/test_notify.py`, `tests/test_round_trip.py`, `tests/conftest.py` (`webhook_sink`) |
| DASH-09 alert history (API side) | `pulse_ingest/store.py` (`list_alerts`, `AlertHistory`), `pulse_ingest/app.py` (`GET /alerts`), `tests/test_alert_store.py`, `tests/test_alert_endpoints.py`, `tests/fakes.py`; page in `dashboard/` |
| OPS-02 end-to-end smoke test | `pulse_ingest/smoke.py` (also hosts the SMTP/webhook stand-ins the tests use), `scripts/smoke-test.sh`, `tests/test_smoke.py`, `tests/conftest.py` |
| OPS-03 restart catch-up (found against a test fleet) | `pulse_ingest/alerts.py` (`CATCH_UP_SECONDS`, `RuleEvaluator` catching-up flag, `plan_transitions(hold_rule_ids=)`, `AlertTracker`), `pulse_ingest/store.py` (`enabled_rule_ids`), `tests/test_alerts.py`, `tests/test_alert_store.py`; the rest of OPS-03 is in `agent/`, `scripts/test-fleet.sh`, and `docs/ops-03-stability-run.md` |

## Task mapping (Week 9)

| Task | File(s) |
| --- | --- |
| ANOM-01 rolling mean / std-dev baseline per series | `pulse_ingest/anomaly.py` (`rolling_baseline`), `pulse_ingest/app.py` (`GET /hosts/{host}/metrics/{name}/baseline`, `_time_range`), `tests/test_anomaly.py`, `tests/test_dashboard_endpoints.py`, `tests/fakes.py` |
| ANOM-02 anomaly rule type | `migrations/005_anomaly_rules.sql`, `pulse_ingest/schemas.py` (`kind`, `baseline_seconds`), `pulse_ingest/anomaly.py` (`baseline`, `spread`, `deviation`), `pulse_ingest/alerts.py` (`_evaluate`, `Evaluation.against`, `plan_transitions`), `pulse_ingest/store.py`, `pulse_ingest/notify.py` (`_condition`, `_baseline_details`), `pulse_ingest/app.py`, `tests/test_alerts.py`, `tests/test_anomaly.py`, `tests/test_schemas.py`, `tests/test_migrate.py`, `tests/test_alert_queries.py`, `tests/test_alert_store.py`, `tests/test_rule_store.py`, `tests/test_rule_endpoints.py`, `tests/test_notify.py`; UI in `dashboard/` |
| DASH-10 anomaly markers (API side) | `pulse_ingest/anomaly.py` (`find_anomalies`, `Anomaly`, `DEFAULT_SIGMA`), `pulse_ingest/app.py` (`GET /hosts/{host}/metrics/{name}/anomalies`, `_baselines`, `_anomaly_dict`), `tests/test_anomaly.py`, `tests/test_dashboard_endpoints.py`; UI in `dashboard/` |

## Task mapping (Week 15)

| Task | File(s) |
| --- | --- |
| ALERT-06 host-down alerts | `migrations/007_host_down_rules.sql`, `pulse_ingest/schemas.py` (`host_down` kind, `_host_down_defaults`, `_check_kind`), `pulse_ingest/store.py` (`host_down_series`, `RETIRED_AFTER_SECONDS`, `_RULE_SERIES_QUERY`), `pulse_ingest/alerts.py` (`_evaluate`, `RuleEvaluator.evaluate_once`), `tests/test_alerts.py`, `tests/test_alert_store.py`, `tests/test_schemas.py`, `tests/test_rule_endpoints.py` |
| ALERT-07 host-down notifications (API side) | `pulse_ingest/notify.py` (`describe`, `_condition`, `_silence`), `tests/test_notify.py`; UI in `dashboard/` |
| STORE-04 nightly pruning of old samples | `pulse_ingest/retention.py` (`RetentionConfig`, `next_prune_time`, `Pruner`, the CLI), `pulse_ingest/store.py` (`prune_samples`, `vacuum_samples`, `count_samples_before`), `pulse_ingest/app.py` (`_pruner`, lifespan), `tests/test_retention.py`; Compose settings in `docker-compose.yml`, `.env.example` |

## Task mapping (Week 12)

| Task | File(s) |
| --- | --- |
| OPS-06 load test and tuning | `pulse_ingest/loadtest.py`, `scripts/load-test.sh`, `migrations/006_index_metric_values_metric_ts.sql`, `pulse_ingest/store.py` (`_INSERT_VALUES`, `_LIST_HOSTS`, `_LATEST_QUERY`, `LATEST_WINDOW_SECONDS`, `_configure_connection`), `pulse_ingest/alerts.py` (slow-cycle warning), `tests/test_queries.py`, `tests/test_migrate.py`, `tests/test_alerts.py`; results in `docs/ops-06-load-test.md`; the agent's buffer change is in `agent/` |
