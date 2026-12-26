#!/data/data/com.termux/files/usr/bin/bash
# Set up the branch tool on an Android phone or tablet, in Termux.
#
# What it does, in order (safe to run again; it skips what is already done):
#   1. In Termux: installs proot-distro and gh, signs you in to GitHub, asks for storage access.
#   2. Installs Debian under proot (claude and agy are built for glibc Linux, which Termux isn't).
#   3. In Debian: installs git, Python and gh; clones the vault and its repositories into
#      Documents/branches, so Obsidian on the device opens the same folder the page uses.
#      Each repository's .git data lives inside Debian (git misbehaves on Android's shared
#      storage); the folders in Documents hold the files, with a .git file pointing there.
#   4. Installs claude and agy, lets them run any command except sudo WITHOUT ASKING YOU, and offers
#      to log in to each. Replies need that, because nobody is there to approve; read step 4 first.
#   5. Adds the command `branch-page` to Termux, which starts the page.
#
# Get it onto the device and run it, in Termux:
#   pkg install -y gh && gh auth login
#   gh api -H "Accept: application/vnd.github.raw" \
#     repos/OWNER/REPO/contents/.branch/termux-setup.sh > termux-setup.sh     (your own copy of this repository)
#   VAULT_URL=https://github.com/OWNER/REPO.git bash termux-setup.sh
#
# Another place for the vault:  VAULT=/storage/emulated/0/Notes/branches bash termux-setup.sh
set -euo pipefail

VAULT="${VAULT:-/storage/emulated/0/Documents/branches}"
VAULT_URL="${VAULT_URL:?Set VAULT_URL to your own copy of this repository, as in the lines above}"
DISTRO=debian
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }

if [[ "${PREFIX:-}" != *com.termux* ]]; then
  echo "Run this in Termux on the phone or tablet." >&2
  exit 1
fi

say "Termux packages"
pkg update -y
pkg install -y proot-distro gh

say "GitHub sign-in"
if ! gh auth status >/dev/null 2>&1; then
  echo "Sign in to GitHub (pick HTTPS, and log in with a web browser):"
  gh auth login
fi
GH_TOKEN_FOR_DEBIAN="$(gh auth token)"

say "Storage access"
if ! ls /storage/emulated/0 >/dev/null 2>&1; then
  echo "Android will ask to allow Termux access to files. Allow it."
  termux-setup-storage
  for _ in $(seq 60); do ls /storage/emulated/0 >/dev/null 2>&1 && break; sleep 1; done
fi
ls /storage/emulated/0 >/dev/null 2>&1 || { echo "No storage access. Run termux-setup-storage, allow it, then run this again." >&2; exit 1; }
mkdir -p "$(dirname "$VAULT")"

say "Debian under proot"
ROOTFS="$PREFIX/var/lib/proot-distro/installed-rootfs/$DISTRO"
if [ ! -d "$ROOTFS" ]; then
  proot-distro install "$DISTRO"
else
  echo "Already installed."
fi

# The rest runs inside Debian. It is written into Debian's /root and run from there, so the
# logins at its end can talk to you.
cat > "$ROOTFS/root/branch-setup-inner.sh" <<'INNER'
#!/bin/bash
set -euo pipefail
say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
export PATH="$HOME/.local/bin:$PATH"
GITDIRS="$HOME/git"   # each repository's .git data, kept off shared storage

if [ -z "${SKIP_INSTALL:-}" ]; then
  say "Debian packages"
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y git python3 curl ca-certificates gh
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || { echo "The page needs Python 3.11 or later; this Debian has $(python3 --version)." >&2; exit 1; }

say "GitHub, for git"
if [ -n "${GH_TOKEN_FOR_DEBIAN:-}" ]; then
  printf '%s\n' "$GH_TOKEN_FOR_DEBIAN" | gh auth login --with-token
fi
gh auth setup-git
if [ -z "$(git config --global user.name || true)" ]; then
  login="$(gh api user -q .login)"; id="$(gh api user -q .id)"
  git config --global user.name "$login"   # the account name, not the display name, which may be your real name
  git config --global user.email "$id+$login@users.noreply.github.com"
  echo "Commits from this device are signed $(git config --global user.name) <$(git config --global user.email)>."
fi
git config --global --add safe.directory '*'   # shared storage belongs to another Android user

# clone_or_pull URL FOLDER: the files in FOLDER, the .git data under $GITDIRS.
clone_or_pull() {
  local url="$1" dir="$2" name
  name="$(basename "$dir")"
  if [ -e "$dir/.git" ]; then
    echo "$name: pulling"
    git -C "$dir" pull --ff-only
  elif [ -d "$dir" ] && [ -n "$(ls -A "$dir")" ]; then
    echo "$dir exists and isn't a clone. Move it away, or pick another VAULT, then run this again." >&2
    exit 1
  else
    echo "$name: cloning"
    mkdir -p "$GITDIRS"
    git clone --separate-git-dir="$GITDIRS/$name.git" "$url" "$dir"
  fi
  git -C "$dir" config core.fileMode false     # shared storage keeps no file modes
}

say "The vault, in $VAULT"
clone_or_pull "$VAULT_URL" "$VAULT"
base="$(dirname "$VAULT_URL")"
for repo in $(python3 -c 'import sys, tomllib; print(" ".join(tomllib.load(open(sys.argv[1], "rb")).get("repos", [])))' \
                "$VAULT/.branch/config.toml"); do
  clone_or_pull "$base/$repo.git" "$VAULT/$repo"
done
mkdir -p "$VAULT/chats"

if [ -z "${SKIP_INSTALL:-}" ]; then
  say "Claude Code"
  command -v claude >/dev/null || curl -fsSL https://claude.ai/install.sh | bash
  say "Antigravity CLI (agy)"
  command -v agy >/dev/null || curl -fsSL https://antigravity.google/cli/install.sh | bash
fi
grep -q 'HOME/.local/bin' "$HOME/.bashrc" 2>/dev/null || echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.bashrc"

say "Permissions for replies (any command except sudo, without asking)"
python3 - "$VAULT" <<'PY'
import json, os, sys
vault = sys.argv[1]
rules = {
    "~/.claude/settings.json": {
        "allow": ["Bash", "Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "WebSearch", "WebFetch"],
        "deny": ["Bash(sudo *)"]},
    "~/.gemini/antigravity-cli/settings.json": {
        "allow": ["command(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "mcp(*)"],
        "deny": ["command(sudo)"]},
}
for path, want in rules.items():
    f = os.path.expanduser(path)
    os.makedirs(os.path.dirname(f), exist_ok=True)
    s = json.load(open(f)) if os.path.isfile(f) else {}
    perms = s.setdefault("permissions", {})
    perms["allow"] = list(want["allow"])
    perms["deny"] = perms.get("deny", []) + [r for r in want["deny"] if r not in perms.get("deny", [])]
    if "claude" in path:
        # Debian under proot runs as uid 0, where claude refuses bypassPermissions; acceptEdits + allow list gives full access.
        perms["defaultMode"] = "acceptEdits" if os.geteuid() == 0 else "bypassPermissions"
        s["skipDangerousModePermissionPrompt"] = True
    if "gemini" in path:
        s["agentMode"] = "accept-edits"
        s["allowNonWorkspaceAccess"] = True
        s["toolPermission"] = "always-proceed"
        s["trustedWorkspaces"] = s.get("trustedWorkspaces", []) + [vault] * (vault not in s.get("trustedWorkspaces", []))
    json.dump(s, open(f, "w"), indent=2)
    print("  " + path)
PY

if [ -z "${SKIP_INSTALL:-}" ] && [ -t 0 ]; then
  say "Logins"
  read -rp "Log in to Claude now? It opens Claude Code: type /login, follow it, then /exit. [Y/n] " a
  [[ "$a" =~ ^[Nn] ]] || (cd "$VAULT" && claude) || true
  read -rp "Log in to Antigravity now? It opens agy: sign in, then quit it. [Y/n] " a
  [[ "$a" =~ ^[Nn] ]] || (cd "$VAULT" && agy) || true
fi
INNER

say "Setting up inside Debian"
proot-distro login "$DISTRO" -- env GH_TOKEN_FOR_DEBIAN="$GH_TOKEN_FOR_DEBIAN" VAULT="$VAULT" VAULT_URL="$VAULT_URL" \
  bash /root/branch-setup-inner.sh
rm -f "$ROOTFS/root/branch-setup-inner.sh"

say "The branch-page command"
cat > "$PREFIX/bin/branch-page" <<EOF
#!/data/data/com.termux/files/usr/bin/bash
# Start the branch tool's page; Ctrl+C stops it. Pulls the vault first, for tool updates.
termux-wake-lock 2>/dev/null || true
(sleep 3; termux-open-url http://localhost:8765 2>/dev/null) &
proot-distro login $DISTRO -- bash -lc 'export PATH="\$HOME/.local/bin:\$PATH"; cd "$VAULT" && git pull --ff-only -q || echo "(could not pull the vault; starting anyway)"; python3 .branch/branch.py serve'
termux-wake-unlock 2>/dev/null || true
EOF
chmod +x "$PREFIX/bin/branch-page"

say "Done"
cat <<EOF
To chat:   type  branch-page  in Termux. The browser opens http://localhost:8765 by itself;
           if it doesn't, open that address. Ctrl+C in Termux stops the page.
Obsidian:  open the folder $VAULT as a vault.

Keep Termux running while an AI replies: branch-page holds a wake lock, and in Android's
settings you can turn off battery optimisation for Termux. Chats are per device (chats/
isn't in git), so the laptop's chats don't show here. Run this script again any time to
pull updates and re-check the setup.
EOF
