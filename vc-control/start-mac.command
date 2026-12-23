#!/bin/sh
# Double-click to start VC Control. It runs while this Terminal window is open.
exec "$(dirname "$0")/start.sh" --open
