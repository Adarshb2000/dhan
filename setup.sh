#!/bin/sh
# Installer for a self-hosted Paisa: checks the host, asks a few questions, writes .env
# (with generated secrets) and starts the stack.
#
#   ./setup.sh
#
# Safe to re-run: it shows your current answers and lets you keep them, change them or
# update Paisa. It never changes POSTGRES_PASSWORD or DATABASE_URL of an existing .env
# (the database volume was initialised with them) and never prints secrets.
#
# Prompts are read from /dev/tty, so this also works as `curl ... | sh` via install.sh.
# Without a terminal (or with PAISA_NONINTERACTIVE=1) answers come from environment
# variables, then from the existing .env, then from defaults:
#   PAISA_URL, PAISA_PROXY_MODE (none|caddy|host|docker|custom), PAISA_PROXY_SOFTWARE
#   (nginx|caddy|haproxy|traefik|npm|other; host and docker only), PAISA_CLOUDFLARE (yes|no),
#   PAISA_TRUSTED_PROXIES (docker, custom), PAISA_LLM (local|remote), PAISA_LLM_URL,
#   PAISA_LLM_KEY, PAISA_LLM_MODEL, PAISA_LLM_GPU (nvidia|none, asked only for
#   the local LLM), PAISA_MAIL (local|cloudflare|none), PAISA_MAIL_DOMAIN,
#   PAISA_MAIL_SMTP_PORT, PAISA_SMTP (yes|no: server email, default no), PAISA_SMTP_HOST,
#   PAISA_SMTP_PORT, PAISA_SMTP_SECURITY (none|starttls|tls), PAISA_SMTP_USER,
#   PAISA_SMTP_PASSWORD, PAISA_SMTP_FROM, PAISA_SMTP_VERIFY_CERT (true|false),
#   PAISA_ADMIN_PASSWORD, PAISA_ACTION (keep|change|update),
#   PAISA_REF (release tag to update to)
# Other switches: PAISA_CF_IPS_FILE (read Cloudflare ranges from a file instead of
# downloading them), PAISA_SKIP_UP=1 (write .env only: no Docker checks, no start),
# PAISA_SKIP_PULL=1 (start without `docker compose pull`, for locally built images),
# PAISA_BUNDLE_URL (use this deploy bundle, e.g. file:///tmp/paisa-deploy.tar.gz, for
# tests; its checksum is read from the same URL plus ".sha256"), PAISA_CHECK_ORIGIN=1
# (also check the public URL after a non-interactive start), PAISA_CHECK_FORCE=1 (test
# only: do not skip the check for localhost URLs), PAISA_CHECK_WAIT (seconds to retry the
# bundled Caddy's certificate, default 90).
#
#   ./setup.sh check    tests whether the public URL reaches this Paisa (needs a finished setup)
set -eu

cd "$(dirname "$0")"

JWT_PLACEHOLDER="your-super-secret-jwt-key-change-in-production"
DOCKER_INSTALL_URL="https://docs.docker.com/engine/install/"
# Cloudflare's published ranges (https://www.cloudflare.com/ips-v4 and ips-v6), copied on
# 2026-12-08. Used only when the live lists cannot be downloaded.
CF_FALLBACK="173.245.48.0/20 103.21.244.0/22 103.22.200.0/22 103.31.4.0/22 141.101.64.0/18 108.162.192.0/18 190.93.240.0/20 188.114.96.0/20 197.234.240.0/22 198.41.128.0/17 162.158.0.0/15 104.16.0.0/13 104.24.0.0/14 172.64.0.0/13 131.0.72.0/22 2400:cb00::/32 2606:4700::/32 2803:f800::/32 2405:b500::/32 2405:8100::/32 2a06:98c0::/29 2c0f:f248::/32"
TMP=""
STTY_SAVED=""
ANS=""
ASK_EOF=0

cleanup() {
  if [ -n "$STTY_SAVED" ]; then stty "$STTY_SAVED" 2>/dev/null </dev/tty || true; fi
  if [ -n "$TMP" ]; then rm -f "$TMP"; fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

die() { echo "setup.sh: $*" >&2; exit 1; }

NONINT=0
if [ "${PAISA_NONINTERACTIVE:-0}" = "1" ]; then
  NONINT=1
elif ! (: </dev/tty) 2>/dev/null; then
  NONINT=1
fi

# --- bundle download (this block is duplicated in install.sh; keep both in step) ---------
# fetch_file URL DEST: download (or, for file://, copy) one file.
fetch_file() {
  case $1 in
    file://*) cp "${1#file://}" "$2" ;;
    *)
      if command -v curl >/dev/null 2>&1; then curl -fsSL --retry 2 -o "$2" "$1"
      else wget -q -O "$2" "$1"; fi
      ;;
  esac
}

# sha256_of FILE: the SHA-256 of FILE as hex (sha256sum, or shasum on macOS).
sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else echo "Neither sha256sum nor shasum found; cannot verify the download." >&2; return 1; fi
}

# fetch_bundle URL DESTDIR: download URL and URL.sha256 into DESTDIR, verify the checksum
# and unpack it there (top-level directory paisa/). Nothing is unpacked on a mismatch.
fetch_bundle() {
  fetch_file "$1" "$2/paisa-deploy.tar.gz" || { echo "Could not download $1" >&2; return 1; }
  fetch_file "$1.sha256" "$2/paisa-deploy.tar.gz.sha256" || { echo "Could not download $1.sha256" >&2; return 1; }
  _want=$(cut -d' ' -f1 "$2/paisa-deploy.tar.gz.sha256" | head -n 1)
  _got=$(sha256_of "$2/paisa-deploy.tar.gz") || return 1
  if [ -z "$_want" ] || [ "$_want" != "$_got" ]; then
    echo "Checksum mismatch for $1: the download is corrupt or has been tampered with. Nothing was installed." >&2
    return 1
  fi
  # Look before extracting: only paisa/..., no "..", no symlinks or hardlinks.
  tar -tzf "$2/paisa-deploy.tar.gz" 2>/dev/null | awk '
    $0 == "paisa" || $0 == "paisa/" || index($0, "paisa/") == 1 { if (index($0, "..")) bad = 1; next }
    { bad = 1 }
    END { exit bad }' || { echo "The bundle has unexpected entries (outside paisa/ or with ..). Nothing was installed." >&2; return 1; }
  if tar -tvzf "$2/paisa-deploy.tar.gz" 2>/dev/null | cut -c1 | grep -Eq '^[lh]$'; then
    echo "The bundle contains links. Nothing was installed." >&2
    return 1
  fi
  tar -xzf "$2/paisa-deploy.tar.gz" -C "$2" || { echo "Could not unpack the bundle." >&2; return 1; }
  [ -f "$2/paisa/setup.sh" ] && [ -f "$2/paisa/docker-compose.yml" ] && [ -f "$2/paisa/VERSION" ] \
    || { echo "The bundle is missing setup.sh, docker-compose.yml or VERSION." >&2; return 1; }
}
# --- end of the duplicated block ---------------------------------------------------------

# --- .env helpers ----------------------------------------------------------------------

# get_val KEY: current value in .env (empty if missing), surrounding single quotes removed.
get_val() {
  [ -f .env ] || return 0
  _v=$(grep -E "^$1=" .env | head -n 1 | cut -d= -f2- || true)
  case $_v in
    \'*\') _v=${_v#\'}; _v=${_v%\'} ;;
  esac
  printf '%s' "$_v"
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

# del_val KEY: remove every KEY= line (same safe file writing as set_val). Needed for
# COMPOSE_FILE: an empty `COMPOSE_FILE=` breaks docker compose, so it must be absent.
del_val() {
  TMP=$(mktemp)
  awk -v key="$1=" 'index($0, key) != 1' .env > "$TMP"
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

has_profile() {
  case ",$(get_val COMPOSE_PROFILES)," in
    *",$1,"*) return 0 ;;
  esac
  return 1
}

guide_url() {
  _repo=${PAISA_REPO:-https://github.com/Adarshb2000/dhan.git}
  _ref=${PAISA_REF:-$(get_val PAISA_VERSION)}
  if [ -z "$_ref" ] && [ -f VERSION ]; then _ref=$(head -n 1 VERSION); fi
  case $_repo in
    *OWNER*) echo "docs/selfhost/$1" ;;
    *) echo "${_repo%.git}/blob/${_ref:-main}/docs/selfhost/$1" ;;
  esac
}

# --- prompts ---------------------------------------------------------------------------

env_answer() { eval "printf '%s' \"\${$1-}\""; }

# ask PROMPT DEFAULT ENVNAME: sets ANS. Interactive: prompt with the default on /dev/tty.
# Not interactive: the PAISA_* variable ENVNAME, else DEFAULT.
ask() {
  if [ "$NONINT" -eq 1 ]; then
    ANS=$(env_answer "$3")
    [ -n "$ANS" ] || ANS=$2
    return 0
  fi
  if [ -n "$2" ]; then printf '%s [%s]: ' "$1" "$2"; else printf '%s: ' "$1"; fi
  ASK_EOF=0
  IFS= read -r ANS </dev/tty || { ANS=""; ASK_EOF=1; }
  [ -n "$ANS" ] || ANS=$2
}

# ask_secret PROMPT ENVNAME: like ask, but input is not echoed and there is no default.
ask_secret() {
  if [ "$NONINT" -eq 1 ]; then
    ANS=$(env_answer "$2")
    return 0
  fi
  printf '%s: ' "$1"
  STTY_SAVED=$(stty -g 2>/dev/null </dev/tty || true)
  stty -echo 2>/dev/null </dev/tty || true
  IFS= read -r ANS </dev/tty || ANS=""
  if [ -n "$STTY_SAVED" ]; then stty "$STTY_SAVED" 2>/dev/null </dev/tty || true; STTY_SAVED=""; fi
  echo
}

# bad MESSAGE: an invalid answer. Fatal without a terminal; otherwise print it and let
# the caller ask again.
bad() {
  if [ "$NONINT" -eq 1 ]; then die "$1"; fi
  echo "$1"
}

# yes_no ANS: true for yes-like answers.
is_yes() {
  case $1 in
    [Yy]|[Yy][Ee][Ss]|true|1) return 0 ;;
  esac
  return 1
}

# info LINE: an explanation line, shown only when a person is answering.
info() { [ "$NONINT" -eq 1 ] || printf '%s\n' "$1"; }

# read_more FILE...: where to read more before a question: the local path and the URL.
read_more() {
  [ "$NONINT" -eq 0 ] || return 0
  _lead="Read more:"
  for _f in "$@"; do
    echo "   $_lead docs/selfhost/$_f"
    _u=$(guide_url "$_f")
    [ "$_u" = "docs/selfhost/$_f" ] || echo "              $_u"
    _lead="          "
  done
}

# pick ENVNAME DEFAULT NAME...: asks "Your choice [N = default]" and sets ANS to the chosen
# name. The answer may be the number (the position in NAME...) or the name itself.
pick() {
  _penv=$1; _pdef=$2; shift 2
  _pn=0; _pdn=0; _plist=""; _plast=""
  for _w in "$@"; do
    _pn=$((_pn + 1))
    [ "$_w" != "$_pdef" ] || _pdn=$_pn
    _plist="${_plist:+$_plist, }$_w"
    _plast=$_w
  done
  # A default that is not one of the options (for example a stale value in .env): use the last option.
  if [ "$_pdn" -eq 0 ]; then _pdef=$_plast; _pdn=$_pn; fi
  while :; do
    ask "   Your choice [$_pdn = $_pdef]" "" "$_penv"
    if [ "$ASK_EOF" -eq 1 ]; then die "Could not read an answer from the terminal (end of input). Run ./setup.sh again in a terminal, or set PAISA_NONINTERACTIVE=1 and the PAISA_* answers."; fi
    [ -n "$ANS" ] || ANS=$_pdef
    case $ANS in
      ""|*[!0-9]*) ;;
      *)
        _i=0
        for _w in "$@"; do
          _i=$((_i + 1))
          if [ "$_i" = "$ANS" ]; then ANS=$_w; break; fi
        done
        ;;
    esac
    for _w in "$@"; do
      if [ "$_w" = "$ANS" ]; then return 0; fi
    done
    bad "Choose one of: $_plist (or its number)."
  done
}

# dns_name_note: how to type the record name at different DNS providers.
dns_name_note() {
  echo "   Cloudflare accepts the full name. Providers that add your domain themselves want only the part"
  echo "   before it (for example paisa, mail.paisa, or @ for the domain itself)."
}

# lan_ips: this machine's own IPv4 addresses (not loopback), space separated. Local tools only.
lan_ips() {
  _o=""
  if command -v ip >/dev/null 2>&1; then
    _o=$(ip -4 -o addr show scope global 2>/dev/null | awk '$2 !~ /^(docker0|br-|veth)/ { split($4, a, "/"); print a[1] }' || true)
  fi
  if [ -z "$_o" ] && command -v hostname >/dev/null 2>&1; then _o=$(hostname -I 2>/dev/null || true); fi
  if [ -z "$_o" ] && command -v ifconfig >/dev/null 2>&1; then
    _o=$(ifconfig 2>/dev/null | awk '$1 == "inet" { sub(/^addr:/, "", $2); print $2 }' || true)
  fi
  # Never list loopback or Docker's own networks (the default bridge and paisa-network).
  printf '%s\n' "$_o" | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | grep -Ev '^127\.|^172\.17\.|^172\.28\.' | paste -sd' ' - || true
}

# lan_ip_text: "192.168.1.5 (or 10.0.0.2)", or a hint when none was found.
lan_ip_text() {
  _ips=$(lan_ips)
  if [ -z "$_ips" ]; then echo "<this server's LAN IP: run hostname -I>"; return 0; fi
  _first=${_ips%% *}
  case $_ips in
    *' '*) echo "$_first (other addresses of this server: ${_ips#* })" ;;
    *) echo "$_first" ;;
  esac
}

# --- CIDR lists ------------------------------------------------------------------------

# cidr_list LIST: validates comma/space separated IPs/CIDRs with the same checker nginx
# uses (nginx-real-ip.sh). Prints the valid entries comma-joined; fails when any entry
# is invalid or none is given.
cidr_list() {
  _out=$(mktemp)
  _err=$(REAL_IP_CONF="$_out" TRUSTED_PROXIES="$1" TRUSTED_PROXIES_CF="" sh ./nginx-real-ip.sh 2>&1 >/dev/null) || { rm -f "$_out"; return 1; }
  _list=$(sed -n 's/^set_real_ip_from \(.*\);$/\1/p' "$_out" | paste -sd, -)
  rm -f "$_out"
  [ -z "$_err" ] || return 1
  [ -n "$_list" ] || return 1
  if command -v python3 >/dev/null 2>&1; then
    printf '%s' "$_list" | python3 -c 'import ipaddress, sys
for x in sys.stdin.read().split(","):
    ipaddress.ip_network(x, strict=False)' 2>/dev/null || return 1
  fi
  printf '%s' "$_list"
}

# fetch_cf_ranges: Cloudflare's ranges, comma-joined. Live lists when reachable and valid,
# otherwise the list embedded above (with a warning).
fetch_cf_ranges() {
  _raw=""
  if [ -n "${PAISA_CF_IPS_FILE:-}" ]; then
    _raw=$(cat "$PAISA_CF_IPS_FILE" 2>/dev/null || true)
  elif command -v curl >/dev/null 2>&1; then
    _v4=$(curl -fsSL --max-time 15 https://www.cloudflare.com/ips-v4 2>/dev/null || true)
    _v6=$(curl -fsSL --max-time 15 https://www.cloudflare.com/ips-v6 2>/dev/null || true)
    if [ -n "$_v4" ] && [ -n "$_v6" ]; then _raw="$_v4
$_v6"; fi
  elif command -v wget >/dev/null 2>&1; then
    _v4=$(wget -qO- -T 15 https://www.cloudflare.com/ips-v4 2>/dev/null || true)
    _v6=$(wget -qO- -T 15 https://www.cloudflare.com/ips-v6 2>/dev/null || true)
    if [ -n "$_v4" ] && [ -n "$_v6" ]; then _raw="$_v4
$_v6"; fi
  fi
  if [ -n "$_raw" ] && _list=$(cidr_list "$(printf '%s' "$_raw" | tr -s '\r\n' ' ')"); then
    printf '%s' "$_list"
    return 0
  fi
  echo "Warning: could not download or validate Cloudflare's IP ranges; using the list built into setup.sh (copied 2026-12-08). Re-run setup.sh later to refresh it." >&2
  cidr_list "$CF_FALLBACK"
}

# --- detection (only offered as a default answer) ---------------------------------------

DET_CF=""; CF_CACHE=""
DOMAIN=""

# is_public_name HOST: a dotted DNS name (not localhost, an IP or a local-only suffix).
is_public_name() {
  case $1 in
    ""|localhost|*.local|*.lan|*.internal|*.home.arpa) return 1 ;;
    *.*) ;;
    *) return 1 ;;
  esac
  case $1 in
    *[!0-9.]*) return 0 ;;
  esac
  return 1
}

# resolve_host HOST: A/AAAA addresses, one per line, from the first resolver tool found.
resolve_host() {
  if command -v getent >/dev/null 2>&1; then
    getent ahosts "$1" 2>/dev/null | awk '{print $1}'
  elif command -v dig >/dev/null 2>&1; then
    { dig +short A "$1" 2>/dev/null; dig +short AAAA "$1" 2>/dev/null; }
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c 'import socket, sys
for r in socket.getaddrinfo(sys.argv[1], None):
    print(r[4][0])' "$1" 2>/dev/null
  elif command -v nslookup >/dev/null 2>&1; then
    nslookup "$1" 2>/dev/null | awk '/^Name:/ {f=1} f && /^Address/ {print $NF}'
  fi | grep -E '^[0-9A-Fa-f:.]+$' | sort -u || true
}

# all_in_cidrs CIDRS: reads addresses on stdin; prints yes, no, or unknown (no way to check).
all_in_cidrs() {
  _addrs=$(cat)
  if command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "$_addrs" | python3 -c 'import ipaddress, sys
nets = [ipaddress.ip_network(c, strict=False) for c in sys.argv[1].split(",")]
addrs = [ipaddress.ip_address(l.split()[0]) for l in sys.stdin if l.strip()]
ok = bool(addrs) and all(any(a.version == n.version and a in n for n in nets) for a in addrs)
print("yes" if ok else "no")' "$1" 2>/dev/null || echo unknown
    return 0
  fi
  case $_addrs in
    *:*) echo unknown; return 0 ;;
  esac
  command -v awk >/dev/null 2>&1 || { echo unknown; return 0; }
  printf '%s\n' "$_addrs" | awk -v cidrs="$1" '
    function n(ip,   p) { split(ip, p, "."); return ((p[1]*256+p[2])*256+p[3])*256+p[4] }
    BEGIN { c = split(cidrs, list, ",") }
    NF {
      seen = 1; hit = 0; a = n($1)
      for (i = 1; i <= c; i++) {
        split(list[i], q, "/"); size = 2 ^ (32 - q[2])
        if (int(a / size) == int(n(q[1]) / size)) hit = 1
      }
      if (!hit) bad = 1
    }
    END { print (seen && !bad) ? "yes" : "no" }'
}

detect_cloudflare() {
  is_public_name "$DOMAIN" || return 0
  _addrs=$(resolve_host "$DOMAIN")
  if [ -z "$_addrs" ]; then
    echo "   Warning: $DOMAIN does not resolve yet. Create an A record: name $DOMAIN, value: this server's public IP."
    dns_name_note
    echo "   (Setup lists every DNS record at the end, with the Cloudflare proxy setting.)"
    return 0
  fi
  CF_CACHE=$(fetch_cf_ranges) || CF_CACHE=""
  [ -n "$CF_CACHE" ] || return 0
  _res=$(printf '%s\n' "$_addrs" | all_in_cidrs "$CF_CACHE")
  case $_res in
    yes) DET_CF=yes ;;
    no) DET_CF=no ;;
  esac
}

# detect_setup: after the URL, check whether the domain points to Cloudflare. The result
# only becomes the default of the Cloudflare question; the reverse proxy is always asked.
detect_setup() {
  DET_CF=""
  if [ "$NONINT" -eq 1 ] && [ "${PAISA_DETECT:-0}" != "1" ]; then return 0; fi
  [ "${PAISA_DETECT:-1}" != "0" ] || return 0
  detect_cloudflare
}

# --- preflight -------------------------------------------------------------------------

preflight() {
  command -v openssl >/dev/null 2>&1 || die "openssl is required (used to generate secrets). Install it with your package manager."
  [ "${PAISA_SKIP_UP:-0}" = "1" ] && return 0
  command -v docker >/dev/null 2>&1 || die "Docker is not installed. Install it: $DOCKER_INSTALL_URL"
  docker info >/dev/null 2>&1 || die "The Docker daemon is not reachable. Start Docker, and make sure your user may use it (docker group, or run with sudo). Install help: $DOCKER_INSTALL_URL"
  _cv=$(docker compose version --short 2>/dev/null || true)
  [ -n "$_cv" ] || die "Docker Compose v2 is required ('docker compose'). Install it: $DOCKER_INSTALL_URL"
  _cv=${_cv#v}
  _major=${_cv%%.*}
  _rest=${_cv#*.}
  _minor=${_rest%%.*}
  case $_major$_minor in
    *[!0-9]*) die "Could not read the Docker Compose version ($_cv). Install v2.17 or later: $DOCKER_INSTALL_URL" ;;
  esac
  if [ "$_major" -lt 2 ] || { [ "$_major" -eq 2 ] && [ "$_minor" -lt 17 ]; }; then
    die "Docker Compose $_cv is too old (v2.17 or later is needed for --wait). Upgrade: $DOCKER_INSTALL_URL"
  fi
}

# attached_ip_ok IP: a usable fixed address for a container on paisa-network.
attached_ip_ok() {
  printf '%s\n' "$1" | grep -Eq '^172\.28\.[0-9]{1,3}\.[0-9]{1,3}$' || return 1
  case $1 in
    172.28.0.0|172.28.0.1|172.28.255.250|172.28.255.255) return 1 ;;
  esac
  return 0
}

# classify_services: reads `service|state|health` lines (docker compose ps --format) and
# prints "fail SERVICE" or "benign SERVICE" for each service that is not simply healthy.
# Benign: llm running but not healthy yet (model download), and ai-worker still
# "created" (it waits for them). Everything else that is not running or is unhealthy fails.
classify_services() {
  while IFS='|' read -r svc state health; do
    [ -n "$svc" ] || continue
    case $svc in
      llm)
        if [ "$state" = running ] && { [ "$health" = starting ] || [ "$health" = unhealthy ]; }; then echo "benign $svc"
        elif [ "$state" != running ] || [ "$health" = unhealthy ] || [ "$health" = starting ]; then echo "fail $svc"; fi
        ;;
      ai-worker)
        if [ "$state" = created ]; then echo "benign $svc"
        elif [ "$state" != running ]; then echo "fail $svc"; fi
        ;;
      *)
        if [ "$state" != running ] || [ "$health" = unhealthy ] || [ "$health" = starting ]; then echo "fail $svc"; fi
        ;;
    esac
  done
}

# --- questions -------------------------------------------------------------------------

q_url() {
  _def=$(get_val CORS_ORIGINS)
  [ -n "$_def" ] || _def="http://localhost:3426"
  info "1. Public URL"
  info "   The address people type to open Paisa, for example https://paisa.example.com."
  info "   Use http://localhost:3426 only to try Paisa on this machine. If unsure: your domain, starting with https://."
  read_more README.md
  while :; do
    ask "   Public URL" "$_def" PAISA_URL
    url=${ANS%/}
    case $url in
      http://?*|https://?*) ;;
      *) bad "The URL must start with http:// or https://."; continue ;;
    esac
    case $url in
      *[' ,']*) bad "The URL must not contain spaces or commas."; continue ;;
    esac
    is_quotable "$url" || { bad "The URL must not contain a single quote."; continue; }
    DOMAIN=${url#*://}
    DOMAIN=${DOMAIN%%/*}
    case $DOMAIN in
      \[*\]*) DOMAIN="${DOMAIN%%]*}]" ;;
      *) DOMAIN=${DOMAIN%%:*} ;;
    esac
    if printf '%s\n' "$DOMAIN" | grep -Eq '^[A-Za-z0-9.-]+$|^\[[0-9A-Fa-f:]+\]$'; then break; fi
    bad "The host in the URL may only contain letters, digits, dots and dashes (or be a bracketed IPv6 address)."
  done
  set_quoted CORS_ORIGINS "$url"
  set_quoted PUBLIC_URL "$url"
  set_quoted PAISA_DOMAIN "$DOMAIN"
}

q_cloudflare() {
  _def=no
  [ "$(get_val BEHIND_CLOUDFLARE)" != "true" ] || _def=yes
  info ""
  info "3. Cloudflare"
  info "   Cloudflare can sit between your visitors and this server: the orange cloud next to the DNS record."
  info "   Say yes only if you use that for this domain. If unsure, say no."
  _label="   Behind the Cloudflare proxy (orange cloud)? (yes/no)"
  if [ "$DET_CF" = yes ]; then
    _def=yes
    info "   Detected: this domain already points to Cloudflare addresses, so the default is yes."
    _label="   Behind the Cloudflare proxy (orange cloud)? (yes/no)"
  fi
  read_more cloudflare.md
  ask "$_label" "$_def" PAISA_CLOUDFLARE
  if is_yes "$ANS"; then CF=true; else CF=false; fi
  set_val BEHIND_CLOUDFLARE "$CF"
}

q_proxy() {
  _def=$(get_val PROXY_MODE)
  [ -n "$_def" ] || _def=none
  info ""
  info "2. Reverse proxy"
  info "   A reverse proxy sits in front of Paisa and serves it over HTTPS."
  info "   If unsure and you have a domain, pick 1: Paisa brings its own Caddy (it needs ports 80 and 443)."
  info "     1  caddy   - the Caddy that comes with Paisa; gets HTTPS certificates by itself"
  info "     2  host    - a proxy you already run on this machine (nginx, Caddy, HAProxy, Traefik)"
  info "     3  docker  - a proxy you already run in another container (Nginx Proxy Manager, Traefik, ...)"
  info "     4  custom  - something else; you give its IP addresses"
  info "     5  none    - no proxy; Paisa listens on port 3426 directly (no HTTPS)"
  info "   Each choice has its own guide in docs/selfhost/: proxy-caddy-bundled.md, proxy-host.md, proxy-docker.md, proxy-none.md."
  read_more README.md
  pick PAISA_PROXY_MODE "$_def" caddy host docker custom none
  PROXY=$ANS
  case $PROXY:$url in
    none:https://*) echo "   Warning: with no proxy, Paisa serves plain HTTP; an https:// URL needs a proxy for HTTPS (choose 1 = caddy for automatic HTTPS)." ;;
  esac
  SOFT=""
  case $PROXY in
    host|docker)
      _sdef=$(get_val PROXY_SOFTWARE)
      if [ -z "$_sdef" ]; then _sdef=nginx; [ "$PROXY" != docker ] || _sdef=npm; fi
      info ""
      info "   Which proxy software do you run? Setup prints a ready config block for it."
      info "     1  nginx"
      info "     2  caddy"
      info "     3  haproxy"
      info "     4  traefik"
      info "     5  npm     - Nginx Proxy Manager (the web UI)"
      info "     6  other"
      read_more "proxy-$PROXY.md"
      pick PAISA_PROXY_SOFTWARE "$_sdef" nginx caddy haproxy traefik npm other
      SOFT=$ANS
      ;;
  esac
  BIND=0.0.0.0
  case $PROXY in
    none) TRUSTED="" ;;
    caddy) TRUSTED="172.28.255.250"; BIND=127.0.0.1 ;;
    host) TRUSTED="172.28.0.1"; BIND=127.0.0.1 ;;
    docker)
      _cur=$(get_val TRUSTED_PROXIES)
      [ "$(get_val PROXY_MODE)" = docker ] && [ "$_cur" != "172.28.0.1" ] || _cur=""
      _att=no
      [ -z "$_cur" ] || _att=yes
      info ""
      info "   How will your proxy container reach Paisa?"
      info "     1  Through this server's port 3426 (simplest; works for Nginx Proxy Manager)."
      info "     2  By joining Paisa's Docker network with a fixed IP (advanced)."
      info "   If unsure, pick 1."
      read_more proxy-docker.md
      if [ "$NONINT" -eq 1 ]; then
        ask "" "$_att" PAISA_DOCKER_ATTACHED
        if is_yes "$ANS"; then ATTACHED=yes; else ATTACHED=no; fi
      else
        [ "$_att" = yes ] && _attname=network || _attname="port 3426"
        pick PAISA_DOCKER_ATTACHED "$_attname" "port 3426" network
        if [ "$ANS" = network ]; then ATTACHED=yes; else ATTACHED=no; fi
      fi
      if [ "$ATTACHED" = yes ]; then
        info ""
        info "   Give the proxy container a fixed address on Paisa's network (inside 172.28.0.0/16,"
        info "   for example 172.28.255.240) and forward to paisa-frontend:3000. Paisa trusts only that address."
        while :; do
          ask "   The proxy container's fixed IPv4 address" "$_cur" PAISA_TRUSTED_PROXIES
          case $ANS in
            */*|*,*|*' '*) bad "Enter a single IPv4 address, not a range."; continue ;;
          esac
          if ! attached_ip_ok "$ANS"; then
            bad "The address must be inside 172.28.0.0/16 and not 172.28.0.0, 172.28.0.1 (gateway), 172.28.255.250 (bundled Caddy) or 172.28.255.255."
            continue
          fi
          if TRUSTED=$(cidr_list "$ANS"); then break; fi
          bad "Enter a valid IPv4 address."
        done
        BIND=127.0.0.1
      else
        TRUSTED="172.28.0.1"
        echo "   In your proxy, enter this upstream:"
        echo "     Forward host: this server's LAN IP: $(lan_ip_text)"
        echo "       (not localhost or 127.0.0.1: inside the proxy container that address is the proxy itself)"
        echo "     Port: $(app_port)     Scheme: http"
        echo "   Warning: Paisa will trust the Docker gateway, so port $(app_port) must not be reachable from other machines."
        echo "   Block it in your firewall, or set PAISA_BIND=127.0.0.1 in .env if your proxy can still reach it."
      fi
      ;;
    custom)
      _cur=$(get_val TRUSTED_PROXIES)
      [ "$_cur" != "172.28.0.1" ] || _cur=""
      info ""
      info "   Paisa must know your proxy's address, so it can trust the visitor address the proxy forwards."
      info "   Enter one or more IPs or CIDRs, comma separated (for example 10.0.0.5 or 10.0.0.0/24)."
      read_more proxy-host.md
      while :; do
        ask "   IPs/CIDRs of your proxy" "$_cur" PAISA_TRUSTED_PROXIES
        if TRUSTED=$(cidr_list "$ANS"); then break; fi
        bad "Enter valid IPv4/IPv6 addresses or CIDRs, comma separated."
      done
      ;;
  esac
}

# valid_mail_domain VALUE: a plain DNS name (letters, digits, dots, dashes; no IP-only or bracketed values).
valid_mail_domain() {
  printf '%s\n' "$1" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' || return 1
  case $1 in
    *..*) return 1 ;;
  esac
  return 0
}

# rec_row TYPE NAME CONTENT PROXY PRIORITY: one line of a DNS records table.
rec_row() { printf '   %-5s %-30s %-28s %-24s %s\n' "$1" "$2" "$3" "$4" "$5"; }

# mail_rows MAILDOMAIN MXHOST APPHOST CF: the DNS rows for mail on this server. A separate
# mail host (MXHOST differing from APPHOST) needs its own DNS-only A record.
mail_rows() {
  if [ "$2" != "$3" ]; then
    if [ "$4" = true ]; then _pr="DNS only (grey cloud)"; else _pr="-"; fi
    rec_row A "$2" "this server's public IP" "$_pr" "-"
  fi
  rec_row MX "$1" "$2" "-" "10"
}

q_mail() {
  if has_profile mail; then _def=local
  elif [ -n "$(get_val MAIL_INBOUND_TOKEN)" ]; then _def=cloudflare
  else _def=none; fi
  info ""
  info "5. Mail"
  info "   Paisa gives each user a private address like k3x9...@<mail domain>. Forward your bank and receipt"
  info "   mail there and Paisa reads it. Using your app domain ($DOMAIN) as the mail domain is fine."
  info "     1  local       - receive mail on this server (open TCP port 25 and add DNS records)"
  info "     2  cloudflare  - a Cloudflare Email Worker passes mail on; no open port, domain must be on Cloudflare"
  info "     3  none        - no mail for now; you can add it later by running ./setup.sh again"
  info "   If unsure, pick 3."
  read_more mail-local.md mail-cloudflare.md mail-forwarding.md
  pick PAISA_MAIL "$_def" local cloudflare none
  MAIL=$ANS
  MAIL_LOCAL=0
  if [ "$MAIL" = none ]; then
    set_val MAIL_DOMAIN ""
    set_val MAIL_INBOUND_TOKEN ""
    set_val MAIL_MX_HOST ""
    return 0
  fi
  # Mail is sealed and its attachments are processed with keys derived from SECRETS_KEY, which setup always generates.
  [ -n "$(get_val SECRETS_KEY)" ] || die "Mail needs SECRETS_KEY, but it is empty in .env."
  _mdef=$(get_val MAIL_DOMAIN)
  if [ -z "$_mdef" ]; then
    # The host of the public URL, unless that is an IP address (no MX record can point mail at those).
    _mdef=$DOMAIN
    printf '%s\n' "$_mdef" | grep -Eq '^[0-9.]+$|^\[' && _mdef=""
  fi
  info ""
  info "   Mail domain: the part after the @ in the private addresses."
  if [ "$MAIL" = local ]; then
    info "   Press Enter to use your app domain; no extra setup beyond the records below."
  else
    info "   It is the domain whose Cloudflare Email Routing sends to the Worker."
  fi
  while :; do
    ask "   Mail domain" "$_mdef" PAISA_MAIL_DOMAIN
    _m=$(printf '%s' "$ANS" | tr 'A-Z' 'a-z')
    _m=${_m%.}
    if valid_mail_domain "$_m"; then break; fi
    bad "Enter a domain name such as mail.example.com (letters, digits, dots and dashes)."
  done
  set_val MAIL_DOMAIN "$_m"
  if [ "$MAIL" = local ]; then
    MAIL_LOCAL=1
    set_val MAIL_INBOUND_TOKEN ""
    _pdef=$(get_val MAIL_SMTP_PORT)
    [ -n "$_pdef" ] || _pdef=25
    info ""
    info "   Other mail servers deliver to port 25. Change the port Paisa publishes only if 25 is taken on this machine."
    while :; do
      ask "   SMTP port to publish on this host" "$_pdef" PAISA_MAIL_SMTP_PORT
      case $ANS in
        ""|*[!0-9]*) bad "The port must be a number."; continue ;;
      esac
      if [ "$ANS" -ge 1 ] && [ "$ANS" -le 65535 ]; then break; fi
      bad "The port must be between 1 and 65535."
    done
    set_val MAIL_SMTP_PORT "$ANS"
    # Where the MX record points. With the Cloudflare proxy (or an IP-only URL) the app host
    # cannot be it, so a separate DNS-only mail host is used.
    _isip=0
    printf '%s\n' "$DOMAIN" | grep -Eq '^[0-9.]+$|^\[' && _isip=1
    if [ "$CF" = true ] || [ "$_isip" -eq 1 ]; then
      _mx="mail.$_m"
      # The app host itself must stay proxied (orange), so it cannot also be the grey mail host.
      [ "$_mx" != "$DOMAIN" ] || _mx="smtp.$_m"
    else _mx=$DOMAIN; fi
    set_val MAIL_MX_HOST "$_mx"
    echo "   Create these DNS records (Cloudflare: DNS > Records > Add record):"
    rec_row Type Name Content Proxy Priority
    mail_rows "$_m" "$_mx" "$DOMAIN" "$CF"
    if [ "$_mx" = "$DOMAIN" ]; then
      echo "   The MX record points at your app host, which already has an A record for this server."
    elif [ "$CF" = true ]; then
      echo "   The MX target must be DNS only (grey cloud): Cloudflare does not proxy mail. Your app host stays orange."
    else
      echo "   An MX record needs a host name, not an IP address, so it points at $_mx."
    fi
    echo "   Open TCP port 25 to this server. Many home internet providers block it: if yours does, choose 2 (cloudflare) instead."
    [ "$ANS" = 25 ] || echo "   Forward external TCP 25 to port $ANS on this server (other mail servers always deliver to 25)."
    dns_name_note
    echo "   Test it from another machine once Paisa runs: nc -vz $_mx 25"
    return 0
  fi
  set_val MAIL_MX_HOST ""
  _tok=$(get_val MAIL_INBOUND_TOKEN)
  if [ -z "$_tok" ]; then
    _tok=$(rand_hex 32)
    set_val MAIL_INBOUND_TOKEN "$_tok"
  fi
  _tok=""
  echo "   Set these in the Cloudflare Worker:"
  echo "     PAISA_INBOUND_URL = $url/api/mail/inbound"
  echo "     PAISA_INBOUND_TOKEN (secret) = the MAIL_INBOUND_TOKEN line in .env. It is not printed here."
  echo "   To set the secret without showing it, run this in deploy/cloudflare-email-worker/:"
  echo "     grep '^MAIL_INBOUND_TOKEN=' ../../.env | cut -d= -f2- | npx wrangler secret put PAISA_INBOUND_TOKEN"
  echo "   Full steps: docs/selfhost/mail-cloudflare.md"
}

# set_gpu nvidia|none: stores LLM_GPU and, for nvidia, adds the GPU compose override through
# COMPOSE_FILE so a plain `docker compose up -d` uses it. For none COMPOSE_FILE is removed.
set_gpu() {
  set_val LLM_GPU "$1"
  if [ "$1" = nvidia ]; then
    set_val COMPOSE_FILE "docker-compose.yml:docker-compose.gpu.yml"
  else
    del_val COMPOSE_FILE
  fi
}

# q_gpu: asked only for the local LLM. Never detected; the default is no.
q_gpu() {
  if [ "$(get_val LLM_GPU)" = nvidia ]; then _def=yes; else _def=no; fi
  case $(env_answer PAISA_LLM_GPU) in
    nvidia) PAISA_LLM_GPU=yes ;;
    none) PAISA_LLM_GPU=no ;;
  esac
  info ""
  info "   An NVIDIA graphics card makes the models much faster. Say yes only if Docker can already use it."
  info "   If unsure, say no. Paisa never detects this for you."
  read_more llm-gpu.md
  while :; do
    ask "   Is an NVIDIA GPU already set up for Docker (driver plus NVIDIA Container Toolkit, so \`docker run --rm --gpus all ubuntu nvidia-smi\` works)? (yes/no)" "$_def" PAISA_LLM_GPU
    case $ANS in
      [Yy]*|true) set_gpu nvidia; break ;;
      [Nn]*|false) set_gpu none; break ;;
      *) bad "Answer yes or no." ;;
    esac
  done
}

# set_local_llm: the values of the bundled local models (one llama-server router that serves
# the models "text" and "ocr"). Only for the local "yes" answer.
set_local_llm() {
  set_val LLM_BACKEND openai_compat
  set_val OPENAI_COMPAT_BASE_URL "http://llm:8080/v1"
  set_val OPENAI_COMPAT_API_KEY ""
  set_val OPENAI_COMPAT_MODEL "text"
  set_val OCR_BACKEND vlm
  set_val OCR_VLM_BASE_URL "http://llm:8080/v1"
  set_val OCR_VLM_MODEL "ocr"
  set_val OCR_VLM_PROMPT "Text Recognition:"
  set_val OCR_VLM_TIMEOUT 300
}

# migrate_local_llm: keep and update on a local install. Rewrites only the addresses and model
# names that an older layout (separate ocr server) got differently; every other setting stays.
migrate_local_llm() {
  set_val OPENAI_COMPAT_BASE_URL "http://llm:8080/v1"
  set_val OPENAI_COMPAT_MODEL "text"
  set_val OCR_VLM_BASE_URL "http://llm:8080/v1"
  set_val OCR_VLM_MODEL "ocr"
}

q_llm() {
  if has_profile llm; then _def=local
  elif [ "$(get_val LLM_BACKEND)" = "openai_compat" ]; then _def=remote
  else _def=""; fi
  if [ "$NONINT" -eq 1 ] && [ -z "$(env_answer PAISA_LLM)" ] && [ -z "$_def" ]; then
    die "PAISA_LLM (local or remote) is required without a terminal."
  fi
  [ -n "$_def" ] || _def=no
  [ "$_def" != local ] || _def=yes
  [ "$_def" != remote ] || _def=no
  info ""
  info "4. Language model"
  info "   Paisa uses a language model to read SMS, email and receipts."
  info "   Yes runs a small model on this server (about 4 GB RAM, a 2.5 GB download once)."
  info "   No uses an online service you have an account with (OpenRouter, OpenAI, ...). If unsure: yes with 6 GB RAM or more, otherwise no."
  read_more llm-local.md llm-remote.md
  while :; do
    ask "   Run the language model on this server? (yes/no)" "$_def" PAISA_LLM
    case $ANS in
      local) ANS=yes ;;
      remote) ANS=no ;;
    esac
    case $ANS in
      [Yy]*|[Nn]*|true|false) break ;;
      *) bad "Answer yes or no." ;;
    esac
  done
  if is_yes "$ANS"; then
    LLM_LOCAL=1
    set_local_llm
    q_gpu
    return 0
  fi
  LLM_LOCAL=0
  set_gpu none
  _url=$(get_val OPENAI_COMPAT_BASE_URL)
  case $_url in "http://llm:8080/v1") _url="" ;; esac
  [ -n "$_url" ] || _url="https://openrouter.ai/api/v1"
  info ""
  info "   Paisa needs three things from your service: its base URL, an API key and a model name."
  info "   The URL usually ends in /v1; the default is OpenRouter's."
  read_more llm-remote.md
  while :; do
    ask "   OpenAI-compatible base URL" "$_url" PAISA_LLM_URL
    case $ANS in
      http://?*|https://?*) ;;
      *) bad "The URL must start with http:// or https://."; continue ;;
    esac
    is_quotable "$ANS" || { bad "The URL must not contain a single quote."; continue; }
    llm_url=${ANS%/}
    break
  done
  while :; do
    ask_secret "   API key (hidden; blank keeps the current key or none)" PAISA_LLM_KEY
    is_quotable "$ANS" || { bad "The key must not contain a single quote or newline."; continue; }
    llm_key=$ANS
    break
  done
  _model=$(get_val OPENAI_COMPAT_MODEL)
  case $_model in "text"|"qwen3.5-2b"|"your-model-name") _model="" ;; esac
  while :; do
    ask "   Model name" "$_model" PAISA_LLM_MODEL
    [ -n "$ANS" ] || { bad "A model name is required."; continue; }
    is_quotable "$ANS" || { bad "The model name must not contain a single quote."; continue; }
    llm_model=$ANS
    break
  done
  if [ -z "$llm_key" ]; then
    llm_key=$(get_val OPENAI_COMPAT_API_KEY)
    case $llm_key in "your-api-key-here") llm_key="" ;; esac
  fi
  set_val LLM_BACKEND openai_compat
  set_quoted OPENAI_COMPAT_BASE_URL "$llm_url"
  set_quoted OPENAI_COMPAT_API_KEY "$llm_key"
  set_quoted OPENAI_COMPAT_MODEL "$llm_model"
  set_val OCR_BACKEND paddle
  llm_key=""
}

# q_email: optional server email (set-password links and sign-in alerts). Skipped by default. No password ever goes
# in an email; the relay or provider can read what Paisa sends.
q_email() {
  if [ -n "$(get_val SMTP_HOST)" ]; then _def=yes; else _def=no; fi
  info ""
  info "6. Server email (optional)"
  info "   Paisa can email people a link to choose their password and tell them about a sign-in from a new device."
  info "   It needs an SMTP server (your provider's, or a relay). No password is ever sent by email. If unsure: no."
  read_more README.md
  pick PAISA_SMTP "$_def" yes no
  if [ "$ANS" = no ]; then
    set_val SMTP_HOST ""
    set_val SMTP_FROM ""
    set_val SMTP_USER ""
    set_val SMTP_PASSWORD ""
    return 0
  fi
  _h=$(get_val SMTP_HOST)
  while :; do
    ask "   SMTP host" "$_h" PAISA_SMTP_HOST
    case $ANS in ""|*[!A-Za-z0-9.-]*) bad "Enter a host name such as smtp.example.com."; continue ;; esac
    break
  done
  set_quoted SMTP_HOST "$ANS"
  _p=$(get_val SMTP_PORT)
  [ -n "$_p" ] || _p=587
  while :; do
    ask "   SMTP port" "$_p" PAISA_SMTP_PORT
    case $ANS in ""|*[!0-9]*) bad "The port must be a number."; continue ;; esac
    break
  done
  set_val SMTP_PORT "$ANS"
  info "     1  starttls  - upgrade to TLS on the usual submission port 587"
  info "     2  tls       - TLS from the start (port 465)"
  info "     3  none      - no encryption (only for a relay on this machine)"
  _s=$(get_val SMTP_SECURITY)
  [ -n "$_s" ] || _s=starttls
  pick PAISA_SMTP_SECURITY "$_s" starttls tls none
  set_val SMTP_SECURITY "$ANS"
  _u=$(get_val SMTP_USER)
  ask "   SMTP user (blank = no login)" "$_u" PAISA_SMTP_USER
  if [ -n "$ANS" ]; then
    is_quotable "$ANS" || die "The SMTP user must not contain a single quote."
  fi
  set_quoted SMTP_USER "$ANS"
  ask_secret "   SMTP password (hidden; blank keeps the saved one)" PAISA_SMTP_PASSWORD
  if [ -n "$ANS" ]; then
    is_quotable "$ANS" || die "The SMTP password must not contain a single quote."
    set_quoted SMTP_PASSWORD "$ANS"
    ANS=""
  fi
  _f=$(get_val SMTP_FROM)
  while :; do
    ask "   Send from (for example Paisa <paisa@$DOMAIN>)" "$_f" PAISA_SMTP_FROM
    [ -n "$ANS" ] || { bad "Enter the sender address."; continue; }
    is_quotable "$ANS" || { bad "The address must not contain a single quote."; continue; }
    break
  done
  set_quoted SMTP_FROM "$ANS"
  _v=$(get_val SMTP_VERIFY_CERT)
  [ -n "$_v" ] || _v=true
  ask "   Check the server's TLS certificate (true or false; false for a relay with a self-signed one)" "$_v" PAISA_SMTP_VERIFY_CERT
  case $ANS in false|False|FALSE|no|0) set_val SMTP_VERIFY_CERT false ;; *) set_val SMTP_VERIFY_CERT true ;; esac
}

q_admin() {
  info ""
  info "7. Admin password"
  info "   You sign in as \"admin\" with this password, and must choose your own username and password at first login."
  info "   Leave it blank for a random one, shown once at the end. At least 8 characters."
  read_more README.md
  while :; do
    ask_secret "   Admin password (hidden; blank = random)" PAISA_ADMIN_PASSWORD
    [ -n "$ANS" ] || return 0
    is_quotable "$ANS" || { bad "The password must not contain a single quote."; continue; }
    if [ "${#ANS}" -lt 8 ]; then bad "The password must be at least 8 characters."; continue; fi
    set_quoted ADMIN_PASSWORD "$ANS"
    ANS=""
    echo "   Set ADMIN_PASSWORD."
    return 0
  done
}

# questions: asks everything and writes the answers to .env.
questions() {
  CF=false; PROXY=none; TRUSTED=""; LLM_LOCAL=0; BIND=0.0.0.0; MAIL=none; MAIL_LOCAL=0
  q_url
  detect_setup
  q_proxy
  q_cloudflare
  if [ "$CF" = true ] && [ "$PROXY" = none ]; then
    echo "   Warning: Cloudflare does not proxy port 3426, so visitors cannot reach Paisa this way."
    echo "   The bundled Caddy (proxy choice 1) serves ports 80/443, which Cloudflare does proxy."
  fi
  q_llm
  q_mail
  q_email

  set_val PROXY_MODE "$PROXY"
  set_val PROXY_SOFTWARE "$SOFT"
  set_val TRUSTED_PROXIES "$TRUSTED"
  if [ "$CF" = true ]; then
    if [ -n "$CF_CACHE" ]; then cf_list=$CF_CACHE; else cf_list=$(fetch_cf_ranges) || die "Could not determine Cloudflare's IP ranges."; fi
    set_val TRUSTED_PROXIES_CF "$cf_list"
    if [ "$PROXY" = caddy ]; then
      set_quoted CADDY_TRUSTED_PROXIES "$(printf '%s' "$cf_list" | tr ',' ' ')"
    else
      set_val CADDY_TRUSTED_PROXIES ""
    fi
  else
    set_val TRUSTED_PROXIES_CF ""
    set_val CADDY_TRUSTED_PROXIES ""
  fi
  set_val PAISA_BIND "$BIND"
  profiles=""
  [ "$PROXY" != caddy ] || profiles="caddy"
  if [ "$LLM_LOCAL" -eq 1 ]; then profiles="${profiles:+$profiles,}llm"; fi
  if [ "$MAIL_LOCAL" -eq 1 ]; then profiles="${profiles:+$profiles,}mail"; fi
  set_val COMPOSE_PROFILES "$profiles"
  echo "Saved your answers to .env."
}

show_answers() {
  _sw=$(get_val PROXY_SOFTWARE)
  echo "Current answers in .env:"
  echo "  Public URL:       $(get_val CORS_ORIGINS)"
  echo "  Cloudflare proxy: $(get_val BEHIND_CLOUDFLARE)"
  echo "  Reverse proxy:    $(get_val PROXY_MODE)${_sw:+ ($_sw)} (trusted: $(get_val TRUSTED_PROXIES))"
  if has_profile llm; then echo "  LLM:              local models (profile llm), NVIDIA GPU: $(get_val LLM_GPU | sed 's/^nvidia$/yes/; s/^none$/no/; s/^$/no/')"
  elif [ "$(get_val LLM_BACKEND)" = "openai_compat" ]; then echo "  LLM:              remote, $(get_val OPENAI_COMPAT_BASE_URL)"
  else echo "  LLM:              default ($(get_val LLM_BACKEND))"; fi
  if has_profile mail; then echo "  Mail:             received on this server for $(get_val MAIL_DOMAIN) (profile mail)"
  elif [ -n "$(get_val MAIL_INBOUND_TOKEN)" ]; then echo "  Mail:             Cloudflare Email Worker for $(get_val MAIL_DOMAIN)"
  else echo "  Mail:             off"; fi
}

# --- origin instructions and public URL check -------------------------------------------

# env_domain: the host of the public URL in .env (no port, no brackets handling needed here).
url_host() {
  _h=${1#*://}
  _h=${_h%%/*}
  case $_h in
    \[*\]*) _h="${_h%%]*}]" ;;
    *) _h=${_h%%:*} ;;
  esac
  printf '%s' "$_h"
}

# is_local_host HOST: localhost and loopback addresses, which no public check can reach.
is_local_host() {
  case $1 in
    localhost|127.0.0.1|'[::1]') return 0 ;;
  esac
  return 1
}

# origin_url: the public URL from .env (the first one when several are listed).
origin_url() {
  _u=$(get_val CORS_ORIGINS | cut -d, -f1)
  _u=${_u%/}
  printf '%s' "${_u:-http://localhost:3426}"
}

app_port() {
  _p=$(get_val PAISA_PORT)
  printf '%s' "${_p:-3426}"
}

# upstream_text: where your own proxy must forward to, from the answers in .env.
upstream_text() {
  case $(get_val PROXY_MODE) in
    docker)
      if [ "$(get_val TRUSTED_PROXIES)" != "172.28.0.1" ]; then echo "paisa-frontend:3000"
      else
        _lip=$(lan_ips)
        _lip=${_lip%% *}
        [ -n "$_lip" ] || _lip="<LAN IP of this server>"
        echo "$_lip:$(app_port)"
      fi
      ;;
    *) echo "127.0.0.1:$(app_port)" ;;
  esac
}

# proxy_block SOFTWARE DOMAIN UPSTREAM [SCHEME]: the config for your own proxy. The same text is in
# docs/selfhost/proxy-*.md (with paisa.example.com and 127.0.0.1:3426); keep them in step.
proxy_block() {
  case $1 in
    nginx)
      cat <<'EOF'
server {
    @LISTEN@
    server_name @DOMAIN@;
    @CERT@
    location / {
        proxy_pass http://@UP@;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 25m;
    }
}
EOF
      ;;
    caddy)
      cat <<'EOF'
@DOMAIN@ {
    reverse_proxy @UP@
}
EOF
      ;;
    haproxy)
      cat <<'EOF'
# in your https frontend: use_backend paisa if { hdr(host) -i @DOMAIN@ }
backend paisa
    option forwardfor
    http-request set-header X-Forwarded-Proto https
    server app @UP@
EOF
      ;;
    traefik)
      cat <<'EOF'
# dynamic configuration (file provider)
http:
  routers:
    paisa:
      rule: Host(`@DOMAIN@`)
      entryPoints: [websecure]
      tls: {}
      service: paisa
  services:
    paisa:
      loadBalancer:
        servers:
          - url: http://@UP@
EOF
      ;;
  esac | if [ "${4:-https}" = http ]; then
    sed "/@CERT@/d; s|@LISTEN@|listen 80;|; s|@DOMAIN@|$2|g; s|@UP@|$3|g"
  else
    sed "s|@CERT@|# ssl_certificate ... (for example from certbot)|; s|@LISTEN@|listen 443 ssl;|; s|@DOMAIN@|$2|g; s|@UP@|$3|g"
  fi
}

# forward_lines SOFTWARE: the header lines your proxy must send (for the client IP warning).
forward_lines() {
  case $1 in
    nginx)
      echo "     proxy_set_header Host \$host;"
      echo "     proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;"
      echo "     proxy_set_header X-Forwarded-Proto \$scheme;"
      ;;
    caddy) echo "     Caddy sends them itself. Behind Cloudflare it needs trusted_proxies for the Cloudflare ranges (see the Cloudflare guide)." ;;
    haproxy)
      echo "     option forwardfor"
      echo "     http-request set-header X-Forwarded-Proto https"
      ;;
    traefik) echo "     Traefik sends them by default. Behind Cloudflare set forwardedHeaders.trustedIPs to the Cloudflare ranges." ;;
    npm) echo "     Nginx Proxy Manager sends them by default. Remove any custom config that overrides X-Forwarded-For." ;;
    *) echo "     Send Host, X-Forwarded-For (the visitor's address) and X-Forwarded-Proto (https)." ;;
  esac
}

# print_instructions: the records and settings to create at the domain, the firewall and the
# proxy before Paisa is reachable. Reads everything from .env.
print_instructions() {
  _url=$(origin_url)
  _dom=$(url_host "$_url")
  _mode=$(get_val PROXY_MODE)
  _soft=$(get_val PROXY_SOFTWARE)
  _cflabel=$_soft
  [ -n "$_soft" ] || { _soft=other; _cflabel="your proxy"; }
  _port=$(app_port)
  _up=$(upstream_text)
  _cf=$(get_val BEHIND_CLOUDFLARE)
  _isip=0
  printf '%s\n' "$_dom" | grep -Eq '^[0-9.]+$|^\[' && _isip=1
  _mail=0
  has_profile mail && _mail=1
  _n=1
  echo
  echo "Records and settings to create"
  echo "(The same list, with more detail, is in docs/selfhost/README.md under \"DNS records\".)"
  echo
  echo "$_n. DNS records at your DNS provider (Cloudflare: DNS > Records > Add record)"
  if [ "$_isip" -eq 1 ] && [ "$_mail" -eq 0 ]; then
    echo "   None: the URL uses an IP address."
  else
    rec_row Type Name Content Proxy Priority
    if [ "$_isip" -eq 0 ]; then
      if [ "$_cf" = true ]; then _pr="Proxied (orange cloud)"; else _pr="-"; fi
      rec_row A "$_dom" "this server's public IP" "$_pr" "-"
    fi
    if [ "$_mail" -eq 1 ]; then
      _mdom=$(get_val MAIL_DOMAIN)
      _mx=$(get_val MAIL_MX_HOST)
      [ -n "$_mx" ] || _mx=$_dom
      mail_rows "$_mdom" "$_mx" "$_dom" "$_cf"
    fi
    echo "   Add an AAAA record the same way if the server has IPv6."
    dns_name_note
  fi
  _n=$((_n + 1))
  echo
  case $_mode in
    caddy) echo "$_n. Ports to open on the firewall: 80 and 443 (TCP) and 443 (UDP). The bundled Caddy gets the certificate itself." ;;
    none)
      echo "$_n. Ports to open on the firewall: $_port (TCP)."
      echo "   Warning: without HTTPS the Inbox cannot decrypt mail, and logins cross the network unencrypted."
      ;;
    *) echo "$_n. Ports to open on the firewall: 80 and 443 (80 is needed for Let's Encrypt HTTP challenges)." ;;
  esac
  if [ "$_mail" -eq 1 ]; then
    _sp=$(get_val MAIL_SMTP_PORT)
    if [ "${_sp:-25}" = 25 ]; then echo "   Also 25 (TCP) for mail; many home providers block 25. Test: nc -vz ${_mx:-$_dom} 25"
    else echo "   Forward external TCP 25 to port $_sp on this server for mail. Test: nc -vz ${_mx:-$_dom} 25"; fi
  fi
  _n=$((_n + 1))
  if [ "$_cf" = true ] && [ "$_mode" != none ]; then
    echo
    echo "$_n. Cloudflare SSL/TLS mode (SSL/TLS > Overview): Full, or Full (strict) when the origin has a valid certificate."
    echo "   Never Flexible: it causes a redirect loop. Read more: docs/selfhost/cloudflare.md"
    _n=$((_n + 1))
  fi
  echo
  case $_mode in
    host|docker)
      echo "$_n. Proxy config for $_cflabel, forwarding to $_up:"
      case $_soft in
        nginx|caddy|haproxy|traefik)
          proxy_block "$_soft" "$_dom" "$_up" "${_url%%:*}" | sed 's/^/     /'
          ;;
        npm)
          echo "     Details tab: domain $_dom, scheme http, Forward Hostname/IP ${_up%:*}, Forward Port ${_up##*:}. Turn on Websockets Support."
          case $_up in
            paisa-frontend*) ;;
            *) echo "     (Use this server's LAN IP: localhost or 127.0.0.1 inside the proxy container is the proxy itself.)" ;;
          esac
          echo "     SSL tab: a Let's Encrypt certificate (behind Cloudflare use the DNS challenge, or a Cloudflare Origin Certificate), then Force SSL."
          ;;
        *) echo "     Forward $_dom to http://$_up and send Host, X-Forwarded-For and X-Forwarded-Proto." ;;
      esac
      ;;
    custom) echo "$_n. Proxy config: forward $_dom to http://$_up and send Host, X-Forwarded-For and X-Forwarded-Proto." ;;
    caddy) echo "$_n. Proxy config: none needed, the bundled Caddy is already set up for $_dom." ;;
    *) echo "$_n. Proxy config: none; nothing sits in front of Paisa." ;;
  esac
  if [ "$_cf" = true ] && [ "$_mode" = host ]; then
    case $_soft in
      caddy) echo "   Behind Cloudflare, Caddy needs trusted_proxies static <ranges from TRUSTED_PROXIES_CF in .env> in its global servers block." ;;
      traefik) echo "   Behind Cloudflare, set forwardedHeaders.trustedIPs on the entrypoint to the ranges in TRUSTED_PROXIES_CF in .env." ;;
    esac
  fi
  case $_mode in
    host|custom) _pg=proxy-host.md ;;
    docker) _pg=proxy-docker.md ;;
    caddy) _pg=proxy-caddy-bundled.md ;;
    *) _pg=proxy-none.md ;;
  esac
  echo
  echo "All guides: docs/selfhost/README.md in this folder, or $(guide_url README.md)"
  echo "Proxy guide: docs/selfhost/$_pg"
}

# probe URL: one GET with a 15 s limit. Redirects are not followed and proxy environment
# variables are ignored. Sets P_KIND (resp, dns, conn, tls, other, nocli), P_CODE (resp only),
# P_LOC (redirect target), P_BODY (resp only, first 4 KB) and P_NOTE.
probe() {
  P_KIND=other; P_CODE=""; P_LOC=""; P_BODY=""; P_NOTE=""
  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    P_KIND=nocli
    return 0
  fi
  _f=$(mktemp)
  _rc=0
  if command -v curl >/dev/null 2>&1; then
    _w=$(curl -sS --noproxy '*' --max-time 15 -o "$_f" -w '%{http_code} %{redirect_url}' "$1" 2>/dev/null) || _rc=$?
    P_CODE=${_w%% *}
    P_LOC=${_w#* }
    [ "$P_LOC" != "$_w" ] || P_LOC=""
    case $_rc in
      0) P_KIND=resp ;;
      6) P_KIND=dns ;;
      7|52|55|56) P_KIND=conn; P_NOTE="connection refused or reset" ;;
      28) P_KIND=conn; P_NOTE="timed out" ;;
      35|51|53|54|58|59|60|64|66|77|80|82|83|90|91) P_KIND=tls ;;
      *) P_KIND=other; P_NOTE="curl error $_rc" ;;
    esac
  else
    _e=$(mktemp)
    wget -q -S --no-proxy -T 15 --max-redirect=0 -O "$_f" "$1" 2>"$_e" || _rc=$?
    P_CODE=$(sed -n 's/^ *HTTP\/[0-9.]* \([0-9][0-9][0-9]\).*/\1/p' "$_e" | tail -n 1)
    P_LOC=$(sed -n 's/^ *[Ll]ocation: *\(.*[^[:space:]]\)[[:space:]]*$/\1/p' "$_e" | tail -n 1)
    rm -f "$_e"
    case $_rc in
      0) P_KIND=resp; [ -n "$P_CODE" ] || P_CODE=200 ;;
      5) P_KIND=tls ;;
      4)
        P_KIND=conn; P_NOTE="connection failed"
        _wh=$(url_host "$1")
        if ! printf '%s' "$_wh" | grep -Eq '^[0-9.]+$|^\['; then
          if [ -z "$(resolve_host "$_wh")" ]; then P_KIND=dns; fi
        fi
        ;;
      *) if [ -n "$P_CODE" ]; then P_KIND=resp; else P_KIND=other; P_NOTE="wget error $_rc"; fi ;;
    esac
  fi
  if [ "$P_KIND" = resp ]; then P_BODY=$(dd if="$_f" bs=4096 count=1 2>/dev/null | tr -d '\0' || true); fi
  rm -f "$_f"
  return 0
}

# json_str KEY: the string value of KEY in the JSON text in $P_BODY.
json_str() {
  printf '%s' "$P_BODY" | sed -n "s/.*\"$1\"[[:space:]]*:[[:space:]]*\"\\([^\"]*\\)\".*/\\1/p" | head -n 1
}

# body_ok TOKEN: P_BODY is the setup-check answer of Paisa for this token.
body_ok() {
  [ "$P_CODE" = 200 ] || return 1
  [ "$(json_str service)" = paisa ] || return 1
  [ "$(json_str token)" = "$1" ] || return 1
}

# ip_in_list IP LIST: yes/no/unknown, LIST comma separated addresses or CIDRs.
ip_in_list() {
  [ -n "$2" ] || { echo no; return 0; }
  printf '%s\n' "$1" | all_in_cidrs "$2"
}

# client_ip_verdict IP: prints one of ok, proxy (a proxy address), cf (a Cloudflare address).
client_ip_verdict() {
  [ -n "$1" ] || { echo noip; return 0; }
  case $1 in
    127.*|::1) echo proxy; return 0 ;;
    172.1[6-9].*|172.2[0-9].*|172.3[01].*) echo proxy; return 0 ;;
  esac
  [ "$(ip_in_list "$1" "$(get_val TRUSTED_PROXIES)")" != yes ] || { echo proxy; return 0; }
  if [ "$(get_val BEHIND_CLOUDFLARE)" = true ] && [ "$(ip_in_list "$1" "$(get_val TRUSTED_PROXIES_CF)")" = yes ]; then
    echo cf; return 0
  fi
  echo ok
}

# check_hint: the ports and the upstream that matter for this setup, for failure messages.
check_ports() {
  case $(get_val PROXY_MODE) in
    caddy) echo "80 and 443" ;;
    none) app_port ;;
    *) echo "the ports your proxy listens on (443 for an https URL, 80 for http)" ;;
  esac
}

# run_check: the whole check. Returns 0 when the public URL works, 1 otherwise.
run_check() {
  _url=$(origin_url)
  _dom=$(url_host "$_url")
  _mode=$(get_val PROXY_MODE)
  _soft=$(get_val PROXY_SOFTWARE)
  [ -n "$_soft" ] || _soft=other
  _port=$(app_port)
  if command -v openssl >/dev/null 2>&1; then _tok=$(rand_hex 8); else _tok="t$(date +%s)$$"; fi
  echo "Checking that $_url reaches this Paisa ..."
  probe "http://127.0.0.1:$_port/api/setup-check?token=$_tok"
  if [ "$P_KIND" = nocli ]; then
    echo "Neither curl nor wget is installed, so the public URL cannot be tested. Install one and run ./setup.sh check."
    return 1
  fi
  if [ "$P_KIND" != resp ] || ! body_ok "$_tok"; then
    echo "Paisa is not answering locally on 127.0.0.1:$_port. Containers:"
    docker compose ps 2>&1 || true
    echo "Look at the logs with: docker compose logs --tail 50 backend frontend"
    return 1
  fi
  echo "Paisa answers locally."
  _wait=${PAISA_CHECK_WAIT:-90}
  case $_wait in ""|*[!0-9]*) _wait=90 ;; esac
  _start=$(date +%s)
  while :; do
    probe "$_url/api/setup-check?token=$_tok"
    [ "$P_KIND" != nocli ] || { echo "Neither curl nor wget is installed, so the public URL cannot be tested. Install one and run ./setup.sh check."; return 1; }
    _retry=0
    if [ "$_mode" = caddy ]; then
      case $P_KIND in
        tls|conn) _retry=1 ;;
        resp) case $P_CODE in 521|522|525|526) _retry=1 ;; esac ;;
      esac
    fi
    _left=$((_wait - ($(date +%s) - _start)))
    if [ "$_retry" -eq 1 ] && [ "$_left" -gt 0 ]; then
      echo "Not reachable yet (the certificate may still be issuing). Retrying ..."
      if [ "$_left" -gt 5 ]; then sleep 5; else sleep "$_left"; fi
      continue
    fi
    break
  done
  _addrs=""
  if ! printf '%s' "$_dom" | grep -Eq '^[0-9.]+$|^\['; then _addrs=$(resolve_host "$_dom" | paste -sd' ' - || true); fi
  case $P_KIND in
    dns)
      echo "The name $_dom does not resolve."
      echo "Resolved addresses: ${_addrs:-none}."
      echo "Create an A record for $_dom pointing to this server's public IP. With the Cloudflare proxy on, Cloudflare addresses are expected here."
      return 1
      ;;
    conn)
      echo "Could not connect to $_url ($P_NOTE)."
      [ -z "$_addrs" ] || echo "$_dom resolves to: $_addrs."
      echo "Nothing is listening there, or a firewall blocks it. Open $(check_ports) on the server."
      return 1
      ;;
    tls)
      echo "The TLS handshake with $_url failed: the certificate is missing or invalid."
      if [ "$_mode" = caddy ]; then echo "The bundled Caddy may still be requesting it. Check: docker compose logs caddy"; fi
      if [ "$(get_val BEHIND_CLOUDFLARE)" = true ]; then echo "Cloudflare: check the SSL/TLS mode (Full or Full (strict), never Flexible)."; fi
      return 1
      ;;
    resp) ;;
    *)
      echo "The request to $_url failed ($P_NOTE)."
      return 1
      ;;
  esac
  if body_ok "$_tok"; then
    echo "Public URL works."
    _ip=$(json_str client_ip)
    case $(client_ip_verdict "$_ip") in
      noip) echo "Warning: could not read the client IP from the answer, so X-Forwarded-For was not checked." ;;
      proxy)
        echo "Warning: Paisa sees the visitor as $_ip, an address of your proxy. X-Forwarded-For does not arrive or is not trusted."
        echo "Every visitor then shares one login rate limit. Make your proxy send these headers:"
        forward_lines "$_soft"
        echo "TRUSTED_PROXIES in .env is \"$(get_val TRUSTED_PROXIES)\"; it must list your proxy's address as Paisa sees it. Then run: docker compose up -d"
        if [ "$_mode" = caddy ]; then echo "With the bundled Caddy on Docker Desktop this is expected (see $(guide_url proxy-caddy-bundled.md))."; fi
        ;;
      cf)
        echo "Warning: Paisa sees the visitor as $_ip, a Cloudflare address. Cloudflare's X-Forwarded-For is not trusted end to end."
        echo "Make sure TRUSTED_PROXIES_CF in .env holds the Cloudflare ranges (run ./setup.sh and change answers) and your proxy passes the header. Guide: $(guide_url cloudflare.md)"
        echo "Your proxy must send these headers:"
        forward_lines "$_soft"
        ;;
      *) echo "Client IP passes through correctly." ;;
    esac
    return 0
  fi
  case $P_CODE in
    301|302|303|307|308)
      echo "The URL redirects to ${P_LOC:-another address}."
      case $_url:$P_LOC in
        http://*:https://"$_dom"|http://*:https://"$_dom"/*|http://*:https://"$_dom":*)
          echo "Set the public URL to https://$_dom (run ./setup.sh, choose change)."
          ;;
      esac
      ;;
    525|526)
      echo "Got HTTP $P_CODE: the origin certificate is missing or invalid."
      echo "Wait for Caddy to get its certificate (docker compose logs caddy), and make sure the Cloudflare SSL/TLS mode is not Flexible."
      ;;
    502|504|52[0-9])
      echo "Got HTTP $P_CODE: the proxy cannot reach Paisa."
      case $_mode in
        caddy) echo "Check that the bundled Caddy is running: docker compose logs caddy" ;;
        none) echo "Nothing should sit in front; check what answers on $_dom." ;;
        *) echo "Your proxy must forward to $(upstream_text)." ;;
      esac
      ;;
    *)
      echo "Got HTTP $P_CODE with an unexpected answer: $_dom points to something else, or the proxy sends the request to another service."
      [ -z "$_addrs" ] || echo "$_dom resolves to: $_addrs."
      ;;
  esac
  return 1
}

# origin_check: run the check; after a failure ask what to do (interactive). EXPLICIT=1:
# ./setup.sh check or menu option 4. Returns 0, or 1 only for a failed explicit
# non-interactive check.
origin_check() {
  _d=$(url_host "$(origin_url)")
  if is_local_host "$_d" && [ "${PAISA_CHECK_FORCE:-0}" != 1 ]; then
    [ "$1" != explicit ] || echo "The public URL is local ($(origin_url)): nothing to check."
    return 0
  fi
  if [ "$NONINT" -eq 1 ] && [ "$1" != explicit ] && [ "${PAISA_CHECK_ORIGIN:-0}" != 1 ]; then return 0; fi
  echo
  while :; do
    if run_check; then return 0; fi
    if [ "$NONINT" -eq 1 ]; then
      echo "The check failed. Fix the issue above and run: ./setup.sh check"
      [ "$1" = explicit ] && return 1
      return 0
    fi
    while :; do
      ask "[r]etry, [i]nstructions again, [s]kip" "r" PAISA_CHECK_ACTION
      case $ANS in
        r|R|retry) break ;;
        i|I|instructions) print_instructions ;;
        s|S|skip)
          echo "Skipped. Paisa keeps running. Run ./setup.sh check when your domain and proxy are ready."
          return 0
          ;;
        *) echo "Type r, i or s." ;;
      esac
    done
  done
}

# --- update ----------------------------------------------------------------------------

# latest_tag: tag_name of the latest GitHub release, empty when it cannot be read.
latest_tag() {
  _slug=${PAISA_REPO:-https://github.com/Adarshb2000/dhan.git}
  _slug=${_slug%.git}
  _slug=${_slug#https://github.com/}
  _api="https://api.github.com/repos/$_slug/releases/latest"
  if command -v curl >/dev/null 2>&1; then _json=$(curl -fsSL --max-time 15 "$_api" 2>/dev/null || true)
  elif command -v wget >/dev/null 2>&1; then _json=$(wget -qO- -T 15 "$_api" 2>/dev/null || true)
  else _json=""; fi
  printf '%s' "$_json" | sed -n 's/.*"tag_name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1
}

# install_bundle_files SRC: copy the unpacked bundle over the current folder. The bundle
# holds no .env and no data. setup.sh is replaced through a new file and mv, so this running
# shell keeps reading the old one.
install_bundle_files() {
  cp "$1/setup.sh" ./setup.sh.new
  chmod 755 ./setup.sh.new
  rm -f "$1/setup.sh"
  cp -R "$1/." ./
  mv ./setup.sh.new ./setup.sh
}

do_update() {
  _cur=$(get_val PAISA_VERSION)
  if [ "$NONINT" -eq 0 ] || [ -z "${PAISA_REF:-}" ]; then
    _latest=$(latest_tag)
    _def=${_latest:-$_cur}
  fi
  if [ "$NONINT" -eq 0 ]; then
    if [ -n "$_latest" ]; then echo "Latest release: $_latest (installed: ${_cur:-unknown})."
    else echo "Could not look up the latest release (installed: ${_cur:-unknown})."; fi
    ask "Release tag to update to" "${PAISA_REF:-$_def}" PAISA_REF
    _ref=$ANS
  else
    _ref=${PAISA_REF:-$_def}
  fi
  [ -n "$_ref" ] || die "No release tag to update to. Non-interactive: set PAISA_REF=<tag>."
  case $_ref in
    v[0-9]*) ;;
    *) die "Invalid release tag: $_ref (releases are named like v1.2.0)." ;;
  esac
  case $_ref in
    *[!A-Za-z0-9._-]*) die "Invalid release tag: $_ref" ;;
  esac
  _repo=${PAISA_REPO:-https://github.com/Adarshb2000/dhan.git}
  _url=${PAISA_BUNDLE_URL:-${_repo%.git}/releases/download/$_ref/paisa-deploy.tar.gz}
  _work=$(mktemp -d)
  trap 'rm -rf "$_work"; cleanup' EXIT
  echo "Downloading Paisa $_ref ..."
  fetch_bundle "$_url" "$_work" || exit 1
  if [ "$(cat "$_work/paisa/VERSION")" != "$_ref" ]; then
    _got=$(cat "$_work/paisa/VERSION")
    die "The bundle is for $_got, not $_ref. Nothing was changed."
  fi
  install_bundle_files "$_work/paisa"
  rm -rf "$_work"
  trap cleanup EXIT
  set_val PAISA_VERSION "$_ref"
  echo "Updated the program files to $_ref. Re-running setup with the new version."
  PAISA_REF=$_ref PAISA_ACTION=keep PAISA_UPDATED=1 exec sh ./setup.sh
}

if [ "${PAISA_TEST_CLASSIFY:-0}" = "1" ]; then classify_services; exit 0; fi

# instructions_step: interactive only, and only for a public URL: show what to set up at the
# domain and the proxy, then wait for Enter.
instructions_step() {
  [ "$NONINT" -eq 0 ] || return 0
  is_local_host "$(url_host "$(origin_url)")" && return 0
  print_instructions
  echo
  printf 'Press Enter when this is done (you can also do it later and run ./setup.sh check). '
  IFS= read -r ANS </dev/tty || ANS=""
}

if [ "${1:-}" = check ]; then
  [ -f .env ] || die ".env not found. Run ./setup.sh first."
  [ -z "$(get_val CORS_ORIGINS)" ] && die "CORS_ORIGINS is not set in .env. Run ./setup.sh first."
  origin_check explicit
  exit $?
fi

# --- main ------------------------------------------------------------------------------

if [ "$NONINT" -eq 0 ] && [ ! -f .env ] && [ "${PAISA_UPDATED:-0}" != "1" ]; then
  cat <<EOF
Before you start

You need:
  - a domain name, for example paisa.example.com
  - access to its DNS settings (for example in Cloudflare)
  - the ports to open on this server: 80 and 443, plus 25 if Paisa receives your mail
  - about 10 minutes

Every guide is in $(pwd)/docs/selfhost/ (start with README.md) and online:
  $(guide_url README.md)
Each question tells you which guide has more detail ("Read more").
Press Ctrl-C at any time; nothing is started until the last question.

EOF
fi

preflight

if [ ! -f .env ]; then
  [ -f .env.example ] || die ".env.example not found; run this from the repository."
  cp .env.example .env
  chmod 600 .env
  NEW_ENV=1
  echo "Created .env from .env.example."
else
  chmod 600 .env 2>/dev/null || true
  NEW_ENV=0
fi

# An empty COMPOSE_FILE= (written by an earlier version) makes every docker compose command fail.
if [ -z "$(get_val COMPOSE_FILE)" ]; then del_val COMPOSE_FILE; fi

# Generated secrets are hex or URL-safe base64 only (no $, #, quotes or spaces), so they
# are safe unquoted. Anything a person types is written single-quoted.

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
  echo "Generated POSTGRES_PASSWORD and DATABASE_URL."
  echo
  questions
  q_admin
  instructions_step
else
  echo "Found an existing .env (the database password is never changed)."
  echo
  show_answers
  echo
  echo "  1) keep these answers and restart"
  echo "  2) change answers"
  echo "  3) update Paisa (download a release) and restart"
  echo "  4) check that the public URL reaches Paisa (no restart)"
  while :; do
    if [ "${PAISA_UPDATED:-0}" = "1" ]; then ANS=keep; else ask "Choose" "1" PAISA_ACTION; fi
    case $ANS in
      1|keep) action=keep ;;
      2|change) action=change ;;
      3|update) action=update ;;
      4|check) action=check ;;
      *) bad "Choose 1, 2, 3 or 4."; continue ;;
    esac
    break
  done
  case $action in
    change) questions; instructions_step ;;
    update) do_update ;;
    check) origin_check explicit; exit $? ;;
  esac
fi

# A local install (keep, update or change) always runs the current local-model layout.
case ",$(get_val COMPOSE_PROFILES)," in
  *,llm,*) migrate_local_llm ;;
  *) case $(get_val OPENAI_COMPAT_BASE_URL) in http://llm:8080/v1) migrate_local_llm ;; esac ;;
esac

# The images to run: the release in the VERSION file of the deploy bundle (a source checkout
# has none and sets PAISA_VERSION itself). The host port of the web UI is always written.
if [ -f VERSION ]; then
  _v=$(head -n 1 VERSION)
  case $_v in
    ""|*[!A-Za-z0-9._-]*) die "VERSION holds an invalid value." ;;
  esac
  set_val PAISA_VERSION "$_v"
fi
if [ -z "$(get_val PAISA_PORT)" ]; then set_val PAISA_PORT 3426; fi

if [ "${PAISA_SKIP_UP:-0}" = "1" ]; then
  echo "PAISA_SKIP_UP=1: not starting Docker."
else
  echo
  [ -n "$(get_val PAISA_VERSION)" ] || die "PAISA_VERSION is not set (no VERSION file). Source checkouts use docker-compose.dev.yml; see README."
  if [ "${PAISA_SKIP_PULL:-0}" != "1" ]; then
    echo "Downloading the Paisa images (this can take a while)..."
    docker compose pull || die "docker compose pull failed. Check your network and that the images for $(get_val PAISA_VERSION) are published (docs/selfhost/publishing.md)."
  fi
  echo "Starting Paisa (model downloads can take a while)..."
  if ! docker compose up -d --wait --remove-orphans; then
    classes=$(docker compose ps -a --format '{{.Service}}|{{.State}}|{{.Health}}' 2>/dev/null | classify_services)
    failing=$(printf '%s\n' "$classes" | sed -n 's/^fail //p')
    models=$(printf '%s\n' "$classes" | grep -Ec '^benign llm$' || true)
    if [ -z "$failing" ] && [ "$models" -gt 0 ]; then
      echo
      echo "Models are still downloading; paisa works meanwhile. Check with: docker compose ps"
    else
      echo >&2
      echo "Paisa did not start cleanly." >&2
      docker compose ps -a >&2 || true
      [ -n "$failing" ] || failing=$(docker compose ps -a --services 2>/dev/null || true)
      for svc in $failing; do
        echo "--- last 50 log lines of $svc ---" >&2
        docker compose logs --no-color --tail 50 "$svc" >&2 || true
      done
      exit 1
    fi
  fi
fi

if [ "${PAISA_SKIP_UP:-0}" != "1" ]; then origin_check auto; fi

url=$(get_val CORS_ORIGINS)
echo
echo "Paisa is ready: ${url:-http://localhost:3426}"
if [ "$NEW_ENV" -eq 1 ] && [ "${PAISA_SKIP_UP:-0}" != "1" ]; then
  echo "Sign in as \"admin\"."
  if [ -z "$(get_val ADMIN_PASSWORD)" ]; then
    echo "Generated password (shown once here, read from the backend logs):"
    docker compose logs --no-color --no-log-prefix backend 2>/dev/null | grep -A3 "paisa admin" | head -n 4 || true
  else
    echo "Password: the one you chose."
  fi
  echo "You must change the username and password at first login."
fi

echo
echo "All guides are in $(pwd)/docs/selfhost/ (start with README.md) and online."
echo "Guides for your setup:"
echo "  $(guide_url README.md)"
[ "$(get_val BEHIND_CLOUDFLARE)" != "true" ] || echo "  $(guide_url cloudflare.md)"
case $(get_val PROXY_MODE) in
  caddy) echo "  $(guide_url proxy-caddy-bundled.md)" ;;
  host|custom) echo "  $(guide_url proxy-host.md)" ;;
  docker) echo "  $(guide_url proxy-docker.md)" ;;
  *) echo "  $(guide_url proxy-none.md)" ;;
esac
if has_profile llm; then echo "  $(guide_url llm-local.md)"; [ "$(get_val LLM_GPU)" != nvidia ] || echo "  $(guide_url llm-gpu.md)"; else echo "  $(guide_url llm-remote.md)"; fi
if has_profile mail; then echo "  $(guide_url mail-local.md)"; fi
if [ -n "$(get_val MAIL_INBOUND_TOKEN)" ] && [ -n "$(get_val MAIL_DOMAIN)" ]; then echo "  $(guide_url mail-cloudflare.md)"; fi
if [ -n "$(get_val MAIL_DOMAIN)" ]; then echo "  $(guide_url mail-forwarding.md)"; fi
echo "  $(guide_url backups.md)"
