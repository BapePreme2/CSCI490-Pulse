# Pulse run-book

How to operate Pulse once it is set up: start and stop it, tell whether it
is healthy, make routine changes, and fix it when something goes wrong.
Setup itself is in [setup.md](setup.md); how the parts work is in
[architecture.md](architecture.md).

Commands are run from the repository root and assume the API on
`127.0.0.1:8000` and the development Postgres container from
`scripts/dev-db.sh`. SQL is run in `scripts/dev-db.sh psql`. With a
different Postgres, use `psql "$PULSE_DATABASE_URL"` instead. For the Docker
Compose stack, [deploy.md](deploy.md#operating-it) has the equivalent
commands (logs, SQL shell, upgrades, backups); the symptoms and fixes below
are the same.

- [What runs where](#what-runs-where)
- [Starting and stopping](#starting-and-stopping)
- [Health check](#health-check)
- [Routine tasks](#routine-tasks)
- [When something goes wrong](#when-something-goes-wrong)
- [Log messages](#log-messages)

## What runs where

| Component | Runs as | Logs | Healthy when |
| --- | --- | --- | --- |
| Postgres | Docker container `pulse-postgres` | `docker logs pulse-postgres` | `scripts/dev-db.sh status` says `(healthy)` |
| Ingest API | `uvicorn pulse_ingest.app:app`, exactly **one** process | Its standard output | `curl http://127.0.0.1:8000/health` returns `{"status":"ok",...}` and `GET /hosts` returns `200` |
| Rule evaluator and notifier | Threads inside the API process | The API's log | No `Alert evaluation skipped` or `Alert evaluation failed` lines |
| Pruner (STORE-04) | A thread inside the API process, running nightly | The API's log | A `Pruned N sample(s)` line every night |
| Agent | `pulse-agent`, one per monitored host; on servers, the `pulse-agent` systemd service | Standard output; on servers, `journalctl -u pulse-agent` | Its host is `"online"` in `GET /hosts` |
| Dashboard | `npm run dev` (Vite) in development | The browser's developer console | Pages load without "Could not reach the ingestion API." |

## Starting and stopping

**Start in this order:** Postgres, migrations, API, then agents and the
dashboard.

```bash
scripts/dev-db.sh up
(cd ingest && .venv/bin/python -m pulse_ingest.migrate)    # "Database is up to date." if nothing new
(cd ingest && source .venv/bin/activate && PULSE_API_KEYS=... uvicorn pulse_ingest.app:app)
```

The order is forgiving. An agent started before the API keeps its metrics
and delivers them once the API is up. An API started before Postgres
starts anyway: `/health` answers, everything that needs the database
answers `503`, and the log shows `Alert evaluation skipped, database
unavailable` every cycle. Once Postgres is up it carries on by itself, with
no restart.

**Stopping.** Ctrl-C (or `SIGTERM`) stops any part cleanly:

- **API:** stops evaluating, then sends any queued notifications for up to
  10 seconds before exiting. Agents keep collecting meanwhile and deliver
  everything when it is back, as long as the outage fits in their buffer:
  100 collection cycles by default (`buffer_max_batches`), about 16 minutes
  at the default 10s interval.
  For 90 seconds after it starts again, alerts on quiet hosts are held
  rather than resolved, so a restart doesn't resolve and re-fire every
  alert.
- **Agent:** exits at once and logs how many collected metrics, if any,
  were never delivered.
- **Postgres:** `scripts/dev-db.sh down`. The data stays in its Docker
  volume. (`scripts/dev-db.sh reset` deletes it.)

`scripts/demo.sh` starts and stops everything except Postgres in one
terminal, on its own `pulse_demo` database.

## Health check

Four commands that answer "is it working?":

```bash
curl -s http://127.0.0.1:8000/health
curl -s http://127.0.0.1:8000/hosts \
  | python3 -c 'import json,sys; [print(h["status"].ljust(8), h["hostname"]) for h in json.load(sys.stdin)["hosts"]]'
curl -s 'http://127.0.0.1:8000/alerts?state=firing&limit=1' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["firing_count"], "alert(s) firing")'
docker exec pulse-postgres psql -U pulse -d pulse -tAc \
  "SELECT pg_size_pretty(pg_database_size(current_database()))"
```

1. The API is up.
2. Every host you expect is listed as `online`. A host is offline when the
   API hasn't heard from it in 30 seconds.
3. How many alerts are firing right now (the same number the Alerts page
   shows).
4. How big the database is. It levels off once the oldest samples reach
   the retention period (7 days by default); see
   [Check disk use and prune old samples](#check-disk-use-and-prune-old-samples).

The API's log should have no `ERROR` lines and no tracebacks, except
`Database unavailable` ones while Postgres is down. `WARNING` lines for
alerts firing are expected.

## Routine tasks

### Add a host

Install and start the agent on it ([`agent/DEPLOY.md`](../agent/DEPLOY.md)).
Its first report registers it (the API logs `New host registered: <name>`),
and fleet-wide rules cover it at once. Nothing needs to change on the API.

### Remove a host

Stop its agent first, or its next report registers it again. Then:

```sql
DELETE FROM hosts WHERE hostname = 'old-host';
```

This also deletes all its samples, its alerts, and any rules scoped to that
host alone. Fleet-wide rules are unaffected. There is no API endpoint for
this, on purpose: it deletes history.

A host that is renamed (a new `hostname` in its config) shows up as a new
host, and the old name stays listed as offline until it is removed this way.
Their histories are not merged.

### Rotate the API key

Without losing data from any agent:

1. Restart the API with both keys:
   `PULSE_API_KEYS="<old-key>,<new-key>"`.
2. Put the new key in each agent's `config.yaml` and restart the agent
   (`sudo systemctl restart pulse-agent` on servers).
3. Restart the API with only the new key.

An agent still on the old key after step 3 logs
`HTTP 401 from <endpoint>: check api_key; will retry` and keeps its metrics
until it is fixed, within its buffer limit.

### Silence a noisy rule

On the **Alert rules** page, edit the rule and untick **Enabled**. Its open
alerts resolve on the next cycle as **No longer evaluated**, with a
notification that says so. There is no snooze: a rule is on or off. When it
is turned back on it judges the stored history straight away, so if the
condition has already held for the rule's duration, it fires on its first
cycle.

### Change notification settings

Set the new `PULSE_SMTP_*`, `PULSE_ALERT_EMAIL_*`, or
`PULSE_SLACK_WEBHOOK_URL` values and restart the API. The startup log shows
which channels are on. Alerts already open are unaffected; the next fire or
resolve uses the new settings.

### Upgrade Pulse

Back up first (below), then:

```bash
git pull
(cd ingest && .venv/bin/pip install -e ".[dev]" && .venv/bin/python -m pulse_ingest.migrate)
# restart the API
(cd dashboard && npm install)
# restart the dashboard (or npm run build for a static build)
scripts/smoke-test.sh
```

Each migration runs in its own transaction, so a failed one leaves the
database as it was. Agents on servers are upgraded separately, a wheel at a
time ([`agent/DEPLOY.md`](../agent/DEPLOY.md#updating)).

### Back up and restore

```bash
docker exec pulse-postgres pg_dump -U pulse -d pulse -Fc > pulse-$(date +%F).dump
```

To restore, into a new database so nothing is overwritten by accident:

```bash
docker exec pulse-postgres createdb -U pulse pulse_restored
docker exec -i pulse-postgres pg_restore -U pulse -d pulse_restored --no-owner < pulse-2026-11-16.dump
```

Then point the API at it with
`PULSE_DATABASE_URL=postgresql://pulse:pulse@localhost:5432/pulse_restored`.
The dump includes the `schema_migrations` table, so the migration tool
knows the restored database's version.

### Check disk use and prune old samples

The API deletes samples older than `PULSE_RETENTION_DAYS` (default 7) every
night at `PULSE_PRUNE_TIME` (default 03:00), and logs `Pruned N sample(s)
older than 7 days ...` when it does
([Retention](../ingest/README.md#retention-store-04)). Its startup log says
which setting it's using. To see where the space goes:

```sql
SELECT count(*) AS samples,
       min(ts) AS oldest,
       pg_size_pretty(pg_total_relation_size('metric_values')) AS samples_size,
       pg_size_pretty(pg_database_size(current_database())) AS database_size
FROM metric_values;
```

`oldest` should be no older than the retention period plus a day (the
time until tonight's prune).

How much disk the samples need, at about 270 MB per host per day
([OPS-06](ops-06-load-test.md)), counting the extra day before each night's
prune:

| `PULSE_RETENTION_DAYS` | 1 host | 3 hosts | 5 hosts |
| --- | --- | --- | --- |
| 2 | 0.8 GB | 2.4 GB | 4 GB |
| 7 (default) | 2.2 GB | 6.5 GB | 11 GB |
| 14 | 4.1 GB | 12 GB | 20 GB |
| 30 | 8.4 GB | 25 GB | 42 GB |

To keep a different amount, set `PULSE_RETENTION_DAYS` and restart the API.
It can't be less than 2: rule windows reach back as far as a rule's
duration plus its baseline, at most 24 hours each. `0` keeps everything.
To free space now, without waiting for the night (after lowering the
setting, or with the disk filling up):

```bash
(cd ingest && .venv/bin/python -m pulse_ingest.retention --dry-run)     # how many would go
(cd ingest && .venv/bin/python -m pulse_ingest.retention --days 3)      # delete all but the last 3 days
```

Each prune ends with `VACUUM`, which makes the freed space reusable for new
samples without shrinking the files on disk. `VACUUM FULL metric_values`
returns it to the operating system, but locks the table, and with it
ingestion, while it runs, which can take minutes on a large table. Agents
ride out up to about 16 minutes in their buffers. Alert history lives in `alerts` and is
not affected.

## When something goes wrong

Each entry is a symptom, then what to check, in order.

### A host shows offline

The API hasn't received a report from it in 30 seconds.

1. **Is the agent running?** On a server, `systemctl status pulse-agent`
   and `journalctl -u pulse-agent -n 50`. In the test fleet,
   `scripts/test-fleet.sh status` and `scripts/test-fleet.sh logs fleet-2`.
2. **What does its log say?**
   - `Could not reach <endpoint>`: the API is down, or the host can't reach
     it. From the host, `curl <endpoint without /metrics>/health`.
   - `HTTP 401 from <endpoint>: check api_key`: the key isn't in the API's
     `PULSE_API_KEYS` (see [Rotate the API key](#rotate-the-api-key)).
   - `Config error: ...`: the message names the field to fix.
3. **Did the API just restart?** Every host shows offline for a few seconds
   afterwards, until each agent's next retry lands. That is expected and
   doesn't affect alerts.
4. **Is `interval_seconds` above 30?** Then the host is offline between
   every pair of reports. Lower it.

A host-down rule (the **Host down** type in the dashboard's rule form, or
`"kind": "host_down"` through the API) turns this into an alert: it fires
once a host has been silent for the rule's threshold (at least 30 seconds)
and resolves when the host reports again. It waits 90 seconds after the API
restarts before judging any host, so a restart doesn't fire it.

### The API answers 503, or logs "database unavailable"

Postgres is unreachable.

1. `scripts/dev-db.sh status`. If it isn't running, `scripts/dev-db.sh up`.
2. If you use another Postgres, check `PULSE_DATABASE_URL` and that the
   server accepts connections from the API's machine.

Meanwhile, every request that needs the database waits up to 5 seconds for
a connection before answering `503`, and logs `ERROR pulse_ingest.app:
Database unavailable` with a traceback. Agents see the `503`, keep their
metrics, and retry. Because each attempt waits those 5 seconds, their
reports arrive about every 15 seconds instead of 10 until the database is
back.

The API reconnects on its own; there is no need to restart it. The agents'
buffered metrics are then delivered, so the outage leaves no gap in the
data unless it outlasts their buffer. (Checked with a 34-second outage: no
samples lost, and an API started while Postgres was down recovered the same
way.)

### The API won't start

| Error at startup | Fix |
| --- | --- |
| `Email notifications are only partly configured; also set ...` | It names the missing variables. Set them, or unset every `PULSE_SMTP_*` and `PULSE_ALERT_EMAIL_*` variable. |
| `PULSE_SLACK_WEBHOOK_URL must be a webhook URL starting with https://` | Set it to the full `https://hooks.slack.com/services/...` URL, or unset it. |
| `[Errno 98] error while attempting to bind on address ('127.0.0.1', 8000): address already in use` | Something already listens on port 8000, often a forgotten API or `scripts/demo.sh`. Find it with `ss -ltnp \| grep :8000`. |

If it starts but requests fail with `500 Internal Server Error` and the log
shows `relation "..." does not exist` or `column "..." does not exist`
(with `Alert evaluation failed` every cycle), the database is missing some
or all of its migrations: `(cd ingest && .venv/bin/python -m pulse_ingest.migrate)`.

### Locked out of the dashboard

- **"Wrong username or password."** The username is `PULSE_ADMIN_USERNAME`
  (default `admin`). To set a new password, run `python -m
  pulse_ingest.auth hash-password` in `ingest/`, put the output in
  `PULSE_ADMIN_PASSWORD_HASH`, and restart the API. That also signs out
  every existing session.
- **"Too many sign-in attempts."** Five failures from one address within 15
  minutes lock that address out until the oldest failure is 15 minutes old.
  Wait, or restart the API, which clears the count.
- **"Sign-in isn't set up on the server."** The API has no password; set
  `PULSE_ADMIN_PASSWORD_HASH`.
- **Signed in, but sent straight back to the sign-in page.** The browser
  isn't keeping the cookie. Behind HTTPS this works as is. Over plain HTTP
  to a non-local address, a `Secure` cookie is dropped, so check that
  `PULSE_COOKIE_SECURE` isn't `true`. In development, load the dashboard
  from `localhost`, not `127.0.0.1`, since the API is at `localhost`.
- **Everyone is signed out after a restart.** Set `PULSE_SESSION_SECRET` so
  sessions survive restarts.

### The dashboard says "Could not reach the ingestion API."

1. **Is the API up?** `curl http://127.0.0.1:8000/health`.
2. **CORS?** Open the browser's developer console. "Blocked by CORS policy"
   means `PULSE_CORS_ORIGINS` doesn't include the dashboard's exact origin:
   scheme, host, and port all count, so `http://127.0.0.1:5173` and
   `http://localhost:5173` are different. Set it and restart the API.
3. **Right address?** The dashboard looks for the API at
   `VITE_API_BASE_URL` (default `http://localhost:8000`), read when Vite
   starts. Restart `npm run dev` after changing it.

### An alert should have fired but didn't

Work down the list; it usually stops at the second or third item.

1. **Is the rule enabled?** The Alert rules page shows an enabled badge.
2. **Does it match any series?** List what the host actually reports:

   ```bash
   curl -s http://127.0.0.1:8000/hosts/web-1/metrics/latest | python3 -m json.tool
   ```

   The rule's metric name must match exactly, and its tag filter must match
   the series' tags. `cpu.usage` with no filter watches every core *and* the
   overall reading; `{"core": null}` (core "must be absent" in the form)
   means overall CPU only.
3. **Is the threshold in the metric's own unit?** `disk.free` is in GB,
   memory in MB, CPU and disk usage in percent.
4. **Was the breach sustained?** A rule with a duration needs an unbroken
   run of breaching samples that long. A single sample back under the
   threshold, or a gap over 30 seconds between samples, starts the run
   over. At a 10s interval, a 5-minute rule needs 31 breaching samples in a
   row. A pending alert shows in SQL:

   ```sql
   SELECT id, rule_name, state, pending_since, last_value FROM alerts WHERE state <> 'resolved';
   ```

5. **Is the host's clock right?** A series is evaluated only if its latest
   sample is less than 30 seconds old *by the API server's clock*, and
   sample times come from the agent's clock. A host whose clock runs more
   than 30 seconds slow stays online on the dashboard but is never
   evaluated by any rule. Check `timedatectl` on both machines and turn on
   NTP.
6. **Anomaly rule?** It needs 30 samples in its baseline window before it
   judges anything (the first 5 minutes of a new host at a 10s interval),
   and deviations are measured in at least 1% of the baseline mean, so a
   nearly flat series needs a real change to count.
7. **Is the evaluator running?** The API log should not show
   `Alert evaluation failed` (with a traceback) or
   `Alert evaluation skipped, database unavailable`.

### An alert fired but no email or Slack message arrived

1. **Is the channel on?** The API's startup log says
   `Email notifications on: ...` or `... off (PULSE_SMTP_HOST not set)`,
   and the same for Slack.
2. **What did the notifier log?** For each notification, either
   `Sent email notification for alert N (fired)` or, after retries at 5s
   and 30s, `Giving up on email notification for alert N ... after 3
   attempts: <reason>`. The reason is the mail server's or Slack's answer:
   an authentication error usually means Gmail needs an app password, and
   `no_service` means the Slack webhook was deleted.
3. **Was it a fire or a resolve?** Pending alerts, and pending alerts that
   recover before firing, send nothing.
4. **Was the API killed?** Queued notifications live in memory. A normal
   stop sends them first; `kill -9` or a crash loses them.
5. Check the spam folder.

### A notification arrived twice, or not at all

More than one API process is evaluating the same database: `--workers`
above 1, or a second API (for example `scripts/demo.sh` and a development
API pointed at the same database). Each runs its own evaluator, so two of
them can both send the same transition, or whichever reaches a transition
first handles it with *its own* notification settings, which may have no
channels configured at all. (This happened while writing this run-book: a
leftover API without email settings fired an alert, so only its resolve
email arrived. Its log, not the main API's, had the `FIRING` line.) Find
every API with `pgrep -af uvicorn` and keep one.

### Many alerts resolved as "No longer evaluated" at once

Pulse stopped seeing data for those series. Either their hosts stopped
reporting (check the fleet page, then [A host shows offline](#a-host-shows-offline)),
the API couldn't reach Postgres for longer than its 90-second catch-up
window, or the rule was disabled, edited, or deleted. It never means the
values recovered, which is why it's reported separately.

### An agent logs "Metric buffer full"

The API has been unreachable longer than the agent's buffer holds (100
collection cycles by default, about 16 minutes at a 10s interval), and the
oldest cycle is dropped for each new one, so that period will have a gap.
Fix the connection first. To ride out longer outages, raise
`buffer_max_batches` in the agent's config: each buffered cycle of a
90-metric host takes about 26 KB of the agent's memory (2.5 MB for the
default 100).

### The API logs "Alert evaluation took ...s, longer than its 10s interval"

One pass over every enabled rule took longer than
`PULSE_ALERT_INTERVAL_SECONDS`, so rules are being checked less often than
configured. The cost of a pass is the number of samples in every matching
series' window: hosts × matching series × window length. In order of
effect:

1. **Anomaly rules with long baselines.** Each one reads its whole baseline
   window for every series it watches, every cycle: an hour of samples per
   series by default. Shorten `baseline_seconds`, or narrow the rule with a
   tag filter (overall CPU with `{"core": null}` rather than every core).
2. **Fleet-wide rules on per-core or per-port metrics.** A rule on
   `cpu.usage` with no tag filter watches nine series per 8-core host.
3. **A longer interval.** `PULSE_ALERT_INTERVAL_SECONDS=20` halves the work
   per minute, at the cost of alerts firing up to 20 seconds later.

For scale: in the OPS-06 load test, a pass over 500 hosts with seven
rules, one of them an anomaly rule with a 1-hour baseline, read 294,000
samples in 1.9 seconds, 63% of them for the anomaly rule.
[`docs/ops-06-load-test.md`](ops-06-load-test.md) has the details.

### An agent logs "Server rejected N metric(s) with HTTP 422"

The API refused the batch as invalid, so the agent dropped it rather than
retry forever. The rest of the log line is the API's reason. This normally
means the agent and API versions disagree, or too many `tags` (the limit is
20 per metric, `environment` and `host` included).

### `network.exposed_services` is above zero

A sensitive service (SSH, a database, the Docker API, ...) is listening on
an address other machines can reach. The host's page lists its listening
ports, with the exposed ones marked. Bind the service to `127.0.0.1` if
only local programs need it, or block it with a firewall. If the exposure
is intended, remove that port from the agent's `sensitive_ports` on that
host. Pulse sees only what the host listens on, so a cloud security group
or firewall may already block it.

### The database is growing too large

1. The API's startup log should say `Sample pruning on: keeping 7 days of
   samples, ...`. `Sample pruning off` means `PULSE_RETENTION_DAYS=0`.
2. Each night should log `Pruned N sample(s) ...`. A `Sample pruning
   skipped` or `Sample pruning failed` line instead says why it didn't.
   The API also has to be running at `PULSE_PRUNE_TIME`.
3. If pruning works and the disk is still too small, keep fewer days or
   prune now: see
   [Check disk use and prune old samples](#check-disk-use-and-prune-old-samples).

For scale: one host sending 90 metrics every 10 seconds adds about 780,000
rows a day.

## Log messages

The lines worth knowing, and what they mean.

**Ingest API**

| Message | Meaning |
| --- | --- |
| `New host registered: <name>` | A host's first report. |
| `Alert N pending, fires if sustained for 300s: ...` | A rule started breaching on a series. |
| `Alert N FIRING: ...` (WARNING) | The breach was sustained; notifications go out. |
| `Alert N resolved (recovered) after 420s firing: ...` | The value came back within the threshold (for a host-down rule, the host is reporting again). |
| `Alert N resolved (not_evaluated) ...` | The series stopped being evaluated; not a recovery. |
| `Alert evaluation skipped, database unavailable: ...` | Postgres is down; the evaluator retries every cycle. |
| `Database unavailable` (ERROR) + traceback | A request failed because Postgres is down; it was answered with `503`. |
| `psycopg.pool: error connecting in 'pool-1': ...` (WARNING) | The connection pool is still trying to reach Postgres. |
| `Alert evaluation failed` + traceback | A bug. The evaluator keeps running; report it with the traceback. |
| `Sample pruning on: keeping 7 days of samples, pruned nightly at 03:00 (next 2026-12-07 03:00 PST)` | The retention setting, at startup. |
| `Sample pruning off (PULSE_RETENTION_DAYS=0): metric samples are kept forever` | Nothing is ever deleted; the database grows by about 270 MB per host per day. |
| `Pruned N sample(s) older than 7 days (before ...) in 1.3s` | The nightly prune ran. |
| `Sample pruning skipped, database unavailable: ...` (WARNING) | Postgres was down at the prune time; the next night deletes both days' share. |
| `Sample pruning failed` + traceback | A bug. Pruning tries again the next night; report it with the traceback. |
| `Alert evaluation took 12.3s, longer than its 10s interval; ...` (WARNING) | Rules are being checked less often than configured; see [above](#the-api-logs-alert-evaluation-took-s-longer-than-its-10s-interval). |
| `No API keys configured (PULSE_API_KEYS); all agent requests will be rejected` | `PULSE_API_KEYS` is empty. |
| `Dashboard login off: no PULSE_ADMIN_PASSWORD_HASH or PULSE_ADMIN_PASSWORD set, so the dashboard and rule endpoints are open to anyone who can reach the API` (WARNING) | Sign-in is off. Fine on a development machine; on a server, set `PULSE_ADMIN_PASSWORD_HASH`. |
| `PULSE_SESSION_SECRET not set; dashboard sessions end whenever the API restarts` (WARNING) | Set `PULSE_SESSION_SECRET` to keep people signed in across restarts. |
| `Failed dashboard sign-in for user '<name>' from <address>` (WARNING) | A wrong username or password. |
| `Dashboard sign-in from <address> refused: too many failed attempts` (WARNING) | That address hit `PULSE_LOGIN_MAX_FAILURES`; see [Locked out of the dashboard](#locked-out-of-the-dashboard). Many of these is someone guessing. |
| `Dashboard sign-in: <name> from <address>` / `Dashboard sign-out` | Someone signed in or out. |
| `Sent <channel> notification for alert N (fired)` | A notification was delivered. |
| `<channel> notification for alert N (fired) failed, retrying in 5s: ...` | A delivery failed and will be retried. |
| `Giving up on <channel> notification for alert N ...` (ERROR) | It failed three times and was dropped. |

**Agent**

| Message | Meaning |
| --- | --- |
| `Pulse agent starting: host=... endpoint=... interval=...` | Started with this configuration. |
| `Could not reach <endpoint>: ...` | Network error or timeout; metrics kept, retried with backoff up to 60s. |
| `HTTP 401 from <endpoint>: check api_key; will retry` | Wrong API key. |
| `Send failed with HTTP 503 from <endpoint>; will retry` | The API is up but can't reach Postgres. |
| `Server rejected N metric(s) with HTTP 422, dropping them: ...` | Invalid batch; dropped, not retried. |
| `Metric buffer full (100 batches), dropped N oldest metric(s)` | The API has been unreachable longer than the buffer holds. |
| `Endpoint ... is not HTTPS; the API key is sent in plaintext` | Use `https://` for anything beyond a local test. |
