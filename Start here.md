# Start here

This vault holds your branching chats with Claude and Gemini. On a computer, chat in the page (`python3 .branch/branch.py serve`, then open http://localhost:8765). Use Obsidian to read, search and connect.

## Where things are

- **Chats:** `chats/<date>-<title>/`. Each message is a note named `0001`, `0002`, ….
  - `_branch` reads one branch from top to bottom. It shows the branch you last looked at in the page.
  - `_tree` is a canvas: every message as a card, every branch drawn. Claude's cards are orange, Gemini's cyan.
- **A research project, if you add one:** its repositories sit beside `chats/`. `.branch/example/` shows the shape.

## Five things worth learning in Obsidian

1. **Quick switcher** (Ctrl+O): type part of a note's name to open it, such as `0007` or `Start here`.
2. **Search** (Ctrl+Shift+F): search every file. `path:chats "map"` looks only in the chats.
3. **Command palette** (Ctrl+P): every action has a name. Try "Open graph view" or "Toggle reading view".
4. **Links and backlinks:** each message's `parent` is a link, so the graph view draws every chat as a tree, and a message's backlinks panel lists the replies to it.
5. **Reading view** (Ctrl+E) renders the math. If you use a notation pack, install the Extended MathJax plugin and run `python3 .branch/branch.py preamble`, so Obsidian knows its macros.

## Writing a message on the phone

Until the AIs run on the phone, you can still write your side there:

1. Open the chat folder and create a new note in it (any name).
2. Run "Templates: Insert template" and pick **Reply**.
3. In `parent`, type `[[` and pick the message you are answering. Write below the second `---`.

On the laptop, the message shows up in the page under its parent, ready for an AI to answer.
