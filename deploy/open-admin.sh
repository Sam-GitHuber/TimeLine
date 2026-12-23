#!/usr/bin/env bash
# Open the live site's admin from your own computer. Ctrl-C closes it again.
#
# The admin isn't on the internet. This goes through SSH to a port that only the
# server itself can reach. See "The admin is private" in docs/deploy.md.
set -euo pipefail

HOST="${TIMELINE_SSH_HOST:-timeline-aws}"
PORT=8001

echo "Open http://admin.localhost:${PORT}/admin/ in Chrome or Firefox."
echo "Press Ctrl-C here when you've finished."

# ControlPath=none: with a shared connection, the way in would stay open after this
# stops. ExitOnForwardFailure: say so if it can't open, rather than sit there.
exec ssh -N \
  -o ControlPath=none \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=30 \
  -L "127.0.0.1:${PORT}:127.0.0.1:${PORT}" \
  "$HOST"
