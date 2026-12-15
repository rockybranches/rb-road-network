#!/usr/bin/env bash
# rb: helper commands for developing and deploying rb-road-network.
#
# `nix develop` puts this on PATH as `rb` (see flake.nix) with everything it
# calls. It also runs straight from a checkout as scripts/rb.sh, given uv and
# node; gum is optional and only makes the prompts nicer.

set -euo pipefail

ROOT="${RB_ROOT:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
WORKER="$ROOT/worker"
D1_BUILD="$ROOT/build/d1"
DATASETS=(roads counties population)
ASSUME_YES="${RB_YES:-}"

# ---------------------------------------------------------------- output --

if [[ -t 1 && -z "${NO_COLOR:-}" ]]; then
  BOLD=$'\e[1m' DIM=$'\e[2m' RESET=$'\e[0m'
  ORANGE=$'\e[38;5;208m' GREEN=$'\e[38;5;78m' RED=$'\e[38;5;203m'
  YELLOW=$'\e[38;5;221m' BLUE=$'\e[38;5;75m'
else
  BOLD="" DIM="" RESET="" ORANGE="" GREEN="" RED="" YELLOW="" BLUE=""
fi

have_gum() { command -v gum >/dev/null 2>&1; }
interactive() { [[ -t 0 && -t 1 ]]; }

step() { printf '\n%s▸ %s%s\n' "$BOLD$ORANGE" "$*" "$RESET"; }
ok() { printf '%s✓%s %s\n' "$GREEN" "$RESET" "$*"; }
warn() { printf '%s!%s %s\n' "$YELLOW" "$RESET" "$*" >&2; }
die() {
  printf '%s✗%s %s\n' "$RED" "$RESET" "$*" >&2
  exit 1
}

# Print a command, then run it.
run() {
  printf '%s$ %s%s\n' "$DIM" "$*" "$RESET"
  "$@"
}

# Ask before anything that changes the deployed Worker or its database.
confirm() {
  [[ -n "$ASSUME_YES" ]] && return 0
  interactive || die "$1 Refusing without a terminal; pass --yes to go ahead."
  if have_gum; then
    gum confirm --default=false "$1"
  else
    local answer
    read -r -p "$1 [y/N] " answer
    [[ "$answer" == [yY]* ]]
  fi
}

# ------------------------------------------------------------- execution --

# The Worker and the repo root are separate uv projects. A virtualenv that is
# already active belongs to at most one of them, so it is dropped for both.
worker_uv() { (cd "$WORKER" && run env -u VIRTUAL_ENV uv "$@"); }
root_uv() { (cd "$ROOT" && run env -u VIRTUAL_ENV uv "$@"); }
pywrangler() { worker_uv run pywrangler "$@"; }

# Take --yes / -y out of the arguments; what is left lands in ARGS.
parse_yes() {
  ARGS=()
  local arg
  for arg in "$@"; do
    case "$arg" in
      -y | --yes) ASSUME_YES=1 ;;
      *) ARGS+=("$arg") ;;
    esac
  done
}

# "local" or "remote", as the flag wrangler's d1 commands take.
d1_target() {
  case "${1:-}" in
    local | --local) echo "--local" ;;
    remote | --remote) echo "--remote" ;;
    *) die "Say which database: local or remote." ;;
  esac
}

# -------------------------------------------------------------- commands --

cmd_setup() {
  step "Worker environment"
  worker_uv sync
  step "Command-line client and ingest tools"
  root_uv sync --extra dev --extra ingest
  ok "Environments are ready."
}

cmd_dev() {
  step "Local database schema"
  pywrangler d1 migrations apply DB --local
  if ! compgen -G "$D1_BUILD/*.sql" >/dev/null; then
    warn "build/d1 has no data, so the map will be empty. See 'Build the data' in worker/README.md, then: rb data local"
  fi
  step "Worker at http://localhost:8787"
  pywrangler dev "$@"
}

cmd_test() {
  local target="all"
  case "${1:-}" in
    worker | cli | all)
      target="$1"
      shift
      ;;
  esac
  if [[ "$target" != cli ]]; then
    step "Worker and ingest tests"
    worker_uv run pytest tests ../tools/ingest/tests "$@"
  fi
  if [[ "$target" != worker ]]; then
    step "Command-line client tests"
    root_uv run --extra dev --extra ingest pytest "$@"
    # The Worker's environment has no numpy, which skips the rasterizer
    # tests above; here they all run.
    step "Ingest tests with numpy"
    root_uv run --extra dev --extra ingest pytest tools/ingest/tests "$@"
  fi
  ok "Tests passed."
}

# The Worker job of .github/workflows/ci.yml.
cmd_check() {
  step "Worker and ingest tests"
  worker_uv sync --locked
  worker_uv run pytest tests ../tools/ingest/tests
  step "Map page script"
  run node --check "$WORKER/public/app.js"
  run node --check "$WORKER/public/vendor/rb-viz.js"
  step "Bundle the Worker (dry run)"
  pywrangler deploy --dry-run
  ok "Ready to deploy."
}

cmd_migrate() {
  parse_yes "$@"
  local target
  target="$(d1_target "${ARGS[0]:-}")"
  if [[ "$target" == --remote ]]; then
    confirm "Apply migrations to the production database?" || die "Nothing applied."
  fi
  step "Migrations ($target)"
  pywrangler d1 migrations apply DB "$target"
}

cmd_data() {
  parse_yes "$@"
  local target name
  target="$(d1_target "${ARGS[0]:-}")"
  local names=("${ARGS[@]:1}")
  [[ ${#names[@]} -gt 0 ]] || names=("${DATASETS[@]}")
  for name in "${names[@]}"; do
    [[ -f "$D1_BUILD/$name.sql" ]] ||
      die "build/d1/$name.sql is missing. See 'Build the data' in worker/README.md."
  done
  if [[ "$target" == --remote ]]; then
    confirm "Load ${names[*]} into the production database?" || die "Nothing loaded."
  fi
  for name in "${names[@]}"; do
    step "Load $name ($target)"
    pywrangler d1 execute DB "$target" --file "$D1_BUILD/$name.sql"
  done
  ok "Loaded ${names[*]}."
}

cmd_deploy() {
  local migrate="" checks=1 arg
  parse_yes "$@"
  for arg in "${ARGS[@]}"; do
    case "$arg" in
      --migrate) migrate=1 ;;
      --skip-checks) checks="" ;;
      *) die "Unknown option for deploy: $arg" ;;
    esac
  done
  [[ -z "$checks" ]] || cmd_check
  confirm "Deploy the Worker to production${migrate:+, applying migrations first}?" ||
    die "Not deployed."
  if [[ -n "$migrate" ]]; then
    step "Migrations (--remote)"
    pywrangler d1 migrations apply DB --remote
  fi
  step "Deploy"
  pywrangler deploy
  ok "Deployed."
}

cmd_secret() {
  [[ $# -eq 1 ]] || die "Usage: rb secret NAME"
  pywrangler secret put "$1"
}

cmd_cli() { root_uv run rb-road-network "$@"; }

cmd_doctor() {
  local tool
  step "Tools"
  for tool in uv node python3.14 gdalinfo; do
    if command -v "$tool" >/dev/null 2>&1; then
      printf '  %-12s %s\n' "$tool" "$("$tool" --version 2>&1 | head -n1)"
    else
      printf '  %-12s %smissing%s\n' "$tool" "$RED" "$RESET"
    fi
  done
  # Asked through npx, since that is how pywrangler reaches wrangler.
  printf '  %-12s %s\n' "wrangler" \
    "$(cd "$WORKER" && npx --yes --silent wrangler --version 2>&1 | tail -n1)"

  step "Project"
  if [[ -d "$WORKER/.venv" ]]; then ok "worker/.venv"; else warn "worker/.venv is missing: rb setup"; fi
  if [[ -d "$ROOT/.venv" ]]; then ok ".venv"; else warn ".venv is missing: rb setup"; fi
  for tool in "${DATASETS[@]}"; do
    if [[ -f "$D1_BUILD/$tool.sql" ]]; then
      ok "build/d1/$tool.sql"
    else
      warn "build/d1/$tool.sql is missing (see 'Build the data' in worker/README.md)"
    fi
  done

  step "Cloudflare"
  if [[ -n "${CLOUDFLARE_API_TOKEN:-}" ]]; then
    ok "CLOUDFLARE_API_TOKEN is set"
  else
    warn "CLOUDFLARE_API_TOKEN is not set; wrangler will use the login from: rb login"
  fi
}

# ------------------------------------------------------------------ help --

# name | arguments | description; a line with no bars is a section heading.
COMMANDS=(
  "Develop"
  "setup||Install both Python environments"
  "dev||Run the Worker locally with its D1, R2 and queue"
  "test|[worker|cli]|Run the tests (default: all of them)"
  "cli|ARGS...|Run the rb-road-network client"
  "Data"
  "migrate|local|remote|Apply D1 migrations"
  "data|local|remote [NAME...]|Load build/d1/*.sql into D1"
  "Deploy"
  "check||What CI checks: tests, page script, dry-run bundle"
  "deploy|[--migrate]|Check, then deploy to Cloudflare"
  "tail||Stream the deployed Worker's logs"
  "secret|NAME|Set a Worker secret"
  "Cloudflare"
  "login||Sign wrangler in to Cloudflare"
  "whoami||Show the signed-in account"
  "wrangler|ARGS...|Any other wrangler command, through pywrangler"
  "Shell"
  "doctor||Check tools, environments, data and credentials"
  "menu||Pick a command from a list"
)

banner() {
  local title="rb-road-network" tagline="Cloudflare Worker · command-line client · data tools"
  if have_gum && [[ -n "$RESET" ]]; then
    gum style --border rounded --border-foreground 208 --padding "0 2" --margin "1 0 0 0" \
      "$BOLD$ORANGE$title$RESET" "$DIM$tagline$RESET"
  else
    printf '\n%s\n%s\n' "$title" "$tagline"
  fi
}

usage() {
  local entry name rest args desc
  banner
  for entry in "${COMMANDS[@]}"; do
    if [[ "$entry" != *"|"* ]]; then
      printf '\n %s%s%s\n' "$BOLD" "$entry" "$RESET"
      continue
    fi
    name="${entry%%|*}"
    rest="${entry#*|}"
    args="${rest%|*}"
    desc="${rest##*|}"
    printf '   %srb %-9s%s%s%-24s%s %s\n' \
      "$ORANGE" "$name" "$RESET" "$BLUE" "$args" "$RESET" "$desc"
  done
  printf '\n %sdeploy, migrate remote and data remote ask first; --yes skips the question.%s\n\n' \
    "$DIM" "$RESET"
}

cmd_menu() {
  if ! have_gum || ! interactive; then
    die "The menu needs gum and a terminal. Try: rb help"
  fi
  local choices=(
    "dev             Run the Worker locally"
    "test            Run all the tests"
    "check           What CI checks"
    "deploy          Check, then deploy to Cloudflare"
    "migrate local   Apply D1 migrations locally"
    "migrate remote  Apply D1 migrations to production"
    "data local      Load build/d1 into the local D1"
    "data remote     Load build/d1 into the production D1"
    "tail            Stream the deployed Worker's logs"
    "setup           Install both Python environments"
    "doctor          Check tools, environments, data and credentials"
    "whoami          Show the signed-in Cloudflare account"
  )
  local choice
  choice="$(gum choose --header "rb-road-network" --height 14 "${choices[@]}")" || exit 0
  local parts
  read -r -a parts <<<"${choice%%  *}"
  main "${parts[@]}"
}

# ------------------------------------------------------------------ main --

main() {
  [[ -f "$WORKER/wrangler.jsonc" ]] ||
    die "No worker/wrangler.jsonc under $ROOT. Run rb inside the repository, or set RB_ROOT."

  local command="${1:-help}"
  [[ $# -eq 0 ]] || shift
  case "$command" in
    setup) cmd_setup "$@" ;;
    dev) cmd_dev "$@" ;;
    test) cmd_test "$@" ;;
    cli) cmd_cli "$@" ;;
    migrate) cmd_migrate "$@" ;;
    data) cmd_data "$@" ;;
    check) cmd_check "$@" ;;
    deploy) cmd_deploy "$@" ;;
    tail) pywrangler tail "$@" ;;
    secret) cmd_secret "$@" ;;
    login) pywrangler login "$@" ;;
    whoami) pywrangler whoami "$@" ;;
    wrangler | w) pywrangler "$@" ;;
    doctor) cmd_doctor "$@" ;;
    menu) cmd_menu "$@" ;;
    help | -h | --help) usage ;;
    *)
      usage >&2
      die "Unknown command: $command"
      ;;
  esac
}

main "$@"
