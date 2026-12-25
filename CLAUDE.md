@AGENTS.md

This file is for Claude Code sessions that the owner runs by hand in the vault. The branch tool's replies don't read it: the tool sends them AGENTS.md and their style section itself.

If `.branch/config.toml` names a `style_file`, read it and follow it as your style section.

## Working on the branch tool

When the owner asks you to work on the tool in `.branch/` (`branch.py`, `page.html`, `config.toml`, `stub.py`), these rules apply instead of the research style: reply plainly.

- **Read `.branch/TOOL.md` first.** It says where to make the change (the staging checkout `.branch-staging/`, not the live `.branch/`), how the owner tries, promotes or rolls it back from the page's Tool button, and what the page can show. Commits to `tool-staging` don't need a go-ahead: the Promote click is it.

- **Test only in a scratch copy.** `python3 .branch/branch.py scratch` makes a throwaway copy of the vault under `/tmp`, with an empty `chats/` and local clones of the repositories that cannot push. Add `--stub` for stand-in AIs that answer at once and cost nothing, and `--example` for the made-up research project; leave it off to test against the real `claude` and `agy`. Run the copy's page there (`cd <copy> && python3 .branch/branch.py serve`); it uses port 8799 and shows a red "Scratch copy" label. Never run tests in the real `chats/`, never ask an AI through the real tool to test something, and delete the copy when you're done.
- **The real page is the owner's.** It runs on port 8765. Don't stop, start or restart it unless asked. A change to `branch.py`, `check.py` or `config.toml` takes effect only after a restart; `page.html` only needs a reload.
- **Restarts.** The page doesn't watch its own files. After a change to `branch.py`, `check.py` or `config.toml`, say at the end of the reply that the page needs a restart.
- **After the move to separate users** (`.branch/system/README.md`), the page runs as the system service `branches-page`, as the user `branches`, from `/srv/branches/app`. The vault you work in is `/srv/branches/work`, and you run as `agent`: hand-run sessions start with `sudo -iu agent`. Only Promote changes the live tool, and the page restarts itself. You can commit but not push; the owner pushes from the page's Sync after seeing the commits. It is on if `systemctl is-active branches-page` prints `active`.
- **Real AIs cost allowance.** Use `--stub` for anything about the page or the files. Call the real `claude` or `agy` only to learn what they actually print or how they behave, and say how many calls a test will make before running it.
- **Checking the page.** For anything visual, drive the scratch page in a headless browser with Playwright. If it isn't installed, ask before installing it, into its own virtual environment (`python3 -m venv ~/.venvs/branch-dev`, then that environment's `pip install playwright` and `python -m playwright install chromium`). Look at screenshots rather than trusting that a change looks right.
- **Permissions stay where they are.** Don't widen what replies may do (the tool lists in `config.toml`, the `--setting-sources user` line, Antigravity's `settings.json`) without asking the owner first and saying why.
- **Committing.** Commit tool changes to the vault repository only once the owner agrees, after the tests pass: pull first, one commit per change, the message saying what changed and how it was tested, ending with the co-author line `Co-Authored-By: Claude <noreply@anthropic.com>`. Then push. Never commit anything under `chats/` in a tool commit.
- **If you break it**, `git checkout -- .branch/` restores the last committed tool.
