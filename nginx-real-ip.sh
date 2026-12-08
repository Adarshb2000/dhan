#!/bin/sh
# Runs at container start (nginx image runs /docker-entrypoint.d/*.sh). Writes the
# set_real_ip_from lines that nginx.conf includes, from TRUSTED_PROXIES and
# TRUSTED_PROXIES_CF (comma or space separated IPs/CIDRs). Invalid entries are skipped
# with a warning. With no valid entry nothing is trusted: nginx then passes the real
# peer address to the backend as the client IP.
#
# REAL_IP_CONF overrides the output path (used by tests).
set -eu

OUT=${REAL_IP_CONF:-/etc/nginx/snippets/real-ip.conf}

# v6_ok ADDR: a well-formed IPv6 address (1-4 hex digits per group, 8 groups or one "::").
v6_ok() {
  printf '%s\n' "$1" | awk '
    function groups(str,   n, i, g) {
      if (str == "") return 0
      n = split(str, g, ":")
      for (i = 1; i <= n; i++)
        if (g[i] !~ /^[0-9A-Fa-f]+$/ || length(g[i]) > 4) bad = 1
      return n
    }
    {
      if ($0 !~ /^[0-9A-Fa-f:]+$/ || $0 ~ /:::/) exit 1
      t = $0
      dc = gsub(/::/, "@", t)
      if (dc > 1) exit 1
      if (dc == 1) {
        split(t, parts, "@")
        total = groups(parts[1]) + groups(parts[2])
        if (total > 7 || bad) exit 1
      } else {
        if (groups(t) != 8 || bad) exit 1
      }
      exit 0
    }'
}

# valid_entry ENTRY: IPv4 or IPv6 address with an optional prefix length.
valid_entry() {
  e=$1
  addr=${e%%/*}
  has_mask=0
  case $e in */*) has_mask=1; mask=${e#*/} ;; esac
  case $addr in
    *:*)
      v6_ok "$addr" || return 1
      limit=128
      ;;
    *)
      printf '%s\n' "$addr" | grep -Eq '^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9]?[0-9])$' || return 1
      limit=32
      ;;
  esac
  if [ "$has_mask" -eq 1 ]; then
    printf '%s\n' "$mask" | grep -Eq '^[0-9]{1,3}$' || return 1
    [ "$mask" -le "$limit" ] || return 1
  fi
  return 0
}

# Entries are split on whitespace only; never let the shell expand them as globs.
set -f
if [ "${PROXY_MODE:-}" = "legacy" ]; then
  echo "paisa: proxy settings are missing from .env, trusting the Docker gateway as before; run ./setup.sh to set them." >&2
fi

TMP="$OUT.tmp"
{
  echo "# Generated at container start from TRUSTED_PROXIES and TRUSTED_PROXIES_CF."
  for entry in $(printf '%s,%s' "${TRUSTED_PROXIES:-}" "${TRUSTED_PROXIES_CF:-}" | tr ',' ' '); do
    if valid_entry "$entry"; then
      echo "set_real_ip_from $entry;"
    else
      echo "paisa: ignoring invalid trusted proxy entry: $entry" >&2
    fi
  done
} > "$TMP"
mv "$TMP" "$OUT"
