"""Load test (OPS-06): how many hosts one Pulse API and Postgres can keep up
with, and which queries slow down as history piles up.

    scripts/load-test.sh                 # a quick run, about three minutes
    scripts/load-test.sh --history-hosts 20 --history-hours 24 --hosts 100,250,500,1000,2000

Everything runs against a scratch database and a real API process (started
the way a deployment starts it, with notifications off), in three phases:

1. History. Seeds `--history-hours` of samples for `--history-hosts` hosts
   straight into Postgres: 90 series per host every 10 seconds, the size of
   the development machine's reports, inserted in time order the way real
   ingestion lays rows out on disk.
2. Queries. Times every endpoint the dashboard polls, and one pass of the
   rule evaluator (its query plus evaluate()) over a realistic rule set,
   against that history.
3. Ingest. Ramps up simulated agents, each POSTing a 90-metric batch every
   `--interval` seconds through the real HTTP API (API-key check,
   validation, write path), and measures latency, errors, and whether the
   API keeps up, plus how the fleet page does meanwhile and whether the
   evaluator keeps to its 10-second cycle.
   Stops after the first step that doesn't keep up.

Needs a running Postgres (scripts/dev-db.sh up). The load generator runs on
the same machine as the API and Postgres, so its own CPU use counts against
them; each step reports how late the generator was, and a step where it fell
behind is marked as such rather than blamed on the API.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing
import os
import random
import secrets
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from pulse_ingest.alerts import evaluate
from pulse_ingest.migrate import apply_migrations, database_url
from pulse_ingest.notify import NOTIFY_ENV_VARS
from pulse_ingest.smoke import free_port
from pulse_ingest.store import STALE_AFTER_SECONDS, PostgresMetricStore

INGEST_DIR = Path(__file__).resolve().parents[1]

SAMPLE_INTERVAL_SECONDS = 10.0
QUERY_REPEATS = 5

# A step keeps up when the API answers this share of what was offered...
MIN_ACHIEVED_RATIO = 0.95
# ...with no more than this share of errors, and 95% of requests faster than
# this. An agent's next cycle waits for its send, so a slow API stretches
# every host's reporting interval.
MAX_ERROR_RATIO = 0.005
MAX_P95_SECONDS = 1.0
# Generator lag (how late sends start) beyond this means the load generator,
# not the API, was the bottleneck.
MAX_GENERATOR_LAG_SECONDS = 0.5

# What a real fleet would have watching it: threshold rules on overall CPU,
# every core, the root disk, memory, network errors, and exposed services,
# plus one anomaly rule. On the simulated data none of them fire, so the
# cost measured is evaluation, not alert bookkeeping.
RULES = [
    {"name": "High CPU", "metric_name": "cpu.usage", "operator": ">", "threshold": 90,
     "duration_seconds": 300, "tag_filter": {"core": None}},
    {"name": "Core pegged", "metric_name": "cpu.usage", "operator": ">", "threshold": 98,
     "duration_seconds": 60},
    {"name": "Root disk", "metric_name": "disk.usage", "operator": ">", "threshold": 90,
     "duration_seconds": 300, "tag_filter": {"mount": "/"}},
    {"name": "Low memory", "metric_name": "memory.available", "operator": "<", "threshold": 500,
     "duration_seconds": 120},
    {"name": "Network errors", "metric_name": "network.errors", "operator": ">", "threshold": 10,
     "duration_seconds": 60},
    {"name": "Exposed service", "metric_name": "network.exposed_services", "operator": ">", "threshold": 0,
     "duration_seconds": 0},
    {"name": "CPU anomaly", "metric_name": "cpu.usage", "kind": "anomaly", "operator": ">", "threshold": 3,
     "baseline_seconds": 3600, "duration_seconds": 60, "tag_filter": {"core": None}},
]

_PORTS = [22, 25, 53, 80, 111, 443, 631, 2375, 3000, 3306, 3389, 5000, 5432, 5672, 5900, 6379, 8000,
          8080, 8443, 9000, 9090, 9100, 9200, 11211, 15672, 27017, 30000, 50051]


@dataclass(frozen=True)
class Series:
    name: str
    unit: str
    tags: dict[str, str]
    base: float
    noise: float


def series_template() -> list[Series]:
    """The 90 series one simulated host reports, modelled on a real agent's
    report: 8 cores, 3 mounts and block devices, 4 interfaces, 28 ports."""
    s = [Series("cpu.usage", "percent", {}, 25, 20)]
    s += [Series("cpu.usage", "percent", {"core": str(c)}, 25, 30) for c in range(8)]
    s += [Series("load.avg", "load", {"window": w}, 1.5, 1) for w in ("1m", "5m", "15m")]
    s += [
        Series("memory.total", "MB", {}, 16000, 0),
        Series("memory.used", "MB", {}, 6000, 800),
        Series("memory.free", "MB", {}, 4000, 800),
        Series("memory.available", "MB", {}, 9000, 800),
        Series("memory.swap_used", "MB", {}, 200, 50),
        Series("memory.swap_free", "MB", {}, 3800, 50),
    ]
    for mount, device in (("/", "/dev/sda1"), ("/boot", "/dev/sda2"), ("/data", "/dev/sdb1")):
        tags = {"mount": mount, "device": device}
        s += [Series("disk.usage", "percent", tags, 55, 2), Series("disk.free", "GB", tags, 120, 2)]
    for device in ("sda", "sdb", "nvme0n1"):
        tags = {"device": device}
        s += [
            Series("disk.read_throughput", "MB/s", tags, 2, 3),
            Series("disk.write_throughput", "MB/s", tags, 3, 4),
            Series("disk.read_iops", "ops/s", tags, 40, 50),
            Series("disk.write_iops", "ops/s", tags, 60, 60),
        ]
    for interface in ("eth0", "eth1", "docker0", "lo"):
        tags = {"interface": interface}
        s += [
            Series("network.bytes_sent", "MB/s", tags, 0.5, 0.8),
            Series("network.bytes_recv", "MB/s", tags, 0.8, 1.2),
            Series("network.packets_sent", "pkts/s", tags, 400, 300),
            Series("network.packets_recv", "pkts/s", tags, 500, 400),
            Series("network.errors", "errors/s", tags, 0, 0),
            Series("network.drops", "drops/s", tags, 0, 0),
        ]
    for i, port in enumerate(_PORTS):
        address = "127.0.0.1" if i % 3 == 0 else "0.0.0.0"
        tags = {"protocol": "tcp", "address": address, "port": str(port), "process": f"service-{i}"}
        s.append(Series("network.listening_port", "bool", tags, 1, 0))
    s += [
        Series("network.listening_ports", "count", {}, len(_PORTS), 0),
        Series("network.exposed_services", "count", {}, 0, 0),
    ]
    return s


TEMPLATE = series_template()
ENVIRONMENT = "load"


def host_name(index: int) -> str:
    return f"load-{index:04d}"


def sample_value(s: Series) -> float:
    value = max(s.base + (random.random() - 0.5) * s.noise, 0.0)
    return min(value, 100.0) if s.unit == "percent" else value


def build_batch(host: str, now: float) -> bytes:
    """One agent flush, as the agent sends it: every metric tagged with host
    and environment, all collected within a few milliseconds."""
    metrics = [
        {
            "name": s.name,
            "value": sample_value(s),
            "unit": s.unit,
            "tags": {**s.tags, "environment": ENVIRONMENT, "host": host},
            "timestamp": now + i * 0.0001,
        }
        for i, s in enumerate(TEMPLATE)
    ]
    return json.dumps({"host": host, "metrics": metrics}).encode()


# Ordered by time, then host, like rows written by a live fleet, so an index
# scan for one host's history touches as many pages as it would in a real
# database. Each host's samples are offset by a few seconds, as real agents'
# are.
_SEED_SQL = """
INSERT INTO metric_values (host_id, metric_id, ts, value, tags)
SELECT h.id, m.id, t.ts + h.offset_s * interval '1 second',
       least(greatest(s.base + (random() - 0.5) * s.noise, 0),
             CASE WHEN s.unit = 'percent' THEN 100 ELSE 'Infinity'::float8 END),
       s.tags
FROM generate_series(to_timestamp(%(start)s), to_timestamp(%(end)s) - interval '1 microsecond',
                     %(interval)s * interval '1 second') AS t(ts)
CROSS JOIN unnest(%(host_ids)s::bigint[], %(offsets)s::float8[]) AS h(id, offset_s)
CROSS JOIN unnest(%(names)s::text[], %(units)s::text[], %(tags)s::jsonb[],
                  %(bases)s::float8[], %(noises)s::float8[]) AS s(name, unit, tags, base, noise)
JOIN metrics m ON m.name = s.name AND m.unit = s.unit
ORDER BY t.ts, h.id
"""


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return float("nan")
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * (len(ordered) - 1))))
    return ordered[index]


def ms(seconds: float) -> str:
    return f"{seconds * 1000:,.0f} ms" if seconds >= 0.01 else f"{seconds * 1000:.1f} ms"


def size(n_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n_bytes < 1024 or unit == "GB":
            return f"{n_bytes:,.0f} {unit}" if unit == "B" else f"{n_bytes:,.1f} {unit}"
        n_bytes /= 1024
    return ""


@dataclass
class QueryTiming:
    label: str
    times: list[float]
    detail: str

    @property
    def median(self) -> float:
        return statistics.median(self.times)


@dataclass
class StepResult:
    hosts: int
    duration: float
    offered_rps: float
    latencies: list[float] = field(default_factory=list)
    lags: list[float] = field(default_factory=list)
    errors: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    api_cpu_percent: float | None = None
    fleet_page_seconds: float | None = None
    fleet_page_error: str | None = None
    slow_evaluations: int = 0

    @property
    def completed(self) -> int:
        return len(self.latencies)

    @property
    def achieved_rps(self) -> float:
        return (self.completed - self.errors) / self.duration

    @property
    def metrics_per_second(self) -> float:
        return self.achieved_rps * len(TEMPLATE)

    @property
    def error_ratio(self) -> float:
        return self.errors / self.completed if self.completed else 1.0

    @property
    def generator_limited(self) -> bool:
        return bool(self.lags) and percentile(self.lags, 95) > MAX_GENERATOR_LAG_SECONDS

    @property
    def keeps_up(self) -> bool:
        return (
            self.achieved_rps >= MIN_ACHIEVED_RATIO * self.offered_rps
            and self.error_ratio <= MAX_ERROR_RATIO
            and percentile(self.latencies, 95) <= MAX_P95_SECONDS
        )


class LoadTestError(Exception):
    pass


class LoadTest:
    def __init__(self, workdir: Path, out: Callable[[str], None] = print) -> None:
        self.workdir = workdir
        self.out = out
        self.admin_url = database_url()
        self.db_name = f"pulse_load_{secrets.token_hex(4)}"
        self.db_created = False
        self.api_key = secrets.token_urlsafe(16)
        self.api_url = ""
        self.api: subprocess.Popen | None = None
        self.api_log = workdir / "api.log"
        self.store: PostgresMetricStore | None = None
        self.history_end: float | None = None

    @property
    def db_url(self) -> str:
        info = psycopg.conninfo.conninfo_to_dict(self.admin_url)
        info["dbname"] = self.db_name
        return psycopg.conninfo.make_conninfo(**info)

    # --- setup and teardown ---

    def create_database(self) -> None:
        try:
            admin = psycopg.connect(self.admin_url, autocommit=True, connect_timeout=3)
        except psycopg.OperationalError:
            raise LoadTestError("Postgres not reachable (start it: scripts/dev-db.sh up)")
        with admin:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(self.db_name)))
        self.db_created = True
        applied = apply_migrations(self.db_url)
        self.out(f"Scratch database {self.db_name}, {len(applied)} migrations applied")

    def start_api(self) -> None:
        port = free_port()
        self.api_url = f"http://127.0.0.1:{port}"
        inherited = {k: v for k, v in os.environ.items() if k not in NOTIFY_ENV_VARS and not k.startswith("PULSE_")}
        env = {**inherited, "PULSE_DATABASE_URL": self.db_url, "PULSE_API_KEYS": self.api_key}
        log = self.api_log.open("w")
        self.api = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "pulse_ingest.app:app", "--host", "127.0.0.1", "--port", str(port),
             "--no-access-log"],
            cwd=INGEST_DIR, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.api.poll() is not None:
                raise LoadTestError(f"API exited at startup:\n{self.api_log.read_text()[-2000:]}")
            try:
                if httpx.get(f"{self.api_url}/health", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        else:
            raise LoadTestError("API didn't become healthy within 30s")
        self.store = PostgresMetricStore(self.db_url)
        self.store.open()
        with httpx.Client(base_url=self.api_url, timeout=10) as client:
            for rule in RULES:
                client.post("/rules", json=rule).raise_for_status()
        self.out(f"API on :{port} (one process, rules evaluated every 10s), {len(RULES)} rules created")

    def cleanup(self, keep: bool = False) -> None:
        if self.store is not None:
            self.store.close()
        if self.api is not None and self.api.poll() is None:
            self.api.terminate()
            try:
                self.api.wait(10)
            except subprocess.TimeoutExpired:
                self.api.kill()
        if self.db_created and not keep:
            with psycopg.connect(self.admin_url, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(self.db_name)))
        elif self.db_created:
            self.out(f"Kept database {self.db_name}")

    # --- phase 1: history ---

    def seed_history(self, hosts: int, hours: float) -> None:
        if hosts <= 0 or hours <= 0:
            self.out("History: none")
            return
        end = time.time()
        self.history_end = end
        start = end - hours * 3600
        names = [host_name(i + 1) for i in range(hosts)]
        started = time.monotonic()
        with psycopg.connect(self.db_url, autocommit=True) as conn:
            host_ids = [
                conn.execute(
                    "INSERT INTO hosts (hostname, first_seen_at, last_seen_at) "
                    "VALUES (%s, to_timestamp(%s), to_timestamp(%s)) RETURNING id",
                    (name, start, end),
                ).fetchone()[0]
                for name in names
            ]
            pairs = sorted({(s.name, s.unit) for s in TEMPLATE})
            conn.execute(
                "INSERT INTO metrics (name, unit) SELECT * FROM unnest(%s::text[], %s::text[]) ON CONFLICT DO NOTHING",
                ([p[0] for p in pairs], [p[1] for p in pairs]),
            )
            params = {
                "interval": SAMPLE_INTERVAL_SECONDS,
                "host_ids": host_ids,
                "offsets": [random.uniform(0, SAMPLE_INTERVAL_SECONDS) for _ in host_ids],
                "names": [s.name for s in TEMPLATE],
                "units": [s.unit for s in TEMPLATE],
                "tags": [Jsonb({**s.tags, "environment": ENVIRONMENT}) for s in TEMPLATE],
                "bases": [float(s.base) for s in TEMPLATE],
                "noises": [float(s.noise) for s in TEMPLATE],
            }
            chunk = 3600.0
            chunk_start = start
            while chunk_start < end:
                chunk_end = min(chunk_start + chunk, end - SAMPLE_INTERVAL_SECONDS)
                if chunk_end > chunk_start:
                    conn.execute(_SEED_SQL, {**params, "start": chunk_start, "end": chunk_end})
                chunk_start += chunk
            conn.execute("ANALYZE")
            rows = conn.execute("SELECT count(*) FROM metric_values").fetchone()[0]
            table = conn.execute("SELECT pg_relation_size('metric_values')").fetchone()[0]
            total = conn.execute("SELECT pg_total_relation_size('metric_values')").fetchone()[0]
        elapsed = time.monotonic() - started
        self.out(
            f"History: {hosts} hosts x {hours:g}h x {len(TEMPLATE)} series = {rows:,} samples "
            f"({size(table)} table, {size(total)} with indexes), seeded in {elapsed:.0f}s"
        )

    # --- phase 2: queries ---

    def time_queries(self, history_hosts: int, history_hours: float) -> list[QueryTiming]:
        host = host_name(1)
        now = time.time()
        timings: list[QueryTiming] = []
        with httpx.Client(base_url=self.api_url, timeout=120) as client:
            def endpoint(label: str, path: str, params: dict | None = None) -> None:
                times, body = [], b""
                for _ in range(QUERY_REPEATS):
                    t0 = time.perf_counter()
                    response = client.get(path, params=params)
                    times.append(time.perf_counter() - t0)
                    if response.status_code != 200:
                        raise LoadTestError(f"GET {path} returned {response.status_code}: {response.text[:200]}")
                    body = response.content
                timings.append(QueryTiming(label, times, size(len(body))))

            endpoint("Fleet page: GET /hosts", "/hosts")
            if history_hosts:
                endpoint("Host page header: GET /hosts/{host}", f"/hosts/{host}")
                endpoint("Host page tiles: GET .../metrics/latest", f"/hosts/{host}/metrics/latest")
                for label, seconds in (("1h", 3600), ("6h", 6 * 3600), ("24h", 86400), ("7d", 7 * 86400)):
                    if seconds <= history_hours * 3600 or label == "1h":
                        endpoint(f"CPU chart, {label}: GET .../metrics/cpu.usage", f"/hosts/{host}/metrics/cpu.usage",
                                 {"start": now - seconds, "end": now})
                endpoint("CPU chart markers, 1h: GET .../cpu.usage/anomalies",
                         f"/hosts/{host}/metrics/cpu.usage/anomalies", {"start": now - 3600, "end": now})
            endpoint("Alerts page: GET /alerts", "/alerts")

        # As of the end of the seeded history, so the history hosts count as
        # live with full rule windows (an hour of samples for the anomaly
        # rule): the steady-state cost for a fleet of that size. Evaluated
        # as of "now" instead, their samples are too old to be evaluated at all.
        as_of = self.history_end or now
        times, detail = [], ""
        for _ in range(QUERY_REPEATS):
            seconds, detail = self.evaluation_pass(as_of)
            times.append(seconds)
        timings.append(QueryTiming(f"Rule evaluation pass ({len(RULES)} rules)", times, detail))
        return timings

    def evaluation_pass(self, now: float) -> tuple[float, str]:
        """What the evaluator does every cycle, minus the alert bookkeeping:
        fetch every rule's windows (the query and building its results),
        then evaluate them."""
        assert self.store is not None
        t0 = time.perf_counter()
        series = self.store.rule_series(since=now - STALE_AFTER_SECONDS, padding=STALE_AFTER_SECONDS)
        t1 = time.perf_counter()
        evaluate(series, STALE_AFTER_SECONDS)
        t2 = time.perf_counter()
        hosts = len({s.hostname for s in series})
        samples = sum(len(s.points) for s in series)
        return t2 - t0, (
            f"{hosts:,} hosts, {len(series):,} series, {samples:,} samples "
            f"(fetch {ms(t1 - t0)}, evaluate {ms(t2 - t1)})"
        )

    # --- phase 3: ingest ---

    def run_step(self, hosts: int, interval: float, duration: float, processes: int) -> StepResult:
        """One ramp step: `hosts` simulated agents split across `processes`
        generator processes (one Python process can't drive more than about
        1,500 agents through httpx without falling behind itself), all
        starting together, plus one fleet-page load halfway through."""
        result = StepResult(hosts=hosts, duration=duration, offered_rps=hosts / interval)
        names = [host_name(i + 1) for i in range(hosts)]
        shares = [share for share in (names[i::processes] for i in range(processes)) if share]
        # Long enough for every spawned process to import and be waiting.
        start_at = time.time() + 5.0

        context = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(max_workers=len(shares), mp_context=context) as pool:
            futures = [
                pool.submit(generate_load, self.api_url, self.api_key, share, interval, duration, start_at)
                for share in shares
            ]
            time.sleep(max(0.0, start_at - time.time()))
            cpu_before = self._api_cpu_seconds()
            slow_before = self.slow_evaluations()
            cpu_started = time.monotonic()

            time.sleep(duration / 2)
            t0 = time.perf_counter()
            try:
                httpx.get(f"{self.api_url}/hosts", timeout=60)
                result.fleet_page_seconds = time.perf_counter() - t0
            except httpx.HTTPError as exc:
                result.fleet_page_error = type(exc).__name__

            for future in futures:
                part = future.result()
                result.latencies += part["latencies"]
                result.lags += part["lags"]
                result.errors += part["errors"]
                for status, count in part["statuses"].items():
                    result.statuses[status] = result.statuses.get(status, 0) + count

        result.slow_evaluations = self.slow_evaluations() - slow_before
        cpu_after = self._api_cpu_seconds()
        if cpu_before is not None and cpu_after is not None:
            result.api_cpu_percent = (cpu_after - cpu_before) / (time.monotonic() - cpu_started) * 100
        return result

    def _api_cpu_seconds(self) -> float | None:
        """User + system CPU time of the API process, from /proc (Linux)."""
        if self.api is None:
            return None
        try:
            fields = Path(f"/proc/{self.api.pid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError):
            return None

    def slow_evaluations(self) -> int:
        """How many times the API's evaluator has logged a cycle slower than its interval."""
        if not self.api_log.exists():
            return 0
        return self.api_log.read_text().count("Alert evaluation took")

    def api_warnings(self) -> list[str]:
        if not self.api_log.exists():
            return []
        return [line for line in self.api_log.read_text().splitlines() if " WARNING " in line or " ERROR " in line]


def generate_load(api_url: str, api_key: str, hosts: list[str], interval: float, duration: float,
                  start_at: float) -> dict:
    """Run in a generator process: each of `hosts` POSTs a batch every
    `interval` seconds from `start_at` (wall clock) for `duration` seconds.
    Returns the raw measurements for the parent to merge."""
    return asyncio.run(_generate_load(api_url, api_key, hosts, interval, duration, start_at))


async def _generate_load(api_url: str, api_key: str, hosts: list[str], interval: float, duration: float,
                         start_at: float) -> dict:
    latencies: list[float] = []
    lags: list[float] = []
    statuses: dict[str, int] = {}
    errors = 0
    loop = asyncio.get_running_loop()
    started = loop.time() + (start_at - time.time())
    stop_at = started + duration
    limits = httpx.Limits(max_connections=min(len(hosts), 1000), max_keepalive_connections=min(len(hosts), 1000))
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    async with httpx.AsyncClient(base_url=api_url, limits=limits, headers=headers, timeout=30) as client:
        async def agent(name: str) -> None:
            nonlocal errors
            due = started + random.uniform(0, interval)
            while due < stop_at:
                idle = due - loop.time()
                if idle > 0:
                    await asyncio.sleep(idle)
                    # Only an agent that was idle can be late because of the
                    # generator; one still waiting on its last response is
                    # late because of the API, as a real agent would be.
                    lags.append(max(0.0, loop.time() - due))
                body = build_batch(name, time.time())
                t0 = time.perf_counter()
                try:
                    response = await client.post("/metrics", content=body)
                    status = str(response.status_code)
                    failed = response.status_code != 202
                except httpx.HTTPError as exc:
                    status, failed = type(exc).__name__, True
                latencies.append(time.perf_counter() - t0)
                statuses[status] = statuses.get(status, 0) + 1
                errors += failed
                due += interval

        await asyncio.gather(*(agent(name) for name in hosts))
    return {"latencies": latencies, "lags": lags, "statuses": statuses, "errors": errors}


def print_queries(timings: list[QueryTiming], out: Callable[[str], None]) -> None:
    out("")
    out(f"Queries (median of {QUERY_REPEATS}, then the slowest)")
    width = max(len(t.label) for t in timings)
    for t in timings:
        out(f"  {t.label.ljust(width)}  {ms(t.median):>10}  {ms(max(t.times)):>10}   {t.detail}")


def print_step(step: StepResult, out: Callable[[str], None]) -> None:
    verdict = "keeps up" if step.keeps_up else "FALLS BEHIND"
    if step.generator_limited:
        verdict += " (generator lagging: result limited by the load generator)"
    statuses = ", ".join(f"{k}: {v:,}" for k, v in sorted(step.statuses.items()))
    cpu = f"{step.api_cpu_percent:.0f}%" if step.api_cpu_percent is not None else "n/a"
    out(
        f"  {step.hosts:>5} hosts  {step.offered_rps:6.1f} req/s offered  {step.achieved_rps:6.1f} ok/s  "
        f"{step.metrics_per_second:8,.0f} metrics/s  p50 {ms(percentile(step.latencies, 50)):>8}  "
        f"p95 {ms(percentile(step.latencies, 95)):>8}  p99 {ms(percentile(step.latencies, 99)):>8}  "
        f"API CPU {cpu:>5}  {verdict}"
    )
    extras = []
    if step.fleet_page_seconds is not None:
        extras.append(f"fleet page {ms(step.fleet_page_seconds)}")
    if step.fleet_page_error is not None:
        extras.append(f"fleet page failed: {step.fleet_page_error}")
    extras.append(f"evaluator cycles over 10s: {step.slow_evaluations}")
    extras.append(f"generator lag p95 {ms(percentile(step.lags, 95))}")
    extras.append(f"responses {statuses}")
    out(f"         {'; '.join(extras)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pulse-load-test", description="Load-test the Pulse ingest API")
    parser.add_argument("--history-hosts", type=int, default=10, help="hosts to seed history for (default 10)")
    parser.add_argument("--history-hours", type=float, default=6, help="hours of history per host (default 6)")
    parser.add_argument("--hosts", default="50,100,200,500",
                        help="comma-separated simulated host counts for the ingest ramp (default 50,100,200,500)")
    parser.add_argument("--interval", type=float, default=10, help="seconds between each host's reports (default 10)")
    parser.add_argument("--step-seconds", type=float, default=30, help="how long each ramp step runs (default 30)")
    parser.add_argument("--generator-processes", type=int, default=4,
                        help="processes the simulated agents are split across (default 4)")
    parser.add_argument("--skip-ingest", action="store_true", help="only seed history and time the queries")
    parser.add_argument("--keep", action="store_true", help="keep the scratch database afterwards")
    args = parser.parse_args(argv)

    try:
        steps = [int(n) for n in args.hosts.split(",") if n.strip()]
    except ValueError:
        parser.error("--hosts must be a comma-separated list of numbers")

    # Line by line even when redirected to a file, so a long run shows progress.
    sys.stdout.reconfigure(line_buffering=True)
    print("Pulse load test")
    with tempfile.TemporaryDirectory(prefix="pulse-load-") as workdir:
        test = LoadTest(Path(workdir))
        try:
            test.create_database()
            test.seed_history(args.history_hosts, args.history_hours)
            test.start_api()
            print_queries(test.time_queries(args.history_hosts, args.history_hours), print)

            if not args.skip_ingest:
                print("")
                print(f"Ingest ramp ({len(TEMPLATE)} metrics per report, every {args.interval:g}s, "
                      f"{args.step_seconds:g}s per step, {args.generator_processes} generator processes)")
                capacity = None
                for hosts in steps:
                    step = test.run_step(hosts, args.interval, args.step_seconds, max(1, args.generator_processes))
                    print_step(step, print)
                    if not step.keeps_up or step.generator_limited:
                        break
                    capacity = step
                print("")
                if capacity is None:
                    print("Result: the API didn't keep up even at the first step.")
                else:
                    print(f"Result: kept up with {capacity.hosts:,} hosts "
                          f"({capacity.metrics_per_second:,.0f} metrics/s) at a {args.interval:g}s interval.")
            warnings = test.api_warnings()
            if warnings:
                print(f"API log: {len(warnings)} warning/error line(s), the last few:")
                for line in warnings[-5:]:
                    print(f"  {line[:200]}")
        except LoadTestError as exc:
            print(f"FAIL: {exc}")
            return 1
        finally:
            test.cleanup(keep=args.keep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
