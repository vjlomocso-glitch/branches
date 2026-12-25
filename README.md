# Branches

> Small AI experiment, released into the public domain (Unlicense). Made by one person working with AI assistants. Anyone may reuse, fork or adapt it. No guarantee of usability, correctness, stability or maintenance. Archived: not accepting changes.
> **Status: Usable**, the page, the command line and the tests work on Linux with Python 3.11 or newer; the phone setup and the lock-down scripts were hardly tested, and this cleaned-up copy has only been run with stand-in AIs.

A chat page for talking with several AIs in one conversation that can **branch**. Every message is a small Markdown file that names its parent, so a conversation is a tree: ask Claude and Gemini the same question, follow both answers, go back three messages and try another path, then ask one AI to wrap up the whole tree.

It doesn't use any AI company's API. It runs the command-line tools you already have and are signed in to (`claude` for Claude Code, `agy` for Google's Antigravity), so replies come out of your normal plan, and the AIs can read and edit the files in the folder.

## Before you run it with real AIs

**Replies run on your computer with nobody there to approve what they do.** The default `config.toml` lets Claude run any shell command except `sudo`, read and edit files, and use the web. That is what makes it useful and it is also the risk. Look at the `command` lists in [.branch/config.toml](.branch/config.toml), cut them down to what you're comfortable with, or run the whole thing in a container or as a separate user. Try it with the stand-in AIs first.

## Try it in two minutes, no AI needed

You need Python 3.11+ and git. Nothing to install.

```
git clone <this repository> branches && cd branches
python3 .branch/branch.py scratch /tmp/branches-try --stub --example
cd /tmp/branches-try && python3 .branch/branch.py serve
```

Open http://localhost:8799. The AIs there are stand-ins that answer at once and cost nothing. `--example` adds a tiny made-up research project so you can see the research features; leave it off for a plain chat. Delete the folder when you're done.

## Use it for real

1. Make this folder your own private repository. Your chats will be saved in it as files, so don't put them in a public one.
2. Set your name in `.branch/config.toml`, and check the AI tables: the commands, the model names and what each AI may do. Model names go out of date fast.
3. Run `python3 .branch/branch.py serve` and open http://localhost:8765.

`python3 .branch/branch.py --help` lists the rest: new, say, ask, show, search, check, sync and so on.

## What's in it

| Path | What it is |
| --- | --- |
| `.branch/branch.py` | the server and the command line, one file, standard library only |
| `.branch/page.html` | the page, one file, made for phone, tablet and laptop |
| `.branch/config.toml` | your name, the AIs and how each is called |
| `.branch/archive.py`, `reimport.py` | turn Claude and Gemini exports into the same note format |
| `.branch/check.py` | looks for broken links and labels |
| `.branch/stub.py`, `test_branch.py` | the stand-in AIs and the tests |
| `.branch/example/` | the made-up project the tests run on |
| `.branch/system/` | scripts that move the page and the AIs to separate users |
| `.branch/termux-setup.sh` | runs it all on an Android phone, in Termux |
| `.branch/TOOL.md` | how an AI should change the tool itself: staging, try, promote, roll back |
| `docs/` | why chats are files, and a sketch of a shared message format |
| `AGENTS.md`, `CLAUDE.md`, `GEMINI.md` | what the AIs are told about the folder |

The folder also opens as an [Obsidian](https://obsidian.md) vault: see [Start here.md](Start%20here.md).

## Ideas worth stealing

- **Cold replies.** An AI answering a message isn't shown that another AI has answered it too, so you get a second opinion instead of an echo.
- **An AI's own turns are marked "(you)"** and every other AI is spoken of by name, so nobody takes credit for, or defends, what another one said.
- **A cheap editor pass.** A small model reads your prompt first and suggests a rewording, a split, or a short answer, before you spend a big model on it.
- **The tool can be changed from inside itself.** An AI edits a staging copy, you press Try, then Promote or Roll back.

## What to know before building on it

- It grew around one person's philosophical logic research. Some prompts inside `branch.py` still speak of logic, decisions and "leanings". Search for `<editor>` and change the wording to suit you.
- `python3 .branch/test_branch.py` runs the tests in a throwaway copy, with stand-in AIs (about half a minute). They passed on this copy, on Ubuntu 24.04 with Python 3.13. The page was also opened in Chromium at laptop and phone size.
- **Not tested on this copy:** real `claude` and `agy` replies, the Termux script, Tailscale, push notifications. The scripts in `.branch/system/` were only ever tested in a container.
- `branch.py` and `page.html` are about 300 KB each. AIs wrote them in small steps, and nobody has tidied them.

## Licence

The tool's own code and text are in the public domain under [the Unlicense](UNLICENSE). The bundled libraries keep their own licences: see [THIRD-PARTY.md](THIRD-PARTY.md).
