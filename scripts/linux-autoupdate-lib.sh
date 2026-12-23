#!/usr/bin/env bash
# Shared Linux auto-update helpers for install-linux.sh / install-flatpak.sh.
# Enables gamesphere-import-update.timer for new users (Game Mode / SSH / reboot).
# Opt out: GAMESPHERE_AUTO_UPDATE=0
# shellcheck disable=SC2034

gs_update_service_body() {
  cat <<'EOF'
[Unit]
Description=GabeSphere Companion Tool auto-update from GitHub Releases
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Nice=10
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/.local/bin/gamesphere-import-update.sh

[Install]
WantedBy=default.target
EOF
}

gs_update_timer_body() {
  cat <<'EOF'
[Unit]
Description=Daily GabeSphere Companion Tool update check

[Timer]
OnBootSec=5min
OnUnitActiveSec=24h
Persistent=true
RandomizedDelaySec=10min

[Install]
WantedBy=timers.target
EOF
}

gs_write_update_units() {
  local unit_dir="${1:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"
  mkdir -p "$unit_dir"
  gs_update_service_body >"$unit_dir/gamesphere-import-update.service"
  gs_update_timer_body >"$unit_dir/gamesphere-import-update.timer"
  chmod 644 "$unit_dir/gamesphere-import-update.service" \
    "$unit_dir/gamesphere-import-update.timer"
}

gs_write_git_path_wrapper() {
  local bin_link="${1:-$HOME/.local/bin/gamesphere-import}"
  local install_dir="${2:-$HOME/.local/share/gamesphere-import-tool}"
  mkdir -p "$(dirname "$bin_link")"
  cat >"$bin_link" <<EOF
#!/usr/bin/env bash
# GabeSphere Companion Tool — git/Decky checkout.
# Lives in ~/.local/bin so leftover Flatpak exports cannot steal this command.
set -euo pipefail
export PATH="\$HOME/.local/bin:\${PATH}"
cd "$install_dir"
exec uv run main.py "\$@"
EOF
  chmod +x "$bin_link"
}

gs_write_path_environment() {
  local dest="${XDG_CONFIG_HOME:-$HOME/.config}/environment.d/50-gamesphere-import-path.conf"
  mkdir -p "$(dirname "$dest")"
  cat >"$dest" <<EOF
# Prefer git/Decky ~/.local/bin/gamesphere-import over leftover Flatpak exports.
PATH=$HOME/.local/bin:\$PATH
EOF
}

# User systemd + linger so the timer survives Game Mode, SSH, and reboot.
gs_prepare_user_systemd() {
  local uid user runtime linger
  uid="$(id -u)"
  user="$(id -un)"
  runtime="${XDG_RUNTIME_DIR:-/run/user/${uid}}"
  export XDG_RUNTIME_DIR="$runtime"
  if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=${runtime}/bus"
  fi
  if command -v loginctl >/dev/null 2>&1; then
    linger="$(loginctl show-user "$user" -p Linger --value 2>/dev/null || true)"
    if [[ "$linger" != "yes" ]]; then
      if loginctl enable-linger "$user" 2>/dev/null; then
        echo "==> Enabled linger for $user (auto-update runs in Game Mode / after reboot)"
      else
        echo "==> Could not enable linger — timer will run while this user is logged in"
        echo "    Optional: loginctl enable-linger $user"
      fi
    fi
  fi
  local i
  for i in 1 2 3 4 5 6 7 8 9 10; do
    if [[ -S "${runtime}/bus" ]] || systemctl --user show-environment >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.4
  done
  return 0
}

gs_enable_update_timer() {
  local unit_dir="${1:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"
  if [[ "${GAMESPHERE_AUTO_UPDATE:-1}" =~ ^(0|false|no|off)$ ]]; then
    echo "==> Auto-update timer skipped (GAMESPHERE_AUTO_UPDATE=0)"
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "==> No systemctl — auto-update timer not installed (use --apply-update)"
    return 0
  fi
  if [[ ! -f "$unit_dir/gamesphere-import-update.timer" ]]; then
    echo "==> Missing $unit_dir/gamesphere-import-update.timer — skip"
    return 0
  fi
  gs_prepare_user_systemd
  if [[ "${GAMESPHERE_SKIP_UPDATE_TIMER:-}" == "1" ]]; then
    echo "==> Update timer units installed (enable skipped during self-update)"
    return 0
  fi
  systemctl --user daemon-reload || true
  if systemctl --user enable --now gamesphere-import-update.timer; then
    echo "==> Enabled gamesphere-import-update.timer (GitHub Releases; opt out: GAMESPHERE_AUTO_UPDATE=0)"
    return 0
  fi
    echo "==> Could not enable gamesphere-import-update.timer from this session."
    echo "    After a desktop login, run:"
    echo "      systemctl --user enable --now gamesphere-import-update.timer"
  return 0
}

gs_host_bridge_unit_body() {
  cat <<'EOF'
[Unit]
Description=GabeSphere Companion host daemon (TCP 47998)
Documentation=https://github.com/trevlars/GabeSphere-Companion-Tool/blob/main/docs/HOST_INTEGRATION.md
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=-%h/.local/share/gamesphere-import-tool
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
ExecStart=%h/.local/bin/gamesphere-host-bridge
Restart=always
RestartSec=3
TimeoutStopSec=15
KillMode=process
SuccessExitStatus=0 SIGTERM SIGINT
StandardOutput=journal
StandardError=journal
SyslogIdentifier=gamesphere-host-bridge

[Install]
WantedBy=default.target
EOF
}

gs_write_host_bridge_wrapper() {
  local dest="${1:-$HOME/.local/bin/gamesphere-host-bridge}"
  local src="${2:-}"
  mkdir -p "$(dirname "$dest")"
  if [[ -n "$src" && -f "$src" ]]; then
    install -m 755 "$src" "$dest"
    return 0
  fi
  cat >"$dest" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
INSTALL_DIR="${GAMESPHERE_IMPORT_DIR:-$HOME/.local/share/gamesphere-import-tool}"
FLATPAK_ID="io.github.trevlars.GamesphereImportTool"
APPIMAGE="${GAMESPHERE_APPIMAGE:-$HOME/.local/bin/GabeSphere-Companion-Tool-x86_64.AppImage}"
if [[ ! -x "$APPIMAGE" ]]; then
  # A copy saved before 1.5.40 keeps the file name it was downloaded under.
  for legacy in GameSphere-Import-Tool-x86_64.AppImage GameSphere-Import-Tool.AppImage; do
    if [[ -x "$HOME/.local/bin/$legacy" ]]; then
      APPIMAGE="$HOME/.local/bin/$legacy"
      break
    fi
  done
fi
export PATH="${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
if [[ -x "$INSTALL_DIR/.venv/bin/python3" && -f "$INSTALL_DIR/main.py" ]]; then
  cd "$INSTALL_DIR"
  exec "$INSTALL_DIR/.venv/bin/python3" -u "$INSTALL_DIR/main.py" --host-bridge
fi
if command -v uv >/dev/null 2>&1 && [[ -f "$INSTALL_DIR/main.py" ]]; then
  cd "$INSTALL_DIR"
  exec uv run python3 -u main.py --host-bridge
fi
if [[ -x "${HOME}/.local/bin/gamesphere-import" ]]; then
  exec "${HOME}/.local/bin/gamesphere-import" --host-bridge
fi
if command -v flatpak >/dev/null 2>&1 && flatpak info --user "$FLATPAK_ID" >/dev/null 2>&1; then
  exec flatpak run "$FLATPAK_ID" --host-bridge
fi
if [[ -x "$APPIMAGE" ]]; then
  exec "$APPIMAGE" --host-bridge
fi
echo "gamesphere-host-bridge: no Companion install found" >&2
exit 1
EOF
  chmod 755 "$dest"
}

gs_install_linux_host_stack() {
  local install_dir="${1:-${GAMESPHERE_IMPORT_DIR:-$HOME/.local/share/gamesphere-import-tool}}"
  local hide_src="$install_dir/scripts/gamesphere-hide-steam-clones.sh"
  local fw_src="$install_dir/scripts/gamesphere-host-firewall.sh"
  local udev_rule="/etc/udev/rules.d/99-gamesphere-hide-steam-clones.rules"
  local bindir="$HOME/.local/bin"
  local raw="https://raw.githubusercontent.com/trevlars/GabeSphere-Companion-Tool/main"
  mkdir -p "$bindir"
  if [[ ! -f "$hide_src" ]]; then
    hide_src="$(mktemp)"
    curl -fsSL "$raw/scripts/gamesphere-hide-steam-clones.sh" -o "$hide_src" 2>/dev/null || hide_src=""
  fi
  if [[ -n "$hide_src" && -f "$hide_src" ]]; then
    install -m 755 "$hide_src" "$bindir/gamesphere-hide-steam-clones.sh"
    echo "==> Installed $bindir/gamesphere-hide-steam-clones.sh (Steam 28de:11ff clones)"
  fi
  if [[ ! -f "$fw_src" ]]; then
    fw_src="$(mktemp)"
    curl -fsSL "$raw/scripts/gamesphere-host-firewall.sh" -o "$fw_src" 2>/dev/null || fw_src=""
  fi
  if [[ -n "$fw_src" && -f "$fw_src" ]]; then
    install -m 755 "$fw_src" "$bindir/gamesphere-host-firewall.sh"
    "$bindir/gamesphere-host-firewall.sh" || true
  fi
  # Older releases hid every Steam Input clone system-wide, which leaves Proton games
  # without a controller. The host daemon now hides clones only while an emulator runs.
  rm -f "${XDG_CONFIG_HOME:-$HOME/.config}/gamesphere-import-tool/udev/99-gamesphere-hide-steam-clones.rules"
  if [[ -f "$udev_rule" ]]; then
    if sudo -n mv -f "$udev_rule" "$udev_rule.disabled" 2>/dev/null; then
      sudo -n udevadm control --reload-rules 2>/dev/null || true
      echo "==> Retired $udev_rule (Steam Input clones stay readable for Steam games)"
    else
      echo "==> Please disable $udev_rule: sudo mv $udev_rule $udev_rule.disabled"
    fi
  fi
  if [[ -f "$install_dir/host_tuning/host_stack.py" ]]; then
    (
      cd "$install_dir"
      if [[ -x "$install_dir/.venv/bin/python3" ]]; then
        "$install_dir/.venv/bin/python3" -c "from host_tuning.host_stack import install_linux_stack; install_linux_stack()" 2>/dev/null || true
      elif command -v uv >/dev/null 2>&1; then
        uv run python3 -c "from host_tuning.host_stack import install_linux_stack; install_linux_stack()" 2>/dev/null || true
      fi
    )
  fi
}

gs_enable_host_bridge() {
  local unit_dir="${1:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"
  local install_dir="${GAMESPHERE_IMPORT_DIR:-$HOME/.local/share/gamesphere-import-tool}"
  local wrapper="${GAMESPHERE_HOST_BRIDGE_BIN:-$HOME/.local/bin/gamesphere-host-bridge}"
  if [[ "${GAMESPHERE_ENABLE_HOST_BRIDGE:-1}" =~ ^(0|false|no|off)$ ]]; then
    echo "==> Host daemon skipped (GAMESPHERE_ENABLE_HOST_BRIDGE=0)"
    return 0
  fi
  local src="$install_dir/scripts/gamesphere-host-bridge.sh"
  gs_write_host_bridge_wrapper "$wrapper" "$src"
  mkdir -p "$unit_dir"
  local unit_src="$install_dir/scripts/systemd/gamesphere-host-bridge.service"
  if [[ -f "$unit_src" ]]; then
    install -m 644 "$unit_src" "$unit_dir/gamesphere-host-bridge.service"
  else
    gs_host_bridge_unit_body >"$unit_dir/gamesphere-host-bridge.service"
    chmod 644 "$unit_dir/gamesphere-host-bridge.service"
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    echo "==> No systemctl — installed $wrapper (start it yourself)"
    gs_install_linux_host_stack "$install_dir"
    return 0
  fi
  gs_prepare_user_systemd
  systemctl --user daemon-reload || true
  local was_running=0
  if systemctl --user is-active --quiet gamesphere-host-bridge.service 2>/dev/null; then
    was_running=1
  fi
  if systemctl --user enable --now gamesphere-host-bridge.service; then
    echo "==> Enabled gamesphere-host-bridge.service (Companion host daemon; opt out: GAMESPHERE_ENABLE_HOST_BRIDGE=0)"
    echo "    Restarting the bridge never restarts Sunshine. Linger keeps it up after reboot / Game Mode."
    gs_install_linux_host_stack "$install_dir"
    # enable --now leaves a daemon that was already running on the code it
    # started with, so an update only took effect at the next reboot.
    if [[ "$was_running" == 1 ]]; then
      gs_refresh_host_bridge 0
    fi
    return 0
  fi
  echo "==> Could not enable gamesphere-host-bridge.service from this session."
  echo "    After a desktop login, run:"
  echo "      systemctl --user enable --now gamesphere-host-bridge.service"
  gs_install_linux_host_stack "$install_dir"
  return 0
}

gs_restart_host_bridge_only() {
  if ! command -v systemctl >/dev/null 2>&1; then
    return 0
  fi
  if systemctl --user restart gamesphere-host-bridge.service 2>/dev/null; then
    echo "==> Restarted gamesphere-host-bridge.service (Sunshine untouched)"
  fi
}

# True while a stream is, or may be, running: Sunshine (or Apollo) reports an
# app running, or the host daemon's session flag is there and under six hours
# old (a daemon stopped mid-stream can leave one behind).
gs_stream_active() {
  local port="${GAMESPHERE_SUNSHINE_HTTP_PORT:-47989}" info
  local re='<currentgame>[[:space:]]*([0-9]+)[[:space:]]*</currentgame>'
  if command -v curl >/dev/null 2>&1; then
    info="$(curl -fsS -m 2 "http://127.0.0.1:${port}/serverinfo" 2>/dev/null || true)"
    if [[ "$info" =~ $re ]] && [[ "${BASH_REMATCH[1]}" != "0" ]]; then
      return 0
    fi
  fi
  local dir="${GAMESPHERE_STREAM_FLAG_DIR:-${XDG_RUNTIME_DIR:-/run/user/$(id -u)}}" name
  for name in gamesphere-stream-active sunshine-stream-active; do
    if [[ -n "$(find "$dir" -maxdepth 1 -name "$name" -mmin -360 2>/dev/null)" ]]; then
      return 0
    fi
  done
  return 1
}

# Put a running host daemon on the code that was just installed. It restarts
# now, or, while a stream is running, a transient systemd timer runs
# scripts/gamesphere-host-bridge-refresh.sh every 10 minutes and restarts it
# once the stream has ended. After a day of waiting it restarts anyway.
# Never touches Sunshine.
#   gs_refresh_host_bridge [check number] [retry]
gs_refresh_host_bridge() {
  local check="${1:-0}" mode="${2:-}"
  local max="${GAMESPHERE_BRIDGE_RESTART_MAX_CHECKS:-144}"
  command -v systemctl >/dev/null 2>&1 || return 0
  systemctl --user is-active --quiet gamesphere-host-bridge.service 2>/dev/null || return 0
  if (( check < max )) && gs_stream_active; then
    gs_schedule_host_bridge_refresh "$((check + 1))" "$mode"
    return 0
  fi
  if systemctl --user restart gamesphere-host-bridge.service; then
    echo "==> Restarted gamesphere-host-bridge.service on the new version (Sunshine untouched)"
  else
    echo "==> Could not restart gamesphere-host-bridge.service; it runs the new version after the next reboot" >&2
  fi
  return 0
}

gs_schedule_host_bridge_refresh() {
  local check="$1" mode="${2:-}"
  local install_dir="${GAMESPHERE_IMPORT_DIR:-$HOME/.local/share/gamesphere-import-tool}"
  local script="$install_dir/scripts/gamesphere-host-bridge-refresh.sh"
  local every="${GAMESPHERE_BRIDGE_RESTART_EVERY:-10min}"
  local bash_bin
  bash_bin="$(command -v bash || echo /bin/bash)"
  # One chain of checks at a time. A check that re-arms itself skips this: its
  # own timer may still be listed while it runs.
  if [[ "$mode" != "retry" ]] \
    && systemctl --user list-timers --all --no-legend 'gamesphere-host-bridge-refresh-*' 2>/dev/null | grep -q .; then
    echo "==> A stream is running; a host daemon restart is already waiting for it to end"
    return 0
  fi
  if [[ -f "$script" ]] && command -v systemd-run >/dev/null 2>&1 \
    && systemd-run --user --quiet --collect \
      --unit="gamesphere-host-bridge-refresh-$(date +%s)-${check}" \
      --on-active="$every" \
      --setenv=GAMESPHERE_IMPORT_DIR="$install_dir" \
      "$bash_bin" "$script" "$check" >/dev/null 2>&1; then
    if [[ "$mode" != "retry" ]]; then
      echo "==> A stream is running; the host daemon restarts on the new version once it ends (checked every $every)"
    fi
    return 0
  fi
  echo "==> A stream is running; the host daemon runs the new version after the next reboot" >&2
  return 0
}
