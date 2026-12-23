#!/usr/bin/env bash
# Restart the GabeSphere Companion host daemon once no stream is running.
#
#   gamesphere-host-bridge-refresh.sh <check number>
#
# An update that lands during a stream schedules this through a transient systemd
# timer (gs_refresh_host_bridge in linux-autoupdate-lib.sh). Each run checks again,
# re-arms the timer while the stream goes on, and restarts the daemon once it has
# ended, or after a day. Never touches Sunshine.
set -euo pipefail

INSTALL_DIR="${GAMESPHERE_IMPORT_DIR:-$HOME/.local/share/gamesphere-import-tool}"
# shellcheck disable=SC1091
source "$INSTALL_DIR/scripts/linux-autoupdate-lib.sh"
gs_refresh_host_bridge "${1:-1}" retry
