#!/bin/sh
# Thin wrapper so the CLI is `./newsfeed.sh <command>` without activating the venv.
exec "$(dirname "$0")/.venv/bin/python" -m newsfeed "$@"
