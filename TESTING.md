# Testing Strategy

This document captures what's tested in Magic Monitor, what's
deliberately not, and the rationale for both. It doubles as a
planning artifact — testing strategy is a design decision worth
making explicitly rather than implicitly.

## What's tested

Tests live in two suites, mirroring the two Python codebases:

### Poller Lambda — `infra/lambda/poller/tests/`

Run from the repo root: `pytest infra/lambda/poller`

| Module under test | What's verified |
|---|---|
| `weather.detect_storm_shift` | Storm-shift detection logic that gates the plan-weather-shift alert: false-positive cases (storm already in prior forecast → no re-alert), false-negative cases (storm newly appears → alert fires), edge cases (None prior, storm clearing). |
| `weather.format_storm_window` | Human-readable phrase used in Pushover bodies — non-empty, includes clock time, handles malformed input. |
| `db` cooldown helpers | DOWN / BACK_UP / LOW_WAIT / weather-shift cooldowns set and read symmetrically; cooldown keys don't collide across types or across (user, plan) tuples. Stubs `_table` with an in-memory dict; no real DDB required. |
| `db.put_weather_snapshot` / `get_prior_weather_snapshot` | Snapshot round-trips intact for the storm-shift detector's prior-state input. |
| BACK UP alert path (`tests/test_back_up_alerts.py`) | Recovery alerts survive every route back to OPERATING (via CLOSED / REFURBISHMENT / a lost DOWN_SINCE marker), fire inside the closing buffer while DOWN alerts still respect it, stay silent for a previous park-day's stale marker or an ordinary park open, and go out at Pushover priority 1. Drives `index.handler` with stubbed `db`/`wait_times`/`notifier`; park-day + alert-window math tested as pure functions with an injected clock. |

### MCP server — `mcp/tests/`

Run with `cd mcp && pytest` (NOT `pytest mcp` from the repo root — that
bypasses `testpaths` and would collect the paid eval suite; `pytest.ini`
now also `--ignore=evals` as a backstop). Run the evals deliberately with
`pytest evals/` from `mcp/`. Test modules: `test_trip_planner` +
`test_server_http_trip` (plan/trip CRUD, both transports),
`test_server_http_oauth` (JWT middleware + DCR + registered-client gate),
`test_jwt_verifier`, `test_dcr_proxy`, `test_calibration`,
`test_load_vs_forecast`, `test_park_day_window`,
`test_server_http_analytics`.

| Function under test | What's verified |
|---|---|
| `_compute_calibration_summary` | The cross-session feedback loop's pre-computation: aggression averaging + threshold interpretation, timing distribution counts, per-ride bias from `completed_rides` (mid-trip mark_ride_complete path), per-ride bias from `per_item_feedback` (end-of-day recall path), confidence labels at the 5 / 3 / <3 sample-size thresholds, edge cases (no outcomes, missing fields). |
| `_compute_load_vs_forecast` | The live "today is running X% above/below forecast" signal: wait-weighted ratio math, exclusion of DOWN rides + low-predicted rides (noise filter) + rides without forecasts, confidence labels at the n>=5 / n>=3 / n<3 thresholds, per-ride breakdown included in the response. |

## Design philosophy

**The pattern worth naming:** the things tested here are the
"data plane does the math, LLM narrates the lesson" functions —
pure pre-computation that the LLM consumes via `get_planning_context`
or `get_user_plan_history`. They're the most consequential code in
the system because the agentic planner trusts their output without
re-deriving it. They're also the easiest to test rigorously because
they're pure functions.

The alert-side helpers (`detect_storm_shift`, cooldown helpers) are
tested for the same reason: they gate user-visible Pushover pings.
A false positive sends a real Pushover at 3am; a false negative
misses a real plan-disrupting event. Testing the logic is cheaper
than the alternative.

## Failure modes we explicitly watch for

Categories of bug that the codebase's shape makes likely, and how
we defend against them. Surface these in any design or review that
touches the relevant area — don't wait to be asked.

### Silent regressions from data growth

Code whose correctness depends on an implicit assumption about
data shape or volume — table size, row distribution, average
request payload size — can silently start producing wrong output
when reality drifts past the assumption, WITHOUT any code change.
Code review and most unit tests don't catch this category because
nothing in the code changed.

**Concrete case (2026-05-24):** `web/src/lib/dynamodb.ts`
`getParkRides()` did a single-page DDB Scan with a FilterExpression.
The original comment said "1 round-trip, well under 4KB" — true at
the time. M6-B Phase 1 (shipped 2026-05-17) started writing WAIT#
rows on every poll. The table grew past 1MB. The first scan page
stopped containing any STATE rows. The function silently returned
`[]`. The live park pages rendered "0 attractions" for roughly 7
days before being caught accidentally.

**Three-layer defense (apply for the whole category, not just this
specific bug):**

1. **Code-time** — explicit comments that name when an assumption
   expires. Treat data-shape assumptions as expiring contracts,
   not permanent facts. For DDB Scans specifically: always
   paginate via `ExclusiveStartKey` / `LastEvaluatedKey`, OR
   document a written upper bound on table size with a written
   switch-to-GSI condition. Either is fine; the implicit "small
   enough" without a stated cutover is not.
2. **Test-time** — unit tests with a mocked client returning
   paginated responses, asserting the function reads all pages
   and accumulates. The poller test suite uses an in-memory stub
   table; the web app has Vitest coverage in
   `web/src/lib/dynamodb.test.ts` + `dynamodb-writes.test.ts`
   (mocking `@aws-sdk/lib-dynamodb`), including explicit
   pagination-accumulation tests for the read paths.
3. **Runtime** — synthetic canary against the live URL that
   asserts the response renders non-empty data. Catches the
   failure mode within the canary cadence even when nobody
   anticipated the trigger. MM's canary lives at
   `.github/workflows/canary.yml` and runs hourly.

**Generalization:** the category applies beyond DDB scans —
cached computations, "in practice 1 page" patterns, "we don't need
to paginate yet" comments, "the dataset is small enough to
[expensive thing]." When in doubt, ask "what catches this when
the implicit assumption breaks?" If the answer is "nothing,"
that's the bug waiting.

### Plausible-but-wrong AI output

The MCP planner's tool-use surface produces natural-language plans
that LOOK reasonable even when they're subtly wrong (silently
dropped constraints, ignored calibration data, wrong park, missing
weather consideration). Code-level tests don't catch behavioral
drift. The eval framework in `mcp/evals/` exists for this category.

**Defense:** when adding a new MCP tool, changing a docstring, or
changing the agentic planner's instructions, add an eval case that
exercises the new behavior. The existing 13 cases cover the core
planning flow (happy path, write-side guardrail, context-reading,
personalization, calibration, ambiguity resolution), the M5
multi-day surface (future trip build, on-the-day activation,
future-day lookup, single future-dated record, trip deletion), and
two contract guards added 2026-10-10 (`trip_rides_carry_ride_ids`,
`party_night_full_window`); new dimensions deserve new cases. Run
`pytest evals/` from `mcp/` before merging.

**The eval surface is a SECOND copy of the contract.**
`evals/tool_schemas.py` holds Anthropic-API tool definitions that
mirror the MCP docstrings by hand. On 2026-10-10 the create_trip
`ride_sequence` gap existed in BOTH — a shapeless
`{"type": "object"}` next to an opaque `[...]` docstring — so an
eval could not have caught the bug it was meant to guard. When you
change a tool's docstring, update the matching schema in the same
pass or the eval tests a contract that no longer exists.

### Multi-source alert dispatch picking the wrong winner

When more than one alert source (favoriter subscription, plan
membership, future per-type opt-in) matches the same user for the
same event, the order of dispatch silently determines which message
they get. A naive "loop A, then loop B skipping anyone in A" pattern
silently picks whichever source ran first — which is almost never
the most actionable one for the user.

**Defense:** `infra/lambda/poller/alert_routing.py` resolves
candidates via explicit priority constants. When adding a new alert
source, append candidates with the right priority — don't introduce
coordination via `if user in other_set: continue` checks. The
priority order lives in one place; adding a source is one line of
candidate-construction and one priority constant.

### Asymmetric paired alert paths

When a feature ships as a *pair* of alerts — "it went down" / "it
came back", "you're over budget" / "you're back under" — the two
halves get written at different times, read as mirror images, and
then drift apart in ways no single-branch review catches. Nothing
compares them, so a gate that looks symmetric in the file can be
badly asymmetric in effect.

Surfaced 2026-08-27: users were getting every DOWN alert and no BACK
UP alert. Detection was fine (HIST rows showed recoveries recorded
normally) — the recovery push was being lost three separate ways
downstream, each invisible from the branch it lived in:

- **Guard shape.** DOWN fired on `new_status == "DOWN"` from any
  prior status; BACK UP required exactly `old_status == "DOWN"`. Any
  intermediate hop (`DOWN → CLOSED → OPERATING` on a weather hold)
  dropped the recovery. Downs were structurally un-droppable this
  way; only recoveries were exposed.
- **A shared gate with an ordering bias.** Both paths used the same
  `close - CLOSING_BUFFER_MINS` cutoff. Because a recovery *always*
  trails its own outage, any outage straddling that cutoff delivered
  the DOWN and swallowed the UP. Identical code, one-directional
  effect.
- **Delivery.** DOWN sent at Pushover priority 1 (bypasses quiet
  hours), UP at priority 0 (held by them). The alert that mattered
  least always arrived; the one that mattered most never did.

**Defenses:**

1. **Test the pair, not the branch.** For any paired alert, assert
   the *relationship* explicitly — same recipients, same
   deliverability, and each half reachable from every state the
   other is. `tests/test_back_up_alerts.py` is the pattern.
2. **Ask which half is time-critical, and check the code agrees.**
   Recoveries are worth more than outages here (missing "it's down"
   costs an annoyance; missing "it's back" costs the ride), so any
   gate that treats them as equal-or-lesser is a bug. Priority,
   cooldown, retry and park-hours all encode that judgement — they
   must encode the same one.
3. **Watch for gates whose inputs are time-ordered.** A cutoff
   applied to two events where one reliably precedes the other is
   not symmetric, however symmetric the code reads.
4. **Count the pair in production.** `down_count` vs
   `recovery_count` per park-day (`get_ride_downtime_today`) is the
   cheap runtime check that the halves stay balanced; a persistent
   gap is the signal.

### Cadence-dependent ratio metrics

When a metric is defined as a ratio of counts over two populations,
both populations need to be sampled at the same rate — or the ratio
will be silently biased by sampling differences. Surfaced 2026-05-25
during the M6-B Phase 4 aggregator cutover: `downtime_pct =
ride_down_polls / ride_active_polls` had been quietly wrong the whole
time, in two compounding ways.

**The bug shape:**

1. Pi snapshot data turned out to have **multiple concurrent poller
   processes** writing to `wait_history` (two distinct 2-min cadences
   offset by ~21 seconds, plus irregular extras — almost certainly a
   leftover from earlier iteration where a systemd service AND a cron
   job both ended up running). Pi data was 2-4× denser than the
   single-stream cadence everyone assumed.

2. The DDB live poller's WAIT# write rule filters to
   `status='OPERATING' AND wait_mins IS NOT NULL`. Walkthrough
   attractions and any OPERATING poll without a wait estimate are
   silently absent from WAIT#.

For the SQLite path: both numerator and denominator carried the
multi-stream inflation symmetrically, so the ratio was approximately
right *by accident*.

For the DDB path during cutover: WAIT# inherited the Pi-multi-stream
inflation on the OPERATING side (one row per upstream poll, even the
duplicates), but synthesized DOWN polls at single-stream 2-min
cadence from HIST# transitions. Asymmetric inflation produced
downtime_pct of ~50% of truth for most rides and ~14× truth for
walkthrough-adjacent rides where the denominator collapsed.

**Always do when designing or reviewing:**

1. When defining a percentage from two count-based accumulators,
   ask: are both accumulators sampled at the same rate, and will
   they stay that way under all future data inputs (multiple
   processes, schema changes, write-rule changes, sampling rules)?
2. Prefer wall-clock duration over sample counts when the underlying
   thing being measured is a duration (downtime %, uptime %,
   utilization, latency above threshold %). Durations don't depend
   on the observer's sampling rate.
3. When migrating between data sources, verify the metric's
   numerator and denominator pick up the new source's sampling
   rules consistently — a write-filter rule on one side and not
   the other is exactly this bug.

**Three-layer defense for this category:**

- **Code-time:** when reviewing an `X / Y * 100` computation, name
  what X and Y count and check the units. If both are "poll counts"
  or "row counts," ask about underlying observation cadence and
  whether it can vary across the populations.
- **Test-time:** diff-test the new metric against a known-correct
  ground-truth computed a different way (e.g., wall-clock duration
  derived from poll timestamps independently). This is exactly how
  the cutover bug was caught.
- **Runtime:** cross-check ratio metrics against a different
  derivation when feasible — during the dual-source window, DDB
  downtime % was checked against Pi-snapshot wall-clock-minutes
  downtime %. Significant divergence forced the investigation.

**Defense in code:** `tools/aggregate-analytics.py` accumulates
in wall-clock minutes via `_bucket_minutes()`. The SQLite path
uses gap-to-next-poll (which auto-corrects for cadence variance);
the DDB path uses HIST# transition pairs (which encode duration
directly). Both produce cadence-independent totals.

This pattern generalizes beyond polling — any ratio of derived
counts is vulnerable when underlying observation cadence varies.
Examples: error rate / request rate, sessions / unique visitors,
anything aggregated from sampled instrumentation. The general fix
is "measure what you're trying to count" — if the answer is a
duration, use duration; if it's an event count over a stable rate,
keep counts.

## What's deliberately not tested

Trade-offs are explicit:

| What's not tested | Why |
|---|---|
| **End-to-end Lambda invocation** | Requires real AWS resources (DDB, SSM, Pushover credentials). Out of scope for CI. Verified post-deploy via `aws lambda invoke` (see RUNBOOK). |
| **MCP tool routing / FastMCP framework** | Framework integration code; tested by the framework upstream. Manual smoke-test via Claude Desktop after each deploy. |
| **Web app (Next.js Server Components, route handlers)** | `tsc --noEmit` typecheck + Vitest unit tests (`web/src/lib/*.test.ts`, run via `pnpm test`) covering the DDB read paths and their pagination. CI runs both in the web-typecheck job. The smoke test in RUNBOOK (`curl` the park paths, expect 200) plus the hourly canary are the runtime layer. |
| **themeparks.wiki / Open-Meteo fetchers** | External APIs — mocking them tests the mock, not the integration. Real-world validation through production usage. |
| **Pushover delivery** | External API. Production usage is the validation; the notifier `_send` function is straightforward and would mostly test `requests.post` behavior. |
| **CDK stack synth** | `cdk diff` before every deploy serves as the regression check. The CDK constructs are short enough that a unit test would add little signal. One known blind spot: the default `cdk diff` *hides* non-ASCII changes ("Omitted N changes because they are likely mangled non-ASCII characters") and still prints "There were no differences" — pass `--strict` when a clean diff is load-bearing, and see the ASCII guard in the CI table. |

## CI

GitHub Actions runs three parallel jobs on every push to main and
on PRs. The workflow is at `.github/workflows/test.yml`. A green
badge in the README signals current test state.

| Job | What it does | Why |
|---|---|---|
| `python-tests` | pytest both Python suites (poller + MCP) | Pure-function logic that the LLM trusts without re-deriving. The bar from the original test strategy. |
| `web-typecheck` | `tsc --noEmit` against the Next.js app, then `pnpm test` (Vitest) | Catches type drift and read-path regressions (including the data-growth pagination tests) before they ship. |
| `cdk-synth` | builds the CDK TS + `cdk synth`, then `tools/check_template_ascii.py` | Verifies the infrastructure stacks still compile to valid CloudFormation. Catches CDK regressions before deploy. The ASCII check fails the build on any non-ASCII character in a synthesized template: CloudFormation downgrades those on write (em-dash → `?`), so the deployed value can never match the source and every later `cdk diff` reports the same phantom change. It reads the templates, not the TypeScript, so a property nobody thought of is still covered — the 2026-10-25 hand sweep fixed stack + output descriptions and missed `AlarmDescription`. |

The three jobs run in parallel (independent failures, faster
overall feedback). Each does its own setup so one job's failure
doesn't block the others' logs from being readable.

### Known follow-ups in CI

- **ESLint is NOT in CI.** The current `eslint.config.mjs` (default
  scaffolded by Next.js 16) fails at config load with a circular
  structure error when run under ESLint 9 via the `@eslint/eslintrc`
  FlatCompat shim. Fixing requires either pinning ESLint to 8.x,
  updating `eslint-config-next`, or moving to a hand-rolled flat
  config. Deferred until lint becomes load-bearing for a workflow.
- **No web behavioral tests yet.** See "Future work" below.

## Local development

### Poller tests

```bash
cd infra/lambda/poller
pip install -r requirements.txt pytest
pytest
```

### MCP server tests

The MCP server uses a dedicated virtualenv at `mcp/.venv/` because
the MCP SDK is the largest dep. Activate that venv for tests:

```bash
cd mcp
.venv/bin/python -m pytest
```

Or install pytest into the existing system Python alongside the
MCP SDK and run from anywhere:

```bash
python -m pip install -r mcp/requirements.txt pytest
cd mcp && pytest
```

## Adding tests

When you ship a new pure-function piece of logic (calibration step,
alert trigger, classifier, aggregation), add a test for it. The bar
held in the existing suites: **every pre-computation function the
LLM trusts without re-deriving needs a test that pins its math.**

Tests for cooldown / dedup helpers should stub the DDB table — the
pattern is in `tests/test_db.py`. Tests for pure-function logic
should be plain unit tests with literal fixture dicts — the pattern
is in `tests/test_weather.py` and `tests/test_calibration.py`.

## Future work

| Task | Why |
|---|---|
| **Integration tests against `moto` or DDB local** | Closer to production fidelity for the DDB-touching code paths. Today's stub-table tests verify logic, not the boto3 wire protocol. |
| **TypeScript tests for `web/`** | The web app currently relies on `tsc --noEmit` for type checking. Behavioral tests via Playwright or Vitest would add real coverage. |
| **MCP tool integration tests** | End-to-end exercise of each tool via the MCP Inspector, comparing tool output schemas across releases. Catches breaking changes before Claude Desktop notices. |
| **Storybook / visual regression on the analytics page** | The hour×day-of-week heatmap is the most visually complex component. Visual regression would catch unintentional palette / layout changes. |

These are queued for post-portfolio-validation work; current
coverage is sufficient for a single-contributor project at this
scale where production smoke tests handle the integration layer.
