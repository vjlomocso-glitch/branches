# Shared by the setup scripts. Paths and names in one place.
set -euo pipefail
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
cd /   # the other users can't enter your folders, and commands run as them start where we are
BR_ROOT=/srv/branches
BR_APP=$BR_ROOT/app            # the live tool: a clone of the vault repository (only .branch/ checked out), owned by branches
BR_STATE=$BR_ROOT/state        # host.toml and device keys: branches only
BR_WORK=$BR_ROOT/work          # the workspace: the vault and its repositories, owned by agent
BR_MIRRORS=$BR_ROOT/mirrors    # bare copies for pull and push: branches writes, agent reads
AGENT=agent
PAGE=branches
SHARED=branchwork              # agent and branches: so the page can write chat notes beside the agent's files
CREDSTORE=/etc/credstore/branches-github-token
OWNER=${BRANCHES_OWNER:-${SUDO_USER:-}}   # you: the account that runs the desktop today
# the other repositories in the vault, from config.toml
mapfile -t REPOS < <(python3 -c 'import sys, tomllib; print("\n".join(tomllib.load(open(sys.argv[1], "rb")).get("repos", [])))' "$HERE/../config.toml" | grep . || true)
VAULT_REPO=${BRANCHES_VAULT_REPO:-branches}   # the vault's own repository on GitHub
GH_OWNER=${BRANCHES_GH_OWNER:-YOUR-GITHUB-NAME}
GH_BASE=${BRANCHES_GH_BASE:-https://github.com/$GH_OWNER}   # overridable only to test these scripts

need_root() { [ "$(id -u)" = 0 ] || { echo "Run this with sudo." >&2; exit 1; }; }
say() { printf '\n== %s\n' "$*"; }
# sudo -u alone may keep your HOME; git's --global settings must land in the right user's home.
as_agent() { sudo -u "$AGENT" env HOME="$(getent passwd "$AGENT" | cut -d: -f6)" "$@"; }
as_page() { sudo -u "$PAGE" env HOME="$(getent passwd "$PAGE" | cut -d: -f6)" "$@"; }
