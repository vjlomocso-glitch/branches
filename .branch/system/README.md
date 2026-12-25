# Locking down what replies can change

**Tested only in a container, never on a real machine.** Without these steps a reply runs as you: it could push to
any of your repositories, call the page's own API to promote, roll back or delete, and edit `branch.py`.
After these steps:

| A reply can't | Because |
| --- | --- |
| push to GitHub | it runs as `agent`, which holds no GitHub login; the token is in `/etc/credstore`, handed only to the page's service |
| promote, roll back, delete or push through the page | `agent` can't connect to the page (firewall rule by user), and every API call needs a paired device's key, kept in your browsers |
| change the live tool | the live tool is `/srv/branches/app`, owned by `branches`; only Promote changes it |
| run script inside the page | the page refuses any script it didn't load itself, shows raw HTML in replies as text, and loads KaTeX from its own copy |
| reach your files through the page | the page refuses to read or write a link in the workspace that leads out of it |
| read your home, sudo, change Tailscale | file permissions, no sudo rule, not the Tailscale operator |

What replies still do: read and write the workspace, run any command as `agent`, use the web, commit,
branch, merge, run Try, tests and screenshots. Their commits wait for you: **Sync** lists them per
repository and pushes them when you tap **Push**, exactly those commits, never with force, and never a
commit that adds something that looks like a token or a key.

## Who runs what

| User | Runs | Owns |
| --- | --- | --- |
| `agent` | every reply, the editor, Try, workspace git, and tool sessions you run by hand | `/srv/branches/work` (the vault and its repositories) and its own Claude and Gemini logins |
| `branches` | the page (`branches-page.service`, from boot) | `/srv/branches/app` (the live tool), `/srv/branches/state` (device keys, `host.toml`), `/srv/branches/mirrors` (its copies of each repository) |
| you | the desktop, these scripts | everything else |

The page tells itself apart from the old setup by `host.toml` (see `host.toml.example`). Without it, the
tool runs as you, in the folder it is in. Three things hold either way: a POST must come from the page's own address and port, the page sends a script
policy, and HTML in a reply shows as text.

## Steps, on a machine that stays on

Ubuntu or Debian with systemd and Tailscale. Run them from your vault (`cd ~/branches`), one at a time. Each says what's next. Read each script
before you run it; they're short. Nothing switches over until step 5, and step 5 can be undone.

1. **Users and folders.** `sudo bash .branch/system/1-users.sh`
   Makes `agent` (no password, no sudo), `branches` (a system user), the group `branchwork`, the folders
   under `/srv/branches`, and two sudo rules: `branches` may run commands as `agent`, nothing else; and you
   may become `agent` without a password (`sudo -iu agent`), so signing in to a new AI never asks for one.
   Every AI runs as that one `agent` user, so switching or adding a vendor needs no new user: a new table
   in `config.toml` (through Promote), the CLI installed in `agent`'s `~/.local/bin`, and a sign-in.

2. **Firewall.** `sudo bash .branch/system/2-firewall.sh`
   `agent` can't connect to the page (on any address, including the laptop's own Tailscale address, which
   would arrive as you), your tailnet, or your home network. It keeps the internet and name lookups.

3. **The agent's own AI logins** (as `agent`, which has no sudo, so each tool goes in its home):
   ```
   sudo -iu agent
   curl -fsSL https://claude.ai/install.sh | bash     # Claude Code, into ~/.local/bin
   claude                                             # sign in: open the link it prints on your phone
   ```
   Then install `agy` the way you installed it for yourself, into `~/.local/bin`, and sign in with
   `agy` the same way. Copy your Antigravity settings so replies keep the same permissions:
   `~/.gemini/antigravity-cli/settings.json` (from your home, with `sudo cp`, then `sudo chown agent:agent`).
   Type `exit` to come back.

4. **The push token.** On GitHub, Settings → Developer settings → Fine-grained tokens: resource owner
   you, access to the vault's repositories only, permission **Contents: read and write** only.
   Then:
   ```
   sudo install -d -m 700 /etc/credstore
   sudo sh -c 'umask 077; cat > /etc/credstore/branches-github-token'   # paste the token, Enter, Ctrl+D
   ```

5. **The move.** Finish or stop any reply first, and Sync so nothing of the tool is unpushed.
   `sudo BRANCHES_GH_OWNER=your-github-name BRANCHES_VAULT_REPO=your-vault-repo bash .branch/system/3-cutover.sh --login YOU@github`
   Your Tailscale login is what `tailscale whois $(tailscale ip -4)` shows under User. The script stops
   a `branch-page` user service if you made one, copies the vault to `/srv/branches/work` (your `~/branches`
   stays as it is), makes the page's copies of each repository, clones the live tool to
   `/srv/branches/app`, starts `branches-page.service` and runs the isolation check. Same address as before.

6. **Pair your devices.** `sudo branches-pair` prints a code and a link. Open the link on your phone (or
   type the code there). Then on the phone: Editor settings → Devices → Pair another device, for the
   tablet and for the laptop's own browser. Revoke a device there too.

7. **Check.** `sudo bash .branch/system/5-isolation-check.sh`: every line must say ok. Run it again after
   any change to the system.

**To go back:** `sudo bash .branch/system/4-undo-cutover.sh` stops the new page, copies the workspace
(chats and commits made since the move) back into `~/branches` (your old copy is kept beside it as
`branches.before-undo`), points the repositories at GitHub again and starts the old user service.

## After the move

- **Working on the tool by hand:** `sudo -iu agent`, then `cd /srv/branches/work` and `claude` or `agy`.
  Claude's desktop app and anything you start as yourself still run with your rights: use them for
  planning, not for running things in the workspace.
- **Restarting the page:** `sudo systemctl restart branches-page`. Its log:
  `journalctl -u branches-page`. Promote and Roll back restart it by themselves.
- **Memory and processes:** replies run inside the page's service, which is capped at 5 GB and 1024
  processes (`branches-page.service`), so a runaway reply can't take the laptop down.

## Not done yet

- Running any of this on a real machine.
- Pairing is by code or link, not a QR code.
- The root-owned runner that only runs a reviewed commit of a setup script.
- Usage logging and limit detection for both AIs.
- Removing the old `--lan` key and cookie code. The new setup doesn't use it; it stays for the old one
  until the move is done.
- A tailnet policy: no Funnel, your devices only. You set it in Tailscale's admin console.
