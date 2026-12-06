# Setting up Pulse

From a fresh clone to a working stack: Postgres, the ingest API, an agent
on this machine, and the dashboard, then optional notifications and more
hosts. Every step below was run in order on a fresh clone while writing
this.

- Just want to see it running? `scripts/demo.sh` does all of this in one
  command; see the [README](../README.md#try-it).
- Running Pulse on a server? [deploy.md](deploy.md) starts the whole
  server side with Docker Compose, HTTPS included.
- Putting the agent on a real server? See
  [`agent/DEPLOY.md`](../agent/DEPLOY.md).
- Keeping it running, or something is wrong? See the
  [run-book](runbook.md).

## Prerequisites

| Tool | Version | Used for |
| --- | --- | --- |
| Python | 3.10 or newer | The agent and the ingest API |
| Node.js | 20 or newer (18.19 also works) | The dashboard |
| Docker | Any recent version | The development Postgres and the test fleet |
| `git`, `curl` | | Getting the code, checking endpoints |

It runs on Linux, macOS, and Windows under WSL2. Each part (`agent/`,
`ingest/`, `dashboard/`) is its own project with its own dependencies, so
they are installed separately below.

## 1. Get the code

```bash
git clone https://github.com/BapePreme2/CSCI490-Pulse.git
cd CSCI490-Pulse
```

Every command below starts from this directory.

## 2. Start Postgres

```bash
scripts/dev-db.sh up
```

```
Postgres ready: postgresql://pulse:pulse@localhost:5432/pulse
```

This runs PostgreSQL 16 in a Docker container called `pulse-postgres` on
port 5432, with **development-only** credentials (`pulse`/`pulse`) and its
data in a Docker volume, so it survives restarts. `scripts/dev-db.sh` also
takes `down`, `status`, `psql` (a SQL shell), and `reset` (deletes the
container *and all its data*).

To use a Postgres you already run instead, create a database and user for
Pulse and point `PULSE_DATABASE_URL` at it in step 3.

## 3. Start the ingest API

```bash
cd ingest
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m pulse_ingest.migrate
```

The last command creates the tables and prints `Applied: 001_initial_schema,
...`. It is safe to run again; it then prints `Database is up to date.` Then choose an API key for your agents and start
the API:

```bash
export PULSE_API_KEYS="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
echo "$PULSE_API_KEYS"              # copy this; the agent needs it in step 4
export PULSE_ADMIN_PASSWORD_HASH="$(python -m pulse_ingest.auth hash-password)"   # asks for a dashboard password
uvicorn pulse_ingest.app:app        # http://127.0.0.1:8000
```

The dashboard then asks you to sign in as `admin` with that password. Skip
the `PULSE_ADMIN_PASSWORD_HASH` line and sign-in is off: the dashboard opens
without asking, and so does the API, to anyone who can reach it. That's fine
on your own machine, never on a server.

Its log should look like this; notifications stay off until step 7:

```
2026-11-16 03:26:11,819 INFO pulse_ingest.app: Email notifications off (PULSE_SMTP_HOST not set)
2026-11-16 03:26:11,819 INFO pulse_ingest.app: Slack notifications off (PULSE_SLACK_WEBHOOK_URL not set)
INFO:     Started server process [2635]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8000 (Press CTRL+C to quit)
```

Leave it running and check it from another terminal:

```bash
curl http://127.0.0.1:8000/health     # {"status":"ok","version":"0.1.0"}
```

FastAPI's interactive API documentation is at
<http://127.0.0.1:8000/docs>.

## 4. Start an agent on this machine

In a second terminal:

```bash
cd agent
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp config.example.yaml config.yaml
```

Edit `config.yaml` and set two lines (the rest can stay as they are):

```yaml
endpoint: "http://127.0.0.1:8000/metrics"
api_key: "<the key from step 3>"
```

Try one cycle first, so any mistake shows up as a clear error:

```bash
pulse-agent --config config.yaml --once --log-level DEBUG
```

Look for a line like `Sent 40 metric(s): {"accepted":40,"stored":40,"new_host":true}`
and no errors. The first cycle leaves out the rate metrics (disk I/O,
network), which need a second reading, so later cycles send more: about 90
on the development machine. A `401` means the key doesn't match the API's `PULSE_API_KEYS`; a
connection error means the API isn't running or `endpoint` is wrong. Then
run it for real:

```bash
pulse-agent --config config.yaml      # reports every 10s until Ctrl-C
```

The host is registered automatically by its first report:

```bash
curl -s http://127.0.0.1:8000/hosts
```

shows this machine with `"status": "online"`.

## 5. Start the dashboard

In a third terminal:

```bash
cd dashboard
npm install
npm run dev                            # http://localhost:5173
```

Open <http://localhost:5173> and sign in (if you set a password in step 2).
The fleet page lists this machine; click it for live tiles, the CPU history
chart, and the listening ports.

The dashboard calls the API straight from the browser. It expects the API
at `http://localhost:8000`, and the API only answers browser requests from
origins in `PULSE_CORS_ORIGINS` (default `http://localhost:5173`). If you
change either address, set `VITE_API_BASE_URL` for the dashboard and
`PULSE_CORS_ORIGINS` for the API to match, or every page says "Could not
reach the ingestion API." with a CORS error in the browser console.

## 6. Check that alerting works

On the dashboard's **Alert rules** page, click **New rule** and create one
that is always true: name `Test`, metric `memory.total`, operator `>`,
threshold `0`, for `0` seconds. Within one evaluation cycle (10 seconds) the
API logs

```
2026-11-16 03:29:05,605 WARNING pulse_ingest.alerts: Alert 1 FIRING: #1 'Test' on BapePreme: memory.total{environment=dev} = 15547.7 MB (> 0)
```

and the **Alerts** page shows "1 alert firing now." Delete the rule and,
within another cycle, the alert resolves as **No longer evaluated**
(deleting a rule isn't a recovery) and stays in the history.

For the same check automated, with notifications included:

```bash
scripts/smoke-test.sh                  # needs agent/.venv and ingest/.venv from steps 3-4
```

It uses its own scratch database and prints one line per check, ending in
`PASS`. See [Smoke test](../ingest/README.md#smoke-test-ops-02).

## 7. Turn on notifications (optional)

Notifications are configured with environment variables on the API, and
the API needs a restart to pick them up.

**Try email locally**, with a mail server that prints every message instead
of delivering it:

```bash
# terminal A
cd ingest && source .venv/bin/activate
python -m aiosmtpd -n -l 127.0.0.1:1025

# terminal B: restart the API with
export PULSE_SMTP_HOST=127.0.0.1 PULSE_SMTP_PORT=1025 PULSE_SMTP_SECURITY=none
export PULSE_ALERT_EMAIL_FROM=pulse@localhost PULSE_ALERT_EMAIL_TO=me@localhost
uvicorn pulse_ingest.app:app
```

**Real email:** set `PULSE_SMTP_HOST`, `PULSE_ALERT_EMAIL_FROM`,
`PULSE_ALERT_EMAIL_TO`, and (usually) `PULSE_SMTP_USERNAME` and
`PULSE_SMTP_PASSWORD`. For Gmail that is `smtp.gmail.com` with an app
password, not the account password.

**Slack:** set `PULSE_SLACK_WEBHOOK_URL` to an incoming-webhook URL. How to
create one is in [Slack](../ingest/README.md#slack).

The API's startup log says which channels are on. A partly configured
email setup stops the API at startup with a message naming what's missing,
rather than running with alerts that go nowhere.

## 8. Add more hosts (optional)

**Containers on this machine.** `scripts/test-fleet.sh` starts agents in
Docker containers, each a separate host. The containers reach the API
through Docker's network, so restart the API listening on every interface
first:

```bash
uvicorn pulse_ingest.app:app --host 0.0.0.0
PULSE_API_KEY="$PULSE_API_KEYS" scripts/test-fleet.sh up 3     # from the repo root
```

`fleet-1` to `fleet-3` appear on the fleet page within a few seconds.
`scripts/test-fleet.sh down` removes them. Stopping, pausing, and
restarting single hosts to see failures is in
[`docs/ops-03-stability-run.md`](ops-03-stability-run.md#running-it-yourself).

**Real machines.** Follow [`agent/DEPLOY.md`](../agent/DEPLOY.md): build a
wheel, install it under `/opt/pulse-agent`, and run it as a systemd service.
The API has to be reachable from those machines. To put it on the internet,
run it with [deploy.md](deploy.md): behind HTTPS, with sign-in required.

## Configuration reference

### Ingest API

Environment variables, read at startup.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PULSE_DATABASE_URL` | `postgresql://pulse:pulse@localhost:5432/pulse` | Postgres connection URL. Also used by `python -m pulse_ingest.migrate`. |
| `PULSE_API_KEYS` | none | Comma-separated keys agents may use. With none, every agent request is rejected (logged as a warning at startup). List the old and new key together to rotate. |
| `PULSE_CORS_ORIGINS` | `http://localhost:5173` | Comma-separated browser origins allowed to call the API: the dashboard's URL. |
| `PULSE_ADMIN_USERNAME` | `admin` | The dashboard's sign-in name. |
| `PULSE_ADMIN_PASSWORD_HASH` | unset (sign-in off) | The dashboard password, hashed: run `python -m pulse_ingest.auth hash-password` in `ingest/` and paste its output. |
| `PULSE_ADMIN_PASSWORD` | unset | The password in plain text instead, hashed at startup. For local demos; `PULSE_ADMIN_PASSWORD_HASH` wins if both are set. |
| `PULSE_SESSION_SECRET` | random per start | Signs session cookies. Set any long random string so sign-ins survive a restart; changing it signs everyone out. |
| `PULSE_SESSION_TTL_HOURS` | `12` | How long a sign-in lasts (at most 720). |
| `PULSE_COOKIE_SECURE` | `auto` | `auto` marks the session cookie `Secure` (HTTPS only) when the sign-in came over HTTPS; `true` always, `false` never. |
| `PULSE_LOGIN_MAX_FAILURES` | `5` | Failed sign-ins allowed per client address per window, after which it gets `429` until the oldest one ages out. |
| `PULSE_LOGIN_WINDOW_MINUTES` | `15` | That window. |
| `PULSE_ALERT_INTERVAL_SECONDS` | `10` | How often every enabled rule is evaluated. |
| `PULSE_RETENTION_DAYS` | `7` | Samples older than this many days are deleted every night: at least 2, or `0` to keep everything. Each host adds about 270 MB a day. See [Retention](../ingest/README.md#retention-store-04). |
| `PULSE_PRUNE_TIME` | `03:00` | When that happens, as a 24-hour time in the API's time zone. |
| `TZ` | the machine's | The API's time zone, e.g. `America/Los_Angeles`, for `PULSE_PRUNE_TIME` and log timestamps. UTC in the Docker image unless set. |
| `PULSE_SMTP_HOST` | unset (email off) | SMTP server. Email needs this, `PULSE_ALERT_EMAIL_FROM`, and `PULSE_ALERT_EMAIL_TO`. |
| `PULSE_ALERT_EMAIL_FROM` | | Sender, e.g. `Pulse <alerts@example.com>`. |
| `PULSE_ALERT_EMAIL_TO` | | Recipients, comma-separated. |
| `PULSE_SMTP_SECURITY` | `starttls` | `starttls`, `ssl`, or `none` (local test servers only). |
| `PULSE_SMTP_PORT` | 587, 465, or 25 | Defaults to match the security mode. |
| `PULSE_SMTP_USERNAME`, `PULSE_SMTP_PASSWORD` | unset | SMTP login, both or neither. |
| `PULSE_SLACK_WEBHOOK_URL` | unset (Slack off) | Slack incoming-webhook URL. Treat it as a secret. |

`uvicorn` options matter too: `--host` (default `127.0.0.1`, only this
machine) and `--port` (default `8000`). Run exactly **one** API process:
`--workers` above 1 would evaluate every rule more than once.

### Agent

`config.yaml`, passed with `--config`. The full annotated example is
[`agent/config.example.yaml`](../agent/config.example.yaml).

| Key | Default | Meaning |
| --- | --- | --- |
| `endpoint` | required | Full URL of the API's `POST /metrics`, `http://` or `https://`. |
| `api_key` | required | One of the API's `PULSE_API_KEYS`. |
| `interval_seconds` | `10` | Seconds between reports. Keep it at 30 or below: a longer gap marks the host offline between reports and stops duration rules from ever being sustained. |
| `hostname` | the machine's hostname | The name the host appears under. |
| `environment` | none | Optional label added to every metric, e.g. `production`. |
| `tags` | `{}` | Other labels added to every metric. May not contain `host` or `environment`. |
| `buffer_max_batches` | `100` | Collection cycles kept in memory while the API is unreachable, before the oldest is dropped for each new one. 100 is about 16 minutes at a 10s interval. |
| `request_timeout_seconds` | `10` | How long to wait for the API before counting a send as failed. |
| `sensitive_ports` | built-in list | Ports flagged as exposed when reachable from other machines (SSH, RDP, databases, ...). `[]` turns the check off. |

Command-line flags: `--once` (one cycle, then exit), `--dry-run` (log what
would be sent instead of sending it), and `--log-level` (default `INFO`).

### Dashboard

| Variable | Default | Meaning |
| --- | --- | --- |
| `VITE_API_BASE_URL` | `http://localhost:8000` | Where the browser finds the API. Read when `npm run dev` or `npm run build` runs, so a change needs a restart or rebuild. |

### Scripts

| Script | Settings |
| --- | --- |
| `scripts/demo.sh` | `--no-fleet` skips the containers; `PULSE_DEMO_HOSTS` sets how many (default 3); `PULSE_SLACK_WEBHOOK_URL` also posts alerts to a real Slack channel. |
| `scripts/test-fleet.sh` | `PULSE_API_KEY` (required for `up`), `PULSE_FLEET_ENDPOINT` (default `http://host.docker.internal:8000/metrics`), `PULSE_FLEET_INTERVAL` (default 10). |
| `scripts/smoke-test.sh` | `--timeout SECONDS` per step (default 30), `--agent PATH` to test a different `pulse-agent`. Ignores every `PULSE_*` setting in your shell. |
| `scripts/load-test.sh` | `--history-hosts`, `--history-hours`, `--hosts 100,250,...`, `--interval`, `--step-seconds`, `--skip-ingest`, `--keep`. See [Load test](../ingest/README.md#load-test-ops-06). |
| `scripts/dev-db.sh` | `up`, `down`, `status`, `psql`, `reset`. |
| `scripts/image-test.sh`, `scripts/compose-test.sh` | `--no-build` uses the images already built. `compose-test.sh` ignores every `PULSE_*` setting in your shell. |

## Running the tests

```bash
(cd agent && .venv/bin/pytest)
(cd ingest && .venv/bin/pytest)        # start Postgres first; database tests skip without it
(cd dashboard && npm test && npm run build)
scripts/smoke-test.sh
scripts/image-test.sh                  # the container images; needs Docker, takes a minute the first time
scripts/compose-test.sh                # docker-compose.yml, the whole stack; about a minute
```

The ingest suite includes real-process tests that start the API and the
agent as separate programs against a scratch database
(`tests/test_round_trip.py`), so it needs `agent/.venv` as well. `npm run
build` type-checks the dashboard before bundling it. `scripts/image-test.sh`
builds the API and dashboard images and runs them with a throwaway Postgres
on their own Docker network, checking everything through the proxy.
`scripts/compose-test.sh` starts `docker-compose.yml` under a throwaway
project name and checks the stack, including a restart; see
[deploy.md](deploy.md#testing-the-compose-file).
