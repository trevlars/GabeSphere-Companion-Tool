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
#
# Nothing is changed until this user can write every file and folder git has to replace. Decky
# Loader runs as root and takes over the plugin folder the installer links into the checkout, and
# a stash that saves the edits but then fails halfway through cleaning up loses track of them.
set -euo pipefail

DIR="${1:?usage: gamesphere-update-checkout.sh <install dir> <ref>}"
REF="${2:?usage: gamesphere-update-checkout.sh <install dir> <ref>}"

g() { git -C "$DIR" "$@"; }

fix_ownership() {
  echo "==> Fixing install-dir ownership (Decky/root-owned files)..."
  sudo chown -R "$(id -un):$(id -gn)" "$DIR"
}

# True when git could not replace something: a file or folder owned by someone else (.venv is
# ignored by git and left out), or a folder of tracked files this user cannot write.
needs_ownership_fix() {
  if [[ -n "$(find "$DIR" -path "$DIR/.venv" -prune -o ! -user "$(id -u)" -print -quit 2>/dev/null)" ]]; then
    return 0
  fi
  local d
  while IFS= read -r d; do
    [[ -w "$DIR/$d" ]] || return 0
  done < <(g ls-files | sed -n 's:/[^/]*$::p' | sort -u; echo .)
  return 1
}

OLD_HEAD="$(g rev-parse HEAD)"
STASH_BEFORE="$(g rev-parse -q --verify refs/stash 2>/dev/null || true)"
MOVING=0   # 1 once the tree may no longer be OLD_HEAD plus the edits
FINISHED=0

# Our entry is on top of the stash list: pushed, and not popped yet.
ours_stashed() {
  [[ "$(g rev-parse -q --verify refs/stash 2>/dev/null || true)" != "$STASH_BEFORE" ]]
}

restore_old() {
  g reset --hard >/dev/null 2>&1 || true
  g checkout --force "$OLD_HEAD" >/dev/null 2>&1 || true
  if ours_stashed && ! g stash pop >/dev/null 2>&1; then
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

if needs_ownership_fix; then
  if ! fix_ownership || needs_ownership_fix; then
    echo "==> $DIR has files this user cannot replace; the update stopped before changing anything" >&2
    exit 1
  fi
fi

if [[ "${GAMESPHERE_KEEP_LOCAL_EDITS:-1}" != "0" ]] && ! g diff --quiet HEAD --; then
  if ! g stash push -m "gamesphere-update $(date +%Y-%m-%dT%H:%M:%S) from $OLD_HEAD" >/dev/null; then
    # Saved but not cleaned up: going back puts the edits in place again. Not saved: git
    # changed nothing, and resetting now would destroy the edits.
    if ours_stashed; then
      MOVING=1
    fi
    exit 1
  fi
  echo "==> Set aside local edits: $(g stash show --name-only 'stash@{0}' | tr '\n' ' ')"
fi
MOVING=1

g reset --hard >/dev/null
g clean -fd >/dev/null
g checkout --force "$REF" >/dev/null 2>&1

if ours_stashed; then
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
