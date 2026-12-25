#!/usr/bin/env python3
"""Rebuild the exported Claude and Gemini conversations in archive/ as branched chats.

    python3 -I .branch/reimport.py digest  [--only KEY ...]          what the editor reads
    python3 -I .branch/reimport.py build   [--only KEY ...] [--archive DIR]

Sources (read only, never changed): the Claude export (conversations-000.zip), the newest Google
Takeout zip, and the Gemini chat pages saved from Firefox into ~/Downloads/gemini-pages/.

The editor's decisions live in .branch/reimport-plan.json (or --plan): a title for each chat, where a long
conversation splits into several chats, which exchanges are asides, which messages asked two things
and where their reply splits. Everything else is mechanical:

- one source conversation is one tree: Claude's own branches stay; a Gemini prompt sent again in
  other words becomes an edit beside the first; a retry that got no real answer, and a click such
  as "Always allow", are left out;
- a conversation whose first message is the same as another's (sent to Claude and Gemini, or to
  Gemini twice) is one chat whose first message has both replies; the same message sent later in a
  conversation, where the two AIs had different histories, is linked from each reply instead;
- a Claude reply keeps the text after its last working tool call (the in-between narration goes),
  plus what it showed: artifacts, docs, shared files;
- a Gemini reply comes from the saved page when there is one (complete, with math as LaTeX), else
  from Takeout, marked where Google blanked passages; a reply in neither gets a placeholder;
- attached text and documents go into the message as a folded <details> block; images are copied to
  the chat's _files/ folder;
- trailing Key, Housekeeping and To do sections come out of replies: the page shows commits and To
  do changes under each reply, from _activity.json, matched here from the repositories' git logs.

Every note records where it came from (source-file, source-id).
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import functools
import hashlib
import html
import json
import re
import shutil
import subprocess
import sys
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from xml.etree import ElementTree as ET

TOOL_DIR = Path(__file__).resolve().parent
VAULT = TOOL_DIR.parent
sys.path.insert(0, str(TOOL_DIR))
import archive  # noqa: E402  html_to_md, write_archive_conversation, is_research_thread, slugify

# Repositories in the vault whose commits are matched to replies, and the workshop (its relay threads become chats).
REPOS: list[str] = []
WORKSHOP = ""
CLAUDE_ZIP = "conversations-000.zip"
GEMINI_DIR = "Takeout/My Activity/Gemini Apps/"
GEMINI_APP = "https://gemini.google.com/app/"
# Gemini conversations to leave out: {"<id in the conversation's address>": "why"}.
GEMINI_SKIP: dict[str, str] = {}
PRESENT_TOOLS = {"artifacts"}  # shown inline between the reply's paragraphs; every other tool call is work
TAIL_HEAD = re.compile(r"^\s*(?:#{1,4}\s*)?(\*\*)?(Key|Housekeeping|To do)(\*\*)?\s*:?\s*$")
BLANKED = re.compile(r"(?m)^\s*(?:[-*]|\d+\.)?\s*\.(?:\s\.)*\s*$")
PERMISSION = re.compile(r"^\s*always allow\s*\.?\s*$", re.I)
UNSUPPORTED = re.compile(r"```\s*This block is not supported on your current device yet\.\s*```")
ART_URL = re.compile(r"https://claude\.ai/(?:code/)?artifact/[\w-]+")
MERGE_SIM, LINK_SIM, MERGE_HOURS = 0.85, 0.85, 24


def utc(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def stamp(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S")


@functools.lru_cache(maxsize=None)
def norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", s.lower())).strip()


@functools.lru_cache(maxsize=None)
def sim(a: str, b: str) -> float:
    """How alike two messages are, 0 to 1, judged on their opening (enough to tell a resend or an edit)."""
    a, b = norm(a)[:1200], norm(b)[:1200]
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    wa, wb = set(a.split()), set(b.split())
    if len(wa & wb) / len(wa | wb) < 0.35:
        return 0.0
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.real_quick_ratio() < 0.6:
        return 0.0
    return sm.ratio()


def details(summary: str, body: str) -> str:
    return f"<details><summary>{html.escape(summary, quote=False)}</summary>\n\n{body.strip()}\n\n</details>"


# ---------------------------------------------------------------- text helpers

def strip_tail_sections(text: str) -> tuple[str, str]:
    """Take out Key / Housekeeping / To do sections: a heading line and the list under it. The page shows
    commits and To do changes itself, so those go; the Key comes back as (text, key), because a label's
    meaning then can differ from its meaning now. A paragraph after the list, such as "By the way", stays."""
    lines = text.rstrip().splitlines()
    out, key, i = [], [], 0
    while i < len(lines):
        m = TAIL_HEAD.match(lines[i])
        if m and i >= len(lines) * 0.3:
            is_key = m.group(2) == "Key"
            i += 1
            while i < len(lines) and (not lines[i].strip() or re.match(r"^\s*([-*+]|\d+[.)])\s", lines[i])
                                      or lines[i].startswith("  ")):
                if is_key and lines[i].strip():
                    key.append(lines[i])
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip(), "\n".join(key)


def cut(text: str, start: str | None, end: str | None, where: str) -> str:
    if start:
        i = text.find(start)
        if i < 0:
            raise SystemExit(f"{where}: start marker not found: {start!r}")
        text = text[i:]
    if end:
        j = text.find(end)
        if j < 0:
            raise SystemExit(f"{where}: end marker not found: {end!r}")
        text = text[:j]
    return text.strip()


def docx_to_md(data: bytes) -> str:
    """Paragraphs, headings and list items of a .docx, as Markdown (enough to read a spec)."""
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    root = ET.fromstring(zipfile.ZipFile(__import__("io").BytesIO(data)).read("word/document.xml"))
    out = []
    for p in root.iter(f"{{{ns['w']}}}p"):
        style = p.find("w:pPr/w:pStyle", ns)
        style = style.get(f"{{{ns['w']}}}val", "") if style is not None else ""
        listed = p.find("w:pPr/w:numPr", ns) is not None
        text = "".join(t.text or "" for t in p.iter(f"{{{ns['w']}}}t")).strip()
        if not text:
            continue
        m = re.match(r"(?i)heading\s*(\d)", style) or re.match(r"(?i)title", style)
        if m:
            level = int(m.group(1)) if m.groups() else 1
            out.append("#" * min(level + 1, 4) + " " + text)
        elif listed:
            out.append("- " + text)
        else:
            out.append(text)
    return "\n\n".join(out)


# ---------------------------------------------------------------- Claude

def claude_reply(m: dict) -> tuple[str, bool, list[str], list[str]]:
    """(text, committed, marks, detail blocks) of a Claude reply."""
    blocks = m.get("content") or []
    last = -1
    for i, b in enumerate(blocks):
        if b.get("type") == "tool_use" and b.get("name") not in PRESENT_TOOLS:
            last = i
    if last >= 0:
        while last + 1 < len(blocks) and blocks[last + 1].get("type") == "tool_result":
            last += 1
    texts = [(i, (b.get("text") or "").strip()) for i, b in enumerate(blocks)
             if b.get("type") == "text" and (b.get("text") or "").strip()]
    tail = [t for i, t in texts if i > last]
    body = "\n\n".join(tail)
    if len(body) < 200:
        longer = [t for i, t in texts if len(t) >= 200 and t not in tail]
        if longer:
            body = "\n\n".join(longer + tail)
    if not body:
        body = UNSUPPORTED.sub("", m.get("text") or "").strip()
    committed = False
    marks: list[str] = []
    blocks_out: list[str] = []
    shared: list[str] = []
    for i, b in enumerate(blocks):
        if b.get("type") != "tool_use":
            continue
        name, inp = b.get("name"), b.get("input") or {}
        raw = json.dumps(inp)
        if re.search(r"\bgit\b[^\"]*\b(commit|push)\b", raw):
            committed = True
        result = ""
        for nb in blocks[i + 1:i + 3]:
            if nb.get("type") == "tool_result":
                result = json.dumps(nb.get("content"))
                break
        if name == "artifacts" and inp.get("command") == "create" and inp.get("content"):
            blocks_out.append(details(f"Artifact: {inp.get('title') or 'untitled'}", inp["content"]))
        elif name == "Artifact" and inp.get("action") == "publish":
            url = inp.get("url") or next(iter(ART_URL.findall(result)), "")
            label = inp.get("label") or " ".join((inp.get("description") or "an artifact").split()[:8]) + "…"
            marks.append(f"Claude published an artifact: [{label}]({url})." if url else f"Claude published an artifact: {label}.")
        elif name == "mcp__Claude_Docs__batch" and isinstance(inp.get("container"), dict) and inp["container"].get("create"):
            doc = inp["container"]["create"].get("name") or "a doc"
            url = next(iter(ART_URL.findall(result)), "")
            marks.append(f"Claude made the doc [{doc}]({url})." if url else f"Claude made the doc {doc}.")
        elif name in ("SendUserFile", "present_files"):
            files = inp.get("files") or inp.get("filepaths") or []
            if isinstance(files, str):
                files = [files]
            shared += [Path(str(f)).name for f in files]
    shared += [f.get("file_name", "") for f in m.get("files") or []  # deliverables, not repo files or scratch scripts
               if re.search(r"\.(html?|pdf|sty|tex|zip|json)$", f.get("file_name") or "")]
    shared = list(dict.fromkeys(s for s in shared if s))
    if shared:
        marks.append("Files Claude shared with this reply (the export keeps only their names): "
                     + ", ".join(f"`{s}`" for s in shared) + ".")
    return body, committed, marks, blocks_out


def load_claude(conv: dict) -> list[dict]:
    raw = conv["chat_messages"]
    out, by_uuid = [], {}
    ckey = f"c:{conv['uuid']}"
    for i, m in enumerate(raw):
        pu = m.get("parent_message_uuid") or ""
        human = m["sender"] == "human"
        d = {"key": f"{ckey}#{i}", "ref": f"#{i}", "conv": ckey, "uuid": m["uuid"],
             "puuid": None if (not pu or pu.startswith("00000000-0000")) else pu,
             "speaker": "author" if human else "claude", "t": utc(m["created_at"]),
             "source_file": CLAUDE_ZIP, "source_id": m["uuid"], "marks": [], "blocks": [], "meta": {}}
        if human:
            text = (m.get("text") or "").strip() or "\n\n".join(
                (b.get("text") or "").strip() for b in m.get("content") or [] if b.get("type") == "text")
            results = [x.get("text", "") for b in m.get("content") or [] if b.get("type") == "tool_result"
                       for x in (b.get("content") or []) if isinstance(x, dict)]
            if not text and results:
                answer = " ".join(results).strip()
                if answer.startswith("Your question"):
                    text = "*The author answered Claude's question card:* " + answer.split(":", 1)[1].strip()
                else:
                    d["drop"] = "a setup step, not a message"
            for a in m.get("attachments") or []:
                ec = (a.get("extracted_content") or "").strip()
                if ec:
                    d["blocks"].append(details(f"Attached: {a.get('file_name') or 'pasted text'}", ec))
            names = [f.get("file_name") or "" for f in m.get("files") or []]
            if d["blocks"]:  # pasted text shows up as a nameless file as well
                names = [n for n in names if n]
            if names:
                shown = ", ".join(f"`{n}`" for n in names if n)
                d["marks"].append(f"The author attached {len(names)} file{'s' if len(names) > 1 else ''}"
                                  f"{' (' + shown + ')' if shown else ''}; the export keeps no copy.")
            d["text"] = text or ("*Attached text only:*" if d["blocks"] else "")
            d["match_text"] = text or "\n".join((a.get("extracted_content") or "") for a in m.get("attachments") or [])
        else:
            d["text"], d["committed"], marks, blocks = claude_reply(m)
            d["marks"] += marks
            d["blocks"] += blocks
            d["reply_end"] = utc(m["created_at"])
        out.append(d)
        by_uuid.setdefault(m["uuid"], d)
    for d in out:
        p = by_uuid.get(d["puuid"]) if d["puuid"] else None
        d["parent"] = p["key"] if p else None
        if d["speaker"] == "claude":
            d["prompt_t"] = p["t"] if p else d["t"]
    drop_claude_retries(out)
    return out


def drop_claude_retries(msgs: list[dict]) -> None:
    """A prompt sent again under the same parent, whose first try got an empty or cut-off answer and went
    nowhere, is a retry: the first try is left out. Other sibling prompts are edits, kept side by side."""
    kids = defaultdict(list)
    for d in msgs:
        kids[d["parent"]].append(d)
    for parent, ks in kids.items():
        prompts = [k for k in ks if k["speaker"] == "author"]
        for i, p in enumerate(prompts):
            later = [q for q in prompts[i + 1:] if sim(p["text"], q["text"]) >= 0.8]
            if not later:
                continue
            replies = kids.get(p["key"], [])
            dead = all(not kids.get(r["key"]) for r in replies)
            weak = all(len(r["text"]) < 600 for r in replies)
            if dead and weak:
                p["drop"] = f"retry, sent again as {later[0]['ref']}"
                p["dup_of"] = later[0]["key"]
                for r in replies:
                    r["drop"] = "answer to a retry"
                    r["dup_of"] = later[0]["key"]
            elif p["text"].strip() != later[0]["text"].strip():
                later[0]["edited_from"] = p["key"]
    for d in msgs:
        if d["speaker"] == "claude" and not d["text"].strip() and not d.get("drop"):
            d["drop"] = "empty reply"


# ---------------------------------------------------------------- Gemini pages

_TAG_RE: dict[str, re.Pattern] = {}


def end_of(s: str, i: int, tag: str) -> int:
    """Index just past the element that opens at s[i], counting nested elements of the same tag."""
    pat = _TAG_RE.setdefault(tag, re.compile(rf"<(/?){re.escape(tag)}(?=[\s>/])[^>]*>"))
    depth = 0
    for m in pat.finditer(s, i):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            return m.end()
    return len(s)


def remove_elements(s: str, start_pat: str, tag: str) -> str:
    out, pos = [], 0
    for m in re.finditer(start_pat, s):
        if m.start() < pos:
            continue
        out.append(s[pos:m.start()])
        pos = end_of(s, m.start(), tag)
    out.append(s[pos:])
    return "".join(out)


def math_to_tex(s: str) -> str:
    out, pos = [], 0
    for m in re.finditer(r'<(span|div)\b[^>]*class="(math-inline|math-block)[^"]*"[^>]*data-math="([^"]*)"[^>]*>', s):
        if m.start() < pos:
            continue
        out.append(s[pos:m.start()])
        tex = html.unescape(m.group(3))
        out.append(html.escape(f"$${tex}$$" if m.group(2) == "math-block" else f"${tex}$"))
        pos = end_of(s, m.start(), m.group(1))
    out.append(s[pos:])
    return "".join(out)


def clean_page_html(s: str) -> str:
    for tag in ("mat-icon", "gem-icon", "button", "source-footnote", "sources-carousel-inline", "sources-list",
                "message-actions", "thinking-overlay", "immersive-entry-chip"):
        s = remove_elements(s, rf"<{tag}(?=[\s>])", tag)
    s = remove_elements(s, r'<div\b[^>]*class="[^"]*code-block-decoration', "div")
    s = remove_elements(s, r'<h5\b[^>]*cdk-visually-hidden', "h5")
    s = remove_elements(s, r'<span\b[^>]*cdk-visually-hidden', "span")
    return math_to_tex(s)


def page_md(chunk: str) -> str:
    md = archive.html_to_md(clean_page_html(chunk)).strip()
    return re.sub(r"\n{3,}", "\n\n", md)


def load_page(path: Path) -> dict:
    s = path.read_text(encoding="utf-8", errors="replace")
    turns = []
    for m in re.finditer(r"<(user-query|model-response)(?=[\s>])", s):
        tag = m.group(1)
        chunk = s[m.start():end_of(s, m.start(), tag)]
        if tag == "user-query":
            q = re.search(r'<div[^>]*class="query-text[^"]*"[^>]*>', chunk)
            body = chunk[q.start():end_of(chunk, q.start(), "div")] if q else chunk
            turns.append({"speaker": "author", "text": page_md(body)})
        else:
            chips = [html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c))).strip()
                     for c in re.findall(r'class="[^"]*immersive-title[^"]*"[^>]*>(.*?)</', chunk, re.S)]
            mc = re.search(r"<message-content(?=[\s>])", chunk)
            text = page_md(chunk[mc.start():end_of(chunk, mc.start(), "message-content")]) if mc else ""
            turns.append({"speaker": "gemini", "text": text, "canvases": [c for c in chips if c]})
    canvas = None
    i = s.find("<immersive-editor")
    if i >= 0:
        chunk = s[i:end_of(s, i, "immersive-editor")]
        title = re.search(r'class="[^"]*(?:immersive-title|title-text)[^"]*"[^>]*>(.*?)</', chunk, re.S)
        canvas = {"title": html.unescape(re.sub(r"<[^>]+>", "", title.group(1))).strip() if title else "",
                  "text": page_md(chunk)}
    return {"file": path.name, "turns": turns, "canvas": canvas}


# ---------------------------------------------------------------- Gemini

def takeout_zip(downloads: Path) -> Path:
    zips = sorted(downloads.glob("takeout-*.zip"))
    if not zips:
        raise SystemExit("No takeout-*.zip in " + str(downloads))
    return zips[-1]


def gemini_conversations(z: zipfile.ZipFile) -> dict[str, list[dict]]:
    items = json.loads(z.read(GEMINI_DIR + "MyActivity.json"))
    convs: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        link = next((d.get("url", "") for d in it.get("details", []) if GEMINI_APP in d.get("url", "")), "")
        if link and (it.get("title") or "").startswith("Prompted "):
            convs[link.rsplit("/", 1)[-1]].append(it)
    for v in convs.values():
        v.sort(key=lambda it: it["time"])
    return dict(convs)


def clean_prompt(t: str) -> str:
    t = t.removeprefix("Prompted ").strip()
    return re.sub(r"^@[\w ]*?MCP Server\s*", "", t).strip()


def gemini_attachments(z: zipfile.ZipFile, it: dict, files: dict) -> tuple[list[str], list[str]]:
    """(detail blocks, marks) for the files a Gemini prompt carried. Images are queued in files."""
    blocks, marks = [], []
    names = {n: None for n in z.namelist()}
    for name in it.get("attachedFiles") or []:
        stem = re.sub(r"-[0-9a-f]{16}(\.\w+)?$", "", name)
        cands = [GEMINI_DIR + name, GEMINI_DIR + re.sub(r"\.md$", "", name)]
        path = next((c for c in cands if c in names), None)
        if not path:
            marks.append(f"The author attached `{stem}`; Takeout keeps no copy.")
            continue
        data = z.read(path)
        if data[:4] == b"PK\x03\x04" and name.endswith(".docx"):
            blocks.append(details(f"Attached: {stem}.docx", docx_to_md(data)))
        elif name.lower().endswith((".jpg", ".jpeg", ".png", ".webp")):
            files[hashlib.sha1(data).hexdigest()[:10] + "-" + re.sub(r"-[0-9a-f]{16}", "", name)] = data
            marks.append(f"The author attached an image: {{img:{hashlib.sha1(data).hexdigest()[:10]}}}.")
        elif name.lower().endswith((".html", ".htm")):
            marks.append(f"The author attached `{stem}.html` ({len(data) // 1024} KB, a web app); "
                         "it is not copied here, and stays in the Takeout zip.")
        else:
            blocks.append(details(f"Attached: {stem}", data.decode("utf-8", errors="replace")))
    return blocks, marks


def full_sim(a: str, b: str) -> float:
    """How alike two whole messages are (tells apart versions of a prompt that open the same way)."""
    a, b = norm(a)[:4000], norm(b)[:4000]
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    wa, wb = set(a.split()), set(b.split())
    if len(wa & wb) / len(wa | wb) < 0.25:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def load_gemini(cid: str, records: list[dict], z: zipfile.ZipFile, page: dict | None,
                zip_name: str, files: dict) -> list[dict]:
    """One Gemini conversation as a tree. With a saved page, the page's turns are the branch that was
    showing (the latest version of every edited prompt); every other prompt hangs off that branch where it
    was replaced. Without a page, prompts follow each other in time, and a prompt that repeats the one
    before it in other words is an edit beside it."""
    ckey = f"g:{cid}"
    recs = [it for it in records if not PERMISSION.match(clean_prompt(it.get("title") or ""))]
    P, Rp = [], []
    for it in recs:
        prompt = clean_prompt(it.get("title") or "")
        t = utc(it["time"])
        key = f"{ckey}@{it['time'][:19]}"
        p = {"key": key + "/q", "ref": it["time"][:16], "conv": ckey, "speaker": "author", "t": t, "text": prompt,
             "source_file": zip_name, "source_id": it["time"], "marks": [], "blocks": [], "meta": {}}
        p["blocks"], p["marks"] = gemini_attachments(z, it, files)
        r = {"key": key + "/r", "ref": it["time"][:16] + "r", "conv": ckey, "speaker": "gemini", "t": t,
             "prompt_t": t, "source_file": zip_name, "source_id": it["time"], "marks": [], "blocks": [],
             "meta": {}, "parent": p["key"]}
        html_ = "\n\n".join(h.get("html") or "" for h in it.get("safeHtmlItem") or [])
        if html_.strip():
            md = archive.html_to_md(html_).strip()
            r["text"] = md
            n = len(BLANKED.findall(md))
            if n:
                r["blanked"] = n
        else:
            r["missing"] = True
            r["text"] = ""
        P.append(p)
        Rp.append(r)
    # The saved page: which records are the branch that was showing.
    on: dict[int, dict] = {}
    if page:
        t = page["turns"]
        pairs = [(x["text"], t[i + 1] if i + 1 < len(t) and t[i + 1]["speaker"] == "gemini" else None)
                 for i, x in enumerate(t) if x["speaker"] == "author"]
        j0 = 0
        for pt, rep in pairs:
            best, score = None, 0.6
            for i in range(j0, len(recs)):
                s_ = full_sim(pt, P[i]["text"])
                if s_ > score or (best is not None and s_ == score and s_ >= 0.6):
                    best, score = i, s_
            if best is not None:
                on[best] = rep or {}
                j0 = best + 1
    for i, rep in on.items():
        if rep.get("text", "").strip():
            r = Rp[i]
            r["text"], r["source_file"] = rep["text"], f"gemini-pages/{page['file']}"
            r.pop("missing", None)
            r.pop("blanked", None)
            for c in rep.get("canvases") or []:
                cv = page.get("canvas")
                if cv and cv["text"] and (not cv["title"] or cv["title"] in c or c in cv["title"]):
                    r["blocks"].append(details(f"Canvas: {c}", cv["text"]))
                    page["canvas"] = None
                else:
                    r["marks"].append(f"Gemini wrote part of this reply in its canvas “{c}”; the canvas text is not saved.")
    for r in Rp:
        if r.get("missing"):
            r["text"] = f"*Missing from Google's export.* [Open the Gemini conversation]({GEMINI_APP + cid})"
        elif r.get("blanked"):
            n = r["blanked"]
            r["marks"].append(f"Google's export blanked about {n} passage{'s' if n != 1 else ''} "
                              "of this reply; each shows as a lone dot.")
    # Structure.
    path = sorted(on)
    slots: dict[str | None, list[int]] = defaultdict(list)
    for i in range(len(recs)):
        if path:
            if i in on:
                k = path.index(i)
                P[i]["parent"] = Rp[path[k - 1]]["key"] if k else None
                slots[P[i]["parent"]].append(i)
                continue
            nxt = next((j for j in path if j > i), None)
            if nxt is not None:
                k = path.index(nxt)
                slot_parent = Rp[path[k - 1]]["key"] if k else None
                prev_off = i - 1 if i and (i - 1) not in on and next((j for j in path if j > i - 1), None) == nxt else None
                if prev_off is None or full_sim(P[i]["text"], P[nxt]["text"]) >= 0.6:
                    P[i]["parent"] = slot_parent
                    slots[slot_parent].append(i)
                else:
                    P[i]["parent"] = Rp[prev_off]["key"]
                continue
        # no page, or after the page's last turn: in time order, an edit when it repeats the one before
        if i and (full_sim(P[i - 1]["text"], P[i]["text"]) >= 0.8
                  or norm(P[i - 1]["text"])[:80] == norm(P[i]["text"])[:80]) \
                and P[i]["t"] - P[i - 1]["t"] < dt.timedelta(hours=6):
            P[i]["parent"] = P[i - 1]["parent"]
            slots[P[i]["parent"]].extend([i - 1, i] if i - 1 not in slots[P[i]["parent"]] else [i])
        else:
            P[i]["parent"] = Rp[i - 1]["key"] if i else None
    # Edits: the versions of one prompt, in time order. The same words sent again is one prompt.
    for parent, idxs in slots.items():
        idxs = sorted(set(idxs))
        first_of: dict[str, int] = {}
        prev = None
        for i in idxs:
            n_ = norm(P[i]["text"])
            if n_ in first_of:
                j = first_of[n_]
                P[i]["drop"], P[i]["dup_of"] = "the same prompt sent again", P[j]["key"]
                Rp[i]["parent"] = P[j]["key"]
                continue
            first_of[n_] = i
            if prev is not None:
                P[i]["edited_from"] = P[prev]["key"]
            prev = i
    # One prompt with several replies: drop the missing ones when another exists, keep one placeholder otherwise.
    by_prompt = defaultdict(list)
    for r in Rp:
        by_prompt[r["parent"]].append(r)
    for rs in by_prompt.values():
        real = [r for r in rs if not r.get("missing")]
        for r in rs:
            if r.get("missing") and (real or r is not rs[0]):
                r["drop"], r["dup_of"] = "missing answer to a retry", (real or rs)[0]["key"]
    out = []
    for p, r in zip(P, Rp):
        out += [p, r]
    return out


# ---------------------------------------------------------------- the plan

def find_ref(msgs: list[dict], ref: str, where: str) -> dict:
    hits = [m for m in msgs if m["ref"] == ref or m["key"].endswith(ref)]
    if not hits:
        hits = [m for m in msgs if m["speaker"] == "author" and m["ref"].startswith(ref)]
    if len(hits) != 1:
        raise SystemExit(f"{where}: {ref!r} matches {len(hits)} messages")
    return hits[0]


def apply_plan(conv_key: str, msgs: list[dict], plan: dict) -> None:
    """The editor's decisions for one source conversation: drops, two-ask splits, asides."""
    by_key = {m["key"]: m for m in msgs}
    kids = lambda k: [m for m in msgs if m["parent"] == k]
    for ref in plan.get("drop", []):
        m = find_ref(msgs, ref, conv_key)
        m["drop"] = "left out by the editor"
        for r in kids(m["key"]):
            if r["speaker"] != "author":
                r["drop"] = "left out by the editor"
    for sp in plan.get("two", []):
        p = find_ref(msgs, sp["at"], conv_key)
        reps = [r for r in kids(p["key"]) if r["speaker"] != "author" and not r.get("drop")]
        p2 = {**p, "key": p["key"] + "+2", "ref": p["ref"] + "+2", "marks": [], "blocks": [], "meta": {}}
        p2.pop("edited_from", None)
        p2["text"] = cut(p["text"], sp["prompt_at"], None, f"{conv_key} {sp['at']}")
        p["text"] = cut(p["text"], None, sp["prompt_at"], f"{conv_key} {sp['at']}")
        msgs.append(p2)
        for r in reps:
            r2 = {**r, "key": r["key"] + "+2", "ref": r["ref"] + "+2", "parent": p2["key"], "marks": list(r["marks"]),
                  "blocks": [], "meta": {}}
            ai = "Claude" if r["speaker"] == "claude" else "Gemini"
            if sp.get("reply_at"):
                r2["text"] = cut(r["text"], sp["reply_at"], None, f"{conv_key} {sp['at']} reply")
                r["text"] = cut(r["text"], None, sp["reply_at"], f"{conv_key} {sp['at']} reply")
                r["marks"].append(f"Part 1 of one {ai} reply that answered two questions; part 2 answers the message beside this one.")
                r2["marks"].append(f"Part 2 of one {ai} reply that answered two questions; part 1 answers the message beside this one.")
                r2["no_activity"] = True
            else:
                r2["text"] = f"*{ai} answered both questions in one reply, under the message beside this one.*"
                r2["marks"] = []
                r2["no_activity"] = True
            msgs.append(r2)
            if sp.get("follow") == 2:
                for c in kids(r["key"]):
                    c["parent"] = r2["key"]
    for ref in plan.get("aside", []):
        p = find_ref(msgs, ref, conv_key)
        anchor = p["parent"]
        p["aside"] = True
        for r in kids(p["key"]):
            r["aside"] = True
            for c in kids(r["key"]):
                if c["speaker"] == "author" and not c.get("aside"):
                    c["parent"] = anchor


def assemble(conv_keys: list[str], msgs: list[dict], plan: dict, titles: dict) -> list[dict]:
    """Cut one tree (one source conversation, or several merged ones) into chats at the plan's split points."""
    every = {m["key"]: m for m in msgs}
    for m in msgs:  # a kept message under a left-out one moves to the nearest kept ancestor or duplicate
        k, seen = m.get("parent"), set()
        while k and k in every and every[k].get("drop") and k not in seen:
            seen.add(k)
            k = every[k].get("dup_of") or every[k]["parent"]
        if not m.get("drop"):
            m["parent"] = k if (k in every and not every[k].get("drop")) else None
    kept = [m for m in msgs if not m.get("drop")]
    by_key = {m["key"]: m for m in kept}
    for m in sorted(kept, key=lambda m: m["t"]):  # a reply continued after a setup step is one reply
        par = by_key.get(m["parent"]) if m["parent"] else None
        if m["speaker"] == "claude" and par and par["speaker"] == "claude" and not par.get("drop"):
            if sum(1 for x in kept if x["parent"] == par["key"] and not x.get("drop")) == 1:
                par["text"] = (par["text"].rstrip() + "\n\n" + m["text"].lstrip()).strip()
                par["marks"] += m["marks"]
                par["blocks"] += m["blocks"]
                par["committed"] = par.get("committed") or m.get("committed")
                par["reply_end"] = m.get("reply_end", par.get("reply_end"))
                m["drop"], m["dup_of"] = "the same reply, continued", par["key"]
                for x in kept:
                    if x["parent"] == m["key"]:
                        x["parent"] = par["key"]
    kept = [m for m in msgs if not m.get("drop")]
    by_key = {m["key"]: m for m in kept}
    sib = defaultdict(list)
    for m in kept:
        if m["speaker"] == "author":
            sib[(m["conv"], m["parent"])].append(m)
    for group in sib.values():  # an edit whose earlier version was left out points to the version before
        group.sort(key=lambda m: m["t"])
        for i, m in enumerate(group):
            if m.get("edited_from") in by_key:
                continue
            prev = [g for g in group[:i] if sim(g["text"], m["text"]) >= 0.6]
            if prev and prev[-1]["text"].strip() != m["text"].strip():
                m["edited_from"] = prev[-1]["key"]
            else:
                m.pop("edited_from", None)
    splits = []
    for ck in conv_keys:
        for sp in plan.get(ck, {}).get("split", []):
            cands = [x for x in kept if x["conv"] == ck and (x["ref"] == sp["at"] or x["key"].endswith(sp["at"]))]
            if not cands:
                cands = [x for x in kept if x["conv"] == ck and x["speaker"] == "author" and x["ref"].startswith(sp["at"])]
            if len(cands) == 1:
                splits.append((cands[0]["key"], sp))
    split_at = dict(splits)

    # A split point takes its later versions too: an edit of the prompt where the chat splits starts there.
    slot_of: dict[str, str] = {}
    for sk in split_at:
        sp = by_key[sk]
        for x in kept:
            if x["speaker"] == "author" and x["parent"] == sp["parent"] and x["t"] >= sp["t"] and x["conv"] == sp["conv"]:
                if x["key"] not in slot_of or by_key[slot_of[x["key"]]]["t"] < sp["t"]:
                    slot_of[x["key"]] = sk

    def segment(m) -> str:
        cur = m
        seen = set()
        while cur and cur["key"] not in seen:
            seen.add(cur["key"])
            if cur["key"] in slot_of:
                return slot_of[cur["key"]]
            cur = by_key.get(cur["parent"]) if cur["parent"] else None
        return ""

    groups: dict[str, list[dict]] = defaultdict(list)
    for m in kept:
        groups[segment(m)].append(m)
    chats = []
    for seg, ms in groups.items():
        ms.sort(key=lambda m: (m["t"], 0 if m["speaker"] == "author" else 1, m["key"]))
        first = ms[0]
        if seg:
            title = split_at[seg].get("title") or first["text"][:60]
            cont = by_key.get(by_key[seg]["parent"]) if by_key[seg]["parent"] else None
            for x in ms:
                if slot_of.get(x["key"]) == seg and x["parent"] == (cont["key"] if cont else None):
                    x["parent"] = None
        else:
            title = titles.get("title") or titles.get("default") or first["text"][:60]
            cont = None
        chats.append({"title": title, "msgs": ms, "continued_from": cont["key"] if cont else None,
                      "convs": sorted({m["conv"] for m in ms})})
    return chats


# ---------------------------------------------------------------- activity from git

_COMMITS: list[dict] | None = None


def all_commits() -> list[dict]:
    global _COMMITS
    if _COMMITS is None:
        rows = []
        for repo in REPOS:
            if not (VAULT / repo / ".git").exists():
                continue
            out = subprocess.run(["git", "-C", str(VAULT / repo), "log", "--all",
                                  "--format=%h%x09%aI%x09%an%x09%(trailers:key=Co-Authored-By,valueonly,separator=%x20)"
                                  "%x09%(trailers:key=Claude-Session,valueonly,separator=%x20)%x09%s"],
                                 capture_output=True, text=True).stdout
            for line in out.splitlines():
                sha, when, author, co, session, subject = line.split("\t", 5)
                who = f"{author} {co}".lower()
                ai = "claude" if "claude" in who else "gemini" if "gemini" in who else ""
                if not ai:
                    continue  # the author's own commits belong to no reply
                rows.append({"repo": repo, "sha": sha, "t": utc(when), "ai": ai, "session": session.strip(),
                             "subject": subject})
        _COMMITS = rows
    return _COMMITS


def todo_changes(sha: str) -> tuple[list[str], list[str]]:
    diff = subprocess.run(["git", "-C", str(VAULT / WORKSHOP), "show", "--format=", sha, "--", "todo.md"],
                          capture_output=True, text=True).stdout
    return ([l[1:] for l in diff.splitlines() if l.startswith("+- ")],
            [l[1:] for l in diff.splitlines() if l.startswith("-- ")])


def assign_activity(notes: list[dict]) -> dict[str, dict]:
    """Each commit goes under one reply: the latest-asked reply by the same AI whose working time covers it."""
    replies = [n for n in notes if n["speaker"] != "author" and not n.get("no_activity")]
    # Gemini: a reply's window runs to the next prompt of its own conversation.
    starts = defaultdict(list)
    for n in notes:
        if n["speaker"] == "author":
            starts[n["conv"]].append(n["t"])
    for n in replies:
        t0 = n["prompt_t"]
        later = sorted(t for t in starts[n["conv"]] if t > t0)
        if n["speaker"] == "claude":
            end = n.get("reply_end", t0) + dt.timedelta(minutes=1)
            n["window"] = (t0, min([end] + later[:1]))
        else:
            n["window"] = (t0, later[0] if later else t0 + dt.timedelta(minutes=30))
    # Claude: only replies that ran git, and only the conversation's own Claude-Session.
    sessions: dict[str, Counter] = defaultdict(Counter)
    commits = all_commits()
    for n in replies:
        if n["speaker"] == "claude" and n.get("committed"):
            a, b = n["window"]
            for c in commits:
                if c["ai"] == "claude" and a <= c["t"] < b and c["session"]:
                    sessions[n["conv"]][c["session"]] += 1
    own = {k: v.most_common(1)[0][0] for k, v in sessions.items()}
    acts: dict[str, dict] = {}
    for c in commits:
        best = None
        for n in replies:
            a, b = n["window"]
            if not (a <= c["t"] < b) or n["speaker"] != c["ai"]:
                continue
            if n["speaker"] == "claude" and (not n.get("committed") or (c["session"] and c["session"] != own.get(n["conv"]))):
                continue
            if best is None or a > best["window"][0]:
                best = n
        if best is None:
            continue
        act = acts.setdefault(best["nid"], {})
        act.setdefault("commits", []).append({"repo": c["repo"], "sha": c["sha"], "subject": c["subject"], "_t": c["t"]})
        if c["repo"] == WORKSHOP:
            added, removed = todo_changes(c["sha"])
            if added:
                act.setdefault("todo_added", []).extend(added)
            if removed:
                act.setdefault("todo_removed", []).extend(removed)
    for act in acts.values():
        act["commits"].sort(key=lambda x: x["_t"])
        for x in act["commits"]:
            x.pop("_t")
    return acts


# ---------------------------------------------------------------- everything

def load_plan(path: Path | None) -> dict:
    if not path or not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


class Sources:
    def __init__(self, downloads: Path, pages: Path, include: set[str] = frozenset()):
        self.downloads = downloads
        z = zipfile.ZipFile(downloads / CLAUDE_ZIP)
        self.claude_all = json.loads(z.read("conversations.json"))
        self.excluded: list[dict] = []
        self.claude = []
        for c in sorted(self.claude_all, key=lambda c: c["created_at"]):
            text = "\n".join((m.get("text") or "") + "".join((b.get("text") or "") for b in m.get("content") or []
                                                            if b.get("type") == "text") for m in c["chat_messages"])
            ok, why = archive.is_research_thread(c.get("name") or "", text)
            if ok or f"c:{c['uuid']}" in include:
                self.claude.append(c)
            elif text.strip():
                self.excluded.append({"date": c["created_at"][:10], "source": "claude.ai",
                                      "title": c.get("name") or "(untitled)", "why": why})
        self.empty_claude = sum(1 for c in self.claude_all if not "".join(
            (m.get("text") or "") for m in c["chat_messages"]).strip() and not any(
            b.get("text") for m in c["chat_messages"] for b in m.get("content") or []))
        self.tz = takeout_zip(downloads)
        self.z = zipfile.ZipFile(self.tz)
        self.gemini = {}
        for cid, recs in gemini_conversations(self.z).items():
            if cid in GEMINI_SKIP and f"g:{cid}" not in include:
                self.excluded.append({"date": recs[0]["time"][:10], "source": "gemini.google.com",
                                      "title": clean_prompt(recs[0]["title"])[:70], "why": GEMINI_SKIP[cid]})
            else:
                self.gemini[cid] = recs
        self.pages = {}
        for f in sorted(pages.glob("*.html")) if pages.is_dir() else []:
            pg = load_page(f)
            prompts = [t["text"] for t in pg["turns"] if t["speaker"] == "author"]
            best, score = None, 0
            for cid, recs in self.gemini.items():
                rp = [clean_prompt(r["title"]) for r in recs]
                s = sum(1 for p in prompts if any(norm(p)[:100] == norm(x)[:100] or sim(p, x) >= 0.85 for x in rp))
                if s > score:
                    best, score = cid, s
            if best:
                self.pages[best] = pg
        self.files: dict[str, bytes] = {}

    def messages(self) -> dict[str, list[dict]]:
        out = {}
        for c in self.claude:
            out[f"c:{c['uuid']}"] = load_claude(c)
        for cid, recs in self.gemini.items():
            out[f"g:{cid}"] = load_gemini(cid, recs, self.z, self.pages.get(cid), self.tz.name, self.files)
        return out


def default_title(ck: str, src: Sources, msgs: list[dict]) -> str:
    if ck.startswith("c:"):
        c = next(c for c in src.claude if f"c:{c['uuid']}" == ck)
        return c.get("name") or msgs[0]["text"][:60]
    pg = src.pages.get(ck[2:])
    if pg and pg["file"].endswith(" - Google Gemini.html") and not pg["file"].startswith(("@", "Google Gemini")):
        t = pg["file"].removesuffix(" - Google Gemini.html")
        if len(t) < 70:
            return t
    first = next((m for m in msgs if m["speaker"] == "author"), msgs[0])
    return re.split(r"(?<=[.?!])\s", first["text"].strip())[0][:70]


def first_prompts(msgs: list[dict]) -> list[dict]:
    return [m for m in msgs if m["speaker"] == "author" and m["parent"] is None and not m.get("drop")]


def plan_merges(all_msgs: dict[str, list[dict]]) -> list[list[str]]:
    """Conversations that opened with the same message: one chat whose first message has every reply."""
    keys = sorted(all_msgs, key=lambda k: min(m["t"] for m in all_msgs[k]))
    host_of: dict[str, str] = {}
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            if b in host_of:
                continue
            if root_match(all_msgs[a], all_msgs[b]):
                host_of[b] = host_of.get(a, a)
    groups = defaultdict(list)
    for k in keys:
        groups[host_of.get(k, k)].append(k)
    return list(groups.values())


def root_match(a: list[dict], b: list[dict]) -> tuple[dict, dict] | None:
    """The pair of first messages (any version of them) that the two conversations share, if any."""
    best, score = None, MERGE_SIM
    for pa in first_prompts(a):
        for pb in first_prompts(b):
            if abs(pb["t"] - pa["t"]) <= dt.timedelta(hours=MERGE_HOURS):
                s_ = sim(pa.get("match_text") or pa["text"], pb.get("match_text") or pb["text"])
                if s_ >= score:
                    best, score = (pa, pb), s_
    return best


def merge_into(host: list[dict], guest: list[dict]) -> None:
    """The guest's first prompt is the host's: its replies move under the host's first prompt."""
    hp, gp = root_match(host, guest)
    join_at(guest, gp, hp)


def join_at(guest: list[dict], gp: dict, hp: dict) -> None:
    """Prompt gp (in guest) is the same message as hp: its replies move under hp, and gp is left out."""
    ai_names = {"claude": "Claude", "gemini": "Gemini"}
    for r in [m for m in guest if m["parent"] == gp["key"]]:
        r["parent"] = hp["key"]
        same = norm(gp.get("match_text") or gp["text"]) == norm(hp.get("match_text") or hp["text"])
        if not same and gp["text"].strip() and len(gp["text"]) <= 700:
            r["marks"].insert(0, f"The author sent this message to {ai_names[r['speaker']]} in a separate conversation, "
                                 f"in other words:\n\n" + "\n".join("> " + l for l in gp["text"].splitlines()))
        elif not same:
            r["marks"].insert(0, f"The author sent this message to {ai_names[r['speaker']]} in a separate conversation, "
                                 "in slightly different words.")
        else:
            r["marks"].insert(0, f"The author sent this message to {ai_names[r['speaker']]} in a separate conversation.")
    gp["drop"] = "same first message as the chat it joined"
    gp["dup_of"] = hp["key"]
    for m in guest:
        if m["parent"] == gp["key"] and m["speaker"] == "author":  # edits of the first prompt stay roots
            m["parent"] = None


def build(src: Sources, plan: dict, archive_root: Path, only: set[str] | None, report: dict) -> list[dict]:
    all_msgs = src.messages()
    for ck, ms in all_msgs.items():
        apply_plan(ck, ms, plan.get(ck, {}))
    groups = plan_merges(all_msgs)
    group_msgs: dict[str, list[dict]] = {}
    for g in groups:
        host = all_msgs[g[0]]
        msgs = list(host)
        for guest in g[1:]:
            merge_into(host, all_msgs[guest])
            msgs += all_msgs[guest]
        group_msgs[g[0]] = msgs
    group_of = {k: g[0] for g in groups for k in g}
    where = {m["key"]: group_of[m["conv"]] for ms in all_msgs.values() for m in ms}
    # The editor's joins: a prompt that opens the same question as another conversation's prompt. The prompt
    # and what follows it (up to the next join) go into that conversation's chat.
    for gk, ms in all_msgs.items():
        joins = [(find_ref(ms, j["at"], gk), j) for j in plan.get(gk, {}).get("join", [])]
        stops = {gp["key"] for gp, _ in joins}
        for gp, j in joins:
            hk = j["into"]
            hms = all_msgs[hk]
            hp = find_ref(hms, j["host_at"], hk) if j.get("host_at") else first_prompts(hms)[0]
            sub, frontier = {gp["key"]}, [gp["key"]]
            while frontier:
                k = frontier.pop()
                for m in ms:
                    if m["parent"] == k and m["key"] not in sub and m["key"] not in stops:
                        sub.add(m["key"])
                        frontier.append(m["key"])
            moving = [m for m in ms if m["key"] in sub]
            join_at(moving, gp, hp)
            for m in moving:
                where[m["key"]] = group_of[hk]
            g_host = next(g for g in groups if g[0] == group_of[hk])
            if gk not in g_host:
                g_host.append(gk)
    group_msgs = defaultdict(list)
    for ms in all_msgs.values():
        for m in ms:
            group_msgs[where[m["key"]]].append(m)
    chats = []
    for g in groups:
        if only and not (set(g) & only):
            continue
        msgs = group_msgs[g[0]]
        host = all_msgs[g[0]]
        if not [m for m in msgs if not m.get("drop")]:
            continue
        if any(plan.get(k, {}).get("skip") for k in g):
            report["skipped_by_editor"].append(g)
            continue
        titles = {"title": plan.get(g[0], {}).get("title"), "default": default_title(g[0], src, host)}
        for ch in assemble(g, msgs, plan, titles):
            ch["source_keys"] = g
            chats.append(ch)
    if not only:
        chats += relay_chats(VAULT / WORKSHOP) if WORKSHOP else []
    # ids and folders
    used = set()
    for ch in chats:
        first = ch["msgs"][0]
        kinds = sorted({"claude" if m["speaker"] == "claude" else "gemini" for m in ch["msgs"] if m["speaker"] != "author"})
        label = ch.get("label") or "-".join(kinds) or ("claude" if first["conv"].startswith("c:") else "gemini")
        words = re.sub(r"[^a-z0-9]+", "-", ch["title"].lower()).strip("-").split("-")
        if words[:1] == [label]:
            words = words[1:]
        short = ""
        for w in words:
            if len(short) + len(w) + 1 > 50:
                break
            short = f"{short}-{w}" if short else w
        base = f"{first['t'].strftime('%Y-%m-%d')}-{label}-{short or 'chat'}"
        slug, n = base, 2
        while slug in used:
            slug, n = f"{base}-{n}", n + 1
        used.add(slug)
        ch["slug"] = slug
        for i, m in enumerate(ch["msgs"], 1):
            m["nid"] = f"{slug}/{i:04d}"
    nid_of = {m["key"]: m["nid"] for ch in chats for m in ch["msgs"]}
    # cross-posted later in a conversation: link the replies both ways
    link_crossposts(chats, report)
    acts = assign_activity([m for ch in chats for m in ch["msgs"]])
    # write
    for ch in chats:
        write_chat(ch, archive_root, nid_of, acts, src)
    report["chats"] = [{"slug": ch["slug"], "title": ch["title"], "notes": len(ch["msgs"]), "sources": ch["source_keys"]}
                       for ch in chats]
    report["nid_of"] = nid_of
    report["dup_of"] = {m["key"]: m.get("dup_of") for ms in all_msgs.values() for m in ms if m.get("drop")}
    report["created"] = {f"{m['conv']}|{stamp(m['t'])}|{m['speaker']}": m["key"] for ms in all_msgs.values() for m in ms}
    return chats


def link_crossposts(chats: list[dict], report: dict) -> None:
    prompts = [(ch, m) for ch in chats for m in ch["msgs"] if m["speaker"] == "author"]
    replies_of = defaultdict(list)
    for ch in chats:
        for m in ch["msgs"]:
            if m["speaker"] != "author":
                replies_of[m["parent"]].append(m)
    seen = set()
    for i, (ca, a) in enumerate(prompts):
        for cb, b in prompts[i + 1:]:
            if a["conv"] == b["conv"] or ca is cb and a["parent"] == b["parent"]:
                continue
            if abs(a["t"] - b["t"]) > dt.timedelta(hours=MERGE_HOURS) or len(a["text"]) < 40:
                continue
            if sim(a["text"], b["text"]) < LINK_SIM:
                continue
            ra, rb = replies_of.get(a["key"], []), replies_of.get(b["key"], [])
            if not ra or not rb or (a["key"], b["key"]) in seen:
                continue
            seen.add((a["key"], b["key"]))
            for x, ys in ((ra, rb), (rb, ra)):
                for r in x:
                    names = {"claude": "Claude", "gemini": "Gemini"}
                    links = ", ".join(f"[{names[y['speaker']]}'s reply](archive/{y['nid']})" for y in ys)
                    r["marks"].append(f"The author sent the same message in another conversation too: {links}.")
            report["linked"].append([a["nid"], b["nid"]])


def write_chat(ch: dict, archive_root: Path, nid_of: dict, acts: dict, src: Sources) -> None:
    slug = ch["slug"]
    folder = archive_root / slug
    if folder.exists():
        shutil.rmtree(folder)
    notes = []
    imgs = {}
    for m in ch["msgs"]:
        text = m["text"].strip()
        key = ""
        if m["speaker"] != "author" and not m.get("missing") and not m.get("relay"):
            text, key = strip_tail_sections(text)
        parts = [text] + m["blocks"] + ([details("Key (labels as they were then)", key)] if key else [])
        for mk in m["marks"]:
            mk = re.sub(r"\{img:(\w+)\}", lambda g: img_link(g.group(1), slug, src, imgs), mk)
            parts.append("\n".join(("*" + l + "*") if l and not l.startswith(">") else l for l in mk.split("\n")))
        notes.append({"id": m["nid"].split("/")[1], "parent": nid_of[m["parent"]].split("/")[1]
                      if m["parent"] and m["parent"] in nid_of and nid_of[m["parent"]].startswith(slug + "/") else None,
                      "speaker": m["speaker"], "created": stamp(m["t"]), "text": "\n\n".join(p for p in parts if p)})
    extra_root = {"source-conversation": ", ".join(ch["source_keys"])}
    if ch["continued_from"]:
        extra_root["continued-from"] = f"[[archive/{nid_of[ch['continued_from']]}]]"
    source = " + ".join(sorted({"claude.ai" if k.startswith("c:") else "workshop relay" if k.startswith("relay:")
                                else "gemini.google.com" for k in ch["source_keys"]}))
    archive.write_archive_conversation(archive_root, slug, ch["title"], source, notes, extra_root=extra_root)
    for m in ch["msgs"]:
        f = folder / (m["nid"].split("/")[1] + ".md")
        raw = f.read_text(encoding="utf-8")
        head, body = raw.split("\n---\n", 1)
        add = [f"source-file: {json.dumps(m['source_file'], ensure_ascii=False)}",
               f"source-id: {json.dumps(m['source_id'])}"]
        if m.get("aside"):
            add.append("aside: true")
        if m.get("edited_from") and m["edited_from"] in nid_of and nid_of[m["edited_from"]].startswith(slug + "/"):
            e = nid_of[m["edited_from"]].split("/")[1]
            add.append(f'edited-from: "[[archive/{slug}/{e}|{e}]]"')
        f.write_text(head + "\n" + "\n".join(add) + "\n---\n" + body, encoding="utf-8")
    own = {k.split("/")[1]: v for k, v in acts.items() if k.startswith(slug + "/")}
    if own:
        (folder / "_activity.json").write_text(json.dumps(own, indent=1, ensure_ascii=False), encoding="utf-8")
    if imgs:
        (folder / "_files").mkdir(exist_ok=True)
        for name, data in imgs.items():
            (folder / "_files" / name).write_bytes(data)


def img_link(h: str, slug: str, src: Sources, imgs: dict) -> str:
    name = next(n for n in src.files if n.startswith(h + "-"))
    clean = name.split("-", 1)[1]
    imgs[clean] = src.files[name]
    return f"[{clean}](archive/{slug}/_files/{clean})"


# ---------------------------------------------------------------- digest for the editor

def digest(src: Sources, plan: dict, only: set[str] | None) -> str:
    all_msgs = src.messages()
    groups = plan_merges(all_msgs)
    out = []
    for g in groups:
        if only and not (set(g) & only):
            continue
        for k in g:
            ms = all_msgs[k]
            kept = [m for m in ms if not m.get("drop")]
            dates = f"{min(m['t'] for m in ms):%Y-%m-%d %H:%M} → {max(m['t'] for m in ms):%m-%d %H:%M}"
            words = sum(len(m["text"].split()) for m in kept)
            out.append(f"\n=== {k}  {'(joins ' + g[0] + ')' if k != g[0] else ''}\n"
                       f"title: {default_title(k, src, ms)!r}  {dates}  notes {len(kept)}  words {words}"
                       f"{'  page' if k.startswith('g:') and k[2:] in src.pages else ''}")
            for m in sorted(ms, key=lambda m: (m["t"], m["key"])):
                if m["speaker"] != "author":
                    flag = " MISSING" if m.get("missing") else ""
                    if m.get("drop"):
                        out.append(f"   [reply dropped: {m['drop']}]")
                    elif m["marks"] or flag:
                        out.append(f"   reply {len(m['text'].split())}w{flag} " + " | ".join(x[:60] for x in m["marks"]))
                    multi = False
                    continue
                txt = re.sub(r"\s+", " ", m["text"])
                flags = []
                if m.get("drop"):
                    flags.append("DROP:" + m["drop"])
                if m.get("edited_from"):
                    flags.append("edit")
                if m["parent"] is None:
                    flags.append("root")
                if m["blocks"]:
                    flags.append(f"{len(m['blocks'])} attached")
                out.append(f" {m['ref']:>17} {m['t']:%m-%d %H:%M} {' '.join(flags)}: {txt[:420]}")
                many = len(re.findall(r"\?", m["text"])) >= 2 or re.search(r"\b(Also|Separately|Second|Regarding)\b", m["text"])
                if many and not m.get("drop"):
                    for r in [x for x in ms if x["parent"] == m["key"] and x["speaker"] != "author"]:
                        heads = [h.strip()[:70] for h in re.findall(r"(?m)^(#{1,4} .+|\*\*[^*\n]{3,60}\*\*)", r["text"])]
                        if heads:
                            out.append("      outline: " + " / ".join(heads[:12]))
    return "\n".join(out)


# ---------------------------------------------------------------- relay threads

def relay_chats(workshop: Path) -> list[dict]:
    """Each relay thread in the workshop as an archived chat: its files in the order they were added, each
    by the AI whose commit added it. A relay was the first way both AIs answered one question."""
    chats = []
    for d in sorted((workshop / "relay").glob("*/")) if (workshop / "relay").is_dir() else []:
        msgs = []
        for f in sorted(d.glob("*.md")):
            out = subprocess.run(["git", "-C", str(workshop), "log", "--diff-filter=A", "--format=%H%x1f%aI%x1f%an %(trailers:key=Co-Authored-By,valueonly)",
                                  "--", str(f.relative_to(workshop))], capture_output=True, text=True).stdout.strip().splitlines()
            if not out:
                continue
            sha, when, who = out[-1].split("\x1f", 2)
            speaker = "claude" if "claude" in who.lower() else "gemini" if "gemini" in who.lower() else "author"
            msgs.append({"key": f"relay:{d.name}/{f.name}", "ref": f.name, "conv": f"relay:{d.name}", "speaker": speaker,
                         "t": utc(when), "text": f.read_text(encoding="utf-8").strip(), "relay": True, "no_activity": True,
                         "source_file": f"{workshop.name}/relay/{d.name}/{f.name}", "source_id": sha[:7],
                         "marks": [], "blocks": [], "meta": {}})
        if not msgs:
            continue
        msgs.sort(key=lambda m: (m["t"], m["ref"] != "question.md", m["ref"]))
        for prev, m in zip([None] + msgs[:-1], msgs):
            m["parent"] = prev["key"] if prev else None
        q = next((m for m in msgs if m["ref"] == "question.md"), msgs[0])
        title = re.sub(r"^#\s*", "", q["text"].splitlines()[0]).strip()
        chats.append({"title": f"Relay {d.name.split('-')[0]}: {title}", "msgs": msgs, "continued_from": None,
                      "convs": [f"relay:{d.name}"], "source_keys": [f"relay:{d.name}"], "label": "relay"})
    return chats


# ---------------------------------------------------------------- index and old links

def write_index(chats: list[dict], src: Sources, report: dict, archive_root: Path) -> None:
    claude_n = sum(1 for ch in chats if any(k.startswith("c:") for k in ch["source_keys"]))
    gemini_n = sum(1 for ch in chats if any(k.startswith("g:") for k in ch["source_keys"]))
    lines = [
        "# Archived conversations", "",
        "Older conversations from Claude (`claude.ai`) and Gemini (`gemini.google.com`), rebuilt as the",
        "Branches tool would have kept them: one chat per line of thought, with each conversation's own branches and",
        "edits, side-questions as asides, and the same first message sent to both AIs shown once with both replies.",
        "",
        f"**{len(chats)}** chats, {sum(len(ch['msgs']) for ch in chats)} messages, rebuilt from "
        f"{len(report['sources_used'])} conversations by `.branch/reimport.py` on {dt.date.today().isoformat()}.", "",
        "- **Where a note came from:** every note names its `source-file` (the export zip, or a Gemini page saved",
        "  from the browser) and its `source-id` (Claude's message id, or the time of the Gemini prompt).",
        "- **What the page shows under a reply:** the commits that reply made and the To do items it added or removed,",
        "  matched from the repositories' git history. Key, Housekeeping and To do sections were taken out of the",
        "  replies for that reason.",
        "- **Gaps:** Google's export lost some Gemini replies (\"Missing from Google's export\", with a link to the",
        "  conversation) and blanked passages in others (marked under the reply). Replies on the saved pages are whole.",
        "- **Attachments:** text you attached is in the message, folded; images are in the chat's `_files/` folder.",
        "", "## Chats", "",
        "| Date | AI | Messages | Chat | Folder |", "| --- | --- | --- | --- | --- |"]
    for ch in sorted(chats, key=lambda c: (c["msgs"][0]["t"], c["slug"]), reverse=True):
        ais = " + ".join(sorted({"Claude" if m["speaker"] == "claude" else "Gemini" for m in ch["msgs"] if m["speaker"] != "author"}))
        lines.append(f"| {ch['msgs'][0]['t']:%Y-%m-%d} | {ais} | {len(ch['msgs'])} | {ch['title']} | `archive/{ch['slug']}` |")
    lines += ["", "## Left out", "",
              "Conversations GEMINI_SKIP or the plan names, and conversations with no text in the exports, were left out "
              f"(including {src.empty_claude} empty Claude conversations).", "",
              "| Date | Source | Title | Why |", "| --- | --- | --- | --- |"]
    for e in sorted(src.excluded, key=lambda e: e["date"]):
        lines.append(f"| {e['date']} | {e['source']} | {e['title'][:70]} | {e['why']} |")
    (archive_root / "_index.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def old_to_new(old_archive: Path, report: dict) -> dict[str, str]:
    """Map every old archive note (folder/NNNN) and folder to its rebuilt chat and note."""
    by_created: dict[tuple[str, str], list[str]] = defaultdict(list)
    for k, key in report["created"].items():
        conv, created, speaker = k.split("|")
        by_created[(created, speaker)].append(key)
    nid_of, dup_of = report["nid_of"], report["dup_of"]

    def resolve(key: str | None, depth=0) -> str | None:
        while key and key not in nid_of and depth < 20:
            key, depth = dup_of.get(key), depth + 1
        return nid_of.get(key) if key else None

    out: dict[str, str] = {}
    for d in sorted(p for p in old_archive.iterdir() if p.is_dir() and not p.name.startswith(("_", "."))):
        first_new = None
        for f in sorted(d.glob("0*.md")):
            raw = f.read_text(encoding="utf-8")
            meta = dict(re.findall(r"(?m)^([\w-]+): \"?(.*?)\"?$", raw.split("\n---\n", 1)[0]))
            cands = by_created.get((meta.get("created", ""), meta.get("speaker", "")), [])
            new = next((n for n in (resolve(c) for c in cands) if n), None)
            if new:
                out[f"{d.name}/{f.stem}"] = new
                first_new = first_new or new
        if first_new:
            out[d.name] = first_new.split("/")[0]
    return out


def relink(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    """Move archive/<old folder>[/NNNN] links to the rebuilt notes. A bare `NNNN` on the same line as one old
    folder's link is a note of that folder too, and moves with it."""
    total = 0
    out = []
    for line in text.split("\n"):
        olds = set(re.findall(r"archive/(20\d\d-\d\d-\d\d-[a-z0-9-]+?)/\d{4}(?![a-z0-9-])", line))
        new_line, k = relink_line(line, mapping)
        if len(olds) == 1:
            folder = olds.pop()
            first = mapping.get(f"{folder}/0001", mapping.get(folder, ""))
            def bare(m):
                nonlocal k
                new = mapping.get(f"{folder}/{m.group(1)}")
                if not new:
                    return m.group(0)
                k += 1
                return f"`{new.split('/')[1]}`" if new.split("/")[0] == first.split("/")[0] else f"`archive/{new}`"
            new_line = re.sub(r"(?<![/\w])`(\d{4})`", bare, new_line)
        out.append(new_line)
        total += k
    return "\n".join(out), total


def relink_line(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    n = 0

    def sub(m):
        nonlocal n
        folder, ident = m.group(1), m.group(2)
        key = f"{folder}/{ident}" if ident else folder
        new = mapping.get(key) or (mapping.get(folder) if ident else None)
        if not new:
            return m.group(0)
        n += 1
        if ident and "/" not in new:
            return f"archive/{new}"
        return f"archive/{new}" if ident else f"archive/{new.split('/')[0]}"
    return re.sub(r"archive/(20\d\d-\d\d-\d\d-[a-z0-9-]+?)(?:/(\d{4}))?(?![a-z0-9-])", sub, text), n


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["digest", "build"])
    ap.add_argument("--old-archive", type=Path, default=None, help="the archive being replaced, to map its links")
    ap.add_argument("--relink", nargs="*", default=[], help="files whose archive/… links move to the rebuilt notes")
    ap.add_argument("--downloads", type=Path, default=Path.home() / "Downloads")
    ap.add_argument("--pages", type=Path, default=None)
    ap.add_argument("--plan", type=Path, default=TOOL_DIR / "reimport-plan.json",
                    help="the editor's decisions (default: .branch/reimport-plan.json)")
    ap.add_argument("--archive", type=Path, default=VAULT / "archive")
    ap.add_argument("--only", nargs="*", default=None)
    ap.add_argument("--report", type=Path, default=None)
    a = ap.parse_args()
    pages = a.pages or (a.downloads / "gemini-pages")
    plan = load_plan(a.plan)
    src = Sources(a.downloads.expanduser(), pages.expanduser(), set(plan.get("_include", [])))
    only = None
    if a.only:
        only = set()
        for o in a.only:
            only |= {k for k in [f"c:{c['uuid']}" for c in src.claude] + [f"g:{g}" for g in src.gemini] if o in k}
    if a.cmd == "digest":
        print(digest(src, plan, only))
        return
    report = {"skipped_by_editor": [], "linked": []}
    chats = build(src, plan, a.archive, only, report)
    report["excluded"] = src.excluded
    report["empty_claude"] = src.empty_claude
    report["pages"] = {k: v["file"] for k, v in src.pages.items()}
    report["sources_used"] = sorted({k for ch in chats for k in ch["source_keys"]})
    if not only:
        write_index(chats, src, report, a.archive)
    if a.old_archive:
        mapping = old_to_new(a.old_archive, report)
        for old, prefix in plan.get("_aliases", {}).items():  # links that already pointed at no folder
            key = next((k for k in report["nid_of"] if k.startswith(prefix)), None) or next(
                (v for k, v in report["dup_of"].items() if k.startswith(prefix) and v), None)
            while key and key not in report["nid_of"]:
                key = report["dup_of"].get(key)
            if key:
                mapping[old] = report["nid_of"][key].split("/")[0]
        report["mapping"] = mapping
        for f in a.relink:
            t, n = relink(Path(f).read_text(encoding="utf-8"), mapping)
            Path(f).write_text(t, encoding="utf-8")
            print(f"{f}: {n} links moved")
    if a.report:
        a.report.write_text(json.dumps(report, indent=1, default=str, ensure_ascii=False), encoding="utf-8")
    print(f"{len(chats)} chats, {sum(len(c['msgs']) for c in chats)} notes")


if __name__ == "__main__":
    main()
