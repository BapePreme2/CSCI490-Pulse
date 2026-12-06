# Pulse Dashboard

Fleet and single-host dashboard. React + TypeScript, built with Vite,
routed with `react-router-dom`.

## Setup

```bash
cd dashboard
npm install
```

## Run

```bash
npm run dev       # http://localhost:5173
```

## Test

```bash
npm test
```

## Type-check + build

```bash
npm run build
```

## Structure

- `src/main.tsx` -- entry point; mounts `<App>` inside `BrowserRouter`.
- `src/App.tsx` -- routes: `/` (fleet overview), `/hosts/:hostname` (a
  single host's page), `/alerts` (alert history), and `/rules` (alert
  rules), all behind `RequireAuth`; plus `/login`, the sign-in page.
- `src/auth/AuthContext.tsx` -- `AuthProvider` asks `GET /auth/session` who
  is signed in when the dashboard loads, and `useAuth()` gives the state
  (`checking`, `signed-in`, `signed-out`, `not-required` when the API has
  sign-in switched off, or `unknown` when the check itself failed), plus
  `signIn` and `signOut`. Any data request answered `401` (an expired or
  revoked session, or an API that started requiring sign-in) flips it to
  `signed-out`.
- `src/auth/RequireAuth.tsx` -- shows "Loading…" during the check, and
  sends a signed-out visitor to `/login` with the page they wanted (path and
  query) and the reason in the router state.
- `src/routes/LoginPage.tsx` -- the sign-in form. Shows the API's reason on
  a failure (wrong credentials, too many attempts, sign-in not set up, API
  unreachable) and clears the password; after signing in it returns to the
  page the user was sent from, or the fleet.
- `src/layout/AppShell.tsx` -- shared header + content area every route
  renders inside. The header's nav (`Fleet`, `Alerts`, `Alert rules`) uses `NavLink`,
  so the current page's link gets `aria-current="page"` and the accent
  color. On the right, "Signed in as admin" and a Sign out button (hidden
  when the API has sign-in off).
- `src/routes/FleetOverviewPage.tsx` -- every known host from `GET /hosts`,
  as a table (hostname linking to its page, a status badge, last-seen, CPU,
  memory), with the same live-polling (`FLEET_POLL_INTERVAL_MS`, 5s) and
  first-load-only-error pattern as `HostPage`. A dash shown for a host's
  CPU/memory means no data yet, not zero. The online/offline status badge
  is the server's `status` field as-is (FLEET-04, `STALE_AFTER_SECONDS` in
  the ingest API) -- the dashboard applies no threshold logic of its own.
- `src/routes/HostPage.tsx` -- the single-host overview: fetches
  `GET /hosts/{host}/metrics/latest` and renders it as tiles, re-polling
  every `TILE_POLL_INTERVAL_MS` (5s) for live updates. Only the first load
  can show loading/not-found/error; once tiles have shown real data, a
  later poll that fails is skipped silently so the last good values stay
  on screen instead of flickering to an error. The heading also polls
  `GET /hosts/{host}` (`fetchHostSummary`) for the same online/offline
  badge and last-seen time the fleet page shows; this one is purely
  supplementary, so any failure (including unknown host) just hides the
  badge instead of showing a second, redundant error message.
- `src/api/client.ts` -- the API client. Reads `VITE_API_BASE_URL` (default
  `http://localhost:8000`); throws `HostNotFoundError` on a 404 and
  `ApiError` for anything else non-2xx or unreachable. Every request sends
  `credentials: "include"`, so the session cookie goes along even though the
  dev server is a different origin from the API; `onUnauthorized` subscribes
  to `401`s from the data endpoints. `fetchSession`, `signIn`, and `signOut`
  wrap the API's `/auth/*` endpoints, and `signIn` turns each failure into a
  message ready to show.
- `src/metrics/select.ts` -- picks entries out of a flat metrics list:
  `findWithoutTag(metrics, name, tagKey)` (the one series lacking a specific
  tag, e.g. overall CPU has no `core` tag) and `metricsNamed` (every series
  under a name, e.g. per-core CPU). `findWithoutTag` checks one tag key
  rather than requiring zero tags total, because an agent's configured
  `tags` (e.g. `environment`) land on every metric it reports, including
  the "overall" one -- see the bug note below.
- `src/metrics/format.ts` -- display formatting (`%`, MB/GB, MB/s).
- `src/components/*Tile.tsx` -- one tile per metric domain (CPU, memory,
  disk, network), each reading straight from the flat metrics array via the
  helpers above and rendering its own empty state.
- `src/components/LineChart.tsx` -- a reusable time-series line chart (plain
  SVG, no charting library). Takes one or more `{label, points}` series and
  draws a colored line per series, with a legend once there's more than one.
  `HostPage` uses it for a "CPU usage (last N)" chart, one line per core,
  via `GET /hosts/{host}/metrics/cpu.usage` and
  `src/metrics/series.ts#toChartSeries` (which turns each series' tags into
  its line's label, e.g. `{core: "0"}` -> `"core 0"`; pass a relevant-key
  allowlist, e.g. `["core"]`, so an agent's other configured tags don't
  clutter every label). A series can also carry `markers`: points drawn as
  dots in the series' color on top of every line, each with a hover
  tooltip, and named once in the legend (`markerLabel`).
- `src/metrics/anomalies.ts` + `src/components/AnomalyList.tsx` -- the CPU
  chart's anomaly markers (DASH-10), from
  `GET /hosts/{host}/metrics/cpu.usage/anomalies` over the chart's range.
  `toChartSeriesWithAnomalies` matches each anomalous run to its line by
  tag set and marks only samples that line actually has, so a marker always
  sits on its line. `AnomalyList` lists them under the chart as events,
  newest first (the 8 most recent): runs that overlap in time are one
  event, so a spike on every core is one entry, not nine. Each says when,
  which series, how many samples, and the sample furthest off, e.g.
  `furthest off: core 3 at 36.6%, +33.5σ from 0.826 ± 1.07%`.
- `src/components/TimeRangeSelector.tsx` + `src/metrics/timeRanges.ts` -- the
  1h/6h/24h/7d buttons above the chart. Selecting one re-fetches the chart's
  history with a new `start`/`end` window; it does not affect the tiles'
  live polling.

- `src/routes/RulesPage.tsx` -- alert rule management (ALERT-05): every rule
  from `GET /rules` as a card (name, enabled badge, the condition as
  `cpu.usage > 80 for 5m`, the scope and tag filter), with Edit and Delete,
  plus a "New rule" button. Create/edit open `RuleForm` above the list;
  saving reloads the list. Delete asks for confirmation first (alerts the
  rule already raised stay in the history). No polling: the list only
  changes when you change it.
- `src/components/RuleForm.tsx` -- the create/edit form: name, metric (with
  the agent's metric names offered as suggestions, but any name accepted),
  operator, threshold, duration in seconds (with a live "Fires after 5m in
  breach" hint), a host picker ("All hosts" or one host from `GET /hosts`),
  tag filter rows (each "equals" a value or "must be absent"), and enabled.
  Mistakes it can catch itself are shown without calling the API; the API's
  own `422` field errors are shown the same way, labelled with the form's
  field names (e.g. "Hosts: Unknown host: ghost"). The **Host down** type
  hides the metric, operator, duration, and tag filter, and asks only for
  the seconds of silence (30-86400), with a "Fires after 1m without a
  report" hint.
- `src/rules/form.ts` -- converts between the form's text fields and the
  API's `AlertRuleInput` (`formFromRule`, `inputFromForm`), including the
  tag filter rows <-> `{"core": null, "mount": "/"}`. Pure functions, so the
  conversion is tested without rendering anything.
- `src/rules/format.ts` -- display text for rules: `formatDuration` (300 ->
  `5m`), `describeCondition`, `describeTagFilter` (`no core tag, mount = /`).
- `src/api/client.ts` also has `fetchRules`/`createRule`/`updateRule`/
  `deleteRule`. A `422` becomes a `RuleValidationError` listing each field
  the API objected to; a `404` on edit/delete means the rule was deleted
  elsewhere and says so.

- `src/routes/AlertsPage.tsx` -- the alert history (DASH-09), from
  `GET /alerts`: every alert that fired, still-firing first, as a card with
  a colored edge and badge for what happened (red **Firing**, green
  **Resolved**, amber **No longer evaluated**, the same colors as the Slack
  messages), the rule's condition, the series, the latest or last value,
  when it fired and resolved ("5m ago", exact time on hover), and how long
  it fired. A still-firing alert's duration reads "so far" and ticks up on
  every poll. A no-longer-evaluated alert says plainly that it did **not**
  recover. A host-down alert shows when the host went silent and for how
  long instead of a series and value. Above the list: how many alerts are firing now, a state filter
  (All / Firing / Resolved) and a host picker. The filters live in the URL
  (`/alerts?state=firing&host=web-1`), so a filtered view can be linked to
  and the back button undoes a change; changing one starts again from a
  loading state rather than briefly showing the old results. It polls every
  `ALERTS_POLL_INTERVAL_MS` (5s) with the fleet page's first-load-only error
  pattern. "Show more" asks for 100 more at a time, up to the API's cap of
  1000.
- `src/alerts/format.ts` -- `alertOutcome` (firing / recovered /
  not_evaluated), `firingSeconds`, `silenceSeconds` (a host-down alert's
  silence), `describeSeries` (`cpu.usage{core=0}`, the notifications'
  format), and `formatAlertValue`.
- `src/api/client.ts` also has `fetchAlerts({host, state, limit})`, which
  returns the whole response (`alerts`, `has_more`, `firing_count`).

The dashboard calls the ingest API directly from the browser (a different
origin in dev), which needs the API's CORS support -- see
`ingest/README.md`'s CORS section. If tiles never load and the browser
console shows a CORS error, check `PULSE_CORS_ORIGINS` on the API side
matches the URL you're loading the dashboard from.

Sign-in uses a cookie, so the dashboard and the API must be the same *site*:
`localhost:5173` with `localhost:8000` works (ports don't matter), but
loading the dashboard from `127.0.0.1:5173` while it calls
`localhost:8000` doesn't, since the browser won't send a `SameSite=Lax`
cookie between them. Use `localhost` for both.

## Container image and proxy (OPS-07)

`dashboard/Dockerfile` builds the dashboard (`npm ci && npm run build` in
`node:22-alpine`) and serves it from `caddy:2-alpine`, which is also the
reverse proxy in front of the API (`Caddyfile`):

- `/api/*` goes to the API with the prefix stripped (`/api/hosts` to
  `/hosts`). The build sets `VITE_API_BASE_URL=/api`, so the browser only
  ever talks to the dashboard's own origin: no CORS, and the session cookie
  is first-party.
- Any other path serves the built files, with `index.html` for paths that
  aren't files, so client-side routes like `/hosts/web-1` survive a reload.
  `/assets/*` (fingerprinted by Vite) is cached for a year; `index.html` is
  `no-cache` so a new build shows up at once.
- `PULSE_SITE_ADDRESS` chooses what to serve: `:80` (the default) is plain
  HTTP under any name. A domain like `pulse.example.com` makes Caddy get and
  renew a Let's Encrypt certificate itself, serve HTTPS on 443, and redirect
  HTTP to it. `PULSE_API_UPSTREAM` is where the API listens (default
  `api:8000`).
- Every response gets `Content-Security-Policy` (everything same-origin),
  `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and
  `Referrer-Policy: same-origin`, and Caddy's `Server` header is removed.
  The image build runs `caddy validate`, so a broken `Caddyfile` fails the
  build.
- A Docker `HEALTHCHECK` asks Caddy for `/healthz` on port 8081, a listener
  bound to the container's own loopback (so other containers can't reach
  it) that works whatever `PULSE_SITE_ADDRESS` is and isn't logged.

```bash
docker build -t pulse-dashboard dashboard                          # from the repo root
docker run -d -p 80:80 -e PULSE_API_UPSTREAM=<api-host>:8000 pulse-dashboard
```

`scripts/image-test.sh` checks the two images together through this proxy.
It runs 14 checks: both containers' health checks, the dashboard and a
deep link, caching and security headers, `401` before sign-in, an agent
batch through `/api/metrics`, the API seeing the client's address (not the
proxy's) in its sign-in log, a client being unable to fake
`X-Forwarded-Proto`, and a `Secure` cookie over HTTPS. In headless
Chromium against the images, with a real agent container reporting through
the proxy, a deep link went to sign-in and back to the host page with live
tiles and the CPU chart. The content security policy blocked nothing.

## Notes

- `npm run build` runs `tsc -b` first, which needs Node >=20 per
  `react-router-dom`'s `engines` field. It works fine on Node 18.19 in
  practice (tested here), but if a real incompatibility ever surfaces,
  upgrading Node is the fix, not downgrading the router.
- `npm audit` currently reports vulnerabilities in `vite`/`vitest`/`esbuild`
  (dev-server and test-runner only, not shipped in `dist/`) with fixes only
  available via a major-version bump. Deferred rather than forced into a
  scaffold task; revisit before this ever runs somewhere untrusted can reach
  the dev server.

## Styling

`src/index.css` defines the whole visual system as CSS custom properties on
`:root` (`--color-bg`, `--color-surface`, `--color-text`, `--color-muted`,
`--color-border`, `--color-accent`, spacing scale, etc.), redefined under
`@media (prefers-color-scheme: dark)`. Every component class reads these
tokens rather than hardcoding colors, so both themes come from one source
of truth. Page content is centered with a max width (900px) so it doesn't
stretch edge-to-edge on wide screens; tiles use `auto-fit` grid columns and
the header/selector wrap, so the layout holds down to a 360px phone width
with no horizontal scroll (verified with real screenshots, not just
reasoning about the CSS -- see the bug note below).

**A real bug this caught:** the selected time-range button was invisible
text-on-background of the same color. `background: currentColor` and
`color: canvas` were in the *same* CSS rule, and `currentColor` resolves to
that rule's own final `color` value, so both properties ended up the same
color. No automated test caught it, since none of them render real CSS.
Fixed by using explicit `--color-accent` / `--color-accent-contrast`
tokens instead of a self-referential `currentColor`.

## A real bug an actual agent config caught

The CPU and Memory tiles silently showed "No data yet" for any agent
configured with a custom tag (`tags: {environment: demo}` in
`agent/config.yaml`, say) -- which is a normal thing to set, and exactly
what this project's own demo config uses. Root cause: the agent attaches
every configured tag to every metric it reports (`agent.py`'s
`collect_once`), but only `host` gets stripped server-side; everything
else, including e.g. `environment`, stays on every sample, the "overall"
one included. The tiles' old `findUntagged` helper required *zero* tags to
recognize that overall reading, so it never matched once any tag was
configured. `DiskTile`/`NetworkTile` were unaffected only because they
group by their own tag (`mount`/`interface`) and never looked for an
entirely-untagged series.

No automated test caught it, because every existing fixture used a bare
`tags: {}` for the "overall" case -- accidentally the one scenario that
can't occur once an agent config sets any tag at all. Caught only by
running the real agent, with its own demo config, against the real
dashboard and looking at it in an actual browser. Fixed by checking for
the absence of one specific tag key (`findWithoutTag`) instead of the
absence of every tag, and by giving the chart's label function the same
kind of allowlist so the legend does not repeat `environment demo` on
every line either.

## Task mapping (Week 5)

| Task | File(s) |
| --- | --- |
| DASH-01 frontend scaffold | this directory: `package.json`, `vite.config.ts`, `src/main.tsx`, `src/App.tsx`, `src/layout/AppShell.tsx`, `src/App.test.tsx` |
| DASH-04 single-host overview page | `src/routes/HostPage.tsx`, `src/api/client.ts`, `src/metrics/`, `src/components/*Tile.tsx` |
| DASH-05 reusable line chart component | `src/components/LineChart.tsx`, `src/metrics/series.ts`, wired into `src/routes/HostPage.tsx` |
| DASH-06 live-polling tiles | `src/routes/HostPage.tsx` (`TILE_POLL_INTERVAL_MS`) |
| DASH-07 time-range selector | `src/components/TimeRangeSelector.tsx`, `src/metrics/timeRanges.ts`, wired into `src/routes/HostPage.tsx` |
| DASH-08 style pass + responsive layout | `src/index.css`, `src/routes/HostPage.tsx` (`page-status` classes) |

## Task mapping (Week 6)

| Task | File(s) |
| --- | --- |
| FLEET-03 fleet overview page | `src/routes/FleetOverviewPage.tsx`, `src/api/client.ts` (`fetchHosts`), `src/metrics/format.ts` (`formatRelativeTime`), `src/index.css` (`.fleet-table`) |
| FLEET-04 online/offline status badge | `src/routes/FleetOverviewPage.tsx`, `src/api/types.ts` (`HostStatus`), `src/index.css` (`.fleet-status`) |
| FLEET-05 per-host status on the detail page | `src/routes/HostPage.tsx`, `src/api/client.ts` (`fetchHostSummary`), `src/index.css` (`.host-page-header`) |

## Task mapping (Week 7)

| Task | File(s) |
| --- | --- |
| ALERT-05 alert rule management UI | `src/routes/RulesPage.tsx`, `src/components/RuleForm.tsx`, `src/rules/`, `src/api/client.ts` (rule requests), `src/api/types.ts` (`AlertRule`), `src/layout/AppShell.tsx` (nav), `src/App.tsx`, `src/index.css` (`.rule-*`, `.button`, `.app-nav`); API side in `ingest/` |

Checked end to end in a real browser (headless Chromium) against the real
API and a real agent: creating, editing, and deleting rules; an API-side
`422` shown in the form; a rule created here firing in the API's evaluator,
then resolving as `not_evaluated` once deleted; both color schemes; and no
horizontal scroll at 360px. That pass caught two things no unit test
could: the host picker was clipped because the form grid made five columns
for four fields at desktop width, and placeholder text like `80` looked
like a value that was already filled in (now `e.g. 80`).

## Task mapping (Week 8)

| Task | File(s) |
| --- | --- |
| DASH-09 alert history page | `src/routes/AlertsPage.tsx`, `src/alerts/format.ts`, `src/api/client.ts` (`fetchAlerts`), `src/api/types.ts` (`Alert`), `src/layout/AppShell.tsx` (nav), `src/App.tsx`, `src/index.css` (`.alert-*`); API side in `ingest/` |

Checked in headless Chromium against the real API, two real agents, and a
synthetic host driven into every outcome: an alert still firing, one that
recovered, and two closed as no longer evaluated by disabling and then
deleting their rule. Also checked: the state and host filters (including
the back button), the host links, the firing duration ticking up between
polls, both color schemes, and no horizontal scroll at 360px. The
screenshots caught what the unit tests couldn't: a tagged series like
`memory.total{environment=demo}` was squeezed into one narrow grid cell and
broke mid-word, so the series now gets its own full-width row, and on a
phone every fact stacked in a single column until the cells were allowed
to go down to 120px for two columns.

## Task mapping (Week 9)

| Task | File(s) |
| --- | --- |
| ANOM-02 anomaly rules in the UI | `src/components/RuleForm.tsx` (Type, Sigma, Baseline fields), `src/rules/form.ts` (sigma sign from the operator, validation), `src/rules/format.ts` (`describeCondition`), `src/alerts/format.ts` (`formatBaseline`), `src/routes/AlertsPage.tsx` (Baseline on anomaly alerts), `src/routes/RulesPage.tsx`, `src/api/types.ts` (`RuleKind`); API side in `ingest/` |
| DASH-10 anomaly markers on the history chart | `src/components/LineChart.tsx` (`markers`, `markerLabel`), `src/metrics/anomalies.ts`, `src/components/AnomalyList.tsx`, `src/routes/HostPage.tsx` (`ANOMALY_SIGMA`, `ANOMALY_WINDOW_SECONDS`), `src/api/client.ts` (`fetchMetricAnomalies`), `src/api/types.ts` (`AnomaliesResponse`), `src/index.css` (`.line-chart-marker*`, `.anomaly-notes*`); API side in `ingest/` |

The CPU chart marks every sample that was 3σ or more from its baseline, the
hour before it: the defaults of a new anomaly rule, and the API does the
math, so a marker means the same thing an anomaly rule's σ does. Markers
are extra detail, fetched separately from the chart's history: if they
can't be fetched, the chart still shows with a note that they're missing.
A marker is a dot in its line's color with a 2px ring in the card's color,
so it stays readable where other cores' lines cross it, and its tooltip
reads `core 3, 05:30:42 AM: 36.6%, +33.5σ from 0.826 ± 1.07%`. Grouping
the list into events came from running it: a CPU spike on an 8-core host
made 9 runs whose start times differ by microseconds (each series is
timestamped as it's collected), so the list showed the same spike 8 times
and the 8-entry limit cut off "overall".

The form shows the sigma as a positive number and lets the operator pick the
side: `<` with 2.5 is sent as `threshold: -2.5`, and an existing rule's
negative threshold comes back as 2.5 when edited. Switching Type resets the
threshold, so a threshold rule's `80` doesn't turn into 80σ. Editing an
anomaly rule sends `kind` and `baseline_seconds` back, so saving it can't
quietly turn it into a threshold rule (which the form, written before rule
kinds existed, would otherwise have done). Checked in headless Chromium
against the real API: creating an anomaly rule from the form, the rule list,
and an anomaly alert's card with its baseline.

## Task mapping (Week 15)

| Task | File(s) |
| --- | --- |
| ALERT-07 host-down rules and alerts in the UI | `src/components/RuleForm.tsx` (Host down type, Silent for field), `src/rules/form.ts` (`hostDownInputFromForm`, `HOST_DOWN_METRIC`, limits), `src/rules/format.ts` (`describeCondition`), `src/alerts/format.ts` (`silenceSeconds`), `src/routes/AlertsPage.tsx` (Went silent / Silent for), `src/routes/RulesPage.tsx` (`fieldLabel`), `src/api/types.ts` (`RuleKind`); API side in `ingest/` |
| OPS-07 container image + reverse proxy | `Dockerfile`, `Caddyfile`, `.dockerignore`; the API's image is `ingest/Dockerfile`; test: `scripts/image-test.sh` |
| OPS-08 Docker Compose stack | `docker-compose.yml`, `.env.example` (repository root); `Dockerfile` (`HEALTHCHECK`), `Caddyfile` (health listener); docs: `docs/deploy.md`; test: `scripts/compose-test.sh` |
| DASH-11 sign-in page, sign-out, redirect on 401 | `src/auth/AuthContext.tsx`, `src/auth/RequireAuth.tsx`, `src/routes/LoginPage.tsx`, `src/layout/AppShell.tsx` (signed-in user, Sign out), `src/App.tsx` (`/login`, guarded routes), `src/api/client.ts` (`credentials: "include"`, `onUnauthorized`, `fetchSession`, `signIn`, `signOut`); API side in `ingest/` (SEC-03) |

A host-down rule is only a name, a number of seconds of silence, and the
hosts it covers: the API fixes the rest (`host.silence >= N`, no duration,
no tag filter), so the form hides those fields and sends the fixed values
whatever they held before the type was switched. Editing one keeps the
hidden fields at the form's defaults, so switching it to a threshold rule
starts from a blank metric rather than `host.silence`. On the alert history
a host-down alert shows **Went silent** (its last report) and **Silent for**
("41s so far" while firing; for a recovered alert, up to the report that
ended the silence; "at least ..." for one closed as no longer evaluated),
the same figures as its email. Checked in headless Chromium against the
real API, an agent, and a local SMTP server: creating the rule from the
form, its card (`no report for 30s`), and its alert firing and then
resolving after the agent was stopped and restarted. The dashboard and the
email agreed the host was silent for 41s.

The dashboard works whether or not the API requires a session yet: it signs
in whenever the API has sign-in configured, skips the sign-in page when
`GET /auth/session` says sign-in is off (or the API has no such endpoint),
and goes to the sign-in page as soon as any request comes back `401`.
Checked in headless Chromium against `scripts/demo.sh`: `/rules` sent to
`/login`, a wrong password's message, signing in returning to `/rules` with
"Signed in as admin" in the header, the session surviving a reload, and
Sign out returning to `/login`, after which `/alerts` went there too.
