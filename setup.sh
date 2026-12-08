#!/bin/sh
# First-time setup for a self-hosted Paisa: creates .env with generated secrets.
#
#   ./setup.sh && docker compose up -d --build
#
# Safe to re-run. On an existing .env it only fills secrets that are empty or still
# the example placeholder, and never touches POSTGRES_PASSWORD or DATABASE_URL (the
# database volume was initialised with them). Secret values are never printed.
set -eu

cd "$(dirname "$0")"

JWT_PLACEHOLDER="your-super-secret-jwt-key-change-in-production"
TMP=""
STTY_SAVED=""

cleanup() {
  if [ -n "$STTY_SAVED" ]; then stty "$STTY_SAVED" 2>/dev/null || true; fi
  if [ -n "$TMP" ]; then rm -f "$TMP"; fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

command -v openssl >/dev/null 2>&1 || { echo "setup.sh needs openssl." >&2; exit 1; }

# get_val KEY: current value in .env (empty if missing).
get_val() {
  grep -E "^$1=" .env | head -n 1 | cut -d= -f2- || true
}

# set_val KEY VALUE: replace the KEY= line (or append one). The value goes through
# the environment, not argv, so it never shows up in a process listing.
set_val() {
  TMP=$(mktemp)
  SETUP_VAL="$2" awk -v key="$1" '
    BEGIN { v = ENVIRON["SETUP_VAL"]; done = 0 }
    index($0, key "=") == 1 && !done { print key "=" v; done = 1; next }
    { print }
    END { if (!done) print key "=" v }
  ' .env > "$TMP"
  cat "$TMP" > .env
  rm -f "$TMP"
  TMP=""
}

# set_quoted KEY VALUE: like set_val, but writes KEY='VALUE'. Docker Compose reads a
# single-quoted .env value literally (no $ interpolation, no " #" comment cutting).
# The caller must have rejected values containing a single quote or a newline.
set_quoted() {
  set_val "$1" "'$2'"
}

# is_quotable VALUE: true when VALUE can sit inside single quotes in .env.
is_quotable() {
  case $1 in
    *"'"*) return 1 ;;
  esac
  case $1 in
    *"
"*) return 1 ;;
  esac
  return 0
}

rand_hex() { openssl rand -hex "$1"; }
fernet_key() { openssl rand -base64 32 | tr '+/' '-_' | tr -d '\n'; }

INTERACTIVE=0
if [ -t 0 ]; then INTERACTIVE=1; fi

if [ ! -f .env ]; then
  [ -f .env.example ] || { echo ".env.example not found; run this from the repository." >&2; exit 1; }
  cp .env.example .env
  chmod 600 .env
  NEW_ENV=1
  echo "Created .env from .env.example."
else
  chmod 600 .env 2>/dev/null || true
  NEW_ENV=0
  echo "Found an existing .env; filling only empty secrets."
fi

# Generated secrets below are hex or URL-safe base64 only (no $, #, quotes or spaces),
# so they are safe unquoted. Anything a person types is written single-quoted.

# --- secrets (new .env, or empty/placeholder values in an existing one) ---

current=$(get_val JWT_SECRET)
if [ -z "$current" ] || [ "$current" = "$JWT_PLACEHOLDER" ]; then
  set_val JWT_SECRET "$(rand_hex 48)"
  echo "Generated JWT_SECRET."
fi

current=$(get_val SECRETS_KEY)
if [ -z "$current" ]; then
  set_val SECRETS_KEY "$(fernet_key)"
  echo "Generated SECRETS_KEY (keep it out of database backups)."
fi

if [ "$NEW_ENV" -eq 1 ]; then
  pg_user=$(get_val POSTGRES_USER); pg_user=${pg_user:-paisa}
  pg_db=$(get_val POSTGRES_DB); pg_db=${pg_db:-paisa}
  pg_pass=$(rand_hex 24)
  set_val POSTGRES_PASSWORD "$pg_pass"
  set_val DATABASE_URL "postgresql+asyncpg://${pg_user}:${pg_pass}@postgres:5432/${pg_db}"
  pg_pass=""
  echo "Generated POSTGRES_PASSWORD and updated DATABASE_URL."

  # --- questions (new .env only, and only when run from a terminal) ---
  if [ "$INTERACTIVE" -eq 1 ]; then
    printf 'Public URL of this server (e.g. https://paisa.example.com), blank for http://localhost:3000: '
    while :; do
      IFS= read -r public_url || public_url=""
      public_url=${public_url%/}
      if is_quotable "$public_url"; then break; fi
      printf "The URL must not contain a single quote. Public URL: "
    done
    if [ -n "$public_url" ]; then
      set_quoted CORS_ORIGINS "$public_url"
      echo "Set CORS_ORIGINS."
    fi

    while :; do
      printf 'Admin password (blank = random, shown in the backend logs): '
      STTY_SAVED=$(stty -g 2>/dev/null || true)
      stty -echo 2>/dev/null || true
      IFS= read -r admin_pw || admin_pw=""
      if [ -n "$STTY_SAVED" ]; then stty "$STTY_SAVED" 2>/dev/null || true; STTY_SAVED=""; fi
      echo
      if [ -z "$admin_pw" ]; then break; fi
      if ! is_quotable "$admin_pw"; then
        echo "The password must not contain a single quote."
        continue
      fi
      if [ "${#admin_pw}" -ge 8 ]; then
        set_quoted ADMIN_PASSWORD "$admin_pw"
        echo "Set ADMIN_PASSWORD."
        break
      fi
      echo "The password must be at least 8 characters."
    done
    admin_pw=""

    # --- Phase 12 will ask its mail-receiver questions here ---
  fi
fi

cat <<'MSG'

Done. Start Paisa with:

  docker compose up -d --build

Then open the public URL (http://localhost:3000 by default) and sign in as "admin".
If you did not set an admin password, read the generated one with:

  docker compose logs backend | grep -A3 "paisa admin"

You will be asked to choose a new username and password at first login.
MSG
