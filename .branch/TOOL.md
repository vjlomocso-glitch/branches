# Working on the branch tool

This is for any AI (Claude, Gemini or another) that the owner asks to change the tool in `.branch/`, whether you're running in a reply inside Branches or in a session run by hand. It covers where to make the change, how the owner gets to see it, and what the page can show.

## Where to change it: the staging checkout

Don't edit the live `.branch/`. The page in use runs from it.

Change the **staging checkout** instead. It is `.branch-staging/` in the vault: a git worktree on the branch `tool-staging` that holds `.branch/` and the vault's top-level files. Git and Obsidian both ignore it.

- `python3 .branch/branch.py staging` creates it if it's missing, and says what's staged and whether the live tool has changed since staging branched off. The page's **Tool** button can also create it.
- Edit `.branch-staging/.branch/…`, then commit there, one commit per change, with a subject the owner can read in a list: `git -C .branch-staging add -A`, then `git -C .branch-staging commit -m "…"`. Each subject shows up on the Tool sheet. Don't push `tool-staging`, and never commit on master.
- If the staging command says the live tool changed, the owner can tap **Update staging from live**. If that hits a conflict, merge the vault's `HEAD` into `tool-staging` in `.branch-staging/` yourself, then commit.
- Only `.branch/` gets promoted. A change to `AGENTS.md`, `CLAUDE.md`, `.gitignore` or a repository's layout is an ordinary vault change. Say so, and leave it to the owner.

## How the owner sees it: Tool → Try → Promote or Roll back

When you finish, tell the owner to open **Tool** on the Desk and tap **Try new version**. That serves your staged tool on the next port (8766 beside the live 8765), on a fresh copy of the chats. Stand-in AIs answer there unless Real AIs is turned on. Nothing done there reaches the real chats or repositories.

If the owner likes it, they tap **Promote** and confirm. The live `.branch/` becomes the staged one in a single commit, which is then pushed, and the page restarts by itself. After the move to separate users, the commit is made in the page's own clone on top of GitHub's branch, and Try runs as the agent. **Roll back** undoes the last promotion the same way. After a roll-back, staging keeps your version so you can fix it.

Promote waits until staging has no uncommitted edits, the live `.branch/` has none either, staging has been updated from live, and no reply is running. The sheet says which of these is holding it up.

The owner clicks and doesn't type. Anything that needs a go-ahead gets a button and an "are you sure" dialog (`confirmSheet`), not a word to type. One press is the go-ahead for that one action.

## What a reply can't do (the gate)

After the move to separate users the page runs as `branches` and every reply, Try and workspace git command runs as `agent`, which can't push, can't reach the page, and can't touch the live tool (`.branch/system/README.md`). Keep it that way when you change the tool:

- **Anything outward-facing or destructive goes through the page** and the owner's tap: push, Promote, Roll back, deletes. Don't add a way for a reply to do one by itself.
- **Never run git as the page in the agent's repositories.** Use `run_git`, which runs it as the agent there. A hook or config line in those repositories would otherwise run with the page's rights.
- **Never load script from the workspace into the page,** and show what an AI wrote as text: the page's script policy and `render()` already do; keep new views on them.
- **A file the page reads or writes in the workspace may be a link.** With `run_as` set, the page refuses one that leads out of the workspace; don't route around that with `os` calls.
- **Host settings** (`run_as`, the workspace, device keys, mirrors) live in `host.toml`, outside the repository, not in `config.toml`.

## What the page can show

It was built for a phone (360×592), a tablet (1500×660 or 980×1376, touch) and a laptop (1226×844), all in Firefox. Anything you add must work at phone width, with tap targets at least 44px.

Before building something, check whether an existing surface already does the job:

- **Replies already link themselves.** Labels, decisions, relay threads, ideas, file paths, and `chats/<chat>/<NNNN>` references in a reply become tappable (`linkify`, `openRef`). A tap opens a card or the side reader (`openSide`). Under each reply the page lists what the reply committed, left uncommitted or didn't push, and the To do items it added or removed. So naming a file or decision is often enough, without any new UI.
- **Header** (`drawDocBtn`): the title and a subtitle line for short state, such as "Scratch copy" or "Trying new version". On the Desk it also has Editor, Tool and Sync. Inside a chat it has Messages, Desk and the chat menu.
- **Desk** (`drawDesk`, `drawDeskFeed`, `drawDeskSide`): the feed of starting points, your threads, accepted changes, and the side panel's tabs (`drawSide`).
- **Sheets** (`#sheetHost`, closed with `closeSheet()`): bottom sheets on a phone and centred dialogs on wide screens. Use them for settings, lists of actions, and anything the owner picks from. Examples are `openDeskSettings` (switches), `openThreadPicker` (a list), `openToolSheet` (status and buttons) and `confirmSheet` (are you sure).
- **Screens** (`#scrChats`, `#scrChat`, `#scrWho`, with `screenBar()`): full-height views such as Chats and This chat.
- **Message sheet** (`openMsgSheet`): actions on one message.
- **Status toast** (`status(msg, isError)`): one line. A message ending in "…" stays up while work runs, an error stays until tapped, and anything else fades.

## Adding to it

- **Server** (`branch.py`, standard library only): add a route to `Handler.do_GET` or `do_POST`. Raise `AskError("…")` for anything the owner should read: it becomes a 409, and the page shows the text as an error toast. Write that text in plain words, saying what to do next.
- **Page** (`page.html`, a single file): call the server with `await api(path, body)`, which throws on an error. Colors come from the CSS variables and icons from `IC`. Follow the patterns above, and match how the Tool sheet is built.
- **Settings** belong in `config.toml`, with defaults set in `load_config` or where the setting is read, so that an older config still works.

## Testing your change

Test before you say it's ready. Run these from the vault folder, one command at a time. Replies inside Branches are allowed to run them:

- `python3 .branch/branch.py test-staging` runs the staged tool's test suite (`test_branch.py`) in a throwaway copy of the vault, with stand-in AIs, then deletes the copy. It takes well under a minute. When you add a feature, add a test for it to `.branch-staging/.branch/test_branch.py`.
- `python3 .branch/branch.py shots-staging` screenshots the staged page on a copy of the chats at phone, tablet and laptop sizes, and saves them under `.branch/runs/shots/`. Open the PNGs with your file tools and look at them; don't assume a change looks right. `--click SELECTOR` (repeatable) clicks before the next screenshot, so `--click '#toolBtn'` opens the Tool sheet, and `--click 'text=Chats'` clicks by visible text. `--size phone` limits the sizes. The throwaway copy isn't a git repository, so its Tool sheet only says that.
- `python3 .branch/branch.py staging` shows what's staged and whether staging is behind the live tool.

Then commit in `.branch-staging/` and tell the owner what changed and what you tested. Point them to Tool, then Try new version. If a test fails and you can't fix it, say so plainly and leave the failing change uncommitted or reverted.

Neither command touches the live page, the chats or the repositories. Both still run code from staging, so keep the staged tool free of anything you wouldn't run on the owner's machine.

In a session run by hand, the vault's CLAUDE.md also applies: test in scratch copies, never in the real `chats/`. Ask the owner before widening what replies may do, meaning the tool lists in `config.toml`, `--setting-sources user`, or Antigravity's `~/.gemini/antigravity-cli/settings.json`.
