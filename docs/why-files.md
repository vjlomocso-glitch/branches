# Why chats are files, and not a database

A design note from December 2026, shortened. It weighed three questions: keep building this or adopt an existing tool, where the chats should live, and what to do next.

## Build or adopt

The point of Branches is that it runs *command-line agents* that read, edit and commit to your own files, on the plans you already pay for. That rules most tools out.

| | Branches | A hosted workspace with AI (such as Notion) | An open-source chat page (such as LibreChat or Open WebUI) |
| --- | --- | --- | --- |
| Cost for one person | nothing beyond your AI plans | a monthly plan plus credits | free, but pays per token through API keys |
| Effort | ongoing: you own about 10,000 lines | low to start; branching and cold replies must be rebuilt by hand | medium: hosting, plus a plugin for agents that touch files |
| Several AI vendors, as agents | any command-line tool is one table in `config.toml` | the vendor's own agents | many APIs, agents limited |
| Phone and tablet | a web page over a private network, Termux, Obsidian | native apps, the best of the three | a web page |
| Lock-in | none, plain Markdown in git | export loses the reply tree | its own database |

The other tools' columns are from general knowledge at the time, not from testing. The real cost of building was attention, not money.

## Where the chats live

Markdown files in git stay the one source of truth, because the agents work on files and Obsidian reads the same folder. Any other store would need an export to files before every reply.

- **Files in git:** free, works offline, keeps history, merges conflicts. One note per message suits a tree well. Chats sit with whoever hosts the remote, so use a private one, or your own machine.
- **A database (SQLite, Postgres):** earns its place only as an index rebuilt from the files, for faster search or lists. At a few megabytes of notes it isn't needed.
- **Object storage (S3 and similar):** no history and no merge, so only good for encrypted backups.

## If you carry on from here

1. Run the page on a machine that is always on, and reach it over a private network such as Tailscale.
2. Read [../.branch/system/README.md](../.branch/system/README.md) first: separate users for the page and the AIs is the part most worth finishing.
3. Add a third AI table. It is the real test of whether the tool is independent of its vendors.
4. Add a database only when listing or search gets slow.
