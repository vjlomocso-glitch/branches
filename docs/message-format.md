# Sketch: one message format for every source

**Status: a sketch. Nothing in the tool reads or writes this yet.** It lists the fields a message would share whatever produced it: a reply in Branches, an imported Claude or Gemini conversation, another bot, an email.

The Markdown note stays the source of truth. This file says what a note's frontmatter *means*, so any message can be written as a note and read back the same way. JSON Lines and SQLite are things you build from the notes when you want them.

## What a note holds today

| Key | Used for |
| --- | --- |
| `parent` | the tree: a wikilink, or `none` at a root |
| `speaker` | who wrote it: `author`, `claude`, `gemini` |
| `created` | local time, with **no time zone** |
| `title` | the chat's title, only on a root |
| `model`, `effort` | which model and setting answered |
| `aside`, `check`, `wrap-up` | the kind of turn, see AGENTS.md |
| `edited`, `edited-by`, `edited-from` | edits; editing an answered message makes a sibling |
| `continued-from` | a chat carried on from another |
| `archived`, `source`, `source-conversation`, `source-file`, `source-id` | where an imported message came from |

Frontmatter is read one line per key, split at the first colon. So a list is written `recipients: claude, gemini`, not as a YAML block.

## The same message as JSON

```json
{
  "v": 1,
  "id": "chats/2026-01-05-plan-a-garden/0002",
  "source": { "system": "branches", "conversation": "2026-01-05-plan-a-garden", "native_id": "0002", "import": null },
  "sender": { "kind": "ai", "id": "claude", "vendor": "anthropic", "model": "the-model-name", "effort": "high" },
  "recipients": [{ "kind": "person", "id": "author" }],
  "time": { "created": "2026-01-05T21:02:39+00:00", "completed": null },
  "thread": { "parent": "chats/2026-01-05-plan-a-garden/0001", "role": "reply", "reply_to_part": null,
              "continued_from": null, "edited_from": null, "edited_by": null },
  "body": { "format": "markdown+latex", "text": "Start with the sunniest corner. ..." },
  "attachments": [],
  "ext": {}
}
```

| JSON field | Note key | Remarks |
| --- | --- | --- |
| `id` | the note's path | a ULID would only help if messages moved between vaults |
| `source.*` | `source`, `source-conversation`, `source-id`, `source-file` | one system per message |
| `sender.id` | `speaker` | kept apart from `model`, so a speaker can change models |
| `sender.model`, `sender.effort` | `model`, `effort` | AIs only |
| `recipients` | none yet: `recipients:` | implicit today; needed once one message goes to several AIs |
| `time.created` | `created` | the note has no offset |
| `time.completed` | none yet: `completed:` | for replies that run long |
| `thread.parent` | `parent` | nothing else is needed for branching |
| `thread.role` | `aside`, `check`, `wrap-up` | one field instead of three flags |
| `thread.reply_to_part` | none yet: `reply-to-part: 120-340` | answer one paragraph of a message |
| `body.text` | the text under the frontmatter | thinking and tool traces stay out |
| `attachments` | the chat's `_files/` folder | name, type, size, hash and where the bytes are |
| `ext` | none | anything only one vendor has, under its name |

Add a new key to the notes only when a feature needs it.

## What could be built from the notes

- `branch.py export <chat>`: one JSON object per line, on demand, never committed.
- An SQLite index with full-text search, rebuilt from the notes, never synced.
- More importers in the style of `.branch/reimport.py`: keep the raw export untouched and write notes from it.

## Why not make JSON Lines the source of truth

An append-only log is tidy, but notes here are not written only once: an unanswered message is edited in place, and tucking a branch away as an aside changes a flag. People also write notes by hand in Obsidian. A log would need an import step for both. Git already keeps every earlier version.

## Still open

1. Which time zone old notes were written in.
2. One message to several AIs: one message with two recipients and two sibling replies, or two records?
3. Group chats with bots: do `recipients` cover them, or is a channel its own thing?
4. Where attachments live, since large files bloat a git history.
