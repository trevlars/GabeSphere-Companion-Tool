#!/usr/bin/env bash
# Move a git install of the Companion Tool to a release tag without losing the host's own edits.
#
#   gamesphere-update-checkout.sh <install dir> <ref>
#
# Edits to tracked files (an HTPC's own audio scripts, say) are set aside, the checkout moves to
# <ref>, and the edits are put back with a three-way merge. If they no longer apply to <ref>, the
# checkout goes back to the version it was on, edits included, and the script exits 3 so the
# update stops there. Any other failure after the edits were set aside also puts the old version
# and the edits back. GAMESPHERE_KEEP_LOCAL_EDITS=0 discards the edits instead (the behaviour up
# to 1.5.43). Untracked files are removed as before (git clean -fd); ignored files (.venv, .env)
# stay.
set -euo pipefail

DIR="${1:?usage: gamesphere-update-checkout.sh <install dir> <ref>}"
REF="${2:?usage: gamesphere-update-checkout.sh <install dir> <ref>}"

g() { git -C "$DIR" "$@"; }

fix_ownership() {
  echo "==> Fixing install-dir ownership (Decky/root-owned files)..."
  sudo chown -R "$(id -un):$(id -gn)" "$DIR"
}

# Run a git command; if it fails, fix ownership once and run it again.
g_owned() {
  if ! g "$@" >/dev/null; then
    fix_ownership
    g "$@" >/dev/null
  fi
}

OLD_HEAD="$(g rev-parse HEAD)"
STASHED=0
MOVING=0   # 1 from the moment the tree may differ from OLD_HEAD plus the edits
FINISHED=0

restore_old() {
  g reset --hard >/dev/null 2>&1 || true
  g checkout --force "$OLD_HEAD" >/dev/null 2>&1 || true
  if [[ "$STASHED" == 1 ]] && ! g stash pop >/dev/null 2>&1; then
    echo "==> Your local edits are saved as stash@{0} in $DIR. Put them back with: git -C \"$DIR\" stash pop" >&2
  fi
}

on_exit() {
  local rc=$?
  if [[ $rc -ne 0 && "$MOVING" == 1 && "$FINISHED" != 1 ]]; then
    echo "==> Update to $REF failed; going back to $(g describe --tags --always "$OLD_HEAD" 2>/dev/null || echo "$OLD_HEAD")" >&2
    restore_old
  fi
}
trap on_exit EXIT

if [[ "${GAMESPHERE_KEEP_LOCAL_EDITS:-1}" != "0" ]] && ! g diff --quiet HEAD --; then
  g_owned stash push -m "gamesphere-update $(date +%Y-%m-%dT%H:%M:%S) from $OLD_HEAD"
  STASHED=1
  echo "==> Set aside local edits: $(g stash show --name-only 'stash@{0}' | tr '\n' ' ')"
fi
MOVING=1

g_owned reset --hard
g_owned clean -fd
g checkout --force "$REF" >/dev/null 2>&1

if [[ "$STASHED" == 1 ]]; then
  if g stash pop >/dev/null 2>&1; then
    echo "==> Kept local edits on $REF"
  else
    echo "==> Local edits no longer apply to $REF; staying on $(g describe --tags --always "$OLD_HEAD") with them" >&2
    restore_old
    FINISHED=1
    exit 3
  fi
fi
FINISHED=1
