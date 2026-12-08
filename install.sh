#!/bin/sh
# One-command installer for Paisa:
#
#   curl -fsSL https://raw.githubusercontent.com/Adarshb2000/dhan/v1.1.0/install.sh | sh
#
# Pin <tag> to a release instead of a branch, so you run the code you reviewed.
# It fetches Paisa into $PAISA_DIR (default ~/paisa) and runs setup.sh, which checks
# Docker, asks a few questions and starts everything.
#
# Environment: PAISA_REPO (git URL), PAISA_REF (tag or branch), PAISA_DIR (target),
# PAISA_ALLOW_ROOT=1 (allow running as root). With PAISA_NONINTERACTIVE=1 and the PAISA_*
# answer variables (see setup.sh) it runs without a terminal.
#
# All the work is in main(), called on the last line, so a truncated download runs nothing.

# The repository the installer clones. A fork sets its own here (see docs/selfhost/publishing.md);
# install.sh refuses to run while this still holds the OWNER placeholder.
PAISA_REPO="${PAISA_REPO:-https://github.com/Adarshb2000/dhan.git}"
# EDIT AT EACH RELEASE: the tag the one-liner installs (for example v1.0.0). "main" follows
# the latest commit instead.
PAISA_DEFAULT_REF="v1.1.0"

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

  if command -v git >/dev/null 2>&1; then
    if [ -d "$DIR/.git" ]; then
      echo "Updating $DIR to $REF ..."
      git -C "$DIR" fetch --tags origin
      git -C "$DIR" checkout -q "$REF"
      if git -C "$DIR" show-ref --verify --quiet "refs/remotes/origin/$REF"; then
        git -C "$DIR" merge --ff-only -q "origin/$REF"
      fi
    elif [ -e "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ]; then
      echo "$DIR exists and is not a Paisa git checkout. Set PAISA_DIR to another folder." >&2
      exit 1
    else
      echo "Cloning $PAISA_REPO into $DIR ..."
      git clone -q "$PAISA_REPO" "$DIR"
      git -C "$DIR" checkout -q "$REF"
    fi
  else
    command -v curl >/dev/null 2>&1 || { echo "Neither git nor curl found. Install git: https://git-scm.com/downloads" >&2; exit 1; }
    command -v tar >/dev/null 2>&1 || { echo "tar not found." >&2; exit 1; }
    if [ -e "$DIR" ] && [ -n "$(ls -A "$DIR" 2>/dev/null)" ] && { [ ! -f "$DIR/setup.sh" ] || [ ! -f "$DIR/docker-compose.yml" ]; }; then
      echo "$DIR exists and is not a Paisa install. Set PAISA_DIR to another folder." >&2
      exit 1
    fi
    echo "git not found; downloading the $REF tarball ..."
    mkdir -p "$DIR"
    # Existing .env and data stay: tar only overwrites the files it ships.
    curl -fsSL "${PAISA_REPO%.git}/archive/$REF.tar.gz" | tar -xz --strip-components=1 -C "$DIR"
  fi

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
