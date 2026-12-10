# Deploying Pulse with Docker Compose

`docker-compose.yml` at the repository root runs the whole server side of
Pulse on one machine with Docker: Postgres, the database migrations, the
ingest API, and the dashboard behind a Caddy reverse proxy that also
handles HTTPS. Agents run on the machines being monitored
([`agent/DEPLOY.md`](../agent/DEPLOY.md)) and report to it over HTTPS.

For development on your own machine, [setup.md](setup.md) runs each part
directly instead, and `scripts/demo.sh` runs everything in one terminal.

- [What runs](#what-runs)
- [Prerequisites](#prerequisites)
  - [Starting from a new cloud server](#starting-from-a-new-cloud-server)
- [1. Configure](#1-configure)
- [2. Start](#2-start)
- [3. Turn on HTTPS](#3-turn-on-https)
- [4. Point agents at it](#4-point-agents-at-it)
- [Operating it](#operating-it)
- [Troubleshooting](#troubleshooting)
- [Testing the Compose file](#testing-the-compose-file)

## What runs

```mermaid
flowchart LR
  B["Browser"] -->|"80 / 443"| WEB
  AG["Agents"] -->|"443: /api/metrics"| WEB
  subgraph Compose["docker compose (one machine)"]
    WEB["web<br/>Caddy: dashboard + proxy"] -->|"/api/*"| API["api<br/>ingest API + rule evaluator"]
    MIG["migrate<br/>runs, then exits"] --> DB[("db<br/>Postgres 16")]
    API --> DB
  end
  API -->|"alerts"| OUT["Email and Slack"]
```

| Service | Image | Reachable from | Data | Healthy when |
| --- | --- | --- | --- | --- |
| `db` | `postgres:16` | the stack's network only | volume `db-data` | `pg_isready` answers |
| `migrate` | `pulse-ingest` (built from `ingest/`) | | | it exits with status 0 after applying any new migrations |
| `api` | `pulse-ingest` | the stack's network only (port 8000) | none | `/health` answers (the image's `HEALTHCHECK`) |
| `web` | `pulse-dashboard` (built from `dashboard/`) | everywhere: ports 80 and 443 | volumes `caddy-data`, `caddy-config` (certificates) | Caddy answers on an internal port (the image's `HEALTHCHECK`) |

Start order is enforced: `migrate` waits for a healthy `db`, `api` waits
for `migrate` to finish successfully, and `web` waits for a healthy `api`.
`db`, `api`, and `web` restart by themselves if they exit, and come back
after a reboot (`restart: unless-stopped`). Container logs are capped at
three 10 MB files each.

With an agent reporting, the running stack used about 100 MB of memory in
testing: Postgres 41 MB, the API 48 MB, Caddy 12 MB. The images take about
1 GB of disk, most of it Postgres. Samples take about 270 MB per host per
day, and the API deletes those older than `PULSE_RETENTION_DAYS` (default
7) every night at `PULSE_PRUNE_TIME` (default 03:00, in `TZ`, UTC unless
set). That's about 2 GB per host, so a 25 GB disk holds a few hosts; the
run-book has a
[sizing table](runbook.md#check-disk-use-and-prune-old-samples).

## Prerequisites

- A Linux machine (x86-64 or ARM) with Docker Engine and the Compose
  plugin: `docker compose version` should print a version. Docker's own
  install instructions include the plugin.
- `git` and `openssl`.
- For HTTPS: a domain name whose DNS record points at the machine, and
  ports 80 and 443 open to the internet (in a cloud provider, the
  firewall or security group too). Plain HTTP needs neither, but don't use
  it beyond a trial: the API key and the sign-in cookie cross the network
  unencrypted.

### Starting from a new cloud server

Any provider works. This is what Pulse's own deployment did on AWS
([ops-09-cloud-deploy.md](ops-09-cloud-deploy.md)):

1. **Create the server.** On AWS EC2: Ubuntu Server 24.04 LTS, `t3.small`
   (2 GB of memory; 1 GB can run out while building the images), a 25 GB
   gp3 disk, and a new key pair. In the network settings, allow SSH, HTTP,
   and HTTPS. Note the instance's public IPv4 address.

   For the SSH rule, check what the console's **My IP** choice fills in.
   If your browser reached AWS over IPv6, it's your IPv6 address; the
   instance has only an IPv4 address, so the rule never matches and SSH
   times out. Use your IPv4 address, or **Anywhere**: EC2's Ubuntu images
   accept only the key, never a password.
2. **Give it a name.** An `A` record at your DNS provider, or a free
   subdomain from DuckDNS (sign in, add a subdomain, and set its IP to the
   server's). `dig +short pulse.example.com` should print the server's
   address. Stopping and starting the instance (not rebooting it) gives it a
   new address unless it has an Elastic IP; point the name at the new one
   then.
3. **Install Docker.** Log in and run:

   ```bash
   ssh -i pulse-key.pem ubuntu@pulse.example.com
   curl -fsSL https://get.docker.com | sudo sh   # Docker Engine and the Compose plugin
   sudo usermod -aG docker ubuntu                # only once the line above has finished
   exit
   ```

   Log in again, since a group change applies only to new sessions, and
   check that `docker ps` prints an empty table rather than `permission
   denied`. Ubuntu already has `git`, `openssl`, and Python 3.12, so in
   step 1 the `python3` way of hashing the password works without building
   an image first.

## 1. Configure

```bash
git clone https://github.com/BapePreme2/CSCI490-Pulse.git
cd CSCI490-Pulse
cp .env.example .env
chmod 600 .env
```

`.env` holds the stack's secrets; git ignores it. Generate the four
required values and put each on its line in `.env`:

```bash
openssl rand -hex 24                       # PULSE_DB_PASSWORD
openssl rand -base64 32 | tr -d '=+/'      # PULSE_API_KEYS (the agents need this)
openssl rand -hex 32                       # PULSE_SESSION_SECRET
docker run --rm -it $(docker build -q ingest) python -m pulse_ingest.auth hash-password
                                           # PULSE_ADMIN_PASSWORD_HASH: asks for the dashboard password
```

The last command builds the API image and prints a hash like
`scrypt$16384$8$1$...`. Paste it between the single quotes:

```bash
PULSE_ADMIN_PASSWORD_HASH='scrypt$16384$8$1$lDz74W8U...'
```

The quotes matter. Without them Compose reads `$` followed by a letter as
a variable, silently drops that part of the hash, and the API refuses to
start. With Python 3.10 or newer on the machine,
`(cd ingest && python3 -m pulse_ingest.auth hash-password)` prints the same
kind of hash without Docker.

Until all four are set, every `docker compose` command stops with a
message like `required variable PULSE_API_KEYS is missing a value: set
PULSE_API_KEYS in .env (see .env.example)`.

The rest of `.env.example` is optional: the site address (next step),
notifications, and the API settings listed in the
[configuration reference](setup.md#ingest-api). Two things to know:

- A variable set in your shell overrides the same one in `.env`.
- `PULSE_DB_PASSWORD` sets the database password only when `db` first
  creates its volume. To change it later, see
  [Change the database password](#change-the-database-password).

## 2. Start

```bash
docker compose up -d --build
docker compose ps
```

The first build takes a few minutes: it installs the API's Python
packages and builds the dashboard. `docker compose ps` should then show
three services up and healthy; `migrate` has exited, as it should, and
isn't listed (some columns left out here):

```
NAME           IMAGE                    SERVICE   STATUS                    PORTS
pulse-api-1    pulse-ingest:latest      api       Up 40 seconds (healthy)   8000/tcp
pulse-db-1     postgres:16              db        Up 46 seconds (healthy)   5432/tcp
pulse-web-1    pulse-dashboard:latest   web       Up 30 seconds (healthy)   0.0.0.0:80->80/tcp, 0.0.0.0:443->443/tcp, ...
```

Ports `8000/tcp` and `5432/tcp` without an arrow are reachable only inside
the stack. Check it from the machine:

```bash
curl http://localhost/api/health          # {"status":"ok","version":"0.1.0"}
```

and open `http://<the machine's address>/` in a browser: the dashboard
asks you to sign in as `admin` (or `PULSE_ADMIN_USERNAME`) with the
password you hashed.

`docker compose up -d --wait` does the same as `up -d` but returns only
once everything is healthy, or fails naming what isn't.

## 3. Turn on HTTPS

Point a DNS record (an `A` record, plus `AAAA` for IPv6) for a name like
`pulse.example.com` at the machine. Check that ports 80 and 443 are open,
then set the name in `.env` and apply it:

```bash
PULSE_SITE_ADDRESS=pulse.example.com
```

```bash
docker compose up -d
docker compose logs -f web               # look for "certificate obtained successfully"
```

Caddy gets a certificate from Let's Encrypt, renews it before it expires,
serves the dashboard on `https://pulse.example.com`, and redirects HTTP to
it. The certificate is kept in the `caddy-data` volume. Keep that volume:
asking Let's Encrypt again for every restart would run into its rate
limits. The session cookie becomes `Secure` (HTTPS only) on its own,
because the API sees that the sign-in came over HTTPS.

## 4. Point agents at it

On each monitored machine, install the agent as in
[`agent/DEPLOY.md`](../agent/DEPLOY.md) and set these two lines in its
`config.yaml`:

```yaml
endpoint: "https://pulse.example.com/api/metrics"
api_key: "<one of PULSE_API_KEYS>"
```

Use the public `https://` address on the Pulse machine itself too: with a
domain set, `http://localhost` redirects to HTTPS, and the certificate
names the domain, not `localhost`. Each host appears on the dashboard with
its first report.

## Operating it

Every command runs from the repository directory, next to
`docker-compose.yml` and `.env`.

| To | Run |
| --- | --- |
| See what's running | `docker compose ps` |
| Follow the API's log | `docker compose logs -f api` (also `web`, `db`, `migrate`) |
| Stop everything, keeping it | `docker compose stop`, later `docker compose start` |
| Remove the containers, keeping the data | `docker compose down` |
| Apply a change to `.env` | `docker compose up -d` (recreates only what changed) |
| Open a SQL shell | `docker compose exec db psql -U pulse -d pulse` |
| Run the migrations by hand | `docker compose run --rm migrate` |
| Delete old samples now | `docker compose exec api python -m pulse_ingest.retention` (`--dry-run` only counts, `--days N` keeps N days) |

`docker compose down --volumes` also deletes the database and the
certificates. Don't run it on a stack you want to keep.

The run-book's [health check](runbook.md#health-check) and
[troubleshooting](runbook.md#when-something-goes-wrong) apply to this stack
too. Send its `curl` commands through the proxy, at
`https://pulse.example.com/api/...` with a session, and its SQL through the
SQL shell above.

### Upgrade

Back up first (below), then:

```bash
git pull
docker compose up -d --build
```

`migrate` runs on every start and applies only migrations the database
hasn't had yet. Each runs in its own transaction, so a failed one leaves
the database as it was, and `api` doesn't start until they succeed.

### Back up and restore

```bash
docker compose exec -T db pg_dump -U pulse -d pulse -Fc > pulse-$(date +%F).dump
```

To restore a dump over the current database, replacing everything in it:

```bash
docker compose stop api
docker compose exec -T db dropdb -U pulse pulse
docker compose exec -T db createdb -U pulse pulse
docker compose exec -T db pg_restore -U pulse -d pulse --no-owner < pulse-2026-12-06.dump
docker compose start api
```

Agents keep their metrics while the API is stopped and deliver them when
it is back, if the outage fits in their buffer (about 16 minutes by
default).

### Change the dashboard password

Make a new hash (step 1), replace `PULSE_ADMIN_PASSWORD_HASH` in `.env`,
and run `docker compose up -d`. Everyone is signed out, since sessions are
signed with a key derived from the hash.

### Rotate the API key

Add the new key after the old one, `PULSE_API_KEYS=old,new`, and run
`docker compose up -d`. Then update each agent's `api_key`. Once all of
them report with the new key, remove the old one and run
`docker compose up -d` again.

### Change the database password

```bash
NEW="$(openssl rand -hex 24)"
docker compose exec -T db psql -U pulse -d pulse -c "ALTER USER pulse PASSWORD '$NEW'"
echo "$NEW"                              # put this in .env as PULSE_DB_PASSWORD
docker compose up -d --wait
```

## Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `required variable ... is missing a value` | A required setting is empty in `.env`, or `.env` isn't in the current directory. |
| `dependency failed to start: container pulse-api-1 is unhealthy`, or `api` keeps restarting | Run `docker compose logs api`. `PULSE_ADMIN_PASSWORD_HASH is not a Pulse password hash` means the hash lost its single quotes or part of itself; paste it again. |
| `service "migrate" didn't complete successfully` | Run `docker compose logs migrate`. `password authentication failed for user "pulse"` means `PULSE_DB_PASSWORD` changed after the database was created; put the old one back or [change it properly](#change-the-database-password). |
| `Bind for 0.0.0.0:80 failed: port is already allocated` | Another web server has the port. Stop it, or set `PULSE_HTTP_PORT` and `PULSE_HTTPS_PORT` (fine for plain HTTP; a Let's Encrypt certificate needs 80 and 443). |
| No certificate; `docker compose logs web` shows ACME errors | The DNS record doesn't point at this machine yet, or ports 80 and 443 are blocked by a firewall or security group. Caddy keeps retrying; fix it and wait, or run `docker compose restart web`. |
| The browser says "Could not reach the ingestion API." | `docker compose ps`: `api` should be up and healthy. `web` returns `502` while it isn't. |

## Testing the Compose file

```bash
scripts/compose-test.sh
```

It runs the stack the way this page does, under a throwaway project name
with generated secrets, its own ports, and its own volumes. It takes about
a minute and makes 12 checks:

- a missing required setting is refused with its message
- `migrate` runs and exits 0, and `db`, `api`, and `web` become healthy
- only `web` publishes ports
- container logs are capped, and optional settings left out of `.env`
  stay unset in the API
- the API's nightly prune uses `PULSE_PRUNE_TIME` and `TZ` from `.env`
- HTTPS works (with Caddy's own certificate authority for `localhost`),
  and HTTP redirects to it
- signing in works with a hash that went through `.env`, with a `Secure`
  cookie and the session length from `.env`
- an agent batch is accepted
- after `down` and `up`, the data, the sign-in, and the certificate are
  all still there
- the API comes back by itself after its process exits

Then it removes everything it created. Without the Compose plugin it runs
Compose from the official `docker:cli` image instead.
