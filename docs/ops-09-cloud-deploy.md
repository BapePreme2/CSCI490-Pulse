# OPS-09 to OPS-11: Pulse on a cloud server

Until OPS-09, Pulse had only ever run on the development machine. OPS-07 and
OPS-08 packaged the server side as a Docker Compose stack with HTTPS and
sign-in; OPS-09 put that stack on a real cloud server on the internet,
OPS-10 pointed agents at it from two real machines, and OPS-11 wrote down
what it took. This is the record of that deployment, what it measured, and
what it turned up.

**In short:** the stack runs on a 2 GB AWS EC2 server at
**<https://pulse-cs.duckdns.org>** (sign-in required), with a Let's Encrypt
certificate it renews itself. It monitors the server it runs on and a
MacBook. The whole server side uses about 175 MB of memory, and the first
build and start took one minute. Following the existing docs on a fresh
machine turned up three gaps and one bug, all now fixed or documented
below.

## Where it runs

| | |
| --- | --- |
| Address | `https://pulse-cs.duckdns.org`, a free DuckDNS name pointing at the server; plain HTTP redirects to HTTPS (`308`) |
| Server | AWS EC2 `t3.small` (2 vCPU, 2 GB RAM), 25 GB gp3 disk, region `us-east-2` (Ohio) |
| Software | Ubuntu 24.04.5 LTS, Docker Engine 29.10, Compose v5.8, the repository's `docker-compose.yml` unchanged |
| Firewall | AWS security group: 80 and 443 open to everyone; 22 (SSH) open to everyone, key-only login |
| Certificate | Let's Encrypt, obtained by Caddy 7 seconds after the domain was set, valid 90 days and renewed automatically |

Two agents report to it every 10 seconds:

| Host | Where | Run by | Tags |
| --- | --- | --- | --- |
| `pulse-server` | The EC2 server itself, outside the containers | systemd, as an unprivileged `pulse-agent` user ([agent/DEPLOY.md](../agent/DEPLOY.md#5-run-it-as-a-systemd-service)) | `environment=production`, `provider=aws`, `region=us-east-2` |
| `macbook` | A MacBook on a home network | launchd, as the logged-in user ([agent/DEPLOY.md](../agent/DEPLOY.md#on-macos-a-launchd-agent)) | `environment=dev`, `device=laptop` |

Both send to `https://pulse-cs.duckdns.org/api/metrics` through the same
proxy as the browser. The server's agent uses the public address too, as
[deploy.md](deploy.md#4-point-agents-at-it) says, because the certificate
names the domain, not `localhost`.

## How it was set up

In order, following [deploy.md](deploy.md) from its new
[fresh-server section](deploy.md#starting-from-a-new-cloud-server):

1. Launched the EC2 instance and opened ports 22, 80, and 443.
2. Pointed the DuckDNS name at the instance's public IPv4 address.
3. Installed Docker with Docker's install script and added the `ubuntu`
   user to the `docker` group.
4. Cloned the repository and filled in `.env`: the database password, API
   key, and session secret generated on the server with `openssl`, and the
   dashboard password hashed with `python3 -m pulse_ingest.auth
   hash-password` (Ubuntu 24.04's Python 3.12 runs it without Docker). The
   secrets were generated on the server and never left it; `.env` is
   readable only by its owner.
5. Started it over plain HTTP first (`docker compose up -d --build --wait`)
   and checked `/api/health` from another machine, so that a broken stack
   and a broken certificate couldn't be confused.
6. Set `PULSE_SITE_ADDRESS=pulse-cs.duckdns.org` and ran `docker compose up
   -d` again. Caddy got the certificate and turned on the HTTP-to-HTTPS
   redirect, and signing in over HTTPS worked.
7. Installed the agent on the server under systemd, then on the MacBook
   under launchd. Each was tested with `--once` first, as
   [agent/DEPLOY.md](../agent/DEPLOY.md#4-test-it-manually-before-trusting-it-to-run-unattended)
   says, and each read the API key straight from the server's `.env` over
   SSH, so the key was never displayed or copied by hand.

## Measured

About an hour after starting, with both agents reporting:

| | |
| --- | --- |
| First `docker compose up -d --build --wait` | 60 s, building both images, until all three services were healthy |
| Memory, per container | `db` 91 MB, `api` 66 MB, `web` (Caddy) 17 MB; the server's agent 20 MB |
| Memory, whole server | 728 MB used of 1.9 GB, including Ubuntu itself; 1.2 GB available |
| Disk | 4.1 GB used of 24 GB: images 865 MB, Docker build cache 608 MB, volumes 97 MB |
| Database | 37 MB, 71,208 samples |
| Migrations | All seven applied on the first start (`migrate` exited 0) |

The two hosts report fewer series than the 90 per host that
[OPS-06](ops-06-load-test.md) sized storage on (38 per cycle from the
server, about 50 from the MacBook), so at OPS-06's 270 MB per host per day,
the seven days the nightly prune keeps come to under 4 GB for both: well
inside the 20 GB free.

## What the agents found

The exposed-service check (SEC-02) flagged one real finding on each host:

- **`pulse-server`: SSH (22) on `0.0.0.0` and `::`.** True: the security
  group lets anyone reach port 22. Login takes the private key only (EC2's
  Ubuntu images turn password login off), which is why it was opened this
  way, but it is exactly what the check is for, and narrowing the security
  group rule to known addresses would clear it.
- **`macbook`: Postgres (5432) on `::`, owned by Docker Desktop.** This is
  the development database from `scripts/dev-db.sh`, which publishes the
  port on every interface, so on a shared network other machines could
  reach it. Publishing it on `127.0.0.1` only would clear it.

On macOS the agent isn't root, so it lists only the listening ports of the
logged-in user's processes; it says so once in its log. That still covered
the Postgres finding, because Docker Desktop runs as the user.

## Problems found along the way

| Problem | Effect | Now |
| --- | --- | --- |
| Fresh Ubuntu 24.04 EC2 images don't include `python3-venv` | `python3 -m venv`, step 2 of agent/DEPLOY.md, fails on a new Ubuntu server | agent/DEPLOY.md lists it as a prerequisite, with the install command |
| The AWS console's **My IP** choice for the SSH rule filled in the browser's IPv6 address | The instance has only an IPv4 address, so the rule never matches and SSH times out | [deploy.md](deploy.md#starting-from-a-new-cloud-server) warns about it |
| Adding the user to the `docker` group takes effect only in a new login session, and fails outright if run before Docker is installed | `docker` commands get `permission denied` on the socket | deploy.md says to log out and back in, and how to check |
| `scripts/demo.sh` gave up on the dashboard on macOS | Vite listens on `::1` on macOS, the script checked `127.0.0.1`, so the local demo stopped after 60 s on a Mac | Fixed: the script checks `localhost` (commit `295c7f7`) |
| agent/DEPLOY.md covered systemd and Docker but not macOS | No documented way to keep the agent running on a Mac | agent/DEPLOY.md has a launchd section |

## Costs and limits

- **Cost:** a `t3.small` is $0.0208 an hour on demand in `us-east-2`,
  about $15 a month, plus the disk.
- **The public IP isn't fixed.** Stopping and starting the instance gives
  it a new IPv4 address, and the DuckDNS name then has to be pointed at the
  new one (an Elastic IP would avoid that). Rebooting keeps the address,
  and everything comes back by itself: the containers have
  `restart: unless-stopped`, and the agent's systemd unit is enabled.
- **One machine, manual backups.** The database lives on the instance's
  disk; [deploy.md](deploy.md#back-up-and-restore) has the backup and
  restore commands, but nothing runs them on a schedule.
- **The MacBook goes offline when it sleeps**, as any host would; a
  host-down rule (ALERT-06) on it would fire and then resolve when it
  wakes.

## Repeating it

[deploy.md](deploy.md) is the procedure for the server side, from a new
cloud server to HTTPS, and [agent/DEPLOY.md](../agent/DEPLOY.md) for each
agent, on Linux or macOS. The steps above are those documents, run once on
real machines.
