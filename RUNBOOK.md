# Magic Monitor — Runbook

Operational reference for Magic Monitor. Read this when:
- Picking the project up after a break
- Debugging a deployment failure
- Onboarding another engineer or AI agent
- Comparing this project's architecture against the earlier project's

`PROJECT.md` is the roadmap (what's done / what's next).
`README.md` is the user-facing setup guide.
This file is the **operational layer** — environment particulars,
hard-won lessons, and the runtime architecture as it actually exists.

## Quick reference

| | Value |
|---|---|
| Live URL | https://magicmonitor.megillini.dev |
| Default Amplify URL | https://main.d1ykat3qyev5c8.amplifyapp.com |
| AWS account | 601669029997 |
| AWS region | us-east-2 |
| AWS CLI profile | `watchtower` (SSO — refresh with `aws sso login --profile watchtower`) |
| GitHub repo | https://github.com/illinigirl/MagicMonitor (public as of 2026-05-11, MIT license) |
| CFN stack name | `DisneyStack` |
| Cognito user pool | `us-east-2_ORhu761AY` (pre-existing, imported here by ID) |
| Cognito hosted-UI | https://auth.megillini.dev (pre-existing, reused as-is) |
| MM Cognito app client | `7m45buvekqqjt8c9vfmtbrfld4` |
| Amplify app id | `d1ykat3qyev5c8` |
| DDB table | `DisneyData` |
| Poller fn name | `DisneyStack-PollerFunction3245213F-WGPWqKXc45P4` |
| Poller schedule | every 2 min, EventBridge rule `disney-poller-every-2min` |
| Pushover SSM | `/disney/pushover/{app_token,megan_user_key}` |

## Architecture as deployed (post-M2-B)

```
                    Cloudflare DNS
                          │
                          ▼
                    CloudFront (Amplify-managed, us-east-1 cert)
                          │
                          ▼
   ┌───────────────────  Amplify SSR Lambda  ──────────────────┐
   │                  (Compute-d1ykat3qyev5c8-...)             │
   │                  (us-east-2, Node.js 22)                  │
   │                                                           │
   │  Server Components (e.g. /parks/[park])                   │
   │     ├── reads DisneyData via @aws-sdk/lib-dynamodb        │
   │     │   (compute role auto-created by L2)                 │
   │     └── reads themeparks.wiki for park hours              │
   │                                                           │
   │  NextAuth handlers (/api/auth/*)                          │
   │     ├── Cognito provider (issuer = us-east-2_ORhu761AY)   │
   │     └── Google IdP behind Cognito (no Google Cloud setup) │
   └───────────────────────────────────────────────────────────┘
                          │
                          ▼
                     DynamoDB DataTable (DisneyData, us-east-2)
                          ▲
                          │
                ┌─────────┴─────────┐
                │  Poller Lambda    │
                │  (Python 3.12)    │
                │  every 2 min      │
                └───────────────────┘
```

**Single-tier read pattern** is deliberate (vs the earlier project's APIGW + FastAPI):
- Server Components scan DDB directly through the Amplify SSR compute role
- M3 writes will be Next.js Route Handlers in the same app (NOT a separate FastAPI Lambda)
- Trade-off: we lose blast-radius separation between read and write paths;
  the SSR compute role grows broader in M3. For a portfolio app at this
  scale, simplicity wins. See `web/src/lib/dynamodb.ts` for the read
  implementation and PROJECT.md "Architecture note" under M2-B.

## M2-B journey — what worked, what didn't, and the lessons

Shipped 2026-05-05. ~7 hours of debugging vs the ~3 hours estimated, almost
entirely because of the issues below. None of these are obvious from AWS
docs or CDK alpha-module signatures.

### Lesson 1: Amplify Hosting + new GitHub apps require manual GitHub App install

**Symptom:** every Amplify build for MM failed in <1 second with
`Unable to assume specified IAM Role`. the earlier project's identical-pattern
build succeeded the same day. Tried clearing roles, recreating roles,
matching trust policies exactly — none of it helped.

**Root cause:** AWS Amplify Hosting requires the `AWS Amplify` GitHub
App (`https://github.com/apps/aws-amplify-<region>`) to be installed on
the GitHub account before any new Amplify app's PAT-based connection
will validate. The error message is wildly misleading — it's the
generic "couldn't bootstrap the build container" and has nothing to do
with IAM. An earlier project was set up before this requirement (or was
installed at the time of its initial console-driven creation).

**Fix:**
1. Visit `https://github.com/apps/aws-amplify-us-east-2/installations/new`
2. Authorize the Amplify GitHub App for the repo
3. In the AWS Amplify console, click into the app, find "Update required" badge,
   click → "Reconnect Repository" → re-authorize via the GitHub App
4. After reconnect, builds work. The connection persists across `cdk
   deploy`s — this is a one-time per-app manual step that CDK can't do.

**For future agents:** if the Amplify build fails with the IAM-role
error and you've checked all the obvious things, **stop chasing IAM**.
Verify the GitHub App is installed AND the AWS console shows no
"Update required" banner on the app. CDK can create the app but
cannot complete the auth dance.

### Lesson 2: Amplify Hosting custom domains need us-east-1 certs

**Symptom:** first deploy of the Amplify app failed at the
`AWS::Amplify::Domain` step with
`Certificate settings are invalid. The custom certificate must exist
in the us-east-1 region.`

**Root cause:** Amplify Hosting fronts via CloudFront, which is
global / served from us-east-1 for cert lookup. The L2's
`addDomain({ customCertificate: cert })` requires that cert to be in
us-east-1, regardless of where Amplify itself runs.

**Fix:** Don't pass `customCertificate` at all. Let Amplify auto-issue
its own us-east-1 cert and emit a validation CNAME for Cloudflare.
That's what the current `disney-stack.ts` does (see comment at the
domain block). Trade-off: one extra DNS-validation CNAME at Cloudflare
on first deploy. Worth it vs maintaining a us-east-1 cert manually.

**Pre-issued us-east-2 cert is a sunk cost** — left it in ACM since
ACM certs are free. Can delete with:
```
aws acm delete-certificate \
  --certificate-arn arn:aws:acm:us-east-2:601669029997:certificate/86e2b187-f95c-4fc2-84be-77ee3b60ad34 \
  --region us-east-2 --profile watchtower
```

### Lesson 3: Turbopack mangles AWS SDK external module names

**Symptom:** Amplify build succeeds, deploy succeeds, home page renders,
but `/parks/[park]` returns bare `Internal Server Error` with no
visible logs (Amplify Hosting SSR Lambdas live in AWS-managed
infrastructure, no CloudWatch access from customer side).

**Diagnostic technique that finally worked:** wrote a temporary
`/api/debug/ddb` route handler that does a dynamic `import()` of the
AWS SDK inside a try/catch. That surfaced the actual error as JSON:
```
Failed to load external module @aws-sdk/client-dynamodb-2031539566c28ec5
Cannot find module '@aws-sdk/client-dynamodb-2031539566c28ec5'
```

**Root cause:** Next.js 16 + Turbopack + `serverExternalPackages`
listing the AWS SDK + pnpm's `.pnpm`-store layout. Turbopack treats
the SDK as external, emits a require for a hash-suffixed module name,
and pnpm's nested store doesn't expose it under that exact name.

**Fix:** drop the AWS SDK from `serverExternalPackages` so Turbopack
bundles it inline. ~600KB extra in the SSR chunk; meaningless at our
scale. Current `web/next.config.ts` is empty (no externals).

**For future agents:** if you see this error on any Amplify SSR
deployment using pnpm + Turbopack, this is the fix. The cost of
having the SDK external is zero (still bundles fine), the cost of
having it inline is a few hundred KB and zero runtime issues.

### Lesson 4: The L2 alpha auto-creates the compute role correctly; don't override

**Symptom:** When I provided a custom `computeRole` (named explicitly,
trust policy = `amplify.amazonaws.com`, identical to the earlier project's
auto-generated role), builds failed.

**Cause unclear** but consistent: the L2 alpha's auto-generated role
works; user-provided ones don't, even when functionally identical.
Possibly a CDK construct-tree path quirk that sets up some implicit
linkage we couldn't replicate.

**Fix:** don't pass `computeRole` to `new amplify.App(...)`. Let the
L2 create it. After the App is constructed, attach permissions via
`webApp.computeRole.addToPrincipalPolicy(...)` or
`dataTable.grantReadData(webApp.computeRole)`. Current
`disney-stack.ts` does this correctly.

### Lesson 5: Trust policy SourceArn conditions can break role assumption silently

**Symptom:** added `aws:SourceArn` condition to the compute role's
trust policy as a defense-in-depth measure (AWS recommends this for
service-principal trusts). Builds continued to fail.

**Cause:** Amplify's runtime assumption goes through a service-role
chain whose source ARN doesn't match the obvious branch ARN we
expected. The condition was too narrow.

**Fix:** keep the trust policy minimal — just `Service:
amplify.amazonaws.com` with no conditions. the earlier project's working role
has none, ours shouldn't either. Add SourceArn ONLY after careful
testing.

### Lesson 5 — round 2: trust-policy conditions can come back on deploy

**Symptom:** during M3 Phase 1 (2026-05-05), a `cdk deploy` that
modified the `AWS::Amplify::App` resource (added an env var + a
buildspec line) caused all subsequent Amplify builds to fail in <1s
with `Unable to assume specified IAM Role`. No "Update required"
banner in the console. GitHub App was installed and the connection
was healthy.

**Diagnosis:** the M2-B deploy used an older `@aws-cdk/aws-amplify-alpha`
that auto-generated the App's service role with `aws:SourceArn` +
`aws:SourceAccount` conditions on the trust policy (per AWS "best
practice"). That role was created and never re-templated until my M3
deploys — at which point Amplify started assuming the role through
its internal service-role chain, where the SourceArn condition no
longer matched. Builds failed silently.

An earlier project didn't have the issue because its role was created on an
even earlier alpha that emitted no conditions, and it hasn't been
re-templated since.

**Fix (manual, fast):**
```
aws iam update-assume-role-policy \
  --role-name DisneyStack-WebAppRole1AA0E641-GrEntXDsq4VT \
  --policy-document '{
    "Version": "2012-10-17",
    "Statement": [{
      "Effect": "Allow",
      "Principal": {"Service": "amplify.amazonaws.com"},
      "Action": "sts:AssumeRole"
    }]
  }' \
  --profile watchtower
```
Then re-trigger an Amplify build. Should succeed.

**Fix (permanent, in CDK):** `disney-stack.ts` now reaches into
`webApp.node.tryFindChild("Role")` and overrides the role's
`AssumeRolePolicyDocument` to the no-conditions form. The current
alpha generates the right thing already, so the override is a
defensive no-op today; if a future alpha upgrade re-introduces the
conditions, the next CDK deploy that touches the role will reset it.

**Diagnostic shortcut:** when an Amplify build fails with the IAM
error and no console banner is shown, inspect the failing role's
trust policy:
```
aws iam get-role --role-name DisneyStack-WebAppRole1AA0E641-... \
  --profile watchtower --query 'Role.AssumeRolePolicyDocument'
```
The working form is a bare `amplify.amazonaws.com` service principal
with no `Conditions` block. If MM's role has a `Conditions` block,
that's the cause.

## Hand-maintained data files

Two JSON files in `mcp/data/` carry data Disney doesn't expose via
any public API. Updated manually; the MCP tools that consume them
surface a freshness signal so callers know how stale the snapshot is.

### `mcp/data/mll_tiers.json` — Multi-Pass tier rosters
- Updates **roughly quarterly**. Disney revises tier assignments
  when a major attraction opens, closes, or has its demand shift.
- Source: My Disney Experience app's booking screen or
  disneyworld.disney.go.com/genie/lightning-lane/.
- ~5 min of work per revision: edit the tier_1 / tier_2 lists per
  park, bump `updated_at`.
- Read by the `get_mll_tiers(park)` MCP tool. Planner docstring
  tells Claude to defer to the user's app if a specific ride's
  tier doesn't match the snapshot.

### `mcp/data/party_calendar.json` — After-hours party dates
- Updates **twice a year per park**: Disney announces MNSSHP dates
  in Feb-Mar, MVMCP in Apr-May, Jollywood Nights in May-Jun.
- Source: `https://disneyworld.disney.go.com/events-tours/` — look
  for the specific event page.
- Procedure: replace the `dates` array, set `dates_status` to
  `verified_from_disney_calendar`, update `dates_caveat` with the
  verification date, bump top-level `updated_at`.
- Read by the `get_party_calendar(date?, days_ahead=14)` MCP tool.
- **Current verification status** (as of 2026-05-11):
  - MNSSHP 2026 → verified
  - MVMCP 2026 → estimated (Disney hasn't announced yet at time of writing)
  - Jollywood Nights 2026 → pending Disney announcement (empty dates array)

## Plan-aware alert path (deployed 2026-05-11)

Beyond the favoriter-based DOWN/BACK UP/STILL DOWN/LOW WAIT alerts
that have been running since M1/M3, the poller now also fires
**plan-disruption alerts** to users who have the affected ride in
TODAY's active plan, regardless of whether they favorited it.

How it works:
- At the top of each poller invocation, `db.build_active_plan_ride_index()`
  scans active plans for the current park-day (`planned_for_date =
  today AND outcome_recorded = false`). Returns a
  `{ride_identifier: [(user_id, plan_id), ...]}` index keyed by
  ride_id (preferred) and ride_name (fallback).
- The DOWN and BACK UP transition blocks in `index.py` use this
  index to fire `notifier.alert_plan_disruption(...)` for users
  in the affected plan set, deduped against the favoriter set
  (one notification per user per event).
- Cooldowns (COOLDOWN#DOWN + COOLDOWN#BACK_UP, 15 min each) gate
  both fanout paths together — a flapping ride doesn't spam plan
  watchers any more than it spams favoriters.

Scale note: at single-digit users, the scan is ~$0.09/day in DDB
RCU. Add a GSI on `(planned_for_date, outcome_recorded)` if user
count grows past ~100 to avoid scanning the full table on every
poll.

## Plan-weather-shift alert path (deployed 2026-05-12)

Second axis of the plan-aware alert story. Sibling to the per-ride
DOWN/UP plan-disruption alerts above, but park-wide: when Open-Meteo's
next-6-hour forecast newly contains a thunderstorm code (95/96/99)
that wasn't in the previous snapshot, every user with an active plan
today gets a Pushover. Storm = lightning hold = Disney pauses outdoor
rides.

How it works:
- The same `db.build_active_plan_ride_index()` scan that feeds the
  per-ride fanout also yields a per-plan summary
  (`active_plans: [{user_id, plan_id, park_key}, ...]`). Single scan,
  two views — no extra DDB cost.
- If `active_plans` is non-empty, `weather.fetch_forecast()` calls
  Open-Meteo (no API key, ~300ms). When the list is empty, the call
  is skipped entirely — off-season days pay nothing.
- `weather.detect_storm_shift(prior, current)` compares prior snapshot
  to current forecast. Fires only when the prior had no storm codes
  in next_6h AND the current does. None prior (first poll after
  deploy / 2-day TTL expiry) is treated as "no prior, storm is new"
  — a single spurious post-deploy alert is contained by the per-plan
  cooldown.
- New snapshot persisted to `WEATHER#WDW/SNAPSHOT` row (2-day TTL)
  for next poll's comparison.
- Per-(user, plan) cooldown: `USER#<id>/COOLDOWN#WEATHER#<plan_id>`
  with `WEATHER_SHIFT_COOLDOWN_SECS` (default 60 min) TTL. A user
  with two active plans today gets one alert (dedup by user_id in
  the handler loop), but a distinct second storm window later in
  the day can still re-alert after the cooldown expires.

Trigger is intentionally narrow (storm only, not precip-jump). FL
afternoon rain shifts daily; storm codes track an actual Disney
operational event. Broaden by lowering the threshold in
`weather._STORM_CODES` or adding precip-jump logic to
`detect_storm_shift` if real plans slip through.

Inspect the latest snapshot:
```
aws dynamodb get-item --profile watchtower --region us-east-2 \
  --table-name DisneyData \
  --key '{"PK":{"S":"WEATHER#WDW"},"SK":{"S":"SNAPSHOT"}}'
```

## Operational tasks

### Refresh AWS SSO (sessions last 8-12 hours)

```
aws sso login --profile watchtower
```

**If the browser never opens, use `--no-browser`** (seen 2026-10-10):

```
aws sso login --profile watchtower --no-browser
```

It prints a URL instead of launching anything; open that URL, approve,
and the waiting command finishes on its own. Keep the shell alive while
you do — the flow redirects back to a `127.0.0.1:<port>` listener that
the command itself is holding open.

The failure signature is silence: no browser, no error, and nothing new
written to `~/.aws/sso/cache/`, so `aws sts get-caller-identity` keeps
reporting "Token has expired and refresh failed". Check the cache
timestamps to tell "login didn't happen" apart from "login happened and
something else is wrong":

```
ls -lt ~/.aws/sso/cache/*.json
```

(The entry with a months-away `expiresAt` is the long-lived client
registration, not an access token — don't read it as a valid session.)

Root cause unconfirmed. Ruled out on 2026-10-10: the AWS CLI itself
(2.32.11, installed Dec 2025 — unchanged since well before SSO last
worked on 2026-08-27), a set `BROWSER` env var (unset), and the
LaunchServices `https` handler (intact, pointing at Chrome). The open
lead is that macOS software updates ran 2026-10-06, between the last
working login and the failure: `aws sso login` launches the browser by
asking macOS to launch another app, and an OS update is a known trigger
for those automation/TCC grants being reset — after which the launch
fails silently. If it recurs, check System Settings → Privacy &
Security → Automation for the terminal app before spending time
elsewhere. `--no-browser` sidesteps the launch entirely either way.

### Tail the poller

```
aws logs tail /aws/lambda/DisneyStack-PollerFunction3245213F-WGPWqKXc45P4 \
  --profile watchtower --region us-east-2 --follow
```

### Trigger a manual poll

```
aws lambda invoke --profile watchtower --region us-east-2 \
  --function-name DisneyStack-PollerFunction3245213F-WGPWqKXc45P4 \
  --cli-binary-format raw-in-base64-out --payload '{}' \
  /tmp/disney-poll.json && cat /tmp/disney-poll.json
```

### Trigger an Amplify build manually

```
aws amplify start-job --app-id d1ykat3qyev5c8 --branch-name main \
  --job-type RELEASE --region us-east-2 --profile watchtower
```

### Check latest build status

```
aws amplify list-jobs --app-id d1ykat3qyev5c8 --branch-name main \
  --region us-east-2 --profile watchtower --max-items 3 \
  --query 'jobSummaries[].{Job:jobId,Status:status,Started:startTime}' \
  --output table
```

### Read a failed Amplify build log

```
JOB=<jobId>
LOG_URL=$(aws amplify get-job --app-id d1ykat3qyev5c8 --branch-name main \
  --job-id $JOB --region us-east-2 --profile watchtower \
  --query 'job.steps[?stepName==`BUILD`].logUrl' --output text)
curl -s "$LOG_URL" | head -50
```

### Deploy CDK changes

```
cd infra
aws sso login --profile watchtower   # if expired
npx cdk diff --profile watchtower
npx cdk deploy --profile watchtower --require-approval never
```

CDK with `--require-approval never` is fine because we always run
`cdk diff` first. Don't skip the diff.

**If any `npx cdk` command dies before CDK even starts** with
`Cannot find module '.../cmux-claude-node-options/restore-node-options.cjs'`
(seen 2026-10-10), the shell's `NODE_OPTIONS` is preloading a temp file
that no longer exists — `/var/folders/.../T/` gets cleared on reboot or
by temp cleanup while the env var still points at it. It's a tooling
artifact, nothing to do with the stack. Run the command with the var
dropped for that invocation:

```
env -u NODE_OPTIONS npx cdk diff DisneyMcpStack
```

Don't permanently unset it — the `--max-old-space-size=4096` it also
carries is worth keeping for large synths.

### Smoke-test the live URL

```
for path in / /parks/magic_kingdom /parks/epcot /parks/hollywood_studios \
            /parks/animal_kingdom /api/auth/providers; do
  curl -s -o /dev/null -w "  $path → %{http_code}\n" \
    -L https://magicmonitor.megillini.dev$path
done
```

All six should return 200.

### Read the Cognito-managed app-client secret (for local dev)

```
aws cognito-idp describe-user-pool-client \
  --user-pool-id us-east-2_ORhu761AY \
  --client-id 7m45buvekqqjt8c9vfmtbrfld4 \
  --region us-east-2 --profile watchtower \
  --query 'UserPoolClient.ClientSecret' --output text
```

Paste the result into `web/.env.local` as `COGNITO_CLIENT_SECRET`.
See `web/.env.local.example` for the full local-dev env shape.

### Set up a new phone (widgets + Pushover)

First written 2026-11-12, after a phone replacement. Nothing about the
widgets is device-bound, so this is all client-side setup — no deploy,
no DDB write, no code change.

The two home-screen widgets are Scriptable scripts in `tools/widget/`
that read JSON feeds authenticated by a per-user **capability token**
living on the DDB `PROFILE` row (`USER#<sub>` / `SK=PROFILE`), not on
the phone (see the `dynamodb-writes.ts` section comments for the
tradeoff). The feed URLs therefore survive a phone swap unchanged —
they only have to be pasted back in.

1. **Install Scriptable, but check iCloud Drive sync first.** If the
   scripts reappear on their own, `FEED_URL` is already filled in and
   only step 4 is left.
2. **Otherwise re-create both scripts** from the repo — each file's
   header comment is its own setup doc, including the widget sizes and
   the park-pin behavior:

   | Repo file | Script name |
   |---|---|
   | `tools/widget/scriptable-waits.js` | MM Waits |
   | `tools/widget/scriptable-plan.js` | MM Plan |

3. **Re-copy the feed URLs**, signed in to the site on the phone, and
   paste each over `PASTE_YOUR_FEED_URL_HERE`:

   | Page | Disclosure to expand | Goes in | Token attribute |
   |---|---|---|---|
   | `/waits` | Phone widget setup | MM Waits | `widget_secret` |
   | `/trips` | Phone widget setup - today's plan | MM Plan | `plan_widget_secret` |

   Two separate tokens on purpose: the waits token is mintable by any
   signed-in user (their own favorites), while the plan feed returns
   SHARED family data and its token is only ever minted on `/trips`,
   behind the family email allowlist. A waits token can't read the plan.

4. **Add the widgets:** long-press home screen -> Scriptable widget ->
   pick the script. Optionally pin a park on a waits widget via Edit
   Widget -> Parameter (`epcot`, `MK`, `animal` - matching is
   forgiving), or tap the script inside Scriptable for a picker that
   copies the code for you. Leave the Parameter blank and the widget
   auto-follows today's active plan.

5. **Pushover** (the alert path, independent of the widgets): install
   it and sign in to the same account. The new phone registers as a
   device, and the user key stored on the MM profile row is
   account-level, so nothing in Magic Monitor changes. Delete the old
   device in the Pushover dashboard so alerts stop fanning out to it.
   The license is per-platform on the account, not per device.

**If the old phone was not wiped** (sold, traded in, lost), the feed
URLs were sitting in plaintext in Scriptable on it. Rotate both — the
documented revocation path is to delete the attributes and let the
pages mint fresh ones on the next visit:

```
aws dynamodb update-item --profile watchtower --region us-east-2 \
  --table-name DisneyData \
  --key '{"PK":{"S":"USER#<sub>"},"SK":{"S":"PROFILE"}}' \
  --update-expression "REMOVE widget_secret, plan_widget_secret"
```

Then redo step 3 — the URLs will have changed, and any widget still
holding an old one gets a uniform 401.

## Known gap: the poller's baselines only refresh on deploy

**Not low priority — it silently degrades short-wait alerts.** Found
2026-10-10.

`infra/lambda/poller/baselines.json` holds the per-ride low-wait
thresholds. The poller reads it from the BUNDLED ASSET at container
init (`index.py:73`, `Path(__file__).parent / "baselines.json"`), so
the thresholds the Lambda uses are frozen at whatever shipped with the
last `cdk deploy`.

The nightly `aggregate.yml` job regenerates the file, uploads it to S3
for the MCP analytics tools, and commits it to git — but it never
deploys. Nothing closes the loop, so git and S3 stay current while the
running poller drifts.

Measured on 2026-10-10: the deployed poller was using thresholds
generated **2026-08-27** while git had **2026-10-09**. Six weeks stale,
with no error, no alarm, and nothing in `cdk diff` that reads as a
problem (it shows only an opaque asset-hash change).

How to check what's actually running — the init line prints on cold
start:

```
aws logs filter-log-events \
  --log-group-name /aws/lambda/<poller fn> --region us-east-2 \
  --start-time $(( ($(date -u +%s) - 3600) * 1000 )) \
  --filter-pattern '"low-wait thresholds"' \
  --query 'events[].message' --output text
# [poller] loaded low-wait thresholds for 33 rides (generated <date>)
```

Compare that date against
`python3 -c "import json;print(json.load(open('infra/lambda/poller/baselines.json'))['generated_at'])"`.
A `cdk deploy DisneyStack` is the current manual fix.

Options, none chosen yet (deliberately deferred 2026-10-10):

1. **Poller reads baselines from S3 at init**, bundled file as
   fallback. The nightly job already uploads them, so thresholds would
   refresh without a deploy. Needs its own design pass — adds an S3
   read to the init path and a failure mode when S3 is unavailable.
2. **Add `cdk deploy` to `aggregate.yml`** after the commit step.
   Simplest, but it means a scheduled job deploys infrastructure
   nightly — much bigger blast radius than uploading a file.
3. **Alarm on staleness** — compare the init line's `generated_at`
   against now and alert past a threshold. Doesn't fix it, but
   converts a silent drift into a visible one.

This is the same shape as the silent-data-growth class in CLAUDE.md:
code whose correctness depends on an artifact that updates somewhere
other than where it's read. Worth asking of any bundled data file:
*what refreshes this in production, and what tells us when it stops?*

## Known follow-ups (low priority)

These don't block anything; clean up when convenient.

1. **`infra/lib/disney-stack.ts`** — the `addToPrincipalPolicy` block
   adding logs perms to the SSR compute role has a misleading comment
   that says "without these, builds fail with 'Unable to assume
   specified IAM Role'." That's wrong; the actual cause was the GitHub
   connection state (Lesson 1). Either delete the block (Amplify
   auto-attaches what it needs) or update the comment to "matches
   the earlier project's auto-generated logs grant; harmless either way."

2. **`web/src/lib/dynamodb.ts`** — the `DISNEY_REGION` env-var
   fallback was added on the (incorrect) theory that the SSR runtime
   was Lambda@Edge in us-east-1. Confirmed the SSR is in us-east-2 and
   `AWS_REGION` is set correctly. The fallback is defensive but dead.

3. **us-east-2 ACM cert** — orphan cert issued during the false start.
   Free to keep, easy to delete (see Lesson 2).

4. **an earlier project** — check the AWS Amplify console for an "Update
   required" badge. If present, run the same Reconnect Repository flow
   we did for MM. Better to do it on your schedule than have a build
   silently break before a demo.

5. **/me single-form trap (M3 Phase 2 polish).** The settings page
   has profile + Pushover key + park toggles all under one Save
   button. Clicking "Pick favorites →" before saving silently loses
   typed input. Fixes (pick one):
   - Per-section auto-save (debounced) so navigating away preserves
     state.
   - Per-section save buttons (profile, parks separately).
   - Unsaved-changes warning before navigating away from `/me`.
   First user to hit this was Megan during M3 Phase 2 sub-migration.

6. **Per-park favorite count on /me (M3 Phase 2 polish).** The park
   toggle row shows "Pick favorites →" but no indication of how many
   favorites the user already has in that park. Add a small count
   inline, e.g. "Pick favorites (10) →". Cheap: the data is already
   fetched server-side via `getUserFavoriteRides` (would need to
   call once per park, or add a multi-park variant).

7. **Legacy `USER#megan` row.** From the M1 manual seed step in
   README.md. Has PROFILE + park subs + a real Pushover user key.
   Still gets alerts under the old fanout (post-Phase-2 poller
   change: only if it has FAV_RIDE rows, which it doesn't). Safe
   to delete with `aws dynamodb delete-item` for `USER#megan/PROFILE`
   plus the four `PARK#*/USER#megan` rows. Left intact for now in
   case you want it as a "system test user" for diagnostics.

8. **Cognito hosted-UI logout doesn't drop Google's session.** The
   SignOutButton calls Cognito `/logout` which clears Cognito's
   own cookie, but Google's session at accounts.google.com persists
   independently. Result: re-clicking "Sign in" silently
   re-authenticates without showing the Google account picker.
   Confusing for shared-browser test scenarios. Could be addressed
   by: (a) setting `prompt=consent` instead of `prompt=select_account`
   to force re-consent each time, or (b) showing the user a "to fully
   sign out, also sign out of Google at accounts.google.com" hint.

9. **"Live status →" link copy on landing-page park cards (M4
   polish).** Was unambiguous when it was the only action on a card;
   now that "Today's shows →" sits right below it (added in M4 Phase
   1), "Live status" reads ambiguously alongside "shows" — status of
   what? Change to "Live ride status →" so the two siblings parallel
   cleanly. The landing-page hero kicker ("Live status / Pick a
   park.") is similarly imprecise but small — judgment call whether
   to touch that copy too. See `web/src/components/park-card.tsx`
   and `web/src/app/page.tsx`.

## What's next — M3 implementation plan

PROJECT.md describes M3 in narrative form. Implementation order:

### Phase 1: profile + park toggles (~half a day)

The smallest end-to-end slice that exercises auth + writes.

- `web/src/app/me/page.tsx` — gated by `auth()`, redirects to
  `/api/auth/signin/cognito` if no session
- Form fields: display name, Pushover user key
- Route handler `web/src/app/api/me/profile/route.ts` — POST writes
  `USER#<sub>/PROFILE` row with `name`, `pushover_user_key`,
  `updated_at`
- Park toggle UI: 4 checkboxes (Magic Kingdom, EPCOT, Hollywood
  Studios, Animal Kingdom). Each writes/deletes a
  `PARK#<key>/USER#<sub>` row on change.
- `disney-stack.ts`: broaden compute role grant from `grantReadData`
  to include scoped `UpdateItem`/`PutItem`/`DeleteItem`. Decision
  point — see "Decision to flag" below.

After this phase you can sign in, paste a Pushover key, toggle a
park, and the next 2-min poll will fire alerts to the right user
when a ride goes down.

### Phase 2: favorite-rides grid (~2-3 days)

The personalization that makes Pushover signal-to-noise sane.

- New page `/me/rides/[park]` with checkbox grid of all rides in
  that park
- Each checkbox toggles `USER#<sub>/FAV_RIDE#<ride_id>` row
- **Update poller logic** (`infra/lambda/poller/`): when a ride
  changes status, look up which users have favorited THAT ride AND
  have THAT park subscribed, fan out only to that intersection.
  Currently the poller fans out per-park. This is per-favorite ∩
  per-park-subscription.
- Probably needs a GSI on `FAV_RIDE#<ride_id>` to find favoriters
  efficiently. Or scan with filter — at this scale fine.

### Phase 3: new-user gating (~half a day)

Without this, fresh sign-ups silently get no alerts and don't know why.

- On first login (no `USER#<sub>/PROFILE` row), redirect to
  onboarding flow
- Onboarding: "Welcome → here are the parks → pick which rides
  matter to you" → save → land on dashboard
- Default zero rides = zero alerts (no surprise pings)

### Decision to flag for Phase 1

How strictly do you scope the SSR compute role's writes?

**Option A** (simpler): `UpdateItem` on the entire `DisneyData`
table; trust the route-handler code to enforce
`PK = USER#<auth().sub>`. Easier, faster to ship.

**Option B** (defense-in-depth): `dynamodb:LeadingKeys` IAM condition
to enforce per-user partition isolation at the IAM layer. Two layers
of protection. ~2 hours more CDK code.

For a single-family app at this scale, A is fine. B is the
defense-in-depth posture if the threat model expands. Personal use
only? A. Inviting non-trusted users? B.
