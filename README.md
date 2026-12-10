# Pulse

A self-built cloud infrastructure monitoring platform for CSCI 490
(Capstone), Fall 2026 — a host agent, an ingestion pipeline, a
threshold-and-duration alerting engine, and a fleet dashboard.

```mermaid
flowchart LR
  AG["pulse-agent<br/>on each host"] -->|"POST /metrics<br/>every 10s"| API["Ingest API<br/>+ rule evaluator"]
  API --> DB[("PostgreSQL")]
  DASH["Dashboard<br/>React"] -->|"REST"| API
  API -->|"fire / resolve"| OUT["Email and Slack"]
```

An agent written for this project (not a wrapper around a cloud provider's
metrics API) reports each host's CPU, load, memory, disk, network, and
listening ports. The API stores them as time series in Postgres, evaluates
alert rules against them every 10 seconds, and notifies by email and Slack.
The dashboard shows the whole fleet, each host's live and historical data,
the alert history, and the rule editor.

**Live:** <https://pulse-cs.duckdns.org> runs this repository's Compose
stack on an AWS EC2 server, monitoring that server and a MacBook
(sign-in required; see
[docs/ops-09-cloud-deploy.md](docs/ops-09-cloud-deploy.md)).

See the semester plan (metrics catalog + week-by-week task breakdown) for
the full scope and schedule.

## Try it

```bash
scripts/demo.sh        # everything, on a fresh demo database; then open http://localhost:5173
```

It starts Postgres, the ingest API, a local inbox that prints every alert
email, this machine's agent, three container hosts, and the dashboard, and
Ctrl-C stops them. It needs Docker, `ingest/.venv` (with the dev extras),
`agent/.venv`, and `dashboard/node_modules`; [docs/setup.md](docs/setup.md)
sets those up. `--no-fleet` skips the containers.

To run it on a server instead, with HTTPS and sign-in, use Docker Compose:

```bash
cp .env.example .env   # fill in the four required settings
docker compose up -d --build
```

[docs/deploy.md](docs/deploy.md) walks through it.

## What it does

- **Collects** 23 host metrics (per core, per disk, per interface) with a
  lightweight Python agent that buffers and retries through API
  outages, and runs under systemd, launchd on macOS, or in Docker.
- **Ingests** batches over an API-key-authenticated HTTP API, validated and
  written in one transaction, idempotently, so retried batches are stored
  once. Samples are kept for a set number of days (7 by default) and
  pruned every night, so the database stops growing.
- **Alerts** on threshold rules ("`cpu.usage > 80` for 5 minutes",
  per host or fleet-wide, filtered by tags), anomaly rules ("more than
  3σ above this series' own baseline"), and host-down rules ("no report
  from a host for 2 minutes"). Each series is judged on its own, through an
  OK → Pending → Firing → Resolved state machine kept in Postgres so
  restarts don't re-fire anything.
- **Notifies** by email and Slack on fire and resolve, and says plainly when
  an alert closed because data stopped arriving rather than because the
  value recovered.
- **Shows** a fleet overview with online/offline status, a page per host
  with live tiles, history charts with anomaly markers, and listening
  ports, the alert history, and a rule editor.
- **Flags** sensitive services (SSH, databases, ...) that other machines
  can reach.

## Documentation

| Document | What it covers |
| --- | --- |
| [docs/architecture.md](docs/architecture.md) | How the parts fit together: diagrams of the system, the data flows, the alert state machine, and the data model; design decisions; security model; known limits |
| [docs/setup.md](docs/setup.md) | From a fresh clone to a running stack, step by step, plus every configuration setting |
| [docs/deploy.md](docs/deploy.md) | Running the server side on one machine with Docker Compose, starting from a new cloud server: configuration, HTTPS, agents, upgrades, backups |
| [docs/runbook.md](docs/runbook.md) | Operating it: starting and stopping, health checks, routine tasks, backups, and fixing problems |
| [agent/README.md](agent/README.md) | Developing the agent: collectors, delivery, labeling |
| [agent/DEPLOY.md](agent/DEPLOY.md) | Installing the agent on a real server as a systemd service, on a Mac as a launchd agent, or in Docker |
| [ingest/README.md](ingest/README.md) | The API in detail: every endpoint, the schema, rule evaluation, alerts, anomaly detection, notifications |
| [dashboard/README.md](dashboard/README.md) | The dashboard's structure and pages |
| [docs/ops-03-stability-run.md](docs/ops-03-stability-run.md) | Running the MVP against a four-host test fleet with injected faults: what broke and how it was fixed |
| [docs/ops-06-load-test.md](docs/ops-06-load-test.md) | Load-testing the API with up to 2,000 simulated hosts and 20 million stored samples: what slowed down, what changed, and what limits it now |
| [docs/ops-09-cloud-deploy.md](docs/ops-09-cloud-deploy.md) | The live deployment on AWS: where it runs, how it was set up, what it measured, and what following the docs on a fresh server turned up |

## Layout

- `agent/` — the host monitoring agent (Python). Collects CPU, load
  average, memory, disk, network, and listening-port data and reports it to
  the ingestion API.
- `ingest/` — ingestion API, Postgres storage layer, rule evaluator, and
  notifications (Python, FastAPI).
- `dashboard/` — fleet and single-host dashboard (React, TypeScript).
- `docs/` — architecture, setup, run-book, the OPS-03 stability run, and
  the OPS-06 load test.
- `scripts/dev-db.sh` — starts/stops the local development Postgres (Docker).
- `scripts/demo.sh` — the whole MVP in one terminal (above).
- `scripts/test-fleet.sh` — starts a fleet of agents in Docker containers,
  each a separate host, against a local API (`up 3`, `down`, `stop fleet-2`,
  ...).
- `scripts/smoke-test.sh` — end-to-end check of the whole pipeline (agent →
  API → alert → email + Slack) against a throwaway database; prints one line
  per check.
- `scripts/load-test.sh` — seeds a scratch database with history, times the
  dashboard's queries and the rule evaluator against it, and ramps up
  simulated agents until the API stops keeping up
  ([results](docs/ops-06-load-test.md)).
- `scripts/image-test.sh` — builds the two container images (`ingest/Dockerfile`,
  `dashboard/Dockerfile`) and checks the stack end to end through the
  proxy, HTTPS included.
- `docker-compose.yml`, `.env.example` — the server side (Postgres,
  migrations, API, dashboard and proxy) as one Docker Compose stack
  ([docs/deploy.md](docs/deploy.md)).
- `scripts/compose-test.sh` — starts that stack under a throwaway name,
  checks it through the proxy, restarts it, and removes it.

Each subdirectory is its own project with its own dependencies.

## Tests

```bash
(cd agent && .venv/bin/pytest)
(cd ingest && .venv/bin/pytest)          # needs Postgres: scripts/dev-db.sh up
(cd dashboard && npm test && npm run build)
scripts/smoke-test.sh
scripts/image-test.sh                    # the container images; needs Docker
scripts/compose-test.sh                  # docker-compose.yml, the whole stack
```

Unit tests, Postgres integration tests, tests that run the real agent and
API as separate processes, and the smoke test. See
[docs/setup.md](docs/setup.md#running-the-tests).

## AI assistance

This project was developed with assistance from Claude Sonnet 5 and Claude
Opus 5.5 (Anthropic), which were used to plan the work, write code, tests,
and documentation, and debug. The author is responsible for the accuracy,
quality, and originality of the submitted work.

## Task mapping (Week 8, cross-cutting)

| Task | File(s) |
| --- | --- |
| OPS-04 MVP walkthrough (one-command demo) | `scripts/demo.sh`, `README.md` ("Try it") |

The other Week 8 tasks are mapped in `ingest/README.md`, `agent/README.md`,
and `dashboard/README.md`.

## Task mapping (Week 11)

| Task | File(s) |
| --- | --- |
| OPS-05 architecture and setup documentation | `README.md`, `docs/architecture.md` (diagrams, design, security, limits), `docs/setup.md` (setup and configuration reference), `docs/runbook.md` (operations and troubleshooting), `agent/DEPLOY.md` (one corrected log message) |

Every step in `docs/setup.md` was run in order on a fresh clone while
writing it, ending with all three test suites and the smoke test passing.
The run-book was checked against that same live stack: the health checks,
removing a host, backup and restore, pruning, a Postgres outage, the
clock-skew case, and each error message it quotes.

## Task mapping (Week 12)

| Task | File(s) |
| --- | --- |
| OPS-06 load test and tuning for fleet-scale writes | `scripts/load-test.sh`, `ingest/pulse_ingest/loadtest.py`, `docs/ops-06-load-test.md` (results); the fixes are mapped in `ingest/README.md` and `agent/README.md` |

## Task mapping (Week 16)

| Task | File(s) |
| --- | --- |
| OPS-09 cloud server, DNS, and HTTPS | The Compose stack, unchanged, on AWS EC2 at <https://pulse-cs.duckdns.org>; `docs/deploy.md` ("Starting from a new cloud server"); `docs/ops-09-cloud-deploy.md` (the record) |
| OPS-10 agents on the cloud server and a MacBook | `agent/DEPLOY.md` (the `python3-venv` prerequisite, installing from a checkout, "On macOS: a launchd agent"); `scripts/demo.sh` (the macOS fix it turned up) |
| OPS-11 deployment write-up | `docs/ops-09-cloud-deploy.md`, `README.md` |
