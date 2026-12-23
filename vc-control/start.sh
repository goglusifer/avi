#!/bin/sh
# Starts VC Control for this user on macOS or Linux. On a Mac, double-click start-mac.command instead.
set -e
umask 077
cd "$(dirname "$0")"

is_mac=""
[ "$(uname -s)" = "Darwin" ] && is_mac=1

if [ -z "$VCC_DATA_DIR" ]; then
  if [ -n "$is_mac" ]; then
    VCC_DATA_DIR="$HOME/Library/Application Support/VCControl"
  else
    VCC_DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/vccontrol"
  fi
fi
export VCC_DATA_DIR
venv="$VCC_DATA_DIR/program"

usable() {
  "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

find_python() {
  if [ -n "$is_mac" ]; then
    # /usr/bin/python3 is skipped: Apple's copy is too old, and calling it can start a developer tools install.
    for minor in 15 14 13 12 11; do
      for folder in /Library/Frameworks/Python.framework/Versions/3.$minor/bin /opt/homebrew/bin /usr/local/bin; do
        if [ -x "$folder/python3.$minor" ] && usable "$folder/python3.$minor"; then
          echo "$folder/python3.$minor"
          return
        fi
      done
    done
  elif usable python3; then
    echo python3
  fi
}

if ! cmp -s requirements.txt "$venv/installed.txt" || ! usable "$venv/bin/python"; then
  python="$(find_python)"
  if [ -z "$python" ]; then
    echo "VC Control needs Python 3.11 or newer. It is free."
    if [ -n "$is_mac" ]; then
      echo "Download the macOS installer from https://www.python.org/downloads/macos/ and run it."
      echo "Then open start-mac.command again."
    fi
    exit 1
  fi
  echo "Preparing VC Control. This happens on the first start and after updates, and needs the internet."
  "$python" -m venv --clear "$venv"
  # Ready-made packages only, so no compiler is needed. On Intel Macs this selects an older cryptography
  # release, because its newer releases have no ready-made package for them.
  if ! "$venv/bin/python" -m pip install --quiet --disable-pip-version-check --only-binary :all: \
    -r requirements.txt; then
    echo "The setup did not finish. Check the internet connection and start VC Control again."
    exit 1
  fi
  cp requirements.txt "$venv/installed.txt"
fi

exec "$venv/bin/python" -m vccontrol "$@"
