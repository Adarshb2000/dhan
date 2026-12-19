#!/bin/sh
# One-command installer for Paisa:
#
#   curl -fsSL https://raw.githubusercontent.com/Adarshb2000/dhan/v1.10.15/install.sh | sh
#
# Pin <tag> to a release instead of a branch, so you run the code you reviewed.
# It needs Docker (with Compose v2.17+) and curl or wget, but not git. It downloads the
# release's deploy bundle (paisa-deploy.tar.gz: compose files and scripts, no source code),
# checks its SHA-256 checksum, unpacks it into $PAISA_DIR (default ~/paisa) and runs
# setup.sh, which asks a few questions, pulls the prebuilt images and starts everything.
#
# Environment: PAISA_REPO (GitHub URL), PAISA_REF (release tag), PAISA_DIR (target),
# PAISA_ALLOW_ROOT=1 (allow running as root). With PAISA_NONINTERACTIVE=1 and the PAISA_*
# answer variables (see setup.sh) it runs without a terminal. For tests, PAISA_BUNDLE_URL
# points at another bundle (for example file:///tmp/paisa-deploy.tar.gz); its checksum is
# read from the same URL plus ".sha256".
#
# All the work is in main(), called on the last line, so a truncated download runs nothing.

# The repository whose releases the installer downloads. A fork sets its own here (see
# docs/selfhost/publishing.md); install.sh refuses to run while this still holds the OWNER
# placeholder.
PAISA_REPO="${PAISA_REPO:-https://github.com/Adarshb2000/dhan.git}"
# EDIT AT EACH RELEASE: the release tag the one-liner installs (for example v1.2.0).
PAISA_DEFAULT_REF="v1.10.15"

# --- bundle download (this block is duplicated in setup.sh; keep both in step) -----------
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

main() {
  set -eu

  REF="${PAISA_REF:-$PAISA_DEFAULT_REF}"
  DIR="${PAISA_DIR:-$HOME/paisa}"

  if [ "$(id -u)" -eq 0 ] && [ "${PAISA_ALLOW_ROOT:-0}" != "1" ]; then
    echo "Refusing to run as root. Run as a normal user in the docker group, or set PAISA_ALLOW_ROOT=1." >&2
    echo "If docker needs sudo on this machine, add your user to the docker group first: https://docs.docker.com/engine/install/linux-postinstall/" >&2
    exit 1
  fi

  case $PAISA_REPO in
    *OWNER*) echo "Set PAISA_REPO in install.sh to your GitHub repository (see docs/selfhost/publishing.md)" >&2; exit 1 ;;
  esac

  case $REF in
    v[0-9]*) ;;
    *)
      echo "PAISA_REF=$REF is not a release tag. install.sh installs releases (v1.2.0, ...) only." >&2
      echo "To run a branch, clone the repository and use the development setup: see the README, section Self-hosting." >&2
      exit 1
      ;;
  esac
  case $REF in
    *[!A-Za-z0-9._-]*) echo "Invalid release tag: $REF" >&2; exit 1 ;;
  esac

  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    echo "Neither curl nor wget found. Install one of them and run this again." >&2
    exit 1
  fi
  command -v tar >/dev/null 2>&1 || { echo "tar not found." >&2; exit 1; }

  if [ "${PAISA_SKIP_UP:-0}" != "1" ]; then
    command -v docker >/dev/null 2>&1 || { echo "Docker is not installed. Install it: https://docs.docker.com/engine/install/" >&2; exit 1; }
    cv=$(docker compose version --short 2>/dev/null || true)
    [ -n "$cv" ] || { echo "Docker Compose v2 ('docker compose') is required. Install it: https://docs.docker.com/engine/install/" >&2; exit 1; }
    cv=${cv#v}
    cmajor=${cv%%.*}
    crest=${cv#*.}
    cminor=${crest%%.*}
    case $cmajor$cminor in
      *[!0-9]*) echo "Could not read the Docker Compose version ($cv). Install v2.17 or later." >&2; exit 1 ;;
    esac
    if [ "$cmajor" -lt 2 ] || { [ "$cmajor" -eq 2 ] && [ "$cminor" -lt 17 ]; }; then
      echo "Docker Compose $cv is too old (v2.17 or later is needed). Upgrade: https://docs.docker.com/engine/install/" >&2
      exit 1
    fi
  fi

  if [ -e "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ]; then
    if [ -f "$DIR/.env" ]; then
      echo "$DIR already has a Paisa install. Nothing was changed."
      echo "To update it, run ./setup.sh in $DIR and choose option 3 (update)."
      exit 0
    fi
    echo "$DIR exists, is not empty and has no .env, so it is not a Paisa install. Set PAISA_DIR to another folder." >&2
    exit 1
  fi

  URL="${PAISA_BUNDLE_URL:-${PAISA_REPO%.git}/releases/download/$REF/paisa-deploy.tar.gz}"
  WORK=$(mktemp -d)
  trap 'rm -rf "$WORK"' EXIT
  echo "Downloading Paisa $REF ..."
  fetch_bundle "$URL" "$WORK" || exit 1

  mkdir -p "$DIR"
  cp -R "$WORK/paisa/." "$DIR/"
  rm -rf "$WORK"
  trap - EXIT

  echo "Unpacked into $DIR. All guides are in $DIR/docs/selfhost/ (start with README.md)."
  cd "$DIR"
  export PAISA_REPO PAISA_REF="$REF"
  # The pipe feeds this script, not setup.sh: give setup.sh the terminal for its prompts.
  # Non-interactive runs take their answers from the environment and need no terminal.
  if [ "${PAISA_NONINTERACTIVE:-0}" != "1" ] && [ -r /dev/tty ] && (: </dev/tty) 2>/dev/null; then
    exec sh ./setup.sh </dev/tty
  fi
  exec sh ./setup.sh
}

main "$@"
