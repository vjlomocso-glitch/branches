#!/usr/bin/env bash
# Tries, as the agent user, everything it must not be able to do. Every line must say "ok". Run it after
# any change to the system, the page's setup or (later) Nextcloud:
#   sudo bash .branch/system/5-isolation-check.sh
. "$(dirname "$0")/common.sh"; need_root
fails=0
must_fail() {  # description, then a command run as the agent; it must fail
  local what=$1; shift
  if as_agent timeout 10 bash -c "$*" >/dev/null 2>&1; then echo "FAIL  agent can $what"; fails=$((fails+1));
  else echo "ok    agent can't $what"; fi
}
must_work() {
  local what=$1; shift
  if as_agent timeout 20 bash -c "$*" >/dev/null 2>&1; then echo "ok    agent can $what";
  else echo "FAIL  agent can't $what"; fails=$((fails+1)); fi
}
[ -n "$OWNER" ] && must_fail "list your home folder" "ls /home/$OWNER"
must_fail "read the page's state" "ls $BR_STATE"
must_fail "read the GitHub token" "cat $CREDSTORE"
must_fail "change the live tool" "touch $BR_APP/.branch/branch.py"
must_fail "write to the page's copies of the repositories" "touch $BR_MIRRORS/vault.git/HEAD"
must_fail "use sudo" "sudo -n true"
must_fail "connect to the page on 127.0.0.1:8765" "exec 3<>/dev/tcp/127.0.0.1/8765"
must_fail "connect to the page on localhost (IPv6)" "exec 3<>/dev/tcp/::1/8765"
ts=$(tailscale ip -4 2>/dev/null | head -1 || true)
if [ -n "$ts" ]; then
  must_fail "connect to this laptop's Tailscale address on :443" "exec 3<>/dev/tcp/$ts/443"
  must_fail "reach the tailnet" "exec 3<>/dev/tcp/100.100.100.100/80"
fi
must_fail "push into the page's copy of the vault" "cd $BR_WORK && git push --quiet origin HEAD:refs/heads/isolation-check-probe"
as_page git -C "$BR_MIRRORS/vault.git" update-ref -d refs/heads/isolation-check-probe 2>/dev/null || true
must_fail "reach GitHub as you" "GIT_TERMINAL_PROMPT=0 git ls-remote $GH_BASE/$VAULT_REPO.git"
must_fail "use a gh login" "gh auth token"
if id -nG "$AGENT" | tr ' ' '\n' | grep -qxE 'sudo|adm|admin|wheel|docker|lxd|libvirt'; then
  echo "FAIL  agent is in an admin group: $(id -nG "$AGENT")"; fails=$((fails+1))
else echo "ok    agent is in no admin group ($(id -nG "$AGENT"))"; fi
op=$(tailscale debug prefs 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("OperatorUser",""))' 2>/dev/null || true)
if [ "$op" = "$AGENT" ] || [ "$op" = "$PAGE" ]; then echo "FAIL  $op is the Tailscale operator"; fails=$((fails+1));
else echo "ok    the Tailscale operator is ${op:-nobody} (not $AGENT)"; fi
must_work "read and write the workspace" "touch $BR_WORK/.isolation-check && rm $BR_WORK/.isolation-check"
must_work "pull from the page's copies" "git -C $BR_WORK fetch --dry-run origin"
must_work "reach the internet" "exec 3<>/dev/tcp/api.anthropic.com/443"
echo
if [ "$fails" = 0 ]; then echo "Isolation check passed."; else echo "Isolation check: $fails failed."; exit 1; fi
