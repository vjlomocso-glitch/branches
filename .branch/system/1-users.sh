#!/usr/bin/env bash
# Step 1: the two users and their folders. Safe to run again. Changes nothing for the running page.
#   sudo bash .branch/system/1-users.sh
. "$(dirname "$0")/common.sh"; need_root
[ -n "$OWNER" ] || { echo "Run it with sudo from your own account (SUDO_USER is empty)." >&2; exit 1; }

say "Group $SHARED"
getent group "$SHARED" >/dev/null || groupadd "$SHARED"

say "User $AGENT: runs every reply. No password, no sudo, no other groups."
if ! id "$AGENT" >/dev/null 2>&1; then
  useradd --create-home --shell /bin/bash --user-group "$AGENT"
fi
passwd -l "$AGENT" >/dev/null
usermod -G "$SHARED" "$AGENT"            # replaces any other supplementary groups
chmod 750 "/home/$AGENT"

say "User $PAGE: runs the page. A system user with no login."
if ! id "$PAGE" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/var/lib/$PAGE" --shell /usr/sbin/nologin --user-group "$PAGE"
fi
usermod -G "$SHARED" "$PAGE"
chmod 750 "/var/lib/$PAGE"

say "Your home stays yours"
chmod o-rwx "/home/$OWNER"
ls -ld "/home/$OWNER"

say "Folders under $BR_ROOT"
install -d -m 755 -o root -g root "$BR_ROOT"
install -d -m 755 -o "$PAGE" -g "$PAGE" "$BR_APP"            # readable: the agent fetches the live tool's commits to merge
install -d -m 700 -o "$PAGE" -g "$PAGE" "$BR_STATE"
install -d -m 2775 -o "$AGENT" -g "$SHARED" "$BR_WORK"
install -d -m 755 -o "$PAGE" -g "$PAGE" "$BR_MIRRORS"

say "The sudo rules: the page, and you, may run anything as $AGENT, and nothing else"
cat > /etc/sudoers.d/branches <<RULE
# The Branches page starts every reply, Try and workspace git command as $AGENT. Nothing else.
Defaults:$PAGE !requiretty
$PAGE ALL=($AGENT) NOPASSWD: ALL
# You become $AGENT without a password (sudo -iu $AGENT), to sign in to an AI or work on the tool by hand.
# It gives you nothing you don't have already, and $AGENT still has no sudo of its own.
$OWNER ALL=($AGENT) NOPASSWD: ALL
RULE
chmod 440 /etc/sudoers.d/branches
visudo -cf /etc/sudoers.d/branches

say "Git: each user trusts the other's repositories it has to read"
for d in "$BR_APP" "$BR_APP/.git" "$BR_MIRRORS/*"; do
  as_agent git config --global --get-all safe.directory | grep -qxF "$d" || as_agent git config --global --add safe.directory "$d"
done
as_agent git config --global pull.rebase false
# Replies commit under your name, as they do today.
for k in user.name user.email; do
  v=$(sudo -u "$OWNER" env HOME="/home/$OWNER" git config --global "$k" || true)
  [ -n "$v" ] && as_agent git config --global "$k" "$v"
done
as_page git config --global user.name "$(sudo -u "$OWNER" env HOME="/home/$OWNER" git config --global user.name || echo Branches)"
as_page git config --global user.email "$(sudo -u "$OWNER" env HOME="/home/$OWNER" git config --global user.email || echo branches@localhost)"

echo; echo "Done. Next: sudo bash $HERE/2-firewall.sh"
