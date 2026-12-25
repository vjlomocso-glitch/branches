#!/usr/bin/env python3
"""Convert exported Claude and Gemini conversations into app-like research notes in archive/.

Safe to run with `python3 -I .branch/archive.py import ~/Downloads`:
standard library only, reads zip archives without extracting executable files, filters out
empty stubs and anything SKIP_TITLE_PATTERNS names (listing what was skipped in archive/_index.md),
and writes each conversation in the same per-message Markdown + _branch.md + _tree.canvas shape
that chats/ uses.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import html.parser
import json
import re
import shutil
import zipfile
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
VAULT = TOOL_DIR.parent

# Conversations to leave out, by title or first words, such as re.compile(r"\bprinter driver\b", re.I).
SKIP_TITLE_PATTERNS: list[re.Pattern] = []

def slugify(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48].strip("-")
    return s or "conversation"


def is_research_thread(title: str, full_text: str) -> tuple[bool, str]:
    """Return (keep, reason_if_excluded)."""
    clean_title = title.strip()
    if not full_text.strip():
        return False, "empty conversation"
    for pat in SKIP_TITLE_PATTERNS:
        if pat.search(clean_title) or pat.search(full_text[:240]):
            return False, "matches SKIP_TITLE_PATTERNS"
    return True, ""


# ---------------------------------------------------------------- HTML -> Markdown (for Gemini Takeout)

class _HtmlToMd(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.out: list[str] = []
        self.list_stack: list[tuple[str, int]] = []
        self.in_pre = False
        self.in_code = False
        self.href_stack: list[str] = []
        self.in_table = False
        self.table_rows: list[list[str]] = []
        self.cur_row: list[str] | None = None
        self.cur_cell: list[str] | None = None

    def _emit(self, s: str) -> None:
        if self.cur_cell is not None:
            self.cur_cell.append(s)
        else:
            self.out.append(s)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        at = dict(attrs)
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            lvl = int(tag[1])
            self._emit(f"\n\n{'#' * lvl} ")
        elif tag == "p":
            if not self.list_stack:
                self._emit("\n\n")
        elif tag == "br":
            self._emit("  \n" if self.cur_cell is None else " ")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag == "pre":
            self.in_pre = True
            self._emit("\n\n```\n")
        elif tag == "code":
            self.in_code = True
            if not self.in_pre:
                self._emit("`")
        elif tag == "blockquote":
            self._emit("\n\n> ")
        elif tag == "ul":
            self.list_stack.append(("ul", 0))
            self._emit("\n")
        elif tag == "ol":
            self.list_stack.append(("ol", 0))
            self._emit("\n")
        elif tag == "li":
            indent = "  " * max(0, len(self.list_stack) - 1)
            if self.list_stack and self.list_stack[-1][0] == "ol":
                kind, n = self.list_stack[-1]
                self.list_stack[-1] = (kind, n + 1)
                self._emit(f"\n{indent}{n + 1}. ")
            else:
                self._emit(f"\n{indent}- ")
        elif tag == "a":
            self.href_stack.append(at.get("href") or "")
            self._emit("[")
        elif tag == "table":
            self.in_table = True
            self.table_rows = []
        elif tag == "tr" and self.in_table:
            self.cur_row = []
        elif tag in ("td", "th") and self.cur_row is not None:
            self.cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._emit("\n\n")
        elif tag == "p":
            if not self.list_stack:
                self._emit("\n\n")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag == "pre":
            self.in_pre = False
            self._emit("\n```\n\n")
        elif tag == "code":
            if not self.in_pre:
                self._emit("`")
            self.in_code = False
        elif tag in ("ul", "ol"):
            if self.list_stack:
                self.list_stack.pop()
            self._emit("\n")
        elif tag == "a":
            href = self.href_stack.pop() if self.href_stack else ""
            self._emit(f"]({href})" if href else "]")
        elif tag in ("td", "th") and self.cur_cell is not None and self.cur_row is not None:
            cell_txt = " ".join("".join(self.cur_cell).split()).replace("|", "\\|")
            self.cur_row.append(cell_txt)
            self.cur_cell = None
        elif tag == "tr" and self.cur_row is not None:
            if any(self.cur_row):
                self.table_rows.append(self.cur_row)
            self.cur_row = None
        elif tag == "table" and self.in_table:
            self.in_table = False
            if self.table_rows:
                cols = max(len(r) for r in self.table_rows)
                padded = [r + [""] * (cols - len(r)) for r in self.table_rows]
                lines = ["| " + " | ".join(padded[0]) + " |",
                         "| " + " | ".join(["---"] * cols) + " |"]
                for r in padded[1:]:
                    lines.append("| " + " | ".join(r) + " |")
                self.out.append("\n\n" + "\n".join(lines) + "\n\n")
            self.table_rows = []

    def handle_data(self, data: str) -> None:
        self._emit(data)

    def handle_entityref(self, name: str) -> None:
        self._emit(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        self._emit(html.unescape(f"&#{name};"))

    def get_markdown(self) -> str:
        raw = "".join(self.out)
        raw = re.sub(r"[ \t]+\n", "\n", raw)
        raw = re.sub(r"\n{3,}", "\n\n", raw)
        return raw.strip()


def html_to_md(src: str) -> str:
    p = _HtmlToMd()
    p.feed(src)
    p.close()
    return p.get_markdown()


# ---------------------------------------------------------------- writing archive folders & views

SPEAKER_NAMES = {"author": "Author", "claude": "Claude", "gemini": "Gemini"}
COLORS = {"claude": "2", "gemini": "5"}


def write_archive_conversation(
    archive_root: Path,
    folder_name: str,
    title: str,
    source: str,
    messages: list[dict],
    extra_root: dict | None = None,
) -> dict:
    """Write messages (each: {id, parent, speaker, created, text}) into archive/<folder_name>/."""
    folder = archive_root / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    rel = f"archive/{folder_name}"

    nodes_by_id = {m["id"]: m for m in messages}
    for i, m in enumerate(messages):
        lines = ["---"]
        if i == 0:
            lines.append(f"title: {json.dumps(title, ensure_ascii=False)}")
            lines.append("archived: true")
            lines.append(f"source: {source}")
            for k, v in (extra_root or {}).items():
                lines.append(f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, str) else v}")
        parent = m.get("parent")
        lines.append(f'parent: "[[{rel}/{parent}|{parent}]]"' if parent else "parent: none")
        lines.append(f"speaker: {m['speaker']}")
        if m.get("created"):
            lines.append(f"created: {m['created']}")
        lines += ["---", "", m["text"].strip(), ""]
        (folder / f"{m['id']}.md").write_text("\n".join(lines), encoding="utf-8")

    focus = max(messages, key=lambda x: (x.get("created") or "", x["id"]))["id"]
    path = []
    cur: str | None = focus
    seen = set()
    while cur and cur in nodes_by_id and cur not in seen:
        seen.add(cur)
        path.append(nodes_by_id[cur])
        cur = nodes_by_id[cur].get("parent")
    path.reverse()

    def kids_of(pid: str | None) -> list[dict]:
        return [m for m in messages if m.get("parent") == pid]

    out = [
        "---",
        "cssclasses: branch-view",
        "---",
        "",
        f"Archived conversation ({source}) ending at **{focus}**: " + " → ".join(n["id"] for n in path),
        "",
    ]
    for idx, n in enumerate(path):
        sname = SPEAKER_NAMES.get(n["speaker"], n["speaker"].title())
        out.append(f"## {sname} · [[{rel}/{n['id']}|{n['id']}]]")
        out.append(f"![[{rel}/{n['id']}]]")
        out.append("")
        nxt = path[idx + 1]["id"] if idx + 1 < len(path) else None
        others = [c for c in kids_of(n["id"]) if c["id"] != nxt]
        if others:
            out.append("> Other branches here: " + ", ".join(
                f"[[{rel}/{c['id']}|{c['id']}]] ({SPEAKER_NAMES.get(c['speaker'], c['speaker'])})" for c in others))
            out.append("")
    (folder / "_branch.md").write_text("\n".join(out), encoding="utf-8")

    W, H, GX, GY = 440, 320, 60, 120
    pos: dict[str, tuple[float, int]] = {}
    leaf = [0]

    def place(ident: str, depth: int) -> float:
        ks = sorted(kids_of(ident), key=lambda x: x["id"])
        if not ks:
            x = leaf[0] * (W + GX)
            leaf[0] += 1
        else:
            xs = [place(k["id"], depth + 1) for k in ks]
            x = sum(xs) / len(xs)
        pos[ident] = (x, depth)
        return x

    for r in sorted(kids_of(None), key=lambda x: x["id"]):
        place(r["id"], 0)
    cnodes, edges = [], []
    for ident, (x, depth) in pos.items():
        n = nodes_by_id[ident]
        c = {"id": f"m{ident}", "type": "file", "file": f"{rel}/{ident}.md",
             "x": int(x), "y": depth * (H + GY), "width": W, "height": H}
        if COLORS.get(n["speaker"]):
            c["color"] = COLORS[n["speaker"]]
        cnodes.append(c)
        p = n.get("parent")
        if p in pos:
            edges.append({"id": f"e{p}-{ident}", "fromNode": f"m{p}",
                          "fromSide": "bottom", "toNode": f"m{ident}", "toSide": "top"})
    (folder / "_tree.canvas").write_text(json.dumps({"nodes": cnodes, "edges": edges}, indent=1), encoding="utf-8")

    return {
        "chat": f"archive/{folder_name}",
        "folder": folder_name,
        "title": title,
        "source": source,
        "date": (messages[0].get("created") or "")[:10],
        "messages": len(messages),
        "branches": sum(1 for m in messages if len(kids_of(m["id"])) > 1),
    }


# ---------------------------------------------------------------- Claude & Gemini parsers

def extract_claude_text(msg: dict) -> str:
    blocks = msg.get("content") or []
    if blocks:
        parts = []
        for b in blocks:
            if isinstance(b, dict) and b.get("type") == "text":
                t = (b.get("text") or "").strip()
                if t:
                    parts.append(t)
        if parts:
            return "\n\n".join(parts)
        if all(isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result", "thinking") for b in blocks):
            return ""
    return (msg.get("text") or "").strip()


def convert_claude_zip(zip_path: Path, archive_root: Path, used_names: set[str]) -> tuple[list[dict], list[dict]]:
    kept, excluded = [], []
    with zipfile.ZipFile(zip_path) as z:
        convs = json.loads(z.read("conversations.json"))

    for c in sorted(convs, key=lambda x: x.get("created_at") or ""):
        raw_msgs = c.get("chat_messages") or []
        title = (c.get("name") or "").strip() or "(untitled)"
        date_str = (c.get("created_at") or "")[:10] or "2026-01-01"

        raw_parent: dict[str, str | None] = {}
        clean_text: dict[str, str] = {}
        msg_by_uuid: dict[str, dict] = {}
        for m in raw_msgs:
            u = m.get("uuid")
            if not u:
                continue
            pu = m.get("parent_message_uuid")
            if not pu or pu.startswith("00000000-0000"):
                pu = None
            raw_parent[u] = pu
            txt = extract_claude_text(m)
            for att in m.get("attachments") or []:
                fn = att.get("file_name") or "attachment"
                ec = (att.get("extracted_content") or "").strip()
                if ec and ec not in txt:
                    snippet = ec if len(ec) <= 12000 else ec[:12000] + "\n… (attachment truncated)"
                    txt = (txt + f"\n\n<details><summary>Attached: {fn}</summary>\n\n{snippet}\n\n</details>").strip()
            clean_text[u] = txt
            msg_by_uuid[u] = m

        full_concat = "\n\n".join(t for t in clean_text.values() if t)
        ok, reason = is_research_thread(title, full_concat)
        if not ok:
            if full_concat.strip():
                excluded.append({"source": "claude", "date": date_str, "title": title,
                                 "messages": len(raw_msgs), "reason": reason})
            continue

        kept_uuids = [m["uuid"] for m in raw_msgs if m.get("uuid") in clean_text and clean_text[m["uuid"]]]
        kept_set = set(kept_uuids)

        def effective_parent(u: str) -> str | None:
            p = raw_parent.get(u)
            visited = set()
            while p and p not in kept_set and p not in visited:
                visited.add(p)
                p = raw_parent.get(p)
            return p if p in kept_set else None

        eff_parent = {u: effective_parent(u) for u in kept_uuids}
        child_counts: dict[str | None, int] = {}
        for u in kept_uuids:
            p = eff_parent[u]
            child_counts[p] = child_counts.get(p, 0) + 1

        merged_nodes: list[dict] = []
        uuid_to_id: dict[str, str] = {}
        for u in kept_uuids:
            m = msg_by_uuid[u]
            speaker = "author" if m.get("sender") == "human" else "claude"
            p = eff_parent[u]
            created = (m.get("created_at") or "")[:19].replace("Z", "")
            if p and p in uuid_to_id:
                prev_id = uuid_to_id[p]
                prev_node = next(x for x in merged_nodes if x["id"] == prev_id)
                if prev_node["speaker"] == speaker and child_counts.get(p, 0) == 1:
                    prev_node["text"] = prev_node["text"] + "\n\n" + clean_text[u]
                    uuid_to_id[u] = prev_id
                    continue
            ident = f"{len(merged_nodes) + 1:04d}"
            uuid_to_id[u] = ident
            merged_nodes.append({
                "id": ident,
                "parent": uuid_to_id.get(p) if p else None,
                "speaker": speaker,
                "created": created,
                "text": clean_text[u],
            })

        if not merged_nodes:
            continue

        base = f"{date_str}-claude-{slugify(title)}"
        fname, n = base, 2
        while fname in used_names:
            fname, n = f"{base}-{n}", n + 1
        used_names.add(fname)
        info = write_archive_conversation(
            archive_root, fname, title, "claude.ai", merged_nodes,
            extra_root={"original_uuid": c.get("uuid", "")}
        )
        kept.append(info)

    return kept, excluded


def gemini_session_title(first_prompt: str, is_canvas: bool) -> str:
    if is_canvas:
        return first_prompt.removeprefix("Created Gemini Canvas titled ").strip()[:72]
    t = first_prompt.strip()
    t = re.sub(r"^@GitHub MCP Server\s*", "", t, flags=re.I)
    t = re.sub(r"^\[note:.*?\]\s*", "", t, flags=re.I | re.S)
    t = re.sub(r"^#+\s*(Intro|1\.\s*Demographics Information)\s*", "", t, flags=re.I)
    first_sent = re.split(r"[\n.?!]", t.strip())[0].strip()
    first_sent = re.sub(r"\s+", " ", first_sent)
    return (first_sent[:68].rstrip(" ,;:") + ("…" if len(first_sent) > 68 else "")) or "Gemini session"


def convert_gemini_zip(zip_path: Path, archive_root: Path, used_names: set[str]) -> tuple[list[dict], list[dict]]:
    kept, excluded = [], []
    with zipfile.ZipFile(zip_path) as z:
        g = json.loads(z.read("Takeout/My Activity/Gemini Apps/MyActivity.json"))

    items = [x for x in reversed(g) if not (x.get("title") or "").startswith("Cleared ")]
    sessions: list[list[tuple[dt.datetime, dict]]] = []
    for x in items:
        ts = dt.datetime.fromisoformat(x["time"].replace("Z", "+00:00"))
        if sessions and (ts - sessions[-1][-1][0]).total_seconds() <= 7200:
            sessions[-1].append((ts, x))
        else:
            sessions.append([(ts, x)])

    for sess in sessions:
        date_str = sess[0][0].strftime("%Y-%m-%d")
        first_raw_title = (sess[0][1].get("title") or "").strip()
        is_canvas = first_raw_title.startswith("Created Gemini Canvas")
        raw_prompt0 = first_raw_title.removeprefix("Prompted ").strip()
        title = gemini_session_title(raw_prompt0 if not is_canvas else first_raw_title, is_canvas)

        turns: list[tuple[str, str, str]] = []
        has_any_reply = False
        for ts, item in sess:
            raw_t = (item.get("title") or "").strip()
            created = ts.strftime("%Y-%m-%dT%H:%M:%S")
            is_item_canvas = raw_t.startswith("Created Gemini Canvas")
            prompt_txt = raw_t[len("Prompted "):].strip() if raw_t.startswith("Prompted ") else f"*{raw_t}*"
            if any(pat.search(prompt_txt) for pat in SKIP_TITLE_PATTERNS):
                continue
            html_chunks = [h.get("html") or "" for h in (item.get("safeHtmlItem") or []) if h.get("html")]
            reply_md = "\n\n".join(html_to_md(ch) for ch in html_chunks).strip()
            if reply_md:
                has_any_reply = True
            elif is_item_canvas:
                # Skip standalone Canvas creation log lines when Takeout stored no text/reply for them
                continue
            if turns and turns[-1][1] == prompt_txt and not turns[-1][2]:
                turns[-1] = (created, prompt_txt, reply_md)
            else:
                turns.append((created, prompt_txt, reply_md))

        if not turns or not has_any_reply:
            excluded.append({"source": "gemini", "date": date_str, "title": title,
                             "messages": len(sess), "reason": "activity log stub with no conversation body in Takeout"})
            continue

        full_concat = "\n\n".join(f"{p}\n{r}" for _, p, r in turns)
        ok, reason = is_research_thread(title, full_concat)
        if not ok:
            excluded.append({"source": "gemini", "date": date_str, "title": title,
                             "messages": len(turns) * 2, "reason": reason})
            continue

        messages: list[dict] = []
        prev_id: str | None = None
        for created, p_txt, r_txt in turns:
            if p_txt:
                pid = f"{len(messages) + 1:04d}"
                messages.append({"id": pid, "parent": prev_id, "speaker": "author",
                                 "created": created, "text": p_txt})
                prev_id = pid
            if r_txt:
                rid = f"{len(messages) + 1:04d}"
                messages.append({"id": rid, "parent": prev_id, "speaker": "gemini",
                                 "created": created, "text": r_txt})
                prev_id = rid

        if not messages:
            continue

        base = f"{date_str}-gemini-{slugify(title)}"
        fname, n = base, 2
        while fname in used_names:
            fname, n = f"{base}-{n}", n + 1
        used_names.add(fname)
        info = write_archive_conversation(archive_root, fname, title, "gemini.google.com", messages)
        kept.append(info)

    return kept, excluded


def import_exports(downloads_dir: Path, archive_root: Path) -> dict:
    if any(archive_root.glob("*/0001.md")) and any(
            "\nsource-file:" in f.read_text(encoding="utf-8") for f in archive_root.glob("*/0001.md")):
        raise SystemExit("archive/ holds chats rebuilt by reimport.py, which this import would delete. "
                         "Rebuild with `python3 -I .branch/reimport.py build` instead.")
    if archive_root.exists():
        for d in archive_root.iterdir():
            if d.is_dir() and not d.name.startswith("."):
                shutil.rmtree(d)
    archive_root.mkdir(parents=True, exist_ok=True)

    used_names: set[str] = set()
    kept_all: list[dict] = []
    excl_all: list[dict] = []

    claude_zip = downloads_dir / "conversations-000.zip"
    if claude_zip.is_file():
        k, e = convert_claude_zip(claude_zip, archive_root, used_names)
        kept_all.extend(k)
        excl_all.extend(e)

    for g_zip in sorted(downloads_dir.glob("takeout-*.zip")):
        k, e = convert_gemini_zip(g_zip, archive_root, used_names)
        kept_all.extend(k)
        excl_all.extend(e)

    kept_all.sort(key=lambda x: (x["date"], x["folder"]), reverse=True)

    lines = [
        "# Archived conversations",
        "",
        "Older conversations imported from Claude (`claude.ai`) and Gemini (`gemini.google.com`).",
        "Each folder uses the same message-note and branch format as `chats/`, so both Obsidian and the branch",
        "tool render its formulas, branches and links natively.",
        "",
        f"Imported **{len(kept_all)}** research conversations ({sum(x['messages'] for x in kept_all)} messages).",
        "",
        "## Conversations",
        "",
        "| Date | Source | Messages | Title | Folder |",
        "| --- | --- | --- | --- | --- |",
    ]
    for item in kept_all:
        br = f" ({item['branches']} forks)" if item.get("branches") else ""
        t_esc = item["title"].replace("|", "\\|")
        lines.append(
            f"| {item['date']} | {item['source']} | {item['messages']}{br} | {t_esc} | "
            f"`archive/{item['folder']}` |"
        )

    lines += [
        "",
        "## Left out",
        "",
        "These items in the raw exports were left out: ones that SKIP_TITLE_PATTERNS names, empty conversations, and",
        "Takeout log lines whose text Google left out.",
        "",
        "| Date | Source | Title | Reason |",
        "| --- | --- | --- | --- |",
    ]
    for ex in sorted(excl_all, key=lambda x: (x["date"], x["source"])):
        t_esc = ex["title"].replace("|", "\\|")
        lines.append(f"| {ex['date']} | {ex['source']} | {t_esc} | {ex['reason']} |")
    lines.append("")

    (archive_root / "_index.md").write_text("\n".join(lines), encoding="utf-8")
    return {"kept": len(kept_all), "messages": sum(x["messages"] for x in kept_all), "excluded": excl_all}


def main() -> None:
    ap = argparse.ArgumentParser(description="Import research conversations into archive/.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("import", help="convert Claude and Gemini zip exports into archive/")
    s.add_argument("downloads", type=Path, help="folder holding conversations-000.zip and takeout-*.zip")
    s.add_argument("--dest", type=Path, default=VAULT / "archive", help="destination archive folder")
    a = ap.parse_args()

    if a.cmd == "import":
        res = import_exports(a.downloads.resolve(), a.dest.resolve())
        print(f"Imported {res['kept']} research conversations ({res['messages']} messages) into {a.dest}.")
        print(f"Excluded {len(res['excluded'])} non-research/bodyless items (listed in {a.dest / '_index.md'}).")


if __name__ == "__main__":
    main()
