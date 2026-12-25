#!/usr/bin/env bash
# Step 3, the move: the page runs as `branches` from /srv/branches/app, replies run as `agent` in
# /srv/branches/work, and only the page holds the GitHub token. Run it from your own account:
#   sudo bash .branch/system/3-cutover.sh --login YOUR-LOGIN@github [--vault ~/branches]
# It copies; it deletes nothing. 4-undo-cutover.sh brings the old page back.
. "$(dirname "$0")/common.sh"; need_root
VAULT=""; LOGIN=""
while [ $# -gt 0 ]; do
  case "$1" in
    --vault) VAULT=$2; shift 2;;
    --login) LOGIN=$2; shift 2;;
    *) echo "Unknown option $1" >&2; exit 1;;
  esac
done
[ -n "$OWNER" ] || { echo "Run it with sudo from your own account." >&2; exit 1; }
VAULT=${VAULT:-/home/$OWNER/branches}
VAULT=$(readlink -f "$VAULT")
[ "$GH_OWNER" != YOUR-GITHUB-NAME ] || { echo "Set BRANCHES_GH_OWNER to your GitHub name: sudo BRANCHES_GH_OWNER=name BRANCHES_VAULT_REPO=repo bash $0 …" >&2; exit 1; }
[ -n "$LOGIN" ] || { echo "Give your Tailscale login: --login you@github (tailscale whois \$(tailscale ip -4) shows it)." >&2; exit 1; }
id "$AGENT" >/dev/null && id "$PAGE" >/dev/null || { echo "Run 1-users.sh first." >&2; exit 1; }
[ -s "$CREDSTORE" ] || { echo "Put the GitHub token in $CREDSTORE first (README, step 3)." >&2; exit 1; }
[ -d "$VAULT/.git" ] || { echo "No vault at $VAULT." >&2; exit 1; }
if [ -n "$(ls -A "$BR_WORK")" ] || [ -n "$(ls -A "$BR_APP")" ]; then
  echo "$BR_WORK or $BR_APP isn't empty: the cutover already ran. Undo it first (4-undo-cutover.sh)." >&2; exit 1
fi
uid=$(id -u "$OWNER")
as_owner() { sudo -u "$OWNER" env HOME="/home/$OWNER" XDG_RUNTIME_DIR="/run/user/$uid" \
               DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" "$@"; }

say "Checking the vault has nothing unpushed in the tool"
ahead=$(as_owner git -C "$VAULT" rev-list --count '@{u}..HEAD' -- .branch 2>/dev/null || echo "?")
if [ "$ahead" != "0" ]; then
  echo "The vault has tool commits that aren't on GitHub ($ahead). Push them (or Sync) first." >&2; exit 1
fi

say "Stopping the old page (your user service)"
as_owner systemctl --user disable --now branch-page.service branch-page-reload.path 2>/dev/null || true

say "The page's copies of each repository (the only place it pushes from)"
tok=$(mktemp); chown "$PAGE" "$tok"; chmod 600 "$tok"; cat "$CREDSTORE" > "$tok"
trap 'rm -f "$tok"' EXIT
helper="!f() { test \"\$1\" = get || exit 0; echo username=x-access-token; printf 'password=%s\\n' \"\$(cat $tok)\"; }; f"
page_git() { as_page git -c credential.helper= -c credential.helper="$helper" "$@"; }
for name in vault "${REPOS[@]}"; do
  repo=$name; [ "$name" = vault ] && repo=$VAULT_REPO
  m=$BR_MIRRORS/$name.git
  [ -d "$m" ] || page_git clone --quiet --bare "$GH_BASE/$repo.git" "$m"
  as_page git -C "$m" config remote.origin.fetch '+refs/heads/*:refs/heads/*'
  page_git -C "$m" fetch --quiet --prune origin
  as_agent git config --global --get-all safe.directory | grep -qxF "$m" || \
    as_agent git config --global --add safe.directory "$m"   # older git ignores the mirrors/* pattern
  echo "  $m"
done

say "The workspace: a copy of $VAULT, owned by $AGENT"
rsync -a --exclude=/.branch/runs --exclude=/.branch/desk --exclude=/.branch/lan-key \
      --exclude=/.branch/editor-usage.jsonl --exclude=/.branch/state "$VAULT"/ "$BR_WORK"/
chown -R "$AGENT:$SHARED" "$BR_WORK"
chmod -R g+rwX "$BR_WORK"
find "$BR_WORK" -type d -exec chmod g+s {} +
agent_git() { as_agent git "$@"; }
[ -e "$BR_WORK/.branch-staging" ] && agent_git -C "$BR_WORK" worktree repair "$BR_WORK/.branch-staging" || true
for name in vault "${REPOS[@]}"; do
  d=$BR_WORK; [ "$name" = vault ] || d=$BR_WORK/$name
  [ -d "$d/.git" ] || continue
  agent_git -C "$d" config core.sharedRepository group
  agent_git -C "$d" remote set-url origin "$BR_MIRRORS/$name.git"
  agent_git -C "$d" remote set-url --push origin "$BR_MIRRORS/$name.git"   # not writable: replies commit, you push
  agent_git -C "$d" fetch --quiet origin
  echo "  $d  (origin: $BR_MIRRORS/$name.git)"
done

say "The live tool: the page's own clone, only .branch/ checked out"
as_page git clone --quiet --no-checkout "$BR_MIRRORS/vault.git" "$BR_APP"
as_page git -C "$BR_APP" remote set-url origin "$GH_BASE/$VAULT_REPO.git"
as_page git -C "$BR_APP" sparse-checkout set .branch
as_page git -C "$BR_APP" checkout --quiet "$(as_owner git -C "$VAULT" rev-parse --abbrev-ref HEAD)"
# the earlier promotions, so Roll back still works
git -c safe.directory="$VAULT" -C "$VAULT" push --quiet "$BR_APP" 'refs/tags/tool-before-*:refs/tags/tool-before-*' 2>/dev/null || true
chown -R "$PAGE:$PAGE" "$BR_APP"
for f in desk editor-usage.jsonl; do
  [ -e "$VAULT/.branch/$f" ] && cp -a "$VAULT/.branch/$f" "$BR_APP/.branch/$f"
done
[ -d "$BR_APP/.branch/desk" ] && chown -R "$PAGE:$PAGE" "$BR_APP/.branch/desk" && chmod -R go-rwx "$BR_APP/.branch/desk"
[ -e "$BR_APP/.branch/editor-usage.jsonl" ] && chown "$PAGE:$PAGE" "$BR_APP/.branch/editor-usage.jsonl"
# KaTeX and core.js run inside the page: they come from the page's own .branch/vendor, never the workspace's

say "Settings and the service"
sed "s/YOUR-LOGIN@github/$LOGIN/" "$HERE/host.toml.example" > "$BR_STATE/host.toml"
chown "$PAGE:$PAGE" "$BR_STATE/host.toml"; chmod 600 "$BR_STATE/host.toml"
install -m 644 "$HERE/branches-page.service" /etc/systemd/system/branches-page.service
cat > /usr/local/sbin/branches-pair <<PAIR
#!/bin/sh
# Prints a one-time code that pairs a device with the Branches page.
exec sudo -u $PAGE env BRANCHES_HOST=$BR_STATE/host.toml /usr/bin/python3 $BR_APP/.branch/branch.py pair --name "\${1:-the laptop}"
PAIR
chmod 755 /usr/local/sbin/branches-pair
systemctl daemon-reload
systemctl enable --now branches-page.service
sleep 3
systemctl --no-pager --lines=5 status branches-page.service || true

say "Isolation check"
bash "$HERE/5-isolation-check.sh" || true

cat <<NEXT

Done. The page answers at the same address. On each device:
  1. On the laptop:   sudo branches-pair
  2. Open the link it prints on your phone (or type the code there).
  3. On that phone, Editor settings > Devices > Pair another device, for the tablet and the laptop's browser.
Your old vault at $VAULT is untouched. Keep it until you're sure; 4-undo-cutover.sh goes back to it.
NEXT
