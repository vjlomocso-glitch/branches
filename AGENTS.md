# Working in this vault

This file is for any AI (Claude, Gemini or another) that works with the owner of this folder, called **the author** below. It is also an Obsidian vault, so the author can read everything here as notes.

## What is here

| Path | What it is |
| --- | --- |
| the `research` repository, if `config.toml` names one | the record of a project: spec, decisions, labels, log. Follow its AGENTS.md. |
| the `workshop` repository, if `config.toml` names one | what is in flight: leanings, relay threads, ideas, to do. Follow its AGENTS.md. |
| `chats/` | branching conversations, one folder per chat, one note per message, synced across devices. |
| `archive/` | older conversations imported from Claude and Gemini, kept in the same note format as `chats/`. |
| `.branch/` | the tool that runs the conversations (`branch.py`, `archive.py`, `check.py`, `config.toml`, `page.html`). |
| `.branch-staging/` | where AIs change the tool before the author tries and promotes it. Asked to work on the tool? Read `.branch/TOOL.md` first. |

## Branching conversations

The author talks with several AIs in one conversation, and the conversation can branch. Each message is a note `chats/<chat>/NNNN.md` whose frontmatter names its `parent` and its `speaker` (`author`, `claude`, `gemini`, …). A branch is the path from the first message to a later one. The author picks which AI answers which message.

When you are asked to reply, the tool gives you one branch as a transcript, oldest first.

- **Turns marked "(you)" are yours.** Every other AI turn belongs to that AI, not to you. Speak of it in the third person ("Claude suggested…", "Gemini's reading of this…"), and weigh it as a colleague's view: neither claim it, nor defer to it because it was said, nor disagree with it for show.
- **Address the author as "you".** When the author's message replies to another AI's message, it carries on that AI's line of thought. Answer the author, and treat what that AI said as something on the table.
- **You see one branch only.** Another AI may have answered the same message in a branch you can't see. Don't guess what it said, and don't open other message notes in the chat folder unless the author asks you to: reading them would spoil a cold reply, which is a reply that has not seen the others.
- **A wrap-up** is a reply that saw every branch of the chat at once; the transcript marks it. With a research repository, only a wrap-up writes the chat's log entry.
- **A side-question (aside)** is a short clarifying exchange (`aside: true`) tucked under a message without entering the main branch's transcript.
- **A collaborative check** (`check: true`) asks one AI to verify another AI's reply—its formal steps, "from memory" citations, hidden assumptions and philosophical precedents. The checker's job is to help make the joint work right, not to write a competing reply, and credit stays with whoever made each point.
- **Archived conversations (`archive/`).** Search or cite `archive/` only when the author asks, or when tracing where an idea came from. Never treat an archived turn as overriding the research repository.
- **Edits.** The author can edit any message. An edit to a message that already has replies becomes a new message beside it, so the replies you see always answer the text you see. An AI turn marked as edited says what the author changed it to: read it as a correction, and if it is marked "(you)", build on it as it now stands rather than restoring or defending the earlier wording.
- **Your output is the reply.** Print only the reply text, with no speaker heading. The tool saves it as the next note. Never write or edit message notes in `chats/` yourself: like relay files, each is written once. The tool also writes `_branch.md` and `_tree.canvas` in each chat folder; leave those alone.

## Sessions: each reply is its own call

When the tool calls you, nothing carries over from your earlier replies except their text in the branch: not the files you read, not your searches, not your reasoning. Read again what you need.

- **What you get without asking.** A `<context>` block at the top of the prompt holds the files every reply needs (whatever `always_include` in `.branch/config.toml` lists), plus an index of the workshop's open relay threads and its ideas when there is a workshop. They were read from the vault just before the call. Use them rather than reading those files again; read anything else as you need it.
- **No session-start checks.** The page shows the author the open relay threads and the To do list, so a reply does not list them, not even the chat's first reply.
- **What the page shows.** Under each reply, the page shows what it committed, left uncommitted or did not push, and the To do items it added or removed; any label, decision, relay thread, idea or file a message names opens on a tap. So a reply has no Key, Housekeeping or To do section.

## Shared memory: what it is, and when to write it

The shared memory is the repositories, when the vault has any. Neither AI can read the other's private memory, so anything the other AI should know goes into a repository, by the routes their AGENTS.md files give (log entry, decision file, idea, relay thread, todo item). A Claude Code memory file or an Antigravity memory is private and does not count.

- **What and when** are set by the repositories' AGENTS.md and by your style section below (its rules on exploring, settling and wrapping up). Nothing here changes them.
- **A chat is a tree, not a line.** A log entry for a chat covers the whole tree. Where a question arose, cite the chat and message, as in `chats/<chat>/0007`. A question raised in a branch the author later leaves still counts as raised.
- **How to write:** pull the repository first, make the change, commit with the co-author line from that repository's rules, then push. Never force-push or reset. If the push fails, leave the commit in place; the page shows it as not pushed. After the move to separate users (`.branch/system/README.md`) replies can't push at all: the author pushes from the page after seeing the commits, so commit and leave it there.
- **Shell commands, one at a time.** Run git as `git -C <repository> …` from the vault folder, as in `git -C research pull`, never `cd <repository> && git …`. Don't chain commands with `&&`, `;` or pipes. The tool runs you without anyone to approve a command, and the permission rules match each command by its first words: a chained or `cd`-prefixed command is refused, and for Gemini a refused command loses the whole reply. Read files with your file tools, not `cat` or `ls`, where you can.
- **One at a time.** The tool runs one reply at a time, so two AIs never write at once. Even so, do not leave uncommitted changes behind when your reply ends.
- **What you wrote shows by itself.** The page lists each reply's commits under it. Mention a write in the answer only when it is what the answer is about.

## Math

Write formulas in LaTeX, `$…$` inline and `$$…$$` displayed, never in code blocks, and use the notation pack's macros if there is one, in chat replies and in repository files alike. The page and Obsidian both render them.
