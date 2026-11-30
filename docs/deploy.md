# Deploying Tillset to Fly.io

Tillset runs at **https://tillset.com** (web) and **https://api.tillset.com** (API) on Fly.io,
with Fly Managed Postgres, Stripe in test mode, Resend for email and Cloudflare for DNS.

Everything that needs the owner's Fly login, a payment method or a dashboard is a command
below for the owner to run. Everything else is in the repos:

| File | What it holds |
|---|---|
| `fly.toml` | `tillset-api`: process groups, env, health check, metrics, machine sizes |
| `Dockerfile`, `.dockerignore` | the API image (uv, Python 3.13 slim, non-root) |
| `deploy/entrypoint.sh` | runs from `/app` with the venv on `PATH`, normalises `DATABASE_URL`'s scheme, then runs the command (also the wrapper for `fly ssh console -C`) |
| `deploy/release.sh` | the `release_command`: `alembic upgrade head` with lock and statement timeouts |
| `deploy/serve.py` | uvicorn on one IPv4 + IPv6 socket (the `app` process) |
| `deploy/bootstrap.sh` | one-time, re-runnable setup: apps, database, secrets, IPs, certificates |
| `.github/workflows/deploy.yml` | deploy on push to main once CI passes, then smoke-check |
| `scripts/healthcheck.py` | the smoke check (standard library only) |
| `deploy/tests/` | tests for all of the above and `fly.toml`'s invariants: `uv run pytest deploy/tests` |
| storefront-fe: `fly.toml`, `Dockerfile`, `.github/workflows/deploy.yml` | `tillset-web` |

## Architecture

```
                         Cloudflare DNS (DNS only, no proxy)
         tillset.com / www.tillset.com            api.tillset.com
                    |                                   |
                    v                                   v
        +-----------------------------------------------------------+
        |  Fly edge (TLS, Let's Encrypt certs, sets Fly-Client-IP)  |
        +-----------------------------------------------------------+
                    |                                   |
                    v                                   |
   tillset-web  (1 machine, iad)                        |   Stripe webhooks,
   Next.js standalone :3000                             |   admin MCP client,
   pages + /api/* rewrite ---------+                    |   curl
                                   | 6PN (private, IPv6, WireGuard)
                                   | http://app.process.tillset-api.internal:8080
                                   v                    v
   tillset-api  (one image, two process groups, iad)
     app     1 machine  uvicorn app.main:app  :8080 public   :9091 metrics (private)
     worker  1 machine  python -m app.jobs.worker            :9091 metrics (private)
     release_command    deploy/release.sh: alembic upgrade head (temporary machine, once per deploy)
                                   |
                                   v
   tillset-db  Fly Managed Postgres 17, Developer plan (iad), direct URL, 20 connections

   Outbound from the API: Stripe (test mode), Resend (email), GitHub (OAuth).
   Fly's managed Prometheus scrapes :9091/metrics on both API groups over 6PN.
```

Why it is shaped like this:

- **The browser only talks to tillset.com.** The web app proxies `/api/*` to the API, so the
  session cookie is same-origin and there's no CORS (storefront-fe README).
  `api.tillset.com` exists for callers that aren't the browser: Stripe's webhooks, the admin
  MCP client, and you with curl.
- **`API_URL` on the API is `https://tillset.com`, not `https://api.tillset.com`.** It is used
  for one thing, the GitHub OAuth callback URL (`app/services/oauth.py`). Cookies are
  host-only, so the callback has to land on the host whose cookies the browser holds:
  tillset.com (through the proxy). A callback on api.tillset.com would not see the OAuth state
  cookie, and the session cookie it set would never reach tillset.com.
- **Web to API over 6PN, not Flycast.** The request goes straight to the API machine without a
  second pass through Fly's proxy, so the `Fly-Client-IP` header the edge set for the visitor
  arrives unchanged and the API's per-IP rate limits (`TRUST_PROXY=true`) see real clients.
  (Checked locally: Next's rewrite proxy forwards `Fly-Client-IP` as it came in and adds no
  `X-Forwarded-For`.) The name `app.process.tillset-api.internal` resolves only to the `app`
  process group; plain `tillset-api.internal` would include the worker, which serves nothing
  on 8080. The web app needs the URL twice: baked into the build for the `/api/*` rewrite
  (`next.config.ts` runs at build time), and in the running server's environment for Server
  Components and Server Functions, which call the API directly (`src/lib/server-api.ts`).
  storefront-fe's `fly.toml` passes it once as a build arg and its Dockerfile carries it into
  the runtime image. It must be a hostname: Next's route parser rejects an IPv6 literal like
  `http://[fdaa::3]:8080`.
- **The API listens on IPv4 and IPv6.** Fly's proxy reaches a machine over IPv4; 6PN is IPv6.
  `uvicorn --host ::` would be IPv6 only (asyncio sets `IPV6_V6ONLY`), so `deploy/serve.py`
  binds one dual-stack socket and hands it to uvicorn.
- **Region iad.** Managed Postgres runs there, it is one of Fly's two cheapest regions, and
  the services every request ends at (Stripe, Resend) are on the US east coast. Web, API and
  database share the region, so the hops that repeat per request are local.
- **One uvicorn process per machine.** Each process starts the Prometheus listener on :9091,
  and the rate limiter is in process memory. Sync endpoints run on uvicorn's thread pool, so
  one process still serves concurrent requests. Scale out with machines, within the
  connection budget.

### Connection budget (Developer plan: 20 connections)

SQLAlchemy's pool is per process: `DB_POOL_SIZE=4` kept open, `DB_MAX_OVERFLOW=2` more under
load, so at most 6 per process.

| Who | Processes | Max connections |
|---|---|---|
| `app` machine | 1 | 4 + 2 = 6 |
| `worker` machine | 1 | 4 + 2 = 6 |
| **steady state** | | **12** |
| `release_command` (alembic, `NullPool`) | 1, before machines are replaced | 1 |
| `fly ssh console` scripts (seed, create_admin) | 1 while it runs | up to 6 |
| headroom for `fly mpg connect`, MPG's own monitoring | | 2+ |

Worst realistic case: 12 + 6 (a seed run) + 1 (psql) = 19. That only holds with **one
machine per group**, which is why every deploy passes `--ha=false` (Fly's default first
deploy creates two machines for a group with a service, which would put the app at 12 on its
own). Before adding a machine, either lower the pool (each extra app machine costs 6) or move
to the Basic plan, which adds PgBouncer. The `bluegreen` strategy would briefly run two app
machines (18 in all) for zero-downtime deploys; it stays `rolling` for now, which means a few
seconds of 502s on `/api` while the single app machine restarts.

## Costs

Fly prices for iad (https://fly.io/docs/about/pricing/), per month, checked 2026-11-29:

| Item | Size | Monthly |
|---|---|---|
| `tillset-api` app machine | shared-cpu-1x, 512 MB | $3.69 |
| `tillset-api` worker machine | shared-cpu-1x, 512 MB | $3.69 |
| `tillset-web` machine | shared-cpu-1x, 512 MB | $3.69 |
| Managed Postgres, Developer plan | shared-1x, 256 MB, 1 GB storage (max 5 GB), backups | $4.00 |
| IPs | shared IPv4 + dedicated IPv6 per app | free |
| Certificates | 3 hostnames (first 10 free) | free |
| Release-command machine | seconds per deploy | ~$0 |
| Outbound bandwidth | $0.02/GB in North America | ~$0 at demo traffic |
| **Total** | | **≈ $15/month** |

Outside Fly: Resend free tier (3,000 emails a month, 100 a day), Stripe test mode, Cloudflare
DNS and GitHub Actions on public repos are all free. The domain is the only other cost.

A dedicated IPv4 ($2/month) isn't needed: Fly routes a shared IPv4 by TLS SNI name.

## First deploy (owner)

**Merge order.** storefront-fe's frontend foundation branch (which sets `output: "standalone"`
in `next.config.ts`) merges before its deploy branch; the web image can't build without it.

Prerequisites: a Fly.io account with a payment method, `flyctl` (`brew install flyctl`), `gh`
logged in (optional, for the deploy tokens), the tillset.com zone on Cloudflare, a Stripe
account in **test mode**, a Resend account.

The web image needs `output: "standalone"` in storefront-fe's `next.config.ts` (the frontend
foundation work adds it). Without it the web build stops with an error saying so.

**1. Create the things whose secrets bootstrap asks for** (each takes a minute in a browser):

- *Stripe webhook endpoint* (test mode): Developers → Webhooks → Add endpoint, URL
  `https://api.tillset.com/api/v1/webhooks/stripe`, the events listed under "Stripe webhook"
  below. Reveal the signing secret (`whsec_...`). The endpoint doesn't need to be live yet
  (nothing is sent to it until a test payment happens). Webhooks go to api.tillset.com, not tillset.com/api, so
  payment events never depend on the web app being up.
- *GitHub OAuth app*: GitHub → Settings → Developer settings → OAuth Apps → New. Homepage
  `https://tillset.com`, callback `https://tillset.com/api/v1/auth/oauth/github/callback`.
  Generate a client secret.
- *Resend API key*: Resend → API Keys → Create, "Sending access", domain tillset.com once added.
- *Stripe API keys*: Developers → API keys: the secret key (`sk_test_...`) and publishable key
  (`pk_test_...`). A restricted key (`rk_test_...`) also works.

**2. Validate both configs, then run the bootstrap** from the storefront-api root.
`fly config validate` checks against the Fly platform and needs a login, so it couldn't be run
when these files were written (they were checked against SchemaStore's schema, which wrongly
rejects `release_command_timeout`, a documented `[deploy]` key). The deploy workflows run it
on every deploy too.

```sh
fly auth login
fly config validate --strict                                   # storefront-api/fly.toml
fly config validate --strict -c ../storefront-fe/fly.toml      # storefront-fe/fly.toml
deploy/bootstrap.sh            # FLY_ORG=<org-slug> deploy/bootstrap.sh for a non-personal org
```

(If validate says the app doesn't exist yet, run it again after bootstrap's step 1.)

It creates `tillset-api`, `tillset-web` and the `tillset-db` cluster, attaches the cluster
(`DATABASE_URL`), asks for each secret without echoing it, generates `ADMIN_MCP_TOKEN`
(copy saved at `~/.config/tillset/admin_mcp_token`, mode 600, for your MCP client), allocates
IPs, adds the three certificates, offers to store a per-app deploy token as `FLY_API_TOKEN` in
each GitHub repo, and prints the DNS records. Secrets are *staged*: the first deploy applies
them. Re-run it any time; it skips what exists.

**3. Add the DNS records in Cloudflare** exactly as printed. Every one is **DNS only** (grey
cloud) except `www`:

| Type | Name | Content | Proxy |
|---|---|---|---|
| A | `tillset.com` | tillset-web's shared IPv4 | DNS only |
| AAAA | `tillset.com` | tillset-web's IPv6 | DNS only |
| CNAME | `www` | `tillset-web.fly.dev` | **Proxied**, plus the redirect rule below |
| CNAME | `api` | `tillset-api.fly.dev` | DNS only |
| CNAME | `_acme-challenge`, `_acme-challenge.www`, `_acme-challenge.api` | the targets `fly certs setup` printed | DNS only |

**Redirect www to the apex** (Cloudflare → Rules → Redirect Rules → Create rule; the "Redirect
from WWW to root" template does exactly this): when hostname equals `www.tillset.com`, dynamic
redirect to `concat("https://tillset.com", http.request.uri.path)`, status **308**, preserve
query string. Why: cookies are host-only and `APP_URL`/`API_URL` name the apex. On www, "Sign
in with GitHub" sets the OAuth state cookie on www while GitHub calls back to tillset.com, which
answers `oauth_state_invalid`; and the guest cart (`sf_cart`) and visitor id (`sf_vid`) are
lost as soon as a redirect lands the visitor on the apex. Redirect rules only run on proxied
records, hence the one orange cloud; those requests never reach Fly, so the reasons below
don't apply to it. Fly still holds a www certificate (validated through its `_acme-challenge`
record), so if the web app ever redirects www itself (open question for storefront-fe's
`src/proxy.ts`), www can go back to DNS only without a certificate gap.

Why the rest are not proxied: Fly terminates TLS with its own Let's Encrypt certificates and needs the
real client. Behind Cloudflare's proxy, `Fly-Client-IP` would be a Cloudflare edge address, so
the per-IP rate limits would throttle everyone behind one edge together; certificate
validation can fail behind the proxy; and each request would be TLS-terminated twice for no
gain, since Fly already serves from an edge near the visitor.

**4. Deploy the API** (storefront-api root):

```sh
fly deploy --remote-only --ha=false
```

The remote builder builds the image; the `release_command` runs `alembic upgrade head` in a
temporary machine; then one `app` and one `worker` machine start. Check:

```sh
fly status -a tillset-api                     # app 1 started (1/1 checks passing), worker 1 started
curl -s https://tillset-api.fly.dev/readyz    # {"status":"ready"}, works before DNS is in
fly logs -a tillset-api                       # JSON logs
```

**5. Deploy the web app** (storefront-fe root): `fly deploy --remote-only --ha=false`, then
`curl -sI https://tillset-web.fly.dev/`.

**6. Certificates**, once DNS has propagated (minutes on Cloudflare):

```sh
fly certs check tillset.com -a tillset-web
fly certs check www.tillset.com -a tillset-web
fly certs check api.tillset.com -a tillset-api
```

**7. Post-deploy setup**: the next section.

**8. Smoke check** from your laptop: `python3 scripts/healthcheck.py` (defaults to the
production URLs). Then buy something with card `4242 4242 4242 4242` and confirm: the order
page shows paid, Stripe → Webhooks shows 200 deliveries, Resend → Emails shows the receipt.

**9. Turn on continuous deployment.** If bootstrap didn't set `FLY_API_TOKEN` in each repo:
`fly tokens create deploy -a tillset-api -x 8760h | gh secret set FLY_API_TOKEN -R sebbers/storefront-api`
(and the same with `tillset-web` / `storefront-fe`). From then on every push to main that
passes CI deploys and smoke-checks itself.

In each repo, also: Settings → Environments → `production` → Deployment branches and tags →
"Selected branches and tags" → add `main`. The workflows already refuse a manual run on any
other branch; this rule makes GitHub refuse it too, so `FLY_API_TOKEN` (an environment-scoped
secret, if you move it there) is never handed to a job from a feature branch.

Optional, once the storefront has a page rendered server-side from API data: set repository
variables `SMOKE_SSR_PATH` (for example `/products`) and `SMOKE_SSR_EXPECT` (text that page
contains only when the data arrived, for example `data-testid="product-card"`) in both repos.
The smoke check then also proves the web server's *runtime* `API_URL` works, which the `/api`
rewrite check can't (see storefront-fe `docs/deploy.md`). Until then that path is untested
after a deploy: check one catalog page by eye.

## Post-deploy setup

**Demo data.** The seed scripts refuse `ENV=prod` without `--force`. Run them on the app
machine; each is idempotent. Always run one-off commands through `/app/deploy/entrypoint.sh`:
`fly ssh console` sessions don't start in the image's working directory and may not get its
`ENV`, and the project isn't an installed package, so a bare `python -m scripts.seed` fails
with `No module named scripts` (and a bare `alembic` with "No config file alembic.ini"). The
entrypoint `cd`s to `/app`, puts the venv first on `PATH` and `/app` on `PYTHONPATH`, and fixes
a `postgres://` `DATABASE_URL` scheme (`deploy/tests` checks all three):

```sh
fly ssh console -a tillset-api -g app -C "/app/deploy/entrypoint.sh python -m scripts.seed --force"
fly ssh console -a tillset-api -g app -C "/app/deploy/entrypoint.sh python -m scripts.seed_tax --force"
# Admin account: prompts for the password (no --password, so it isn't in shell history or logs)
fly ssh console -a tillset-api -g app --pty -C "/app/deploy/entrypoint.sh python -m scripts.create_admin --email you@example.com"
```

`seed` creates the demo customers `alice@example.com` / `bob@example.com` with a published
password: fine for a demo, and the reason the seed is opt-in. `seed_tax` loads illustrative
sample rates, not real ones.

**Stripe webhook.** Endpoint URL `https://api.tillset.com/api/v1/webhooks/stripe`, API version:
the account default. Events, which are exactly the types `app/services/webhooks.py` acts on
(anything else is stored and marked ignored):

| Event | What the code does |
|---|---|
| `payment_intent.succeeded` | payment succeeded → order paid, fulfilment; saves the card for subscriptions |
| `payment_intent.payment_failed` | payment failed |
| `payment_intent.processing` | payment processing |
| `payment_intent.requires_action` | payment needs 3-D Secure etc. |
| `payment_intent.canceled` | payment canceled |
| `setup_intent.succeeded` | card saved for a $0 / trial subscription checkout |
| `charge.refunded` | refund made outside Tillset (Stripe dashboard) is reconciled |
| `charge.refund.updated` | refund status change |
| `refund.created` | refund reconciled |
| `refund.updated` | refund status change |
| `refund.failed` | refund failed |

With the Stripe CLI instead of the dashboard:

```sh
stripe webhook_endpoints create --url https://api.tillset.com/api/v1/webhooks/stripe \
  -d "enabled_events[]=payment_intent.succeeded" -d "enabled_events[]=payment_intent.payment_failed" \
  -d "enabled_events[]=payment_intent.processing" -d "enabled_events[]=payment_intent.requires_action" \
  -d "enabled_events[]=payment_intent.canceled" -d "enabled_events[]=setup_intent.succeeded" \
  -d "enabled_events[]=charge.refunded" -d "enabled_events[]=charge.refund.updated" \
  -d "enabled_events[]=refund.created" -d "enabled_events[]=refund.updated" -d "enabled_events[]=refund.failed"
```

Its `secret` is `STRIPE_WEBHOOK_SECRET`: re-run `deploy/bootstrap.sh` to store it.

**GitHub OAuth app.** Homepage URL `https://tillset.com`; Authorization callback URL
`https://tillset.com/api/v1/auth/oauth/github/callback` (tillset.com, not api.tillset.com:
see Architecture).

**Resend domain.** Resend → Domains → Add `tillset.com`, region us-east-1 (next to iad). Add
the records it shows in Cloudflare, DNS only. They look like this; use Resend's exact values:

| Type | Name | Content |
|---|---|---|
| MX | `send` | `feedback-smtp.us-east-1.amazonses.com`, priority 10 |
| TXT | `send` | `v=spf1 include:amazonses.com ~all` |
| TXT | `resend._domainkey` | the DKIM public key (`p=...`) |
| TXT | `_dmarc` (recommended) | `v=DMARC1; p=none;` |

Mail goes out as `Tillset <receipts@tillset.com>` (`EMAIL_FROM` in `fly.toml`). Until the
domain verifies, Resend rejects those sends; the send_email job retries with backoff and the
failures show in `fly logs -a tillset-api` and on the admin jobs page.

## Day-to-day

```sh
fly status -a tillset-api && fly status -a tillset-web
fly logs -a tillset-api                       # both groups; -s to pick one machine (app or worker)
fly ssh console -a tillset-api -g app         # a shell (as root) on the app machine
fly mpg connect <cluster-id>                  # psql to the database
fly releases -a tillset-api --image           # history, with image references
```

Metrics: Fly's managed Prometheus scrapes `:9091/metrics` on both groups (`[[metrics]]` in
`fly.toml`); query it from the Fly dashboard's Metrics tab or Grafana at
https://fly-metrics.net. `https://api.tillset.com/metrics` is a 404 by design.

## Rollback

Every deploy is a release with an image reference:

```sh
fly releases -a tillset-api --image
fly deploy -a tillset-api --image registry.fly.io/tillset-api:<previous-tag> --rollback --skip-release-command --ha=false
```

Same for `tillset-web` (no release command there). Two cases for the API:

- **No migration between the two releases** (the usual case): the command above is the whole
  rollback.
- **The bad release added a migration.** The old image doesn't know the new revision, so its
  `alembic upgrade head` would fail (hence `--skip-release-command`), and its `/readyz` would
  report `migrations_pending` and fail the health check. Downgrade first, from the *current*
  image, which has the downgrade code, then roll back. This is also the recovery when a deploy's
  migration succeeded but the new machine never became healthy: from the moment the migration
  commits, the *old* machine's `/readyz` is 503 too (its code is behind the database), so
  nothing is in rotation until you either fix forward or do this:

  ```sh
  fly ssh console -a tillset-api -g app -C "/app/deploy/entrypoint.sh alembic -c /app/alembic.ini downgrade -1"
  fly deploy -a tillset-api --image registry.fly.io/tillset-api:<previous-tag> --rollback --skip-release-command --ha=false
  ```

  A downgrade that drops data can't be undone by the rollback; check the migration first, and
  take a backup (below) before you run it.

  If the new machine can't boot at all, `fly ssh console` has nothing to connect to: run the
  downgrade from a temporary machine of the current image instead,
  `fly machine run <current image> -a tillset-api --rm --restart no --region iad -- /app/deploy/entrypoint.sh alembic -c /app/alembic.ini downgrade -1`
  (it gets the app's secrets), then roll back as above.

After a rollback, revert the bad commit on main so the next CI deploy doesn't bring it back.

## Migrations on a live database

The `release_command` (`deploy/release.sh`) runs `alembic upgrade head` while the old app and
worker keep serving. Three consequences:

- **Lock waits are capped.** DDL that needs a lock (`ALTER TABLE`, a plain `CREATE INDEX`)
  queues behind any open transaction on its table, a job the worker holds for instance, and
  every app query on that table then queues behind the DDL. So the migration connection runs
  with `lock_timeout=5s` and `statement_timeout=120s` (through `PGOPTIONS`; the app's own
  connections are unaffected). A migration that can't get its lock fails the deploy loudly
  after 5 seconds with `LockNotAvailable`, nothing is half-applied (one transaction per
  migration), and re-running the deploy usually succeeds. (Checked against Postgres 17
  locally: with a transaction holding `orders`, the release failed in 5s; once it ended, the
  release applied 0010.) For one deploy that needs longer, `fly deploy --env
  MIGRATION_STATEMENT_TIMEOUT=10min ...`, and raise `release_command_timeout` in `fly.toml`
  (5m now) above it first, or Fly kills the release machine before Postgres gives up.
- **Indexes on big tables: `CREATE INDEX CONCURRENTLY`**, in a migration of its own that runs
  outside a transaction (`with op.get_context().autocommit_block():`), so writes continue while
  it builds. A plain `CREATE INDEX` blocks writes to the table for the whole build (0010's
  indexes are plain: fine at today's table sizes, not later). `CONCURRENTLY` can leave an
  `INVALID` index behind if it fails; drop it and retry.
- **The old code must survive the new schema.** Between the migration committing and the
  rolling replacement, the old release still serves (and its `/readyz` turns 503, see Rollback).
  Make schema changes expand/contract: add columns and tables first (nullable or with defaults),
  deploy code that uses them, and drop old ones in a later release. Never rename or drop in the
  same release that stops using something. Today `/readyz` requires the database revision to
  equal the code's head exactly; an open question for the app is to accept a revision that
  descends from it, so the old machine stays ready after an additive migration.

## Deploy order between the web app and the API

The two repos deploy independently, each when its own CI passes, so nothing orders them.
Keep every change deployable in either order:

- **A web change that needs a new API endpoint or field**: merge and deploy the API first
  (check `https://api.tillset.com/readyz` and the endpoint), then merge the web change. Until
  the API is out, the web change must not depend on it (feature-flag it, or handle the 404).
- **An API change that removes or changes something the web app uses**: deploy the web app
  that no longer uses it first, then the API. Contract changes go through
  storefront-contracts, whose versions make the dependency explicit.
- **Rollbacks follow the same rule**: rolling the API back past an endpoint the live web app
  uses breaks those pages; roll the web app back first.

## Worker liveness

The `worker` group has no HTTP service, so `fly.toml` gives it a machine check
(`[checks.worker_alive]`, GET `:9091/metrics` every 30s, on the machine itself). It catches a
dead or hard-wedged process, shows in `fly status` / `fly checks list -a tillset-api`, and gates
rolling deploys. Fly checks don't restart machines (the restart policy does, on exit only), and
a job loop that is stuck while the metrics thread still answers passes the check. That case
shows up in the queue instead: add a Grafana alert on fly-metrics.net (Alerting → New alert
rule, data source: the org's Prometheus):

```promql
max(storefront_jobs_oldest_queued_age_seconds{app="tillset-api"}) > 300
```

pending for 5 minutes, notifying your email. A due job waiting five minutes means no worker is
claiming work (in normal running the oldest queued job is seconds old). Recover with
`fly machine restart <worker machine id> -a tillset-api`; `fly logs -a tillset-api` shows
the last job it started. The alert lives in Grafana, not in these repos.

## Rotating secrets

`fly secrets set` restarts the machines with the new value (a few seconds of downtime with one
machine). Pipe values in so they stay out of shell history: `fly secrets import -a tillset-api`
reads `NAME=VALUE` lines from stdin. List names and digests (never values) with
`fly secrets list -a tillset-api`.

| Secret | How |
|---|---|
| `STRIPE_SECRET_KEY` | Stripe → API keys → Roll key (choose an expiry for the old one), then `fly secrets import`. |
| `STRIPE_WEBHOOK_SECRET` | Stripe → the endpoint → Roll secret, keeping the old one valid for a while (Stripe signs with both until it expires); update Fly within that window. |
| `STRIPE_PUBLISHABLE_KEY` | Rolls with the secret key; update both. |
| `RESEND_API_KEY` | Create a new key, set it, then delete the old one in Resend. |
| `GITHUB_CLIENT_SECRET` | Generate a new secret on the OAuth app (both stay valid), set it, then delete the old one. |
| `ADMIN_MCP_TOKEN` | `openssl rand -hex 32 > ~/.config/tillset/admin_mcp_token`, then `printf 'ADMIN_MCP_TOKEN=%s\n' "$(cat ~/.config/tillset/admin_mcp_token)" \| fly secrets import -a tillset-api`, and update the MCP client. |
| `DATABASE_URL` | `fly mpg users rotate-password <cluster-id> --username <user>` prints the new password; build the URL as `postgresql+psycopg://<user>:<password>@<host>/<db>?sslmode=require` and `fly secrets import` it. Old connections stay open until you pass `--kill-sessions`. |
| `FLY_API_TOKEN` (GitHub) | `fly tokens create deploy -a <app> -x 8760h \| gh secret set FLY_API_TOKEN -R <repo>`; revoke the old one (`fly tokens list`, `fly tokens revoke`). The tokens bootstrap makes expire after a year. |

To force a bootstrap prompt again instead, `fly secrets unset --stage -a tillset-api NAME` and
re-run `deploy/bootstrap.sh`.

## Backups

Managed Postgres backs up every plan, the Developer plan included; restores always go into a
**new** cluster, leaving the original untouched.

```sh
fly mpg list                                   # the cluster ID
fly mpg backup list <cluster-id> --all         # backup IDs
fly mpg backup create <cluster-id>             # an on-demand backup, e.g. before a risky migration
fly mpg restore <cluster-id> --backup-id <id> --name tillset-db-restore
fly mpg restore <cluster-id> --pitr-time 2026-12-01T12:00:00Z --name tillset-db-restore   # if the PITR window covers it
fly mpg status <restored-cluster-id>
```

To switch the app to a restored cluster: `fly mpg detach` the old one, then either `fly mpg
attach <restored-id> -a tillset-api` (sets `postgres://`, fine for the app thanks to the
entrypoint) or remove `DATABASE_URL` and re-run bootstrap, which stores it in the
`postgresql+psycopg://` form.

For a copy you hold yourself (the Developer plan's storage is small, so this is quick):

```sh
fly mpg proxy <cluster-id>       # in one terminal: localhost:16380
pg_dump --format=custom --no-owner -h localhost -p 16380 -U <user> -d <db> -W > tillset-$(date +%F).dump   # -W prompts
```

## Infrastructure as code: what is and isn't

Codified, reviewed in pull requests, reproducible from the repos:

- **Machines and runtime**: both `fly.toml` files: process groups, commands, VM sizes, env,
  health checks, concurrency, metrics, restart policy, release command, region.
- **Images**: both Dockerfiles.
- **Account-level setup**: `deploy/bootstrap.sh`. Imperative rather than declarative, but
  idempotent: it converges apps, the database cluster and its attachment, the *presence* of
  each secret, IPs, certificates and deploy tokens, and re-running it is the drift check.
- **Delivery**: both `deploy.yml` workflows (deploy after CI, migrate, smoke-check).

Not codified (each is a manual step above):

- **Machine counts.** `fly.toml` has no count; `--ha=false` plus `fly scale count` decides it.
  The connection budget depends on it.
- **Secret values**: by design. Only their names are checked.
- **GitHub settings**: the `production` environment's deployment-branch rule, the
  `FLY_API_TOKEN` secret, the optional `SMOKE_SSR_*` variables.
- **The Cloudflare www redirect rule** and the worker queue-age alert in Grafana.
- **Cloudflare DNS records**: entered by hand from bootstrap's output. Next step if wanted:
  Terraform's Cloudflare provider for the zone.
- **Stripe webhook endpoint and event list**: dashboard or the CLI command above. If the event
  list changes in `app/services/webhooks.py`, update the endpoint too.
- **GitHub OAuth app**: GitHub has no API for creating OAuth apps.
- **Resend domain**: dashboard (Resend's API could do it).
- **Fly organization, billing, MPG plan changes**: dashboard or one-off `fly` commands.

Fly's own Terraform provider is no longer maintained, so for Fly itself the `fly.toml` files plus the
bootstrap script are the practical limit.
