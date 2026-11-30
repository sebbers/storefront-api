#!/usr/bin/env bash
# One-time Fly.io setup for Tillset (tillset.com). The OWNER runs this, after `fly auth login`:
#
#     cd storefront-api && deploy/bootstrap.sh
#
# It creates or checks, in order:
#   1. the apps tillset-api and tillset-web
#   2. the Managed Postgres cluster tillset-db (Developer plan, Postgres 17, iad), attached to
#      tillset-api as DATABASE_URL
#   3. the API's secrets (Stripe test keys, Resend, GitHub OAuth, a generated ADMIN_MCP_TOKEN)
#   4. public IPs (a dedicated IPv6 and a shared IPv4, both free) for both apps
#   5. TLS certificates for tillset.com, www.tillset.com (web) and api.tillset.com (API)
#      (www is redirected to the apex by a Cloudflare rule; see the DNS output)
#   6. optionally, a deploy token per app stored straight into each GitHub repo's FLY_API_TOKEN
# and then prints the DNS records to add in Cloudflare.
#
# Safe to re-run: every step checks what exists first and skips it. Re-running is also how you
# finish a step you skipped (for example STRIPE_WEBHOOK_SECRET, which exists only after you
# create the webhook endpoint in Stripe).
#
# It never prints a secret value. Commands whose output contains one (`fly mpg create` and
# `fly mpg attach` print the database password, `fly tokens create` prints the token) have
# their output captured or piped, never shown. Secrets reach Fly via `fly secrets import` on
# stdin, so they are not in argv (`ps`) or shell history either.
#
# It deploys nothing; the first deploy is in docs/deploy.md.
#
# Settings (environment variables, all optional):
#   FLY_ORG       Fly organization slug                    (default: personal)
#   REGION        region for apps and database             (default: iad)
#   GITHUB_OWNER  GitHub owner of the two repos            (default: sebbers)
#   TOKEN_FILE    where the generated ADMIN_MCP_TOKEN is saved (mode 600)
#                 (default: ~/.config/tillset/admin_mcp_token)

set -euo pipefail

FLY_ORG="${FLY_ORG:-personal}"
REGION="${REGION:-iad}"
GITHUB_OWNER="${GITHUB_OWNER:-sebbers}"
TOKEN_FILE="${TOKEN_FILE:-$HOME/.config/tillset/admin_mcp_token}"

API_APP="tillset-api"
WEB_APP="tillset-web"
DB_NAME="tillset-db"
DB_PLAN="Dev-256"        # the Developer plan: shared-1x, 256MB, 20 connections, $4/month
PG_MAJOR="17"            # matches CI (postgres:17) and local development
APEX="tillset.com"
WEB_HOSTS=("$APEX" "www.$APEX")
API_HOSTS=("api.$APEX")

# ---------------------------------------------------------------- helpers

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
step() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
skip() { printf '    \033[2mskip: %s\033[0m\n' "$*"; }
warn() { printf '    \033[33mwarning: %s\033[0m\n' "$*" >&2; }
die()  { printf '\033[31merror: %s\033[0m\n' "$*" >&2; exit 1; }

# Read JSON on stdin and evaluate a Python expression over it (bound to `d`), printing the
# result one item per line. python3 is used instead of jq because macOS ships it.
json() { python3 -c 'import json, sys
d = json.load(sys.stdin) or []
r = eval(sys.argv[1])
for x in (r if isinstance(r, (list, tuple)) else [r]):
    if x is not None and x != "":
        print(x)' "$1"; }

confirm() {  # confirm "question" [default y|n]
  local answer default="${2:-n}" hint="[y/N]"
  [[ "$default" == y ]] && hint="[Y/n]"
  read -r -p "    $1 $hint " answer || true
  answer="${answer:-$default}"
  [[ "$answer" =~ ^[Yy] ]]
}

# Lists are captured before grep: with pipefail, `cmd | grep -q` can fail when grep exits early.
app_exists()    { local apps; apps="$(fly apps list --org "$FLY_ORG" -q)"; grep -qx "$1" <<<"$apps"; }
secret_names()  { fly secrets list -a "$1" --json | json '[s.get("Name") or s.get("name") for s in d]'; }
has_secret()    { local names; names="$(secret_names "$1")"; grep -qx "$2" <<<"$names"; }

# Send NAME=VALUE lines from stdin to Fly as staged secrets (applied on the next deploy). The
# values never touch argv or the terminal.
import_secrets() { fly secrets import --stage -a "$1" >/dev/null; }

# ---------------------------------------------------------------- preflight

step "Preflight"
command -v fly >/dev/null     || die "flyctl not found: brew install flyctl"
command -v python3 >/dev/null || die "python3 not found"
command -v openssl >/dev/null || die "openssl not found"
fly auth whoami >/dev/null 2>&1 || die "not logged in to Fly: run 'fly auth login' first"
info "Fly user:     $(fly auth whoami 2>/dev/null)"
info "organization: $FLY_ORG    region: $REGION"
[[ -f fly.toml && -f Dockerfile ]] || die "run this from the storefront-api repository root"

# ---------------------------------------------------------------- 1. apps

step "1. Apps"
for app in "$API_APP" "$WEB_APP"; do
  if app_exists "$app"; then
    skip "$app exists"
  else
    fly apps create "$app" --org "$FLY_ORG" >/dev/null
    info "created $app"
  fi
done

# ---------------------------------------------------------------- 2. Managed Postgres

step "2. Managed Postgres ($DB_NAME, plan $DB_PLAN, Postgres $PG_MAJOR, $REGION)"
cluster_id() {
  fly mpg list --org "$FLY_ORG" --json \
    | json "[c.get('id') or c.get('ID') for c in d if (c.get('name') or c.get('Name')) == '$DB_NAME'][:1]"
}
DB_ID="$(cluster_id || true)"
if [[ -n "$DB_ID" ]]; then
  skip "cluster $DB_NAME exists ($DB_ID)"
else
  info "creating the cluster; this takes a few minutes..."
  # Its output ends with the connection string, password included: discard it. stdin is not a
  # terminal, so nothing is asked interactively; every choice is a flag.
  fly mpg create --name "$DB_NAME" --org "$FLY_ORG" --region "$REGION" \
    --plan "$DB_PLAN" --pg-major-version "$PG_MAJOR" </dev/null >/dev/null
  DB_ID="$(cluster_id)"
  [[ -n "$DB_ID" ]] || die "cluster created but not found in 'fly mpg list'; re-run this script"
  info "created cluster $DB_NAME ($DB_ID)"
fi

if has_secret "$API_APP" DATABASE_URL; then
  skip "$API_APP already has DATABASE_URL"
else
  # Without a terminal, attach uses the cluster's default user and database and sets the
  # secret DATABASE_URL (the Developer plan has no PgBouncer, so it's the direct URL). It
  # prints that URL, password included: capture it, never echo it.
  attach_out="$(fly mpg attach "$DB_ID" -a "$API_APP" </dev/null 2>&1)" \
    || { unset attach_out; die "fly mpg attach failed (its output is withheld: it may contain the password). Run it yourself: fly mpg attach $DB_ID -a $API_APP"; }
  # Store it again with the scheme SQLAlchemy + psycopg 3 need (postgres:// would load
  # psycopg2, which isn't installed), so `fly ssh console -C "python -m ..."` works too. The
  # image's entrypoint does the same rewrite as a safety net (deploy/entrypoint.sh).
  db_url="$(printf '%s' "$attach_out" | python3 -c 'import re, sys
m = re.search(r"postgres(?:ql)?://[^\s\"'"'"'<>]+", sys.stdin.read())
print(m.group(0) if m else "")')"
  unset attach_out
  if [[ -n "$db_url" ]]; then
    printf 'DATABASE_URL=%s\n' "postgresql+psycopg://${db_url#*://}" | import_secrets "$API_APP"
    info "attached $DB_NAME to $API_APP; DATABASE_URL stored as postgresql+psycopg://..."
  else
    warn "attached, but couldn't find the URL in attach's output; DATABASE_URL keeps the"
    warn "postgres:// scheme. The app works (deploy/entrypoint.sh rewrites it); for fly ssh, run"
    warn "scripts through it: fly ssh console -C '/app/deploy/entrypoint.sh python -m scripts.seed --force'"
  fi
  unset db_url
fi

# ---------------------------------------------------------------- 3. secrets

step "3. API secrets ($API_APP)"
info "Each value is read without echo. Press Enter to skip one and set it on a later run."
info "Stripe must be in TEST mode: the script refuses live keys."
EXISTING="$(secret_names "$API_APP")"

# prompt_secret NAME "description" "required prefix (regex)"
prompt_secret() {
  local name="$1" what="$2" pattern="$3" value
  if grep -qx "$name" <<<"$EXISTING"; then
    skip "$name is set (rotate: docs/deploy.md)"
    return
  fi
  read -r -s -p "    $name ($what): " value || true
  printf '\n'
  if [[ -z "$value" ]]; then
    warn "$name skipped; re-run this script to set it"
    return
  fi
  if [[ "$value" =~ ^(sk|pk|rk)_live_ ]]; then
    unset value
    die "$name is a LIVE Stripe key; Tillset runs Stripe in test mode"
  fi
  if [[ ! "$value" =~ $pattern ]]; then
    unset value
    die "$name doesn't look right (expected to match /$pattern/); nothing was stored"
  fi
  printf '%s=%s\n' "$name" "$value" | import_secrets "$API_APP"
  unset value
  info "$name stored"
}

prompt_secret STRIPE_SECRET_KEY      "Stripe > Developers > API keys, sk_test_..."        '^(sk|rk)_test_[A-Za-z0-9_]+$'
prompt_secret STRIPE_PUBLISHABLE_KEY "Stripe > Developers > API keys, pk_test_..."        '^pk_test_[A-Za-z0-9_]+$'
prompt_secret STRIPE_WEBHOOK_SECRET  "signing secret of the webhook endpoint, whsec_..."  '^whsec_[A-Za-z0-9_]+$'
prompt_secret RESEND_API_KEY         "Resend > API Keys, re_..."                          '^re_[A-Za-z0-9_]+$'
prompt_secret GITHUB_CLIENT_ID       "GitHub OAuth app client ID"                         '^[A-Za-z0-9._-]+$'
prompt_secret GITHUB_CLIENT_SECRET   "GitHub OAuth app client secret"                     '^[A-Za-z0-9._-]+$'

if grep -qx ADMIN_MCP_TOKEN <<<"$EXISTING"; then
  skip "ADMIN_MCP_TOKEN is set"
else
  # 32 random bytes as hex. Saved to a mode-600 file for your MCP client config, not printed.
  mkdir -p "$(dirname "$TOKEN_FILE")"
  ( umask 077 && openssl rand -hex 32 >"$TOKEN_FILE" )
  printf 'ADMIN_MCP_TOKEN=%s\n' "$(cat "$TOKEN_FILE")" | import_secrets "$API_APP"
  info "ADMIN_MCP_TOKEN generated and stored; a copy is in $TOKEN_FILE (mode 600)"
fi
info "secrets are staged: they take effect on the next deploy"

# ---------------------------------------------------------------- 4. IPs

step "4. Public IPs"
ip_types() { fly ips list -a "$1" --json | json '[str(i.get("Type") or i.get("type") or "").lower() for i in d]'; }
for app in "$API_APP" "$WEB_APP"; do
  types="$(ip_types "$app")"
  # A dedicated IPv6 (free; also what lets Fly validate certificates) and a shared IPv4 (free;
  # Fly routes on the TLS SNI name, which is all a single-hostname site needs).
  if grep -qx 'v6' <<<"$types"; then
    skip "$app has a public IPv6"
  else
    fly ips allocate-v6 -a "$app" >/dev/null
    info "$app: allocated a dedicated IPv6"
  fi
  if grep -q 'v4' <<<"$types"; then
    skip "$app has an IPv4"
  else
    fly ips allocate-v4 --shared -a "$app" >/dev/null
    info "$app: allocated a shared IPv4"
  fi
done

# ---------------------------------------------------------------- 5. certificates

step "5. Certificates"
cert_hosts() { fly certs list -a "$1" --json | json '[c.get("Hostname") or c.get("hostname") for c in d]'; }
add_certs() {  # add_certs app host...
  local app="$1"; shift
  local have; have="$(cert_hosts "$app")"
  for host in "$@"; do
    if grep -qx "$host" <<<"$have"; then
      skip "$host on $app"
    else
      fly certs add "$host" -a "$app" >/dev/null
      info "$host added to $app"
    fi
  done
}
add_certs "$WEB_APP" "${WEB_HOSTS[@]}"
add_certs "$API_APP" "${API_HOSTS[@]}"

# ---------------------------------------------------------------- 6. GitHub deploy tokens

step "6. GitHub Actions deploy tokens (FLY_API_TOKEN)"
if ! command -v gh >/dev/null || ! gh auth status >/dev/null 2>&1; then
  warn "gh not installed or not logged in; set FLY_API_TOKEN by hand (docs/deploy.md)"
else
  for pair in "$API_APP:storefront-api" "$WEB_APP:storefront-fe"; do
    app="${pair%%:*}" repo="$GITHUB_OWNER/${pair#*:}"
    gh_secrets="$(gh secret list -R "$repo" 2>/dev/null | awk '{print $1}' || true)"
    if grep -qx FLY_API_TOKEN <<<"$gh_secrets"; then
      skip "$repo already has FLY_API_TOKEN"
    elif confirm "Create a deploy token for $app (1 year) and store it as FLY_API_TOKEN in $repo?" y; then
      # Piped straight from flyctl to gh: never shown, never in a variable.
      fly tokens create deploy -a "$app" -n "github-actions $repo" -x 8760h \
        | gh secret set FLY_API_TOKEN -R "$repo" >/dev/null
      info "$repo: FLY_API_TOKEN set (scoped to $app only, expires in a year)"
    else
      skip "$repo"
    fi
  done
fi

# ---------------------------------------------------------------- DNS records

step "DNS records to add in Cloudflare ($APEX zone)"
addr() {  # addr app v4|v6
  fly ips list -a "$1" --json | json "[i.get('Address') or i.get('address') for i in d
    if ('$2' == 'v6' and str(i.get('Type') or i.get('type')).lower() == 'v6')
    or ('$2' == 'v4' and 'v4' in str(i.get('Type') or i.get('type')).lower())][:1]"
}
WEB_V4="$(addr "$WEB_APP" v4)"; WEB_V6="$(addr "$WEB_APP" v6)"
cat <<EOF

    Type   Name                Content                     Proxy status
    A      $APEX            ${WEB_V4:-<see fly ips list -a $WEB_APP>}
                                                           DNS only (grey cloud)
    AAAA   $APEX            ${WEB_V6:-<see fly ips list -a $WEB_APP>}
                                                           DNS only (grey cloud)
    CNAME  www                 $WEB_APP.fly.dev             Proxied (orange cloud), with the
                                                           redirect rule below
    CNAME  api                 $API_APP.fly.dev             DNS only (grey cloud)

    www.$APEX must redirect to https://$APEX, not serve the site: cookies are host-only
    and APP_URL/API_URL name the apex, so on www a GitHub sign-in fails (oauth_state_invalid:
    the state cookie is on www, the callback lands on the apex) and the guest cart and visitor
    id are lost on the way to the apex. Nothing in the web app redirects yet, so in Cloudflare:
    Rules > Redirect Rules > Create rule > "Redirect from WWW to root" template, or a custom
    rule: hostname equals www.$APEX -> dynamic, concat("https://$APEX", http.request.uri.path),
    status 308, preserve query string. Redirect rules only run on proxied records, which is
    why www alone is proxied; its requests never reach Fly, so the reasons below for "DNS
    only" don't apply to it. (Once the web app redirects www itself, it can go back to DNS
    only; the Fly certificate for www stays valid either way, via its _acme-challenge record.)

    Plus the _acme-challenge CNAMEs below (they let Fly issue and renew certificates by DNS,
    before traffic arrives). Resend's records come from the Resend dashboard (docs/deploy.md).

    Why "DNS only", not proxied, for the apex and api: Fly terminates TLS itself with its own Let's Encrypt
    certificates and needs to see the real client. Through Cloudflare's proxy, Fly-Client-IP
    would be a Cloudflare edge address, so the API's per-IP rate limits (TRUST_PROXY) would
    throttle everyone behind one edge together; certificate validation can fail behind the
    proxy; and every request would be TLS-terminated twice for no gain (Fly already serves
    from an edge near the visitor).
EOF

for host in "${WEB_HOSTS[@]}"; do bold "--- $host ($WEB_APP)"; fly certs setup "$host" -a "$WEB_APP" || true; done
for host in "${API_HOSTS[@]}"; do bold "--- $host ($API_APP)"; fly certs setup "$host" -a "$API_APP" || true; done

step "Done"
info "Next: the first deploy, in docs/deploy.md (\"First deploy\")."
info "Check certificates once DNS is in: fly certs check $APEX -a $WEB_APP"
