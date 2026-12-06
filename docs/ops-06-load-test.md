# OPS-06: load-testing the ingest API

How many hosts can one Pulse API process and Postgres keep up with, and what
slows down as history piles up? OPS-06 built a load test to answer that,
ran it against the code as it stood after OPS-05, fixed what it found, and
ran it again. This is the record of both runs and how to repeat them.

**In short:** every query the dashboard polls had been reading a host's
entire history, so each got slower with every sample stored, and the rule
evaluator read the *whole table* every 10 seconds. All of those now cost the
same however much history there is. With the fixes, one API process keeps
up with **1,500 hosts** reporting every 10 seconds (13,500 metrics/s, up
from 1,000), and a rule-evaluation pass over 500 hosts takes
**1.9 s instead of 23 s**.

## The setup

| | |
| --- | --- |
| Machine | 8-core laptop, 15 GB RAM, WSL2 (Ubuntu 24.04) |
| Postgres | 16, in Docker, stock settings (`shared_buffers` 128 MB, `work_mem` 4 MB) |
| API | One `uvicorn` process, as deployed (one process is a requirement; see [Known limits](architecture.md#known-limits)) |
| Load generator | `scripts/load-test.sh`, on the same machine, split across 4 processes |

Every simulated host reports **90 series every 10 seconds**: overall CPU and
8 cores, load average, 6 memory metrics, 3 mounts and 3 block devices, 4
network interfaces, and 28 listening ports. That's the size of the
development machine's real reports. Each report goes through the real HTTP
API, API-key check, validation, and write path.

Seven rules are enabled the whole time, a realistic set for a fleet: high
overall CPU (5 min), any core pegged (1 min), root disk (5 min), low memory
(2 min), network errors on any interface (1 min), an exposed service, and a
**CPU anomaly rule** (3σ over a 1-hour baseline). None of them fire on the
simulated data, so what's measured is the cost of evaluating them.

Two datasets, each seeded straight into Postgres in time order (the way
live ingestion lays rows out on disk):

- **Deep:** 20 hosts × 24 hours = 15.5 million samples (5.4 GB with
  indexes). For the dashboard's queries, which work on one host's history.
- **Wide:** 500 hosts × 75 minutes = 20.2 million samples. For the rule
  evaluator, which works on every host's recent samples: every host has a
  full window for every rule, including the anomaly rule's hour.

"Before" is the code at OPS-05 (commit `ffb51f8`), run with the same tool
and the same settings.

## Running it

```bash
scripts/dev-db.sh up
scripts/load-test.sh                  # quick: 10 hosts x 6h of history, a ramp to 500 hosts
scripts/load-test.sh --history-hosts 20 --history-hours 24 --hosts 1000,1500,2000,2500    # the deep run
scripts/load-test.sh --history-hosts 500 --history-hours 1.25 --skip-ingest              # the wide run
```

Each run creates a scratch database, starts its own API, and drops the
database when it's done (`--keep` keeps it, to look at query plans). The
ramp stops after the first step that doesn't keep up: under 95% of the
offered requests answered, more than 0.5% errors, or a 95th-percentile
latency over 1 second. A slow API stretches every host's reporting
interval, since an agent's next cycle waits for its send. Each step also
reports how late the generator itself was, so a step limited by the load
generator is labelled as such rather than blamed on the API.

## What the first run found

| Query (deep dataset, before) | Time | How often it runs |
| --- | --- | --- |
| Fleet page, `GET /hosts` | 670 ms | Every 5 s, per open fleet page |
| Host page header, `GET /hosts/{host}` | 649 ms | Every 5 s, per open host page |
| Host page tiles, `GET /hosts/{host}/metrics/latest` | 1,453 ms | Every 5 s, per open host page |
| Rule evaluation pass, 20 hosts | 3,339 ms | Every 10 s |
| Rule evaluation pass, 500 hosts (wide) | 23,037 ms | Every 10 s, so it could never keep up |

Six problems, none of which any test could have caught: each needed
millions of rows, or hundreds of hosts, to show.

### 1. The evaluator read the whole table every 10 seconds (fixed)

`EXPLAIN ANALYZE` showed a sequential scan of all 16.6 million rows of
`metric_values` on every cycle, even when no series matched at all. A
fleet-wide rule asks for one metric's recent samples across every host, and
the only index, the natural key `(host_id, metric_id, ts, tags)`, leads with
`host_id`, so it can't answer that. The evaluator's cost grew with total
history, forever, not with the size of the fleet.

**Fix:** a new index on `(metric_id, ts)` (`migrations/006`), so each rule's
window is a range scan of its own metric. That alone took the 20-host pass
from 3.3 s to 0.86 s. Three more fixes followed from the query plans (see
[Fixes the planner undid](#fixes-the-planner-undid)).

### 2. The fleet page sorted every CPU and memory sample ever stored (fixed)

To show each host's latest CPU and memory, `GET /hosts` ran `DISTINCT ON`
over every `cpu.usage`, `memory.used`, and `memory.total` sample in the
database, sorted, on every 5-second poll. `GET /hosts/{host}`, the host
page's header, reuses the same query, so every open host page paid for the
whole fleet's history too.

**Fix:** for each host, walk the natural-key index backwards from its newest
entry and stop at the first match. 670 ms became 2.4 ms, and it no longer
grows with history.

### 3. The host page read every sample the host had ever sent (fixed)

`GET /hosts/{host}/metrics/latest` ran `DISTINCT ON (metric, tags)` over the
host's entire history to find each series' newest value: 777,600 rows per
day of history, every 5 seconds.

**Fix:** find the host's newest sample (one backwards index step per
metric), then read only the 10 minutes before it. A series a host is still
reporting always has a sample in that window; one it stopped reporting
longer ago (a closed port, an unmounted disk) is now left out, which is
arguably more correct. The window is measured from the host's own newest
sample, not from now, so a host that went offline still shows its last
values. 1,453 ms became 12 ms.

### 4. One INSERT per sample (fixed)

The write path sent each batch as 90 `INSERT` statements (`executemany`).
Now it sends one, with the batch's columns as arrays
(`INSERT ... SELECT FROM unnest(...)`). With this and the query fixes
together, the API's own CPU use at 1,000 hosts fell from 78% to 31%, and the
median request time from 23 ms to 9.7 ms.

### 5. Postgres JIT-compiled the evaluator's query every cycle (fixed)

The evaluator's query is estimated as expensive, so Postgres JIT-compiled it,
every 10 seconds: about 150 ms each time, for no speedup. The store's
connections now run with `jit = off`.

### 6. The agent's buffer held less than its setting said (fixed)

Not the API, but found while sizing outages: the agent's retry buffer was
capped at 5,000 metrics (`buffer_max_batches` × an estimate of 50 per
cycle). Real hosts report 50 to 90, so the default held about 9 minutes of
outage on the development machine, not the 16 the setting implied. The
buffer now counts collection cycles: 100 cycles is 16 minutes at a 10s
interval for any host, about 2.5 MB of the agent's memory when full.

## Fixes the planner undid

Three of the first rewrites were right on paper and wrong in practice,
found only by reading the plans:

- **The host page query flattened back into a full scan.** The first
  rewrite put the per-metric read in a `LATERAL` subquery. Postgres
  flattens a simple `LATERAL` into an ordinary join, then planned it as one
  scan over the host's whole index range: still 944 ms through the API.
  Moving the `DISTINCT ON` inside the subquery stops the flattening and
  forces one index range scan per metric.
- **The evaluator rebuilt each rule's tag filter for every sample it read.**
  The rule's "must not have these tags" list (for `{"core": null}`) was a
  subquery inside the row filter, so it ran 77,080 times per pass instead
  of 7. Computing it once per rule, in a `MATERIALIZED` CTE, fixed that,
  but the planner could no longer estimate the rule count and fell back to
  a full table scan (688 ms). Writing the per-rule scan as an explicit
  `LATERAL ... OFFSET 0` (a standard way to keep Postgres from flattening a
  subquery) makes it one range scan per rule regardless of the estimates.
- **At fleet scale, the evaluator's time was in moving rows, not finding
  them.** For 500 hosts the windows add up to 294,000 samples. Half the
  pass went to sending them one row each, every row with its own JSONB
  tags to decode, and the other half to a sort that spilled 44 MB to disk
  under the default 4 MB `work_mem`. The query now returns one row per
  series with its samples as arrays (9,000 rows instead of 294,000), sorts
  only the columns that identify a series, and gives itself 64 MB of
  `work_mem` for that one transaction.

## The run after the fixes

| Query (deep dataset) | Before | After |
| --- | --- | --- |
| Fleet page | 670 ms | **2.4 ms** |
| Host page header | 649 ms | **2.2 ms** |
| Host page tiles (latest values) | 1,453 ms | **12 ms** |
| CPU chart, 1 hour | 24 ms | 23 ms |
| CPU chart, 24 hours | 649 ms | 639 ms (not changed; see [Not fixed](#not-fixed-for-later)) |
| Alerts page | 2.4 ms | 2.4 ms |
| Rule evaluation pass, 20 hosts | 3,339 ms | **57 ms** |
| Rule evaluation pass, 500 hosts (wide) | 23,037 ms | **1,890 ms** |

Every dashboard query that polls is now independent of history: the same
on the wide dataset's 75 minutes as on the deep dataset's 24 hours. At 500
hosts the fleet page takes 12 ms (it was 844 ms).

### Ingest ramp

Simulated hosts each sending 90 metrics every 10 seconds, 30 seconds per
step, on the deep dataset:

| Hosts | Metrics/s | Before: p50 / p95 / p99 | Before: API CPU | After: p50 / p95 / p99 | After: API CPU |
| --- | --- | --- | --- | --- | --- |
| 1,000 | 9,000 | 23 ms / 389 ms / 708 ms | 78% | 9.7 ms / 176 ms / 669 ms | 31% |
| 1,500 | 13,500 | 12.8 s / 19.5 s / 19.8 s, **falls behind** | 88% | 9.7 ms / 500 ms / 669 ms | 51% |
| 2,000 | 18,000 | 17.7 s / 18.8 s / 19.4 s, **falls behind** | 103% | 49 ms / 1.2 s / 1.4 s, falls behind | 76% |

Every request was answered at every step, before and after; the difference
is how long they waited. Before, the API kept up with 1,000 hosts and
collapsed at 1,500: requests queued for 13 to 19 seconds, and the fleet page
took 19 s to load during the step. After, 1,500 hosts keeps up with a median
request of 9.7 ms, 2,000 is just past the line (a p95 of 1.2 s against the
1-second limit), and the fleet page still loads in 56 ms.

After the fixes, no evaluator cycle ran over its 10-second interval in any
step (the old code had no warning for that, so there's nothing to compare).
Ramp hosts only report for a few minutes, so their windows are short; the
wide dataset is what measures full ones.

## What limits it now

**Ingest: one Python process.** A profile of the API at 2,000 hosts
(`py-spy`) shows the event-loop thread parsing HTTP, decoding JSON, and
running Pydantic validation for every request. The API spends about 4 ms of
CPU per request in all (76% of a core at 200 requests a second), and one
Python process can't run much more than one core of Python at a time.
Latency climbs steeply from about 75% of that core. The rest of the time is
waiting for Postgres (about 19% of samples: the `INSERT` and its commit) and,
in bursts, for one of the pool's 10 connections (5%). The way past this is
more API processes, which today's design rules out: each process runs its
own rule evaluator, and two evaluators double-send notifications. Moving the
evaluator into a process of its own would let the API run with
`--workers N`.

**Evaluation: the anomaly rule's hour.** A pass over 500 hosts reads 294,000
samples, and 63% of them are the anomaly rule's 1-hour baseline (one series
per host, about 370 samples each). The pass takes 1.9 s, so with this rule set the
10-second budget runs out at roughly 2,500 hosts, past what ingest can take
anyway. Most of the 1.9 s is now Postgres reading those rows from wherever
they landed in the table; a covering index could skip that, but would roughly
double the index size, and the newest rows still need a table read until
autovacuum marks them visible.

## Not fixed, for later

- **Disk use.** 90 series every 10 seconds is 777,600 samples per host per
  day, about **270 MB per host per day** including indexes (5.4 GB for the
  deep dataset). Five hosts for the three and a half weeks before the Expo
  would be around 34 GB. Nothing deletes old samples yet, so any
  long-running deployment needs the pruning query in the
  [run-book](runbook.md#check-disk-use-and-prune-old-samples), or a
  retention job. (Since added: STORE-04 prunes samples older than 7 days
  every night, by default.) The tags stored as JSONB on every row (and in the natural
  key) are most of each row's size; storing each distinct series once and
  referring to it by id would shrink that a lot.
- **Long charts send every sample.** The host page's 24-hour CPU chart is
  4.3 MB of JSON and 639 ms; 7 days would be about 30 MB and 60,000 points
  per line, far more than a 900-pixel chart can show. Averaging into time
  buckets on the server for ranges over a few hours would fix it, with the
  anomaly markers moved to their bucket.
- **Postgres runs on stock settings.** `shared_buffers` is Docker's 128 MB
  default; a real deployment would give it about a quarter of the machine's
  memory, which would keep more of the evaluator's reads out of the
  operating system's cache.
- **The generator shares the machine.** The load generator, the API, and
  Postgres all ran on one 8-core laptop, so the capacity figures are a
  floor for an API on its own hardware, not a ceiling.
