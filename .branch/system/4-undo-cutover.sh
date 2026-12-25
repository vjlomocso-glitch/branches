#!/usr/bin/env bash
# Back to the old page: your user service, in your vault, as you. Whatever happened in the workspace since
# the cutover (chats, commits) is copied back into your vault first, so nothing is lost.
#   sudo bash .branch/system/4-undo-cutover.sh [--vault ~/branches]
. "$(dirname "$0")/common.sh"; need_root
VAULT=""
[ "${1:-}" = --vault ] && VAULT=$2
[ -n "$OWNER" ] || { echo "Run it with sudo from your own account." >&2; exit 1; }
VAULT=$(readlink -f "${VAULT:-/home/$OWNER/branches}")
uid=$(id -u "$OWNER")
as_owner() { sudo -u "$OWNER" env HOME="/home/$OWNER" XDG_RUNTIME_DIR="/run/user/$uid" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"; }

say "Stopping the page's system service"
systemctl disable --now branches-page.service 2>/dev/null || true

if [ -d "$BR_WORK/.git" ]; then
  say "Copying the workspace back into $VAULT (your old copy goes to $VAULT.before-undo)"
  [ -e "$VAULT.before-undo" ] && { echo "$VAULT.before-undo exists; move it away first." >&2; exit 1; }
  mv "$VAULT" "$VAULT.before-undo"
  rsync -a "$BR_WORK"/ "$VAULT"/
  for f in desk editor-usage.jsonl; do
    [ -e "$BR_APP/.branch/$f" ] && rsync -a "$BR_APP/.branch/$f" "$VAULT/.branch/"
  done
  chown -R "$OWNER:$OWNER" "$VAULT"
  [ -e "$VAULT/.branch-staging" ] && as_owner git -C "$VAULT" worktree repair "$VAULT/.branch-staging" || true
  for name in vault "${REPOS[@]}"; do
    repo=$name; [ "$name" = vault ] && repo=$VAULT_REPO
    d=$VAULT; [ "$name" = vault ] || d=$VAULT/$name
    [ -d "$d/.git" ] || continue
    as_owner git -C "$d" remote set-url origin "$GH_BASE/$repo.git"
    as_owner git -C "$d" config --unset remote.origin.pushurl || true
  done
  # the live tool as the page last ran it (a Promote after the cutover is in the page's clone)
  as_owner git -C "$VAULT" fetch --quiet origin || true
fi

say "Starting the old page"
as_owner systemctl --user enable --now branch-page.service branch-page-reload.path || \
  echo "Start it yourself: python3 $VAULT/.branch/branch.py serve"
cat <<DONE

Back on the old page. /srv/branches is left as it was, so you can look at it or run the cutover again
(empty $BR_WORK and $BR_APP first). The live tool is whatever your vault has: pull it if the page promoted
a version after the cutover.
DONE
