#!/usr/bin/env python3
"""Branching conversations between you and several AIs, kept as Markdown notes.

Every message is one note in chats/<chat>/ (or archive/<chat>/ for imported pre-vault threads),
numbered 0001.md, 0002.md, ... Its frontmatter names its parent message and its speaker. A branch
is the path from the first message to any later one. Side-questions (`aside: true`) tuck clarifying
exchanges under a message without entering the main branch's transcript.

Run `python3 .branch/branch.py --help` from the vault folder for the commands.
Standard library only (Python 3.11 or later).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import difflib
import hashlib
import hmac
import http.cookies
import http.server
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------- this machine's setup (host.toml)

# Settings that belong to one machine, not to the tool's code: where the workspace is, which Linux user
# replies run as, and whether the page asks every device for its key. They live outside the repository, in
# the file BRANCHES_HOST names (after system/3-cutover.sh, /srv/branches/state/host.toml, set by the page's system
# service). Without it the tool works as before: the vault is the folder above .branch/ and everything runs
# as whoever started the page. A scratch or trial copy never inherits it.
def load_host() -> dict:
    f = os.environ.get("BRANCHES_HOST", "").strip()
    host: dict = {}
    scratch = TOOL_DIR / "scratch.toml"
    if f and (not scratch.is_file() or "honor_host = true" in scratch.read_text(encoding="utf-8")):
        with Path(f).open("rb") as fh:
            host = tomllib.load(fh)
        host["file"] = f
    # the vault the AIs work in; default: the folder above .branch/. BRANCHES_VAULT is how the page tells a
    # copy of itself that runs as the agent (to make a trial copy) where the workspace is.
    host.setdefault("workspace", os.environ.get("BRANCHES_VAULT", "").strip())
    host.setdefault("run_as", "")             # Linux user for replies, the editor, trials and workspace git
    host.setdefault("state_dir", "")          # the page's own state: device keys (default .branch/state)
    host.setdefault("mirrors_dir", "")        # the page's bare copies of each repository, for pull and push
    host.setdefault("token_file", "")         # the GitHub push token; default $CREDENTIALS_DIRECTORY/github-token
    host.setdefault("device_keys", False)     # every /api/ call needs a paired device's key
    host.setdefault("tailscale_logins", [])   # if set: requests must come through tailscale serve as one of these
    return host


HOST = load_host()
VAULT = Path(HOST["workspace"]).resolve() if HOST["workspace"] else TOOL_DIR.parent
LIVE = TOOL_DIR.parent   # the git checkout holding the live tool: the vault itself, or the page's own clone
RUN_AS = HOST["run_as"]
RUNS = TOOL_DIR / "runs"
LONG_PROMPT = 100_000  # characters; longer prompts go through a file (argument limits)
CARRIED_LIMIT = 6_000  # characters carried from an earlier chat's wrap-up or spin-off message
MODEL_SLOT = "{model_and_effort}"  # in a command: becomes --model/--effort, or nothing
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07|\r")

if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))
import check as checker  # noqa: E402


# ---------------------------------------------------------------- settings

def load_config() -> dict:
    path = TOOL_DIR / "config.toml"
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("author", "Author")
    cfg.setdefault("chats_dir", "chats")
    cfg.setdefault("archive_dir", "archive")
    cfg.setdefault("port", 8765)
    cfg.setdefault("timeout_minutes", 20)
    cfg.setdefault("repos", [])
    cfg.setdefault("research", "")
    cfg.setdefault("project", {})
    cfg.setdefault("ai", {})
    # A scratch copy (made by `branch.py scratch`) adds scratch.toml: its own port, and stand-in AIs.
    overlay = TOOL_DIR / "scratch.toml"
    if overlay.is_file():
        with overlay.open("rb") as f:
            extra = tomllib.load(f)
        cfg["port"] = extra.get("port", cfg["port"])
        cfg["scratch"] = True
        # A trial copy (the page's Try button) is a scratch copy running the staged tool beside the live page.
        cfg["trial"] = bool(extra.get("trial"))
        cfg["live_port"] = extra.get("live_port", 0)
        if extra.get("stub"):
            for key, ai in cfg["ai"].items():
                fmt = [f"--stream={ai['stream']}"] if ai.get("stream") else []
                ai.update(command=["python3", str(TOOL_DIR / "stub.py"), key, *fmt, MODEL_SLOT], stdin="prompt",
                          fake_tty=False, instructions="system-file")
                ai.pop("fresh_command", None)
                ai.pop("editor_command", None)
    return cfg


CFG = load_config()
CHATS = VAULT / CFG["chats_dir"]
ARCHIVE = VAULT / CFG["archive_dir"]


# ---------------------------------------------------------------- running things as the agent user

# With run_as set (host.toml), every AI the page starts, and every git command in the workspace, runs as that
# user through one sudo rule (`<page user> ALL=(agent) NOPASSWD: ALL`). The page never runs git inside the
# agent's repositories as itself: a hook or a config line the agent planted there would then run with the
# page's rights. The agent user holds no GitHub credentials, so whatever it runs can't push.
def agent_env_prefix() -> list[str]:
    import pwd
    home = pwd.getpwnam(RUN_AS).pw_dir
    return ["/usr/bin/env", f"HOME={home}", f"USER={RUN_AS}", f"LOGNAME={RUN_AS}", "LANG=C.UTF-8",
            f"PATH={home}/.local/bin:{home}/.npm-global/bin:/usr/local/bin:/usr/bin:/bin"]


def as_agent(cmd: list[str]) -> list[str]:
    """cmd as the agent user would run it (umask 002, so the page can still write chat notes beside its files)."""
    if not RUN_AS:
        return cmd
    return ["sudo", "-n", "-u", RUN_AS, "--", *agent_env_prefix(),
            "/bin/sh", "-c", 'umask 002 && exec "$@"', "agent", *cmd]


def guard_workspace_links() -> None:
    """When the workspace belongs to the agent, a file there may be a link the agent planted, pointing at the
    page's own files (its keys, the token systemd hands it, the live tool). So every file the page reads or
    writes through a path in the workspace must stay in the workspace once links are followed; anything else
    raises PermissionError, as an unreadable file would."""
    import pathlib
    root = VAULT.resolve()

    def check(path) -> None:
        a = Path(os.path.abspath(path))
        if a == root or root in a.parents:
            real = Path(os.path.realpath(a))
            if real != root and root not in real.parents:
                raise PermissionError(f"{a} is a link that leads out of the workspace")

    for name in ("open", "read_text", "read_bytes", "write_text", "write_bytes"):
        orig = getattr(pathlib.Path, name)

        def guarded(self, *args, _orig=orig, **kwargs):
            check(self)
            return _orig(self, *args, **kwargs)
        setattr(pathlib.Path, name, guarded)


if RUN_AS:
    guard_workspace_links()


def in_workspace(where: Path) -> bool:
    """Whether a path belongs to the agent: the workspace, the staging checkout, or anything else not the page's."""
    w = Path(where).resolve()
    own = [LIVE.resolve(), TOOL_DIR.resolve()]
    if HOST["mirrors_dir"]:
        own.append(Path(HOST["mirrors_dir"]).resolve())
    if HOST["state_dir"]:
        own.append(Path(HOST["state_dir"]).resolve())
    if any(w == o or o in w.parents for o in own) and not (w == VAULT or VAULT in w.parents):
        return False
    return True


def run_git(where: Path | str, *args: str, check: bool = False, **kw) -> subprocess.CompletedProcess:
    """git -C where args: as the agent user when where is the agent's, as the page otherwise."""
    cmd = ["git", "-C", str(where), *args]
    if RUN_AS and in_workspace(Path(where)):
        cmd = as_agent(cmd)
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, check=check, **kw)


def shown_path(p: Path) -> str:
    """A path as the page shows it: relative to the vault, or to the live tool's checkout, or whole."""
    for base in (VAULT, LIVE):
        with contextlib.suppress(ValueError):
            return str(Path(p).relative_to(base))
    return str(p)


def ai_names() -> dict[str, str]:
    return {key: a.get("name", key.title()) for key, a in CFG["ai"].items()}


def choices(key: str) -> dict:
    """What the page may pick for this AI: models, and the efforts each allows ("" = no model
    named). Empty when its command has no {model_and_effort}."""
    ai = CFG["ai"][key]
    if MODEL_SLOT not in ai["command"]:
        return {"models": [], "efforts": {}}
    default = list(ai.get("efforts", []))
    narrowed = ai.get("model_efforts", {})
    models = list(ai.get("models", []))
    return {"models": models, "efforts": {"": default, **{m: list(narrowed.get(m, default)) for m in models}}}


def model_args(key: str, model: str, effort: str) -> list[str]:
    """Check a model and effort against config.toml and turn them into flags."""
    c = choices(key)
    name = CFG["ai"][key].get("name", key)
    if (model or effort) and not c["models"] and not c["efforts"].get(""):
        raise AskError(f"{name}'s command in config.toml has no {MODEL_SLOT}, so it takes no model or effort.")
    if model and model not in c["models"]:
        raise AskError(f"{model!r} is not one of {name}'s models in config.toml.")
    if effort and effort not in c["efforts"].get(model, []):
        raise AskError(f"{model or 'The default model'} has no effort {effort!r} in config.toml.")
    return (["--model", model] if model else []) + (["--effort", effort] if effort else [])


def light_model_args(key: str) -> list[str]:
    """Pick a fast, low-allowance model and effort for background title generation."""
    ai = CFG["ai"].get(key, {})
    c = choices(key)
    if not c["models"] and not c["efforts"].get(""):
        return []
    configured = str(ai.get("title_model") or "").strip()
    model = configured if configured in c["models"] else ""
    if not model:
        for hint in ("haiku", "flash", "lite", "mini"):
            hit = next((m for m in c["models"] if hint in m.lower()), "")
            if hit:
                model = hit
                break
    allowed = c["efforts"].get(model, [])
    effort = "low" if "low" in allowed else (allowed[0] if allowed else "")
    return model_args(key, model, effort)


def speaker_name(speaker: str) -> str:
    if speaker == "author":
        return CFG["author"]
    return ai_names().get(speaker, speaker)


# ---------------------------------------------------------------- notes & archive folders

def is_archived(chat: str) -> bool:
    return chat.startswith(f"{CFG['archive_dir']}/") or chat.startswith("archive/")


def chat_rel(chat: str) -> str:
    if is_archived(chat):
        sub = chat.split("/", 1)[1]
        return f"{CFG['archive_dir']}/{sub}"
    return f"{CFG['chats_dir']}/{chat}"


def chat_folder(chat: str, writable: bool = False) -> Path:
    if is_archived(chat):
        if writable:
            raise AskError("Archived conversations are read-only primary sources. Start a new chat from any message to continue.")
        sub = chat.split("/", 1)[1]
        d = (ARCHIVE / sub).resolve()
        if not ARCHIVE.exists() or d.parent != ARCHIVE.resolve() or sub.startswith((".", "_")) or not d.is_dir():
            raise AskError(f"No archived conversation called {chat!r}.")
        return d
    d = (CHATS / chat).resolve()
    if not CHATS.exists() or d.parent != CHATS.resolve() or chat.startswith((".", "_")) or not d.is_dir():
        raise AskError(f"No chat called {chat!r}.")
    return d


class Node:
    def __init__(self, chat: str, ident: str, meta: dict, text: str):
        self.chat, self.id, self.meta, self.text = chat, ident, meta, text

    @property
    def parent(self) -> str | None:
        return parse_link(self.meta.get("parent", ""))

    @property
    def speaker(self) -> str:
        return self.meta.get("speaker", "author") or "author"

    @property
    def aside(self) -> bool:
        return self.meta.get("aside", "") == "true"

    def as_json(self) -> dict:
        return {"id": self.id, "parent": self.parent, "speaker": self.speaker,
                "name": speaker_name(self.speaker), "created": self.meta.get("created", ""),
                "title": self.meta.get("title", ""),
                "edited": self.meta.get("edited", ""), "edited_by": self.meta.get("edited-by", ""),
                "edited_from": parse_link(self.meta.get("edited-from", "")),
                "model": self.meta.get("model", ""), "effort": self.meta.get("effort", ""),
                "wrapup": self.meta.get("wrap-up", "") == "true",
                "aside": self.aside, "check": self.meta.get("check", "") == "true",
                "archived": self.meta.get("archived", "") == "true",
                "source": self.meta.get("source", ""),
                "continued_from": clean_wikilink(self.meta.get("continued-from", "")),
                "text": self.text}


def clean_wikilink(value: str) -> str:
    v = value.strip().strip('"').strip("'").strip()
    m = re.fullmatch(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", v)
    return m.group(1) if m else v


def parse_link(value: str) -> str | None:
    """Accept 0005, "0005", [[0005]], [[chats/x/0005]] or [[chats/x/0005|0005]]."""
    v = value.strip().strip('"').strip("'").strip()
    if v.lower() in ("", "none", "null", "~"):
        return None
    m = re.fullmatch(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]", v)
    if m:
        v = m.group(1)
    v = v.removesuffix(".md")
    return v.rsplit("/", 1)[-1] or None


def read_note(path: Path) -> tuple[dict, str]:
    raw = path.read_text(encoding="utf-8")
    meta: dict = {}
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        if end != -1:
            for line in raw[3:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip().strip('"').strip("'")
            raw = raw[end + 4:]
    return meta, raw.strip("\n")


def load_chat(chat: str) -> dict[str, Node]:
    try:
        folder = chat_folder(chat, writable=False)
    except AskError as e:
        raise SystemExit(str(e))
    nodes = {}
    for p in sorted(folder.glob("*.md")):
        if p.name.startswith("_"):
            continue  # views written by this tool
        meta, text = read_note(p)
        nodes[p.stem] = Node(chat, p.stem, meta, text)
    return nodes


def continued_in_map() -> dict[str, list[dict]]:
    """Map each chat (or archived conversation) to active chats whose root names one of its messages."""
    out: dict[str, list[dict]] = {}
    if not CHATS.is_dir():
        return out
    cdir, adir = CFG["chats_dir"], CFG["archive_dir"]
    pat = re.compile(rf"^({re.escape(cdir)}|{re.escape(adir)}|chats|archive)/([\w.-]+)/(\d{{4}})$")
    for d in sorted(CHATS.iterdir()):
        if not d.is_dir() or d.name.startswith((".", "_")):
            continue
        root_file = d / "0001.md"
        if root_file.is_file():
            rmeta, _ = read_note(root_file)
        else:
            nodes = load_chat(d.name)
            roots = [n for n in nodes.values() if n.parent is None]
            rmeta = roots[0].meta if roots else {}
        cont = clean_wikilink(rmeta.get("continued-from", "")).removesuffix(".md")
        m = pat.match(cont)
        if not m:
            continue
        prefix, slug, msg_id = m.group(1), m.group(2), m.group(3)
        origin = f"archive/{slug}" if prefix in (adir, "archive") else slug
        out.setdefault(origin, []).append({
            "chat": d.name,
            "title": rmeta.get("title", "") or d.name,
            "from_id": msg_id,
        })
    return out


def list_chats(include_archive: bool = True, states: bool = False) -> list[dict]:
    cont_map = continued_in_map()
    out = []
    if CHATS.is_dir():
        for d in CHATS.iterdir():
            if d.is_dir() and not d.name.startswith((".", "_")):
                nodes = load_chat(d.name)
                roots = [n for n in nodes.values() if n.parent is None]
                rmeta = roots[0].meta if roots else {}
                title = rmeta.get("title", "")
                last = max((n.meta.get("created", "") for n in nodes.values()), default="")
                row = {"chat": d.name, "title": title or d.name, "messages": len(nodes), "last": last,
                       "archived": False, "source": "",
                       "continued_in": cont_map.get(d.name, [])}
                if states and nodes:
                    row.update(chat_state(d.name, nodes))
                out.append(row)
    out.sort(key=lambda c: c["last"], reverse=True)
    if include_archive and ARCHIVE.is_dir():
        arch = []
        for d in ARCHIVE.iterdir():
            if d.is_dir() and not d.name.startswith((".", "_")):
                cid = f"archive/{d.name}"
                nodes = load_chat(cid)
                if not nodes:
                    continue
                roots = [n for n in nodes.values() if n.parent is None]
                rmeta = roots[0].meta if roots else {}
                title = rmeta.get("title", "")
                last = max((n.meta.get("created", "") for n in nodes.values()), default=d.name[:10])
                arch.append({"chat": cid, "title": title or d.name, "messages": len(nodes), "last": last,
                             "archived": True, "source": rmeta.get("source", "archive"),
                             "continued_in": cont_map.get(cid, [])})
        arch.sort(key=lambda c: (c["last"], c["chat"]), reverse=True)
        out.extend(arch)
    return out


_SETTLED_CHATS: dict = {}


def chat_state(chat: str, nodes: dict[str, "Node"]) -> dict:
    """Where a chat stands, for grouping the Chats list: what it waits on, from what the tool already knows
    (a reply running, the queue, a settle card, a wrap-up, the last message). No AI is asked."""
    main = sorted((n for n in nodes.values() if not n.aside), key=lambda n: (n.meta.get("created", ""), n.id))
    last = main[-1] if main else None
    with _live_lock:
        live = _live.get("active") and _live.get("chat") == chat
    queue = load_queue(chat)
    settled = settled_chats().get(chat)
    wrapped = any(n.meta.get("wrap-up", "") == "true" for n in nodes.values())
    card = last.id if last and last.speaker != "author" and parse_settle_card(last.text) else ""
    if live:
        state = "replying"
    elif any(not q.get("pause", True) or q.get("wait_for") or q.get("wait_for_aside") for q in queue):
        state = "queued"
    elif settled or wrapped:
        state = "settled" if settled else "wrapped"
    elif queue:
        state = "parked"
    elif card:
        state = "card"
    elif last and last.speaker == "author":
        state = "unanswered"
    else:
        state = "replied"
    note = _read_json(DESK_NOTES, {}).get(chat, {}).get("note") or thread_gist(nodes)
    return {"state": state, "card": card, "queued": len(queue), "note": _clip(note, 200),
            "settled_as": (settled.get("decision") or settled.get("path", "")) if settled else ""}


def settled_chats() -> dict[str, dict]:
    """Chats a live settle was made from, by chat name (cached per research-repository HEAD)."""
    with contextlib.suppress(AskError):
        head = _git(research_dir(), "rev-parse", "HEAD", check=False).stdout.strip()
        if _SETTLED_CHATS.get("head") != head:
            prefix = f"{CFG['chats_dir']}/"
            out: dict[str, dict] = {}
            for s_ in list_settles()["settles"]:
                if not s_["undone"] and s_["source"].startswith(prefix):
                    out.setdefault(s_["source"][len(prefix):].split("/")[0], s_)
            _SETTLED_CHATS.update(head=head, map=out)
        return _SETTLED_CHATS["map"]
    return {}


def path_to(nodes: dict[str, Node], ident: str) -> list[Node]:
    path, seen = [], set()
    cur: str | None = ident
    while cur is not None:
        if cur in seen or cur not in nodes:
            break
        seen.add(cur)
        path.append(nodes[cur])
        cur = nodes[cur].parent
    return list(reversed(path))


def children(nodes: dict[str, Node], ident: str | None) -> list[Node]:
    return [n for n in nodes.values() if n.parent == ident]


def next_id(chat: str) -> str:
    folder = chat_folder(chat, writable=True)
    nums = [int(p.stem) for p in folder.glob("*.md") if p.stem.isdigit()]
    return f"{(max(nums) + 1) if nums else 1:04d}"


def newest(nodes: dict[str, Node]) -> str | None:
    if not nodes:
        return None
    main_nodes = [n for n in nodes.values() if not n.aside]
    pool = main_nodes or list(nodes.values())
    return max(pool, key=lambda n: (n.meta.get("created", ""), n.id)).id


def write_node(chat: str, parent: str | None, speaker: str, text: str,
               extra: dict | None = None, aside: bool = False) -> str:
    folder = chat_folder(chat, writable=True)
    existing = load_chat(chat) if any(folder.glob("[0-9]*.md")) else {}
    extra = dict(extra or {})
    if aside or (parent and parent in existing and existing[parent].aside):
        extra["aside"] = "true"
    ident = next_id(chat)
    rel = chat_rel(chat)
    lines = ["---"]
    if extra.get("title"):
        lines.append(f"title: {json.dumps(extra['title'], ensure_ascii=False)}")
    lines.append(f'parent: "[[{rel}/{parent}|{parent}]]"' if parent else "parent: none")
    lines.append(f"speaker: {speaker}")
    lines.append(f"created: {dt.datetime.now().isoformat(timespec='seconds')}")
    for k, v in extra.items():
        if k != "title":
            lines.append(f"{k}: {v}")
    lines += ["---", "", text.strip(), ""]
    (folder / f"{ident}.md").write_text("\n".join(lines), encoding="utf-8")
    # Keep focus on the main branch when writing an aside so the main conversation does not jump away
    view_focus = parent if extra.get("aside") == "true" and parent and parent in existing and not existing[parent].aside else ident
    write_views(chat, view_focus)
    invalidate_topic_index()
    return ident


def slugify(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48].strip("-")
    return s or "chat"


_meta_lock = threading.Lock()
_title_lock = threading.Lock()
_title_pending: set[str] = set()
_title_seq: int = 0


def title_state() -> dict:
    with _title_lock:
        return {"title_pending": bool(_title_pending), "title_seq": _title_seq}


def fallback_title(text: str) -> str:
    """Instant readable title from the opening line of a message."""
    src = text.strip()
    s = re.sub(r"(^|\n)(```|~~~)[\s\S]*?\2", "\n", src)
    s = re.sub(r"\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]", " ", s)
    lines = [l.strip() for l in s.splitlines() if l.strip()]
    non_quote = [l for l in lines if not l.startswith(">")]
    line = non_quote[0] if non_quote else (lines[0].lstrip("> ").strip() if lines else "")
    line = re.sub(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]",
                  lambda m: (m.group(2) or m.group(1).rsplit("/", 1)[-1]).strip(), line)
    line = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", line)
    line = re.sub(r"\\(?:mathrm|mathbf|mathit|mathsf|text|operatorname)\{([^{}]*)\}", r"\1", line)
    line = re.sub(r"\$([^$\n]+)\$|\\\(([^)\n]+)\\\)", lambda m: m.group(1) or m.group(2) or "", line)
    line = re.sub(r"\\[A-Za-z]+", " ", line)
    line = re.sub(r"^#+\s*|^(?:[-*+]|\d+[.)])\s+", "", line)
    line = re.sub(r"[*_`~{}]+", "", line)
    line = " ".join(line.split()).strip(" \"'“”‘’")
    if not line:
        return "New chat"
    if len(line) > 54:
        m_clause = re.match(r"^(.{12,52}?)[.!?;:—](?:\s|$)", line)
        if m_clause:
            line = m_clause.group(1).strip()
        else:
            cut = line[:53]
            sp = cut.rfind(" ")
            line = (cut[:sp] if sp >= 20 else cut[:52]).rstrip(" ,;:-—") + "…"
    return line.rstrip(".") or "New chat"


def clean_generated_title(raw: str) -> str:
    """Sanitize a one-line title returned by an AI."""
    s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", raw.strip(), flags=re.S).strip()
    lines = [l.strip() for l in s.splitlines() if l.strip() and not l.strip().startswith("<")]
    if not lines:
        return ""
    line = lines[0]
    line = re.sub(r"^(?:title\s*:\s*|#+\s*|[-*•]\s*)", "", line, flags=re.I)
    line = re.sub(r"[*_`~]+", "", line)
    line = " ".join(line.split()).strip(" \"'“”‘’").rstrip(".")
    if len(line) < 2 or line.startswith(("{", "[")):
        return ""
    if len(line) > 68:
        cut = line[:67]
        sp = cut.rfind(" ")
        line = (cut[:sp] if sp >= 24 else cut[:66]).rstrip(" ,;:-—") + "…"
    return line


def _atomic_write_root_meta(root_path: Path, new_title: str) -> None:
    """Set the title in a chat's first note, keeping its other lines as they are (an older chat's mode: and
    question: lines included, though nothing reads them any more)."""
    raw = root_path.read_text(encoding="utf-8")
    end = raw.find("\n---", 3) if raw.startswith("---") else -1
    meta_lines = raw[3:end].strip("\n").splitlines() if end != -1 else []
    body = raw[end + 4:].strip("\n") if end != -1 else raw.strip("\n")
    kept = [l for l in meta_lines if not l.startswith("title:")]
    out_meta = []
    if new_title:
        out_meta.append(f"title: {json.dumps(new_title, ensure_ascii=False)}")
    out_meta.extend(kept)
    tmp = root_path.with_suffix(".md.tmp")
    tmp.write_text("\n".join(["---", *out_meta, "---", "", body, ""]), encoding="utf-8")
    tmp.replace(root_path)


def _set_title_if_unchanged(chat: str, expected_title: str, new_title: str) -> bool:
    """Apply an auto-generated title only if the chat still exists and has not been renamed."""
    with _meta_lock:
        if not (CHATS / chat).is_dir():
            return False
        try:
            folder = chat_folder(chat, writable=True)
        except AskError:
            return False
        nodes = load_chat(chat)
        roots = sorted([n for n in nodes.values() if n.parent is None], key=lambda n: n.id)
        if not roots:
            return False
        root_path = folder / f"{roots[0].id}.md"
        if not root_path.is_file():
            return False
        cur_meta, _ = read_note(root_path)
        if cur_meta.get("title", "") != expected_title:
            return False
        _atomic_write_root_meta(root_path, new_title)
        invalidate_topic_index()
        return True


def generate_chat_title(text: str, key: str = "") -> str:
    """Ask a read-only lightweight AI call for a concise 3-6 word chat title."""
    key = key if key in CFG["ai"] else next(iter(CFG["ai"]), "")
    if not key:
        return ""
    ai = CFG["ai"][key]
    flags = light_model_args(key)
    prompt = (
        "<auto-title>\n"
        "Write a concise, specific title (3 to 6 words, sentence case) for a new conversation starting with the message below.\n"
        "- Print ONLY the title on a single line: no quotes, no Markdown, no trailing period, no explanation.\n"
        "- Name the concrete topic or question directly (keep short project labels like core-02, W1 or Q1a when central).\n\n"
        f"<message>\n{text.strip()[:2500]}\n</message>\n"
        "</auto-title>"
    )
    template = ai.get("fresh_command") or ai["command"]
    uses_stdin = ai.get("stdin") == "prompt"
    RUNS.mkdir(exist_ok=True)
    stamp = f"{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    pfile = RUNS / f"{stamp}-auto-title-{key}.prompt.md"
    ifile = RUNS / f"{stamp}-auto-title-{key}.instructions.md"
    pfile.write_text(prompt, encoding="utf-8")
    ifile.write_text("(auto title)", encoding="utf-8")
    cmd = []
    for part in template:
        if part == MODEL_SLOT:
            cmd += flags
        else:
            cmd.append(part.replace("{prompt}", prompt)
                           .replace("{prompt_file}", str(pfile))
                           .replace("{instructions_file}", str(ifile)))
    temp_cwd = tempfile.mkdtemp(prefix="auto-title-")
    live = Live(ai.get("stream", ""), track_global=False)
    try:
        code, stdout, _ = run_streaming(cmd, prompt if uses_stdin else None, temp_cwd, live, timeout_sec=45)
    except Exception:
        return ""
    finally:
        shutil.rmtree(temp_cwd, ignore_errors=True)
    raw_out = (live.final if ai.get("stream", "") in ("claude", "agy") else ANSI.sub("", stdout)) or ""
    if code != 0 or not raw_out.strip():
        return ""
    return clean_generated_title(raw_out)


def spawn_auto_title(chat: str, initial_title: str, text: str, key: str = "") -> bool:
    if not CFG["ai"]:
        return False
    with _title_lock:
        _title_pending.add(chat)

    def worker() -> None:
        global _title_seq
        try:
            gen = generate_chat_title(text, key=key)
            if gen and gen != initial_title:
                _set_title_if_unchanged(chat, initial_title, gen)
        except Exception:
            pass
        finally:
            with _title_lock:
                _title_pending.discard(chat)
                _title_seq += 1

    threading.Thread(target=worker, daemon=True).start()
    return True


def new_chat(title: str = "", text: str = "", from_ref: str = "",
             auto_title_ai: str | None = None) -> tuple[str, str]:
    """Start a chat with its first message. Every chat is a plain one: settling is a card under a reply, or
    /settle, not a kind of chat."""
    explicit_title = " ".join((title or "").split()).strip()
    initial_title = explicit_title or fallback_title(text)
    CHATS.mkdir(parents=True, exist_ok=True)
    base = f"{dt.date.today().isoformat()}-{slugify(initial_title)}"
    chat, n = base, 2
    while (CHATS / chat).exists():
        chat, n = f"{base}-{n}", n + 1
    (CHATS / chat).mkdir(parents=True)
    extra: dict[str, str] = {"title": initial_title}
    if from_ref.strip():
        extra["continued-from"] = f'"[[{from_ref.strip()}]]"'
    ident = write_node(chat, None, "author", text, extra)
    if not explicit_title and auto_title_ai is not None:
        spawn_auto_title(chat, initial_title, text, auto_title_ai)
    return chat, ident


def update_chat_meta(chat: str, title: str | None = None) -> dict:
    """Rename a chat in its root note. Atomic, and allowed even while an AI reply is running."""
    folder = chat_folder(chat, writable=True)
    nodes = load_chat(chat)
    roots = sorted([n for n in nodes.values() if n.parent is None], key=lambda n: n.id)
    if not roots:
        raise AskError("This chat has no root message.")
    root_path = folder / f"{roots[0].id}.md"
    with _meta_lock:
        latest_meta, _ = read_note(root_path)
        final_title = title.strip() if title is not None else latest_meta.get("title", "")
        _atomic_write_root_meta(root_path, final_title)
        invalidate_topic_index()
        return {"chat": chat, "title": final_title or chat}


# ---------------------------------------------------------------- editing and deleting

@contextlib.contextmanager
def exclusive(what: str):
    """Edits and deletes wait for no one: while a reply runs, they are refused."""
    if not _busy.acquire(blocking=False):
        raise AskError(f"A reply is still running. {what} once it has finished.")
    try:
        yield
    finally:
        _busy.release()


def subtree(nodes: dict[str, Node], ident: str) -> list[str]:
    """The message and every reply under it, at any depth."""
    out, todo, seen = [], [ident], set()
    while todo:
        cur = todo.pop()
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        todo += [c.id for c in children(nodes, cur)]
    return sorted(out)


def mark_edited(path: Path, text: str, by_author: bool) -> None:
    """Rewrite a note's body in place, keeping its frontmatter and stamping the edit."""
    with _meta_lock:
        raw = path.read_text(encoding="utf-8")
        end = raw.find("\n---", 3) if raw.startswith("---") else -1
        lines = [l for l in raw[3:end].strip("\n").splitlines()
                 if not l.startswith(("edited:", "edited-by:"))] if end != -1 else []
        lines.append(f"edited: {dt.datetime.now().isoformat(timespec='seconds')}")
        if by_author:
            lines.append("edited-by: author")
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(["---", *lines, "---", "", text, ""]), encoding="utf-8")
        tmp.replace(path)


def _rewrite_aside_flag(path: Path, aside: bool) -> None:
    raw = path.read_text(encoding="utf-8")
    end = raw.find("\n---", 3) if raw.startswith("---") else -1
    if end == -1:
        return
    meta_lines = [l for l in raw[3:end].strip("\n").splitlines() if not l.startswith("aside:")]
    if aside:
        meta_lines.append("aside: true")
    body = raw[end + 4:].strip("\n")
    path.write_text("\n".join(["---", *meta_lines, "---", "", body, ""]), encoding="utf-8")


def set_aside(chat: str, ident: str, aside: bool) -> dict:
    """Tuck a message subtree under its parent as a side-question, or promote an aside thread back to a main branch."""
    with exclusive("Change side-question"):
        folder = chat_folder(chat, writable=True)
        nodes = load_chat(chat)
        if ident not in nodes:
            raise AskError(f"No message {ident} in this chat.")
        if aside:
            root_id = ident
            if nodes[root_id].parent is None:
                raise AskError("The chat's first message can't be tucked as a side-question.")
            targets = subtree(nodes, root_id)
            for tid in targets:
                _rewrite_aside_flag(folder / f"{tid}.md", True)
            focus = nodes[root_id].parent
            acts = load_activity(chat)
            had_commits = any(bool((acts.get(t) or {}).get("commits")) for t in targets)
            write_views(chat, focus)
            invalidate_topic_index()
            return {"changed": targets, "aside": True, "focus": focus, "parent": focus, "had_commits": had_commits}
        cur = ident
        while nodes[cur].parent in nodes and nodes[nodes[cur].parent].aside:
            cur = nodes[cur].parent
        root_id = cur
        targets = subtree(nodes, root_id)
        for tid in targets:
            _rewrite_aside_flag(folder / f"{tid}.md", False)
        rest = load_chat(chat)
        sub_nodes = [rest[t] for t in targets if t in rest]
        focus = max(sub_nodes, key=lambda n: (n.meta.get("created", ""), n.id)).id if sub_nodes else ident
        write_views(chat, focus)
        invalidate_topic_index()
        return {"changed": targets, "aside": False, "focus": focus, "parent": rest[root_id].parent}


def edit_node(chat: str, ident: str, text: str) -> tuple[str, str]:
    """Change a message. Nobody has answered it: in place. Someone has: a new message beside it,
    under the same parent, and the old branch stays as it was. Returns (id, how)."""
    text = text.strip()
    if not text:
        raise AskError("An edit can't be empty. To remove a message, delete it.")
    with exclusive("Edit"):
        folder = chat_folder(chat, writable=True)
        nodes = load_chat(chat)
        if ident not in nodes:
            raise AskError(f"No message {ident} in this chat.")
        n = nodes[ident]
        if n.text.strip() == text:
            return ident, "unchanged"
        by_author = n.speaker != "author"
        if not children(nodes, ident):
            mark_edited(folder / f"{ident}.md", text, by_author)
            write_views(chat, ident)
            invalidate_topic_index()
            return ident, "in-place"
        rel = chat_rel(chat)
        extra = {"edited-from": f'"[[{rel}/{ident}|{ident}]]"'}
        if by_author:
            extra["edited-by"] = "author"
        if n.meta.get("title"):
            extra["title"] = n.meta["title"]
        if n.aside:
            extra["aside"] = "true"
        return write_node(chat, n.parent, n.speaker, text, extra), "branch"


def delete_messages(chat: str, ident: str, expect: list[str] | None = None) -> dict:
    """Delete a message and every reply under it."""
    with exclusive("Delete"):
        folder = chat_folder(chat, writable=True)
        nodes = load_chat(chat)
        if ident not in nodes:
            raise AskError(f"No message {ident} in this chat.")
        gone = subtree(nodes, ident)
        if expect is not None and sorted(expect) != gone:
            raise AskError("The chat has changed since you asked to delete. Look again, then delete.")
        if len(gone) == len(nodes):
            with _meta_lock:
                shutil.rmtree(folder)
            invalidate_topic_index()
            return {"deleted": gone, "chat_deleted": True, "focus": None}
        for g in gone:
            (folder / f"{g}.md").unlink()
            save_activity(chat, g, None)
            steps_file(chat, g).unlink(missing_ok=True)
        _clean_queue_deleted(chat, gone)
        rest = load_chat(chat)
        parent = nodes[ident].parent
        focus = parent if parent in rest else newest(rest)
        write_views(chat, focus)
        invalidate_topic_index()
        return {"deleted": gone, "chat_deleted": False, "focus": focus}


def delete_chat(chat: str, expect: int | None = None) -> dict:
    """Delete a whole chat folder."""
    with exclusive("Delete"):
        folder = chat_folder(chat, writable=True)
        count = len(load_chat(chat))
        if expect is not None and expect != count:
            raise AskError("The chat has changed since you asked to delete. Look again, then delete.")
        with _meta_lock:
            shutil.rmtree(folder)
        invalidate_topic_index()
        return {"deleted": count}


# ---------------------------------------------------------------- views for Obsidian

def write_views(chat: str, focus: str | None = None) -> None:
    if is_archived(chat):
        return
    folder = chat_folder(chat, writable=False)
    nodes = load_chat(chat)
    focus = focus if focus in nodes else newest(nodes)
    if focus is None:
        return
    rel = chat_rel(chat)
    path = path_to(nodes, focus)
    out = ["---", "cssclasses: branch-view", "---", "",
           f"Branch ending at **{focus}**: " + " → ".join(n.id for n in path),
           "", "Written by the branch tool after each message; edits here are overwritten.", ""]
    for i, n in enumerate(path):
        edited = f" (edited by {CFG['author']})" if n.meta.get("edited-by") == "author" else ""
        marks = " · side-question" if n.aside else (" · collaborative check" if n.meta.get("check") == "true" else "")
        out.append(f"## {speaker_name(n.speaker)}{edited}{marks} · [[{rel}/{n.id}|{n.id}]]")
        out.append(f"![[{rel}/{n.id}]]")
        out.append("")
        nxt = path[i + 1].id if i + 1 < len(path) else None
        asides = [c for c in children(nodes, n.id) if c.id != nxt and c.aside]
        others = [c for c in children(nodes, n.id) if c.id != nxt and not c.aside]
        if asides:
            out.append("> Side-questions here: " + ", ".join(
                f"[[{rel}/{c.id}|{c.id}]] ({speaker_name(c.speaker)})" for c in asides))
            out.append("")
        if others:
            def _branch_lbl(c: Node) -> str:
                same = c.speaker == "author" or any(x.id != c.id and x.speaker == c.speaker for x in others)
                snip = ""
                if same and c.text.strip():
                    one = " ".join(c.text.split())
                    snip = ": " + (one[:44] + "…" if len(one) > 45 else one)
                return f"[[{rel}/{c.id}|{c.id}]] ({speaker_name(c.speaker)}{snip})"
            out.append("> Other branches here: " + ", ".join(_branch_lbl(c) for c in others))
            out.append("")
    (folder / "_branch.md").write_text("\n".join(out), encoding="utf-8")
    write_canvas(chat, nodes)


def write_canvas(chat: str, nodes: dict[str, Node]) -> None:
    folder = chat_folder(chat, writable=False)
    W, H, GX, GY = 440, 320, 60, 120
    pos: dict[str, tuple[float, int]] = {}
    leaf = [0]

    def place(ident: str, depth: int) -> float:
        kids = sorted(children(nodes, ident), key=lambda n: n.id)
        if not kids:
            x = leaf[0] * (W + GX)
            leaf[0] += 1
        else:
            xs = [place(k.id, depth + 1) for k in kids]
            x = sum(xs) / len(xs)
        pos[ident] = (x, depth)
        return x

    for root in sorted(children(nodes, None), key=lambda n: n.id):
        place(root.id, 0)
    colors = {k: str(a.get("color", "")) for k, a in CFG["ai"].items()}
    rel = chat_rel(chat)
    cnodes, edges = [], []
    for ident, (x, depth) in pos.items():
        n = nodes[ident]
        c = {"id": f"m{ident}", "type": "file", "file": f"{rel}/{ident}.md",
             "x": int(x), "y": depth * (H + GY), "width": W, "height": H}
        if colors.get(n.speaker):
            c["color"] = colors[n.speaker]
        cnodes.append(c)
        if n.parent in pos:
            edges.append({"id": f"e{n.parent}-{ident}", "fromNode": f"m{n.parent}",
                          "fromSide": "bottom", "toNode": f"m{ident}", "toSide": "top"})
    (folder / "_tree.canvas").write_text(
        json.dumps({"nodes": cnodes, "edges": edges}, indent=1), encoding="utf-8")


# ---------------------------------------------------------------- asking an AI

def style_text(ai: dict) -> str:
    """The text below the first '---' line of the AI's app instructions."""
    f = ai.get("style_file")
    if not f or not (VAULT / f).exists():
        return ""
    raw = (VAULT / f).read_text(encoding="utf-8")
    parts = re.split(r"^---\s*$", raw, maxsplit=1, flags=re.M)
    return (parts[1] if len(parts) == 2 else raw).strip()


def instructions_for(key: str) -> str:
    ai = CFG["ai"][key]
    agents = VAULT / "AGENTS.md"
    text = agents.read_text(encoding="utf-8") if ai.get("agents_md", True) and agents.exists() else ""
    style = style_text(ai)
    if style:
        text += (f"\n\n# How {ai.get('name', key)} replies to {CFG['author']}\n\n"
                 f"(From {ai['style_file']}.)\n\n" + style)
    return text


def heading(n: Node, key: str, prev: Node | None) -> str:
    label = speaker_name(n.speaker) + (" (you)" if n.speaker == key else "")
    head = f"### {label} · {n.id}"
    if n.aside:
        head += " · side-question (aside)"
    if n.meta.get("check") == "true":
        head += " · collaborative check"
    if n.meta.get("wrap-up") == "true":
        head += " · a wrap-up: this AI saw every branch and wrote the chat's log entry"
    if n.speaker != "author" and n.meta.get("edited-by") == "author":
        head += f" · edited by {CFG['author']}"
    if n.speaker == "author" and prev is not None and prev.speaker != "author":
        whose = "your" if prev.speaker == key else f"{speaker_name(prev.speaker)}'s"
        head += f" · replying to {whose} message {prev.id}"
    return head


def continued_line(nodes: dict[str, Node] | list[Node]) -> str:
    """Where the chat was continued from, as a line for the prompt, or "" when it starts fresh."""
    roots = [n for n in (nodes.values() if isinstance(nodes, dict) else nodes) if n.parent is None]
    cont = clean_wikilink(roots[0].meta.get("continued-from", "")) if roots else ""
    return f"Continued from {cont}." if cont else ""


def carried_block(nodes: dict[str, Node] | list[Node]) -> str:
    """When a chat's first note has continued-from, carry that earlier wrap-up or spin-off message."""
    roots = [n for n in (nodes.values() if isinstance(nodes, dict) else nodes) if n.parent is None]
    cont = clean_wikilink(roots[0].meta.get("continued-from", "")).removesuffix(".md") if roots else ""
    if not cont:
        return ""
    cdir, adir = CFG["chats_dir"], CFG["archive_dir"]
    m = re.match(rf"^({re.escape(cdir)}|{re.escape(adir)}|chats|archive)/([\w.-]+)/(\d{{4}})$", cont)
    if not m:
        return ""
    origin = f"archive/{m.group(2)}" if m.group(1) in (adir, "archive") else m.group(2)
    msg_id = m.group(3)
    with contextlib.suppress(SystemExit, AskError):
        onodes = load_chat(origin)
        if msg_id in onodes:
            body = onodes[msg_id].text.strip()
            if len(body) > CARRIED_LIMIT:
                body = (body[:CARRIED_LIMIT].rstrip()
                        + f"\n\n[…cut at {CARRIED_LIMIT} characters; read the rest in {cont}.md]")
            return (f'<carried from="{cont}">\n'
                    "What the earlier chat handed over. It is a summary, not a transcript:\n"
                    "don't treat its wording as anything said in this chat.\n\n"
                    f"{body}\n</carried>")
    return ""


def transcript(key: str, path: list[Node], new_id: str, check: bool = False, aside: bool = False) -> str:
    me = speaker_name(key)
    author = CFG["author"]
    chat = path[-1].chat
    out: list[str] = []
    carried = carried_block(path)
    if carried:
        out += [carried, ""]
    out += [f'<conversation chat="{chat}" branch="{" > ".join(n.id for n in path)}">', ""]
    settled = settles_in_chat(chat) if not is_archived(chat) else {}
    for i, n in enumerate(path):
        out += [heading(n, key, path[i - 1] if i else None), "", n.text, ""]
        if n.id in settled:
            s = settled[n.id]
            out += [f"[{author} settled from this message: {s['path']} ({s['how']}), "
                    f"commit {s['sha']} in {CFG.get('research')}.]", ""]
    out.append("</conversation>")
    last = path[-1]
    aside_note = (" This exchange is a brief side-question (aside) tucked under the main branch: "
                  "answer concisely and directly without making repository commits unless asked.") if (aside or last.aside) else ""
    if check and (aside or last.aside):
        other = speaker_name(last.speaker)
        task = (f"{author} asks you, {me}, for concise passage-anchored margin notes on {other}'s message ({last.id}), "
                "tucked as a side-question. Quote only the specific phrases or steps (`> ...`) where a formal step "
                "needs checking, a 'from memory' claim needs verification, an assumption is hidden, or a philosophical "
                "precedent clarifies things, followed by a brief note under each quote. Skip repeating parts that hold "
                f"up cleanly, keep credit with {other}, address {author}, and make no repository commits.")
    elif check:
        other = speaker_name(last.speaker)
        task = (f"{author} asks you, {me}, to check {other}'s message ({last.id}) collaboratively. "
                "Your job is to help make the shared work right, not to write a competing answer: "
                "note briefly what holds up, then check formal steps, 'from memory' claims, hidden "
                "assumptions and missing philosophical precedents. Keep credit with whoever made each point, "
                f"address {author}, and speak of {other} in the third person.")
    elif last.speaker == "author":
        task = f"Reply to {author}'s last message ({last.id}) as {me}.{aside_note}"
    elif last.speaker == key:
        task = f"{author} asks you to continue from your own message {last.id}, adding nothing new.{aside_note}"
    else:
        task = (f"{author} asks you, {me}, to respond to {speaker_name(last.speaker)}'s message "
                f"{last.id}, adding nothing new. Address {author} as you, and speak of "
                f"{speaker_name(last.speaker)} in the third person.{aside_note}")
    out += ["", *filter(None, [continued_line(path)]), task]
    if settle_card_offered(path, check, aside):
        out.append(SETTLE_HINT.format(author=author))
    out.append(f"Print only your reply, with no speaker heading. The tool saves it as "
               f"message {new_id} in {chat_rel(chat)}/.")
    return "\n".join(out)


SETTLE_HINT = (
    "Settling. When {author}, in this branch, has just closed a question of the research (chosen between "
    "options, adopted a proposal or rejected one), end your reply with one settle card, which the page shows "
    "{author} with Yes and Edit buttons and exactly what it would write:\n"
    '<settle-card question="the question, as one line" choice="what was chosen, as one line" '
    'decision="the decision it settles, such as w1-13, or empty for a new one" '
    'scope="core, or the theory such as w1, for a new decision" status="adopted, adopted in W1 or rejected">'
    "One sentence: {author}'s reason.</settle-card>\n"
    "Only {author}'s tap writes the decision file and the log.md entry, so don't write them yourself for this. "
    "Suggest a card only when a question has actually closed, at most one per reply; never for a question "
    "still open, a leaning, or the workflow. Most replies have none."
)


def settle_card_offered(path: list[Node], check: bool, aside: bool) -> bool:
    """Settle cards are for ordinary branches: not in a check or a side-question, nor without a research
    repository to write to."""
    return not (check or aside or path[-1].aside or not CFG.get("research"))


def settled_note(chat: str) -> str:
    settled = settles_in_chat(chat) if not is_archived(chat) else {}
    if not settled:
        return ""
    rows = "; ".join(f"{s['path']} from {i} (commit {s['sha']})" for i, s in sorted(settled.items()))
    return (f" {CFG['author']} already settled from this chat, each with its own log.md entry: {rows}. "
            "Don't log those again; your entry can name them.")


def wrapup_transcript(key: str, nodes: dict[str, Node], under: str, new_id: str) -> str:
    """Every message of the chat, every branch, in the order written, for the chat's log entry."""
    me, author = speaker_name(key), CFG["author"]
    chat = nodes[under].chat
    rel = chat_rel(chat)
    out: list[str] = []
    carried = carried_block(nodes)
    if carried:
        out += [carried, ""]
    out += [f'<conversation chat="{chat}" whole-tree="yes">',
            "Every message of the chat, in the order written. Each heading says which message it answers; "
            "messages that answer the same one are branches (or side-questions where marked).", ""]
    for n in sorted(nodes.values(), key=lambda n: n.id):
        head = heading(n, key, None)
        head += f" · answers {n.parent}" if n.parent else " · the chat's first message"
        out += [head, "", n.text, ""]
    out.append("</conversation>")
    if not CFG.get("research"):  # no research repository to log in: the wrap-up is the reply itself
        out += ["", *filter(None, [continued_line(nodes)]),
                f"{author} asks you, {me}, to wrap up this chat, covering the whole tree: every branch, including any "
                f"{author} left. Say what was asked, what was decided and by whom, what is still open (cite each as "
                f"{rel}/NNNN and say who raised it), and end with one line that starts \"Next question:\". Write no files.",
                f"The tool saves your reply as message {new_id} in {rel}/, under message {under}."]
        return "\n".join(out)
    out += ["", *filter(None, [continued_line(nodes)]),
            f"{author} asks you, {me}, to wrap up this chat. Write its entry in {CFG['research']}'s log.md, "
            "in the form its AGENTS.md gives (\"Ending a session: the handoff\"), covering the whole tree: every "
            f"branch, including any {author} left. Cite where each open question arose as {rel}/NNNN, and say who "
            "raised it. Head it as AGENTS.md gives it, with no Think or Settle label. Decided lists the questions the "
            "author settled from this chat (its settle commits) and anything adopted in words; \"none\" if "
            "neither. Open records questions, not positions. If "
            f"log.md already has an entry that cites {rel}, rewrite that entry instead of adding another. Pull, "
            "write, commit with the repository's co-author line, and push. Also record anything else the chat "
            "left for the repositories by their routes (a dated leaning in leanings.md, an idea, a relay thread, "
            "a To do item), if a reply has not already."
            + settled_note(chat),
            f"Your reply is the entry as you wrote it, then one line on anything you could not do. The tool saves "
            f"it as message {new_id} in {rel}/, under message {under}."]
    return "\n".join(out)


# ---------------------------------------------------------------- context sent with every reply

def context_block(key: str) -> str:
    """Files every reply needs, plus a generated index of the workshop, read fresh for each call."""
    ai = CFG["ai"][key]
    parts = []
    for f in list(CFG.get("always_include", [])) + list(ai.get("include", [])):
        p = VAULT / f
        body = p.read_text(encoding="utf-8").strip() if p.is_file() else "(missing)"
        parts.append(f'<file path="{f}">\n{body}\n</file>')
    ws = CFG.get("workshop")
    if ws and (VAULT / ws).is_dir():
        parts.append(workshop_index(ws))
    if not parts:
        return ""
    return ("<context>\nThe tool sends these with every reply, read from the vault just now. "
            "Use them instead of reading the same files again.\n\n" + "\n\n".join(parts) + "\n</context>")


def latest_leanings(leanings_path: Path) -> list[tuple[str, str]]:
    """Return [(theme_heading, newest_bullet_text)] from leanings.md."""
    if not leanings_path.is_file():
        return []
    out: list[tuple[str, str]] = []
    cur_theme = ""
    got_bullet = False
    for line in leanings_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            cur_theme = line[3:].strip()
            got_bullet = False
        elif cur_theme and not got_bullet and line.startswith("- **"):
            txt = line[2:].strip()
            out.append((cur_theme, txt[:220] + "…" if len(txt) > 220 else txt))
            got_bullet = True
    return out


def workshop_index(rel: str) -> str:
    root = VAULT / rel
    lines = [f'<index of="{rel}">', "Open relay threads:"]
    threads = []
    relay = root / "relay"
    for d in sorted(relay.iterdir()) if relay.is_dir() else []:
        if not d.is_dir() or (d / "closed.md").exists():
            continue
        title, asked = d.name, ""
        q = d / "question.md"
        if q.is_file():
            for line in q.read_text(encoding="utf-8").splitlines():
                if line.startswith("# ") and title == d.name:
                    title = line[2:].strip()
                if line.lower().startswith("**asked to answer:**"):
                    asked = line.split(":**", 1)[1].strip().rstrip(".")
        files = ", ".join(sorted(p.name for p in d.glob("*.md")))
        threads.append(f"- relay/{d.name}: {title}" + (f" (asked: {asked})" if asked else "")
                       + f" [files: {files}]")
    lines += threads or ["- none"]
    leans = latest_leanings(root / "leanings.md")
    lines += ["", "Latest dated leanings (from leanings.md; active instincts, not permanent commitments):"]
    lines += [f"- {theme}: {item}" for theme, item in leans] or ["- none"]
    lines += ["", "Ideas (file: its first line):"]
    ideas = sorted((root / "ideas").glob("*.md")) if (root / "ideas").is_dir() else []
    for p in ideas:
        first = next((l.strip() for l in p.read_text(encoding="utf-8").splitlines() if l.strip()), "")
        lines.append(f"- ideas/{p.stem}: " + (first[:157] + "…" if len(first) > 160 else first))
    if not ideas:
        lines.append("- none")
    lines.append("</index>")
    return "\n".join(lines)


_busy = threading.Lock()


class AskError(RuntimeError):
    pass


# ---------------------------------------------------------------- what a running reply is doing, for the page

_live_lock = threading.Lock()
_live: dict = {"active": False}
_running: "Live | None" = None
_batch: dict = {"runner_active": False, "stopping": False, "index": 0, "total": 0,
                "done_seq": 0, "completed": [], "focus": None, "error": "", "chat": ""}
_queue_lock = threading.Lock()
TOOL_KEYS = ("file_path", "pattern", "query", "path", "absolutepath", "targetfile", "command", "commandline",
             "url", "searchpath", "directorypath", "description", "prompt")


def live_snapshot() -> dict:
    with _live_lock:
        return copy.deepcopy(_live)


def tool_label(inp: dict) -> str:
    low = {k.lower(): v for k, v in inp.items() if isinstance(v, str) and v.strip()}
    v = next((low[k] for k in TOOL_KEYS if k in low), next(iter(low.values()), ""))
    if "pattern" in low and v == low["pattern"] and "path" in low:
        v = f"{v}  in {low['path']}"
    v = " ".join(v.replace(str(VAULT) + "/", "").split())
    return v if len(v) <= 160 else v[:159] + "…"


class Live:
    """What a running reply is doing, read from its command's output as it arrives."""

    def __init__(self, fmt: str, track_global: bool = True, **about):
        self.fmt, self.final, self.failed = fmt, None, False
        self.track_global = track_global
        self.tools: dict[str, dict] = {}
        self.blocks: dict[tuple, dict] = {}
        self.cur: dict | None = None
        self.streamed = False
        self.proc: subprocess.Popen | None = None
        self.stopped = False
        self.started = time.time()
        self.local_steps: list[dict] = []
        self.usage: dict | None = None   # what the CLI's final event says it used, if anything
        global _running
        if self.track_global:
            with _live_lock:
                _running = self
                if _batch.get("stopping"):
                    self.stopped = True
                extra = {}
                if _batch.get("runner_active"):
                    extra = {
                        "batch_index": _batch.get("index", 1),
                        "batch_total": _batch.get("total", 1),
                        "done_seq": _batch.get("done_seq", 0),
                        "completed": list(_batch.get("completed", [])),
                        "focus": _batch.get("focus"),
                        "stopping": bool(_batch.get("stopping")),
                    }
                _live.clear()
                _live.update(active=True, started=self.started, steps=[], seq=0, **about, **extra)

    def _add(self, **step) -> dict:
        self.local_steps.append(step)
        if self.track_global:
            _live["steps"].append(step)
        return step

    def line(self, raw: str) -> None:
        with _live_lock:
            try:
                if self.fmt == "claude":
                    self._claude(json.loads(raw))
                elif self.fmt == "agy":
                    self._agy(json.loads(raw))
                else:
                    self._text(ANSI.sub("", raw), "text", "plain")
            except (ValueError, AttributeError, KeyError, TypeError):
                pass
            if self.track_global:
                _live["seq"] = _live.get("seq", 0) + 1

    def end(self) -> None:
        if self.track_global:
            with _live_lock:
                if not _batch.get("runner_active"):
                    _live["active"] = False

    def stop(self) -> None:
        self.stopped = True
        if self.track_global:
            _live["stopping"] = True
        if self.proc is not None:
            kill_group(self.proc, signal.SIGTERM)
            threading.Timer(5, kill_group, (self.proc, signal.SIGKILL)).start()

    def _text(self, text: str, kind: str, key) -> None:
        step = self.blocks.get((key, kind))
        if step is None:
            step = self.blocks[(key, kind)] = self._add(kind=kind, text="")
        step["text"] += text

    def _claude(self, e: dict) -> None:
        t, sub = e.get("type"), bool(e.get("parent_tool_use_id"))
        if t == "stream_event":
            self.streamed = True
            ev = e.get("event") or {}
            if ev.get("type") == "content_block_start":
                cb = ev.get("content_block") or {}
                self.cur = (self._add(kind=cb["type"], text=cb.get("text") or cb.get("thinking") or "", sub=sub)
                            if cb.get("type") in ("text", "thinking") else None)
            elif ev.get("type") == "content_block_delta" and self.cur is not None:
                d = ev.get("delta") or {}
                self.cur["text"] += d.get("text") or d.get("thinking") or ""
            elif ev.get("type") == "content_block_stop":
                self.cur = None
        elif t == "assistant":
            for b in (e.get("message") or {}).get("content") or []:
                if b.get("type") == "tool_use":
                    self.tools[b.get("id")] = self._add(kind="tool", name=b.get("name", "tool"),
                                                        label=tool_label(b.get("input") or {}), state="running", sub=sub)
                elif b.get("type") in ("text", "thinking") and (sub or not self.streamed):
                    text = b.get("text") or b.get("thinking") or ""
                    if text.strip():
                        self._add(kind=b["type"], text=text, sub=sub)
        elif t == "user":
            content = (e.get("message") or {}).get("content")
            for b in content if isinstance(content, list) else []:
                step = self.tools.get(b.get("tool_use_id")) if b.get("type") == "tool_result" else None
                if step:
                    step["state"] = "error" if b.get("is_error") else "done"
        elif t == "result":
            self.final, self.failed = e.get("result") or "", bool(e.get("is_error"))
            self.usage = {k: e[k] for k in ("usage", "total_cost_usd", "modelUsage") if k in e}

    def _agy(self, e: dict) -> None:
        if e.get("event") == "step_update":
            s = e["step_update"]
            i = s.get("step_index")
            for k, v in s.items():
                if k.endswith("_delta") and isinstance(v, str) and v:
                    self._text(v, "text" if k == "text_delta" else "thinking", i)
            if s.get("step_type") == "tool" or s.get("tool_name"):
                info = s.get("tool_info") or {}
                step = self.blocks.get((i, "tool"))
                if step is None:
                    step = self.blocks[(i, "tool")] = self._add(
                        kind="tool", name=s.get("tool_name") or info.get("name") or "tool",
                        label=tool_label(info.get("parameters") or {}), state="running")
                step["state"] = {"DONE": "done", "ERROR": "error"}.get(s.get("state"), "running")
                err = (info.get("error") or {}).get("message")
                if err:
                    step["detail"] = err[:300]
        elif e.get("event") == "result":
            r = e["result"]
            self.final, self.failed = r.get("response") or "", r.get("status") not in (None, "SUCCESS")
            self.usage = {k: v for k, v in {**e, **r}.items() if "usage" in k.lower() or "token" in k.lower()
                          or k.lower() in ("stats", "cost", "cost_usd")}


def kill_group(proc: subprocess.Popen, sig: int) -> None:
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        if RUN_AS:  # the page may not signal the agent's processes itself; the agent may
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(as_agent(["kill", f"-{signal.Signals(sig).name[3:]}", "--", f"-{proc.pid}"]),
                               capture_output=True, timeout=10)


def stop_reply() -> None:
    bchat = ""
    with _live_lock:
        if (_running is None or not _live.get("active")) and not _batch.get("runner_active"):
            raise AskError("No reply is running.")
        _batch["stopping"] = True
        _live["stopping"] = True
        bchat = _batch.get("chat") or _live.get("chat") or ""
        if _running is not None:
            _running.stop()
    if bchat:
        _pause_all_autorun(bchat)


def run_streaming(cmd: list[str], stdin_text: str | None, cwd: str, live: Live,
                  timeout_sec: int | None = None) -> tuple[int, str, str]:
    if RUN_AS:
        # Every AI the page starts runs as the agent user. A folder the page made for it (an empty one, for a
        # call with no tools) must let the agent in; the prompt files under runs/ are readable already.
        if not in_workspace(Path(cwd)):
            raise AskError(f"Won't start an AI in {cwd}: that folder belongs to the page.")
        if Path(cwd).resolve() != VAULT and Path(tempfile.gettempdir()) in Path(cwd).resolve().parents:
            os.chmod(cwd, 0o755)
        cmd = as_agent(cmd)
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, text=True, encoding="utf-8", errors="replace", bufsize=1,
                                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except FileNotFoundError:
        raise AskError(f"Command not found: {cmd[0]}. Is it installed and on your PATH?")
    with _live_lock:
        live.proc = proc
        if live.stopped:
            live.stop()
    out: list[str] = []
    err: list[str] = []

    def feed():
        with contextlib.suppress(BrokenPipeError, OSError):
            proc.stdin.write(stdin_text)
            proc.stdin.close()

    def read_out():
        for line in proc.stdout:
            out.append(line)
            live.line(line)

    threads = [threading.Thread(target=read_out, daemon=True),
               threading.Thread(target=lambda: err.append(proc.stderr.read()), daemon=True)]
    if stdin_text is not None:
        threads.append(threading.Thread(target=feed, daemon=True))
    for t in threads:
        t.start()
    try:
        proc.wait(timeout=timeout_sec if timeout_sec is not None else CFG["timeout_minutes"] * 60)
    except subprocess.TimeoutExpired:
        kill_group(proc, signal.SIGKILL)
        proc.wait()
        raise
    finally:
        for t in threads:
            t.join(timeout=5)
    return proc.returncode, "".join(out), "".join(err)


def ask(chat: str, ident: str, key: str, model: str = "", effort: str = "",
        wrap: bool = False, aside: bool = False, check: bool = False) -> str:
    if key not in CFG["ai"]:
        raise AskError(f"No AI called {key!r} in config.toml")
    chat_folder(chat, writable=True)
    flags = model_args(key, model, effort)
    if not _busy.acquire(blocking=False):
        raise AskError("Another reply is still running. One at a time, so two AIs never write at once.")
    try:
        if wrap and (aside or check):
            raise AskError("A wrap-up reads the whole chat; it can't be a side-question or check.")
        return _ask(chat, ident, key, flags, model, effort, wrap, aside, check)
    finally:
        _busy.release()


def _ask(chat: str, ident: str, key: str, flags: list[str], model: str, effort: str,
         wrap: bool = False, aside: bool = False, check: bool = False) -> str:
    ai = CFG["ai"][key]
    nodes = load_chat(chat)
    if ident not in nodes:
        raise AskError(f"No message {ident} in {chat}")
    if check and nodes[ident].speaker == "author":
        raise AskError("Pick an AI's reply to run a collaborative check on.")
    path = path_to(nodes, ident)
    new_id = next_id(chat)
    RUNS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_chat = chat.replace("/", "-")
    run = RUNS / f"{stamp}-{safe_chat}-{ident}-{key}" if not wrap else RUNS / f"{stamp}-{safe_chat}-wrapup-{key}"

    prompt = (wrapup_transcript(key, nodes, ident, new_id) if wrap
              else transcript(key, path, new_id, check=check, aside=aside))
    instructions = instructions_for(key)
    context = context_block(key)
    if context:
        prompt = f"{context}\n\n{prompt}"
    template = ai["command"]
    cwd = str(VAULT)
    if ai.get("instructions", "prompt") == "prompt" and instructions:
        prompt = f"<instructions>\n{instructions}\n</instructions>\n\n{prompt}"
        instructions = ""

    ifile = run.with_suffix(".instructions.md")
    ifile.write_text(instructions or "(none)", encoding="utf-8")
    pfile = run.with_suffix(".prompt.md")
    pfile.write_text(prompt, encoding="utf-8")

    uses_stdin = ai.get("stdin") == "prompt"
    arg_prompt = prompt
    if not uses_stdin and len(prompt) > LONG_PROMPT:
        arg_prompt = (f"Read the file {pfile} in full. It holds a conversation and your "
                      "instructions. Reply as it asks.")
    cmd = []
    for part in template:
        if part == MODEL_SLOT:
            cmd += flags
        else:
            cmd.append(part.replace("{prompt}", arg_prompt)
                           .replace("{prompt_file}", str(pfile))
                           .replace("{instructions_file}", str(ifile)))
    if ai.get("fake_tty"):
        cmd = ["script", "-qec", shlex.join(cmd), "/dev/null"]

    before = repo_snapshot()
    fmt = ai.get("stream", "")
    live = Live(fmt, chat=chat, parent=ident, ai=key, name=ai.get("name", key),
                wrap=wrap, check=check, aside=aside)
    try:
        code, stdout, stderr = run_streaming(cmd, prompt if uses_stdin else None, cwd, live)
    except subprocess.TimeoutExpired:
        raise AskError(f"{ai.get('name', key)} took longer than {CFG['timeout_minutes']} minutes.")
    finally:
        live.end()
    if fmt in ("claude", "agy"):
        out = (live.final or "").strip()
        if live.failed:
            code = code or 1
            stderr = f"{stderr}\n{out}".strip()
            out = ""
    else:
        out = ANSI.sub("", stdout).strip()
    act = repo_activity(before, repo_snapshot())
    run.with_suffix(".log").write_text(
        f"$ {shlex.join(cmd)[:2000]}\n\nexit {code}\n\n--- stdout\n{stdout}\n\n"
        f"--- stderr\n{stderr}\n", encoding="utf-8")
    if live.stopped and (code != 0 or not out):
        did = describe_activity(act)
        raise AskError(f"Stopped {ai.get('name', key)} after {round(time.time() - live.started)} s. "
                       f"Nothing was saved as a reply. Log: {shown_path(run.with_suffix('.log'))}"
                       + (f"\nBefore it stopped, it did this:\n{did}" if did else ""))
    if code != 0 or not out:
        tail = ANSI.sub("", stderr).strip()[-800:] or "(no error output)"
        did = describe_activity(act)
        raise AskError(f"{ai.get('name', key)} returned "
                       f"{'nothing' if not out else f'exit code {code}'}. "
                       f"Log: {shown_path(run.with_suffix('.log'))}\n"
                       + (f"Before failing, it did this:\n{did}\n" if did else "") + tail)
    extra: dict[str, str] = {}
    if wrap:
        extra["wrap-up"] = "true"
    if check:
        extra["check"] = "true"
    if model:
        extra["model"] = model
    if effort:
        extra["effort"] = effort
    new = write_node(chat, ident, key, out, extra, aside=aside)
    save_activity(chat, new, act)
    steps = copy.deepcopy(live.local_steps)
    save_steps(chat, new, steps, time.time() - live.started)
    _advance_queue_on_reply(chat, ident, new)
    write_preamble()
    return new


# ---------------------------------------------------------------- per-chat follow-up queue & server-side runner

def queue_file(chat: str) -> Path:
    return chat_folder(chat, writable=False) / "_queue.json"


def _read_queue_unlocked(chat: str) -> list[dict]:
    if not chat or is_archived(chat) or not (CHATS / chat).is_dir():
        return []
    f = queue_file(chat)
    if not f.is_file():
        return []
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []
    except ValueError:
        return []


def _write_queue_unlocked(chat: str, items: list[dict]) -> None:
    if not chat or is_archived(chat) or not (CHATS / chat).is_dir():
        return
    f = queue_file(chat)
    if items:
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(f)
    else:
        f.unlink(missing_ok=True)


def load_queue(chat: str) -> list[dict]:
    with _queue_lock:
        return _read_queue_unlocked(chat)


def _clean_queue_deleted(chat: str, gone: list[str]) -> None:
    gone_set = set(gone)
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        if not items:
            return
        kept: list[dict] = []
        for it in items:
            if it.get("parent") in gone_set or it.get("wait_for") in gone_set:
                continue
            if it.get("wait_for_aside") in gone_set:
                it["wait_for_aside"] = ""
            kept.append(it)
        _write_queue_unlocked(chat, kept)


def _advance_queue_on_reply(chat: str, asked_id: str, reply_id: str) -> list[dict]:
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        if not items:
            return []
        changed = False
        for it in items:
            if it.get("wait_for") == asked_id:
                it["parent"] = reply_id
                it["wait_for"] = ""
                changed = True
            if it.get("wait_for_aside") == asked_id:
                it["wait_for_aside"] = ""
                changed = True
        if changed:
            _write_queue_unlocked(chat, items)
        return items


def _pop_next_autorun(chat: str) -> dict | None:
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        for i, it in enumerate(items):
            if not it.get("wait_for") and not it.get("wait_for_aside") and not it.get("pause", True):
                picked = items.pop(i)
                _write_queue_unlocked(chat, items)
                return picked
        return None


def _link_queue_after_author(chat: str, qid: str, author_id: str, will_ask: bool) -> None:
    if not qid:
        return
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        kept: list[dict] = []
        for it in items:
            if it.get("qid") == qid:
                continue
            if it.get("wait_for") == qid:
                if will_ask:
                    it["wait_for"] = author_id
                else:
                    it["parent"] = author_id
                    it["wait_for"] = ""
            kept.append(it)
        _write_queue_unlocked(chat, kept)


def _pause_all_autorun(chat: str) -> None:
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        changed = False
        for it in items:
            if not it.get("pause", True):
                it["pause"] = True
                changed = True
        if changed:
            _write_queue_unlocked(chat, items)


def drop_queue_item(chat: str, qid: str) -> list[dict]:
    chat_folder(chat, writable=True)
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        target = next((it for it in items if it.get("qid") == qid), None)
        if not target:
            return items
        rest = [it for it in items if it.get("qid") != qid]
        for it in rest:
            if it.get("wait_for") == qid:
                it["parent"] = target.get("parent", "")
                it["wait_for"] = target.get("wait_for", "")
        _write_queue_unlocked(chat, rest)
        return rest


def update_queue_item(chat: str, qid: str, text: str | None = None,
                      pause: bool | None = None, aside: bool | None = None,
                      ai: str | None = None) -> list[dict]:
    chat_folder(chat, writable=True)
    with _queue_lock:
        items = _read_queue_unlocked(chat)
        for it in items:
            if it.get("qid") == qid:
                if text is not None:
                    t = text.strip()
                    if not t:
                        raise AskError("A queued message can't be empty. Drop it instead.")
                    it["text"] = t
                if pause is not None:
                    it["pause"] = bool(pause)
                if aside is not None:
                    it["aside"] = bool(aside)
                if ai is not None:
                    if ai and ai not in CFG["ai"]:
                        raise AskError(f"No AI called {ai!r} in config.toml")
                    it["ai"] = ai
                break
        _write_queue_unlocked(chat, items)
        return items


def _run_batch_worker(primary_chat: str, tasks: list[tuple], initial_focus: str | None) -> None:
    focus = initial_focus
    idx = 0
    try:
        while idx < len(tasks):
            with _live_lock:
                if _batch.get("stopping"):
                    break
                _batch["index"] = idx + 1
                _batch["total"] = len(tasks)
            t_chat, t_id, t_key, t_flags, t_model, t_effort, t_wrap, t_aside, t_check = tasks[idx]
            idx += 1
            reply_id = _ask(t_chat, t_id, t_key, t_flags, t_model, t_effort,
                            wrap=t_wrap, aside=t_aside, check=t_check)
            if t_chat == primary_chat and not t_aside and focus in (None, t_id):
                focus = reply_id
            with _live_lock:
                _batch["completed"].append({"chat": t_chat, "asked": t_id, "reply": reply_id, "aside": t_aside})
                _batch["done_seq"] = _batch.get("done_seq", 0) + 1
                _batch["focus"] = focus
                _live["done_seq"] = _batch["done_seq"]
                _live["completed"] = list(_batch["completed"])
                _live["focus"] = focus
            # Materialize and run any unpaused sequential follow-up that just became ready
            while True:
                with _live_lock:
                    if _batch.get("stopping"):
                        break
                nxt = _pop_next_autorun(t_chat)
                if not nxt:
                    break
                q_ai = nxt.get("ai") or ""
                q_model = nxt.get("model") or ""
                q_effort = nxt.get("effort") or ""
                q_flags = model_args(q_ai, q_model, q_effort) if q_ai else []
                q_aside = bool(nxt.get("aside"))
                author_id = write_node(t_chat, nxt["parent"] or None, "author", nxt["text"], aside=q_aside)
                _link_queue_after_author(t_chat, nxt.get("qid", ""), author_id, will_ask=bool(q_ai))
                if t_chat == primary_chat and not q_aside:
                    focus = author_id
                if q_ai:
                    tasks.insert(idx, (t_chat, author_id, q_ai, q_flags, q_model, q_effort, False, q_aside, False))
                    with _live_lock:
                        _batch["total"] = len(tasks)
                    break
    except AskError as e:
        _pause_all_autorun(primary_chat)
        with _live_lock:
            _batch["error"] = str(e)
            _live["error"] = str(e)
    except Exception as e:
        _pause_all_autorun(primary_chat)
        with _live_lock:
            _batch["error"] = f"Unexpected error: {e}"
            _live["error"] = _batch["error"]
    finally:
        if primary_chat and (CHATS / primary_chat).is_dir():
            with contextlib.suppress(Exception):
                write_views(primary_chat, focus)
        with _live_lock:
            _batch["runner_active"] = False
            _live["active"] = False
            _live["focus"] = focus
            _live["done_seq"] = _batch.get("done_seq", 0)
            _live["completed"] = list(_batch.get("completed", []))
            if _batch.get("error"):
                _live["error"] = _batch["error"]
            _batch["total"] = 0
            _batch["index"] = 0
        _busy.release()


def run_plan(body: dict) -> dict:
    """Save one or more split/approved prompt parts and start the server-side reply runner."""
    raw_parts = body.get("parts")
    if not isinstance(raw_parts, list) or not raw_parts:
        raise AskError("Nothing to send.")
    default_ai = (body.get("ai") or "").strip()
    default_model = (body.get("model") or "").strip()
    default_effort = (body.get("effort") or "").strip()
    nc = body.get("new_chat")
    consume_qid = (body.get("consume_qid") or "").strip()

    cleaned_parts: list[dict] = []
    validated_flags: dict[tuple[str, str, str], list[str]] = {}
    for rp in raw_parts:
        if not isinstance(rp, dict):
            continue
        dest = (rp.get("dest") or "main").strip().lower()
        if dest == "drop":
            continue
        if dest not in ("main", "aside", "branch", "next", "new-chat", "park"):
            raise AskError(f"Unknown part destination {dest!r}.")
        txt = (rp.get("text") or "").strip()
        if not txt:
            raise AskError("Every part must have text (or be dropped).")
        p_ai = (rp.get("ai") if rp.get("ai") is not None else default_ai).strip()
        p_model = (rp.get("model") if rp.get("model") is not None else (default_model if p_ai == default_ai else "")).strip()
        p_effort = (rp.get("effort") if rp.get("effort") is not None else (default_effort if p_ai == default_ai else "")).strip()
        want_ask = bool(rp.get("ask", dest != "new-chat")) and bool(p_ai)
        if p_ai:
            if p_ai not in CFG["ai"]:
                raise AskError(f"No AI called {p_ai!r} in config.toml")
            if (p_ai, p_model, p_effort) not in validated_flags:
                validated_flags[(p_ai, p_model, p_effort)] = model_args(p_ai, p_model, p_effort)
        cleaned_parts.append({
            "dest": dest,
            "text": txt,
            "label": (rp.get("label") or "").strip(),
            "aside": bool(rp.get("aside")) or dest == "aside",
            "pause": bool(rp.get("pause", True)),
            "ai": p_ai,
            "model": p_model,
            "effort": p_effort,
            "ask": want_ask,
        })

    if not cleaned_parts:
        raise AskError("All parts were dropped; nothing to send.")

    if not _busy.acquire(blocking=False):
        raise AskError("Another reply is still running. One at a time, so two AIs never write at once.")

    handed_off = False
    try:
        created_ids: list[str] = []
        branch_ids: list[str] = []
        aside_ids: list[str] = []
        new_chats: list[dict] = []
        tasks: list[tuple] = []
        new_queue_items: list[dict] = []

        main_idx = next((i for i, p in enumerate(cleaned_parts) if p["dest"] == "main"), -1)
        if nc:
            if main_idx < 0:
                main_idx = next((i for i, p in enumerate(cleaned_parts) if p["dest"] != "new-chat"), 0)
                cleaned_parts[main_idx]["dest"] = "main"
            mp = cleaned_parts[main_idx]
            explicit_title = (nc.get("title") or mp["label"] or "").strip()
            auto_ai = (mp["ai"] or default_ai) if not explicit_title else None
            chat, main_id = new_chat(explicit_title, mp["text"], nc.get("from_ref") or "",
                                     auto_title_ai=auto_ai)
            base_parent: str | None = main_id
            main_is_aside = False
            created_ids.append(main_id)
            if mp["ask"] and mp["ai"]:
                fl = validated_flags[(mp["ai"], mp["model"], mp["effort"])]
                tasks.append((chat, main_id, mp["ai"], fl, mp["model"], mp["effort"], False, False, False))
        else:
            chat = (body.get("chat") or "").strip()
            chat_folder(chat, writable=True)
            base_parent = (body.get("parent") or "").strip() or None
            if base_parent:
                nodes_now = load_chat(chat)
                if base_parent not in nodes_now:
                    raise AskError(f"No message {base_parent} in {chat}.")
            main_id = None
            main_is_aside = False
            if main_idx >= 0:
                mp = cleaned_parts[main_idx]
                main_is_aside = bool(mp["aside"])
                main_id = write_node(chat, base_parent, "author", mp["text"], aside=main_is_aside)
                created_ids.append(main_id)
                if mp["ask"] and mp["ai"]:
                    fl = validated_flags[(mp["ai"], mp["model"], mp["effort"])]
                    tasks.append((chat, main_id, mp["ai"], fl, mp["model"], mp["effort"], False, main_is_aside, False))

        # Chain tail tracks what sequential "next" items in this chat should wait on
        main_will_ask = bool(main_idx >= 0 and cleaned_parts[main_idx]["ask"] and cleaned_parts[main_idx]["ai"])
        if main_id and not main_is_aside:
            chain_tail = ("wait", main_id) if main_will_ask else ("ready", main_id)
        else:
            chain_tail = ("ready", base_parent or "")

        aside_tasks: list[tuple] = []
        branch_tasks: list[tuple] = []
        newchat_tasks: list[tuple] = []

        for i, p in enumerate(cleaned_parts):
            if i == main_idx:
                continue
            d = p["dest"]
            if d in ("main", "branch"):
                b_parent = None if nc else base_parent
                bid = write_node(chat, b_parent, "author", p["text"])
                created_ids.append(bid)
                branch_ids.append(bid)
                if p["ask"] and p["ai"]:
                    fl = validated_flags[(p["ai"], p["model"], p["effort"])]
                    branch_tasks.append((chat, bid, p["ai"], fl, p["model"], p["effort"], False, False, False))
            elif d == "aside":
                a_parent = main_id if (main_id and not main_is_aside) else base_parent
                aid = write_node(chat, a_parent, "author", p["text"], aside=True)
                created_ids.append(aid)
                aside_ids.append(aid)
                if p["ask"] and p["ai"]:
                    fl = validated_flags[(p["ai"], p["model"], p["effort"])]
                    aside_tasks.append((chat, aid, p["ai"], fl, p["model"], p["effort"], False, True, False))
            elif d == "new-chat":
                spin_anchor = main_id or base_parent
                spin_ref = f"chats/{chat}/{spin_anchor}" if (chat and spin_anchor) else ""
                explicit_nc_title = p["label"].strip()
                nc_auto_ai = (p["ai"] or default_ai) if not explicit_nc_title else None
                nchat, nid = new_chat(explicit_nc_title, p["text"], spin_ref, auto_title_ai=nc_auto_ai)
                nc_shown_title = explicit_nc_title or fallback_title(p["text"])
                new_chats.append({"chat": nchat, "id": nid, "title": nc_shown_title, "asked": bool(p["ask"] and p["ai"])})
                if p["ask"] and p["ai"]:
                    fl = validated_flags[(p["ai"], p["model"], p["effort"])]
                    newchat_tasks.append((nchat, nid, p["ai"], fl, p["model"], p["effort"], False, False, False))
            elif d == "next":
                qid = f"q{secrets.token_hex(4)}"
                q_parent = chain_tail[1] if chain_tail[0] == "ready" else ""
                q_wait = chain_tail[1] if chain_tail[0] != "ready" else ""
                new_queue_items.append({
                    "qid": qid,
                    "parent": q_parent,
                    "wait_for": q_wait,
                    "wait_for_aside": "",
                    "text": p["text"],
                    "label": p["label"],
                    "aside": False,
                    "pause": bool(p["pause"]),
                    "ai": p["ai"],
                    "model": p["model"],
                    "effort": p["effort"],
                    "created": dt.datetime.now().isoformat(timespec="seconds"),
                })
                chain_tail = ("wait", qid)
            elif d == "park":
                qid = f"q{secrets.token_hex(4)}"
                wait_aside = aside_ids[0] if (aside_ids and aside_tasks) else ""
                new_queue_items.append({
                    "qid": qid,
                    "parent": base_parent or "",
                    "wait_for": "",
                    "wait_for_aside": wait_aside,
                    "text": p["text"],
                    "label": p["label"] or "Parked draft",
                    "aside": False,
                    "pause": True,
                    "ai": p["ai"],
                    "model": p["model"],
                    "effort": p["effort"],
                    "created": dt.datetime.now().isoformat(timespec="seconds"),
                })

        tasks.extend(branch_tasks)
        tasks.extend(aside_tasks)
        tasks.extend(newchat_tasks)

        # Update persistent queue in chat (handling consume_qid cleanly even when sub-splitting a queued item)
        if chat and (consume_qid or new_queue_items):
            with _queue_lock:
                existing_q = _read_queue_unlocked(chat)
                if consume_qid:
                    idx_q = next((k for k, it in enumerate(existing_q) if it.get("qid") == consume_qid), -1)
                    if new_queue_items:
                        tail_qid = new_queue_items[-1]["qid"]
                        for it in existing_q:
                            if it.get("wait_for") == consume_qid:
                                it["wait_for"] = tail_qid
                        if idx_q >= 0:
                            existing_q[idx_q:idx_q + 1] = new_queue_items
                        else:
                            existing_q = new_queue_items + existing_q
                    else:
                        first_node = main_id or (branch_ids[0] if branch_ids else "")
                        first_asks = bool(main_will_ask or branch_tasks)
                        rest_q = []
                        for it in existing_q:
                            if it.get("qid") == consume_qid:
                                continue
                            if it.get("wait_for") == consume_qid:
                                if first_node and first_asks:
                                    it["wait_for"] = first_node
                                elif first_node:
                                    it["parent"] = first_node
                                    it["wait_for"] = ""
                            rest_q.append(it)
                        existing_q = rest_q
                else:
                    existing_q.extend(new_queue_items)
                _write_queue_unlocked(chat, existing_q)

        # If no immediate tasks were created yet an unpaused queue item is already ready, pop it now
        if not tasks and chat:
            nxt = _pop_next_autorun(chat)
            if nxt:
                q_ai = nxt.get("ai") or default_ai
                q_model = nxt.get("model") or ""
                q_effort = nxt.get("effort") or ""
                q_flags = model_args(q_ai, q_model, q_effort) if q_ai else []
                q_aside = bool(nxt.get("aside"))
                author_id = write_node(chat, nxt["parent"] or None, "author", nxt["text"], aside=q_aside)
                created_ids.append(author_id)
                _link_queue_after_author(chat, nxt.get("qid", ""), author_id, will_ask=bool(q_ai))
                if not q_aside and not main_id:
                    main_id = author_id
                if q_ai:
                    tasks.append((chat, author_id, q_ai, q_flags, q_model, q_effort, False, q_aside, False))

        focus = (main_id if (main_id and not main_is_aside)
                 else (branch_ids[0] if branch_ids else base_parent))
        if chat:
            write_views(chat, focus)
        queue_now = load_queue(chat) if chat else []

        if not tasks:
            return {
                "chat": chat,
                "focus": focus,
                "created": created_ids,
                "aside_parent": (main_id if (main_id and not main_is_aside) else base_parent) if aside_ids else None,
                "new_chats": new_chats,
                "queued": len(queue_now),
                "started": 0,
                **title_state(),
            }

        t0_chat, t0_id, t0_key, _, _, _, t0_wrap, t0_aside, t0_check = tasks[0]
        with _live_lock:
            _batch.update(
                runner_active=True, stopping=False, index=1, total=len(tasks),
                done_seq=0, completed=[], focus=focus, error="", chat=chat,
            )
            _live.clear()
            _live.update(
                active=True, started=time.time(), steps=[], seq=0,
                chat=t0_chat, parent=t0_id, ai=t0_key, name=CFG["ai"][t0_key].get("name", t0_key),
                wrap=t0_wrap, check=t0_check, aside=t0_aside,
                batch_index=1, batch_total=len(tasks), done_seq=0, completed=[], focus=focus,
            )
        handed_off = True
        threading.Thread(target=_run_batch_worker, args=(chat, tasks, focus), daemon=True).start()
        return {
            "chat": chat,
            "focus": focus,
            "created": created_ids,
            "aside_parent": (main_id if (main_id and not main_is_aside) else base_parent) if aside_ids else None,
            "new_chats": new_chats,
            "queued": len(queue_now),
            "started": len(tasks),
            **title_state(),
        }
    finally:
        if not handed_off:
            _busy.release()


# ---------------------------------------------------------------- composer draft companion (opt-in, read-only)

def check_draft(chat: str | None, parent: str | None, text: str, key: str = "",
                model: str = "", effort: str = "", force_split: bool = False) -> dict:
    """Ask a read-only AI call whether a draft fits the current chat, what already exists in the
    vault/archive, whether a shaky premise wants a prerequisite aside, and how to split multi-topic drafts."""
    text = text.strip()
    if not text:
        raise AskError("Write a draft in the message box first.")
    key = key if key in CFG["ai"] else next(iter(CFG["ai"]), "")
    if not key:
        raise AskError("No AI is configured in config.toml.")
    ai = CFG["ai"][key]
    flags = model_args(key, model, effort)

    chat_context = "New chat (no existing conversation yet)."
    has_parent = False
    if chat and not is_archived(chat) and (CHATS / chat).is_dir():
        nodes = load_chat(chat)
        roots = [n for n in nodes.values() if n.parent is None]
        title = roots[0].meta.get("title", chat) if roots else chat
        mline = continued_line(nodes)
        parent_snip = ""
        if parent and parent in nodes:
            has_parent = True
            pn = nodes[parent]
            parent_snip = f"\nReplying under {pn.id} ({speaker_name(pn.speaker)}):\n{pn.text[:3000]}"
        chat_context = f"Chat: {title} ({chat})" + (f"\n{mline}" if mline else "") + parent_snip

    # Gather local matches with richer excerpts so premise checks can spot misread decisions or spec rules
    hits = search_vault(text[:300], limit=8)
    hit_lines: list[str] = []
    q0 = text.split()[0].lower() if text.split() else ""
    for h in hits[:6]:
        snip = h["snippet"]
        if h.get("path") and (VAULT / h["path"]).is_file():
            raw = (VAULT / h["path"]).read_text(encoding="utf-8")
            idx = raw.lower().find(q0) if q0 else 0
            start = max(0, idx - 160) if idx >= 0 else 0
            snip = " ".join(raw[start:start + 520].split())
        hit_lines.append(f"- {h['ref']} ({h['title']}): {snip}")
    if not hit_lines:
        hit_lines = ["- none matched by keyword"]

    ws = CFG.get("workshop", "")
    reg_file = VAULT / ws / "instructions" / "register.md"
    reg_text = reg_file.read_text(encoding="utf-8")[:1800] if reg_file.is_file() else ""
    leans = latest_leanings(VAULT / ws / "leanings.md")
    lean_lines = [f"- {t}: {b}" for t, b in leans]
    split_mode_tag = f"<force-split>{'yes' if force_split else 'no'}</force-split>\n\n"
    branch_hint = ('"branch" (parallel sibling branch under the same parent message, when replying to distinct points of a multi-point answer), '
                   if has_parent else "")

    prompt = (
        "<draft-check>\n"
        f"{CFG['author']} is drafting a prompt in the branch tool and asked to check"
        + (" and split" if force_split else "") + " it before sending.\n\n"
        + split_mode_tag
        + f"<current-chat>\n{chat_context}\n</current-chat>\n\n"
        + f"<related-in-vault>\n" + "\n".join(hit_lines) + "\n</related-in-vault>\n\n"
        + f"<dated-leanings>\n" + ("\n".join(lean_lines) or "(none)") + "\n</dated-leanings>\n\n"
        + f"<register-guide>\n{reg_text}\n</register-guide>\n\n"
        + f"<draft>\n{text}\n</draft>\n\n"
        "Return ONLY a single JSON object (no Markdown fences, no prose outside JSON) with these keys:\n"
        '  "fit": "here" (belongs in the main branch), "aside" (brief side-question/clarification best tucked as an aside), '
        'or "new-chat" (a distinct topic better spun off as its own chat),\n'
        '  "fit_note": one concise sentence explaining why,\n'
        '  "existing": array of up to 4 objects {"ref": "<label, file path or chat/archive path>", "why": "<short reminder>"} '
        "pointing to relevant existing decisions, spec sections, leanings or archived/past chats,\n"
        '  "polish": optional revised wording of the whole draft ONLY when keeping it as a single message and accidental '
        "software jargon or rough phrasing wants a nudge (keep the author's thought and voice; leave \"\" otherwise),\n"
        '  "polish_note": one short sentence explaining the phrasing nudge, or "",\n'
        '  "prereq": null, OR {"kind": "aside"|"ask-repo", "question": "<short clarifying question>", "why": "<1 sentence>"} '
        "ONLY when the draft appears to rest on a misreading of the spec/decisions in <related-in-vault> or a standard logical "
        "misunderstanding where asking a quick clarification first prevents a wasted main turn,\n"
        '  "parts": [] when the draft belongs together as a single prompt (unless <force-split>yes</force-split> and at least 2 '
        "clauses exist), OR an array of 2..6 objects when splitting genuinely helps:\n"
        "    - Keep two thoughts TOGETHER in one part whenever they may share a hidden philosophical/logical connection.\n"
        "    - Bundle multiple quick confirmations, notation checks or housekeeping notes into ONE \"aside\" part.\n"
        "    - Lightly polish grammar, missing context nouns and software metaphors while preserving the exact same thought.\n"
        "    Each part object has:\n"
        f'      "dest": "main" (primary prompt here), "aside" (quick side-question), {branch_hint}'
        '"next" (ask in the same thread after the previous answer arrives), or "new-chat" (unrelated topic),\n'
        '      "label": "<short 2-5 word topic label>",\n'
        '      "text": "<self-contained prompt text for this part>",\n'
        '      "why": "<concise reason for this destination or grouping>",\n'
        '      "pause": true (default true for "next" so the author can review/edit after reading the answer; false only if independent).\n'
        "</draft-check>"
    )

    template = ai.get("fresh_command") or ai["command"]
    uses_stdin = ai.get("stdin") == "prompt"
    RUNS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    pfile = RUNS / f"{stamp}-check-draft-{key}.prompt.md"
    ifile = RUNS / f"{stamp}-check-draft-{key}.instructions.md"
    pfile.write_text(prompt, encoding="utf-8")
    ifile.write_text("(draft check)", encoding="utf-8")
    cmd = []
    for part in template:
        if part == MODEL_SLOT:
            cmd += flags
        else:
            cmd.append(part.replace("{prompt}", prompt)
                           .replace("{prompt_file}", str(pfile))
                           .replace("{instructions_file}", str(ifile)))

    temp_cwd = tempfile.mkdtemp(prefix="draft-check-")
    live = Live(ai.get("stream", ""), track_global=False)
    try:
        code, stdout, stderr = run_streaming(cmd, prompt if uses_stdin else None, temp_cwd, live)
    finally:
        shutil.rmtree(temp_cwd, ignore_errors=True)
    raw_out = (live.final if ai.get("stream", "") in ("claude", "agy") else ANSI.sub("", stdout)) or ""
    raw_out = raw_out.strip()
    if code != 0 or not raw_out:
        tail = ANSI.sub("", stderr).strip()[-400:] or "(no output)"
        raise AskError(f"Draft check failed: {tail}")

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out, flags=re.S).strip()
    m = re.search(r"\{[\s\S]*\}", cleaned)
    if m:
        with contextlib.suppress(ValueError):
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                raw_pre = parsed.get("prereq")
                prereq = None
                if isinstance(raw_pre, dict) and str(raw_pre.get("question") or "").strip():
                    pk = str(raw_pre.get("kind") or "aside").lower()
                    prereq = {
                        "kind": pk if pk in ("aside", "ask-repo") else "aside",
                        "question": str(raw_pre["question"]).strip(),
                        "why": str(raw_pre.get("why") or "").strip(),
                    }
                allowed_dests = {"main", "aside", "next", "new-chat"} | ({"branch"} if has_parent else set())
                parts_out: list[dict] = []
                for pt in (parsed.get("parts") or []):
                    if not isinstance(pt, dict) or not str(pt.get("text") or "").strip():
                        continue
                    d = str(pt.get("dest") or "main").lower()
                    if d == "branch" and not has_parent:
                        d = "next"
                    if d not in allowed_dests:
                        d = "main"
                    parts_out.append({
                        "dest": d,
                        "label": str(pt.get("label") or "").strip()[:60],
                        "text": str(pt["text"]).strip(),
                        "why": str(pt.get("why") or "").strip()[:180],
                        "pause": bool(pt.get("pause", True)),
                    })
                return {
                    "fit": parsed.get("fit") if parsed.get("fit") in ("here", "aside", "new-chat") else "here",
                    "fit_note": str(parsed.get("fit_note") or ""),
                    "existing": [x for x in (parsed.get("existing") or []) if isinstance(x, dict) and x.get("ref")][:5],
                    "polish": str(parsed.get("polish") or ""),
                    "polish_note": str(parsed.get("polish_note") or ""),
                    "prereq": prereq,
                    "parts": parts_out[:8],
                }
    return {"fit": "here", "fit_note": raw_out[:300], "existing": [], "polish": "", "polish_note": "", "prereq": None, "parts": []}


# ---------------------------------------------------------------- the editor: every prompt passes it on the way out

EDITOR_USAGE = TOOL_DIR / "editor-usage.jsonl"   # one line per editor pass, on this machine only (gitignored)
_usage_lock = threading.Lock()


def editor_settings() -> dict:
    """[editor] in config.toml: which AI reads each prompt before it is sent, with which model and effort."""
    ed = dict(CFG.get("editor", {}))
    key = ed.get("ai") or ("claude" if "claude" in CFG["ai"] else next(iter(CFG["ai"]), ""))
    return {"enabled": bool(ed.get("enabled", True)) and key in CFG["ai"],
            "ai": key, "name": speaker_name(key) if key else "",
            "model": str(ed.get("model", "")), "effort": str(ed.get("effort", "")),
            "skip_under_words": int(ed.get("skip_under_words", 8))}


def usage_numbers(raw: dict | None) -> dict:
    """Tokens and cost from a CLI's final event. Claude reports usage and total_cost_usd (at list price);
    other CLIs' field names differ, so look for the usual ones anywhere in what was kept."""
    out = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "cost_usd": None, "model": "", "reported": False}
    if not raw:
        return out
    u = raw.get("usage") if isinstance(raw.get("usage"), dict) else None
    if u and "input_tokens" in u:
        out.update(input=int(u.get("input_tokens") or 0), output=int(u.get("output_tokens") or 0),
                   cache_read=int(u.get("cache_read_input_tokens") or 0),
                   cache_write=int(u.get("cache_creation_input_tokens") or 0), reported=True)
    else:
        names = {"input": ("prompttokencount", "prompt_token_count", "input_tokens", "inputtokens", "prompt_tokens"),
                 "output": ("candidatestokencount", "candidates_token_count", "output_tokens", "outputtokens",
                            "completion_tokens"),
                 "cache_read": ("cachedcontenttokencount", "cached_content_token_count", "cache_read_input_tokens")}

        def walk(v):
            if isinstance(v, dict):
                for k, x in v.items():
                    for slot, keys in names.items():
                        if k.lower() in keys and isinstance(x, (int, float)) and not out[slot]:
                            out[slot] = int(x)
                            out["reported"] = True
                    walk(x)
            elif isinstance(v, list):
                for x in v:
                    walk(x)
        walk(raw)
    cost = raw.get("total_cost_usd", raw.get("cost_usd", raw.get("cost")))
    if isinstance(cost, (int, float)):
        out["cost_usd"] = float(cost)
        out["reported"] = True
    models = raw.get("modelUsage")
    if isinstance(models, dict) and models:
        out["model"] = ", ".join(models)
    return out


def record_editor_usage(entry: dict) -> None:
    with _usage_lock, EDITOR_USAGE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def editor_usage(recent: int = 0) -> dict:
    """Running totals of the editor's passes: all of them and today's, plus the latest few."""
    rows: list[dict] = []
    if EDITOR_USAGE.is_file():
        for line in EDITOR_USAGE.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                rows.append(json.loads(line))
    today = dt.date.today().isoformat()

    def tally(rs: list[dict]) -> dict:
        calls = [r for r in rs if r.get("kind") == "call"]
        return {"total": len(rs), "calls": len(calls),
                "skipped": sum(1 for r in rs if r.get("kind") == "skip"),
                "no_change": sum(1 for r in calls if r.get("verdict") == "pass"),
                "input": sum(r.get("input", 0) + r.get("cache_read", 0) + r.get("cache_write", 0) for r in rs),
                "output": sum(r.get("output", 0) for r in rs),
                "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rs), 6),
                "unreported": sum(1 for r in calls if not r.get("reported"))}
    out = {"all": tally(rows), "today": tally([r for r in rows if str(r.get("at", "")).startswith(today)])}
    if recent:
        out["recent"] = rows[-recent:][::-1]
    return out


EDITOR_DESTS = {"main", "next", "aside", "branch", "new-chat"}


def editor_review(chat: str | None, parent: str | None, text: str, new_chat: dict | None = None,
                  run_id: str = "") -> dict:
    """The editor reads a prompt on its way out and says one of: pass (send it as it is), edit (a suggested
    rewording, shown as a diff), split (parts in the order to ask them) or answer (a shallow question the
    repositories answer, answered here so no branch is spent on it). Read-only; it writes nothing but a
    line of usage. Short prompts skip the call entirely."""
    run_id = run_id if re.fullmatch(r"[\w-]{1,40}", run_id or "") else ""
    text = text.strip()
    if not text:
        raise AskError("Write a prompt first.")
    st = editor_settings()
    if not st["enabled"]:
        return {"verdict": "pass", "why": "The editor is off in config.toml.", "skipped": True}
    started = time.time()
    words = len(text.split())
    if words < st["skip_under_words"] and "?" not in text:
        entry = {"at": dt.datetime.now().isoformat(timespec="seconds"), "kind": "skip", "ai": st["ai"],
                 "verdict": "pass", "chat": chat or "", "words": words}
        record_editor_usage(entry)
        return {"verdict": "pass", "why": f"Under {st['skip_under_words']} words with no question: sent as written.",
                "skipped": True, "usage": entry, "totals": editor_usage()}

    key = st["ai"]
    ai = CFG["ai"][key]
    flags = model_args(key, st["model"], st["effort"])

    where = "A new chat."
    has_parent = False
    if new_chat:
        where = "A new chat."
    elif chat and not is_archived(chat) and (CHATS / chat).is_dir():
        nodes = load_chat(chat)
        roots = [n for n in nodes.values() if n.parent is None]
        title = roots[0].meta.get("title", chat) if roots else chat
        where = f"Chat: {title}\n{continued_line(nodes)}".strip()
        if parent and parent in nodes:
            has_parent = True
            pn = nodes[parent]
            body = pn.text if len(pn.text) <= 2500 else pn.text[:2500] + " …"
            where += f"\nReplying under {pn.id}, by {speaker_name(pn.speaker)}:\n{body}"

    excerpts = [x if len(x) <= 1300 else x[:1300] + " …</match>" for x in ask_repo_excerpts(text)[:4]]
    ws = CFG.get("workshop", "")
    reg_file = VAULT / ws / "instructions" / "register.md"
    register = reg_file.read_text(encoding="utf-8")[:1200] if reg_file.is_file() else ""
    dests = '"main", "next", "aside"' + (', "branch"' if has_parent else "") + ', "new-chat"'

    prompt = (
        "<editor>\n"
        f"You are the editor in {CFG['author']}'s research tool. {CFG['author']} is about to send the prompt below "
        "to an AI in a branching research conversation. Read it once and decide, in this order of preference:\n"
        '- "pass": the prompt is clear and asks one thing (or things that belong together). Most prompts pass. '
        'Then reply with exactly {"verdict":"pass"} and nothing else.\n'
        '- "edit": a small change would make it clearly better: an unclear referent, a missing word, a typo that '
        "changes the meaning, or software phrasing where the register guide prefers the idiom of logic and "
        f"philosophy. Keep {CFG['author']}'s thought, voice and LaTeX; never add a claim, question or argument. "
        "Give the whole revised prompt.\n"
        '- "split": it asks for two or more separable things and the answer to one should come first. Give the '
        "parts in the order to ask them, each self-contained, with the first as part 1.\n"
        '- "answer": it is a shallow question (what a label, decision or section says; where something was decided; '
        "a definition) and the excerpts below answer it fully. Answer in at most 120 words, citing labels, "
        "decision ids or file paths as they appear. A question that needs an argument, a proof, a judgement or a new "
        "idea is deep: never answer it, pass it.\n\n"
        f"<where>\n{where}\n</where>\n\n"
        + f"<register-guide>\n{register}\n</register-guide>\n\n"
        + "<repository-excerpts>\n" + ("\n\n".join(excerpts) or "(no matches)") + "\n</repository-excerpts>\n\n"
        + f"<prompt>\n{text}\n</prompt>\n\n"
        "Reply with ONE JSON object and nothing else:\n"
        '{"verdict": "pass"|"edit"|"split"|"answer", "why": "<one short sentence>",\n'
        ' "edited": "<edit only: the whole revised prompt>",\n'
        f' "parts": [<split only: {{"label": "<2-5 words>", "text": "<the part>", "dest": {dests}, "why": "<short>"}}>],\n'
        ' "order_note": "<split only: why this order, e.g. part 2 depends on part 1>",\n'
        ' "answer": "<answer only>"}\n'
        "</editor>"
    )

    parsed, entry, kind, stderr = _editor_call(prompt, st, chat or "", words, run_id, started)

    result: dict = {"verdict": "pass", "why": ""}
    if kind == "call":
        if not isinstance(parsed, dict):
            parsed = {"verdict": "pass", "why": "The editor's reply wasn't readable, so the prompt goes as written."}
        verdict = str(parsed.get("verdict") or "pass").lower()
        result = {"verdict": verdict if verdict in ("pass", "edit", "split", "answer") else "pass",
                  "why": str(parsed.get("why") or "").strip()[:300]}
        if result["verdict"] == "edit":
            edited = str(parsed.get("edited") or "").strip()
            if edited and edited != text:
                result["edited"] = edited
            else:
                result["verdict"] = "pass"
        elif result["verdict"] == "split":
            parts = []
            for pt in parsed.get("parts") or []:
                if isinstance(pt, dict) and str(pt.get("text") or "").strip():
                    d = str(pt.get("dest") or "next").lower()
                    d = d if d in EDITOR_DESTS and (d != "branch" or has_parent) else "next"
                    parts.append({"dest": d, "label": str(pt.get("label") or "").strip()[:60],
                                  "text": str(pt["text"]).strip(), "why": str(pt.get("why") or "").strip()[:180]})
            if len(parts) >= 2:
                parts[0]["dest"] = "main" if parts[0]["dest"] in ("next", "branch") else parts[0]["dest"]
                result.update(parts=parts[:6], order_note=str(parsed.get("order_note") or "").strip()[:300])
            else:
                result["verdict"] = "pass"
        elif result["verdict"] == "answer":
            ans = str(parsed.get("answer") or "").strip()
            if ans:
                result["answer"] = ans
            else:
                result["verdict"] = "pass"
    entry["verdict"] = result["verdict"] if kind == "call" else ""
    _editor_finish(entry, kind, stderr)
    return {**result, "usage": entry, "totals": editor_usage()}


def _editor_call(prompt: str, st: dict, chat: str, words: int, run_id: str = "",
                 started: float | None = None, tag: str = "editor") -> tuple[dict | None, dict, str, str]:
    """One read-only editor pass: run the editor's command on a prompt, keep a log of it, and read the JSON
    object it replies with. Returns (parsed object or None, the usage entry, kind, stderr), where kind is
    call, stopped or error. The caller records the entry once it knows the verdict (_editor_finish)."""
    started = started or time.time()
    key = st["ai"]
    ai = CFG["ai"][key]
    flags = model_args(key, st["model"], st["effort"])
    template = ai.get("editor_command") or ai.get("fresh_command") or ai["command"]
    uses_stdin = ai.get("stdin") == "prompt"
    RUNS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    pfile = RUNS / f"{stamp}-{tag}-{key}.prompt.md"
    ifile = RUNS / f"{stamp}-{tag}-{key}.instructions.md"
    pfile.write_text(prompt, encoding="utf-8")
    ifile.write_text("(editor)", encoding="utf-8")
    cmd = []
    for part in template:
        if part == MODEL_SLOT:
            cmd += flags
        else:
            cmd.append(part.replace("{prompt}", prompt)
                           .replace("{prompt_file}", str(pfile))
                           .replace("{instructions_file}", str(ifile)))

    temp_cwd = tempfile.mkdtemp(prefix="editor-")
    live = Live(ai.get("stream", ""), track_global=False)
    if run_id:
        with _live_lock:
            _asks[run_id] = live
    try:
        code, stdout, stderr = run_streaming(cmd, prompt if uses_stdin else None, temp_cwd, live, timeout_sec=180)
    except subprocess.TimeoutExpired:
        code, stdout, stderr = 1, "", "The editor took longer than 3 minutes."
    finally:
        shutil.rmtree(temp_cwd, ignore_errors=True)
        with _live_lock:
            _asks.pop(run_id, None)
    raw_out = (live.final if ai.get("stream", "") in ("claude", "agy") else ANSI.sub("", stdout)) or ""
    raw_out = raw_out.strip()
    (RUNS / f"{stamp}-{tag}-{key}.log").write_text(
        f"$ {shlex.join(cmd)[:2000]}\n\nexit {code}\n\n--- stdout\n{stdout}\n\n--- stderr\n{stderr}\n", encoding="utf-8")

    used = usage_numbers(live.usage)
    kind = "stopped" if live.stopped else ("call" if code == 0 and raw_out else "error")
    entry = {"at": dt.datetime.now().isoformat(timespec="seconds"), "kind": kind, "ai": key,
             "model": used.pop("model") or st["model"], "effort": st["effort"], "chat": chat,
             "words": words, "prompt_chars": len(prompt), "seconds": round(time.time() - started, 1), **used}
    if tag != "editor":
        entry["pass"] = tag
    parsed = None
    if kind == "call":
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_out, flags=re.S).strip()
        m = re.search(r"\{[\s\S]*\}", cleaned)
        if m:
            with contextlib.suppress(ValueError):
                parsed = json.loads(m.group(0))
    return (parsed if isinstance(parsed, dict) else None), entry, kind, stderr


def _editor_finish(entry: dict, kind: str, stderr: str) -> None:
    """Log the pass's usage, then turn a stopped or failed pass into the error the page shows."""
    record_editor_usage(entry)
    if kind == "stopped":
        raise AskError("Skipped the editor.")
    if kind == "error":
        tail = ANSI.sub("", stderr).strip()[-400:] or "(no output)"
        raise AskError(f"The editor failed: {tail}")


# ---------------------------------------------------------------- the desk: the editor at the center
#
# You write to the editor; the editor answers small questions itself, suggests edits, splits a prompt
# into parts and says which thread (chat) each part goes to. Its own conversation, its notes on each thread
# and its standing settings live in .branch/desk/ on this machine, never in a repository.
#
# What the editor sees on each pass stays small (about 3-8k tokens however long the project runs): the new
# prompt, one line per open thread (its title and a short note), the standing settings and a few repository
# excerpts. Notes replace transcripts: a thread whose note is older than its latest reply sends just that
# latest exchange, and the same pass rewrites the note. Full text comes in only for a thread the prompt names.

DESK_DIR = TOOL_DIR / "desk"
DESK_LOG = DESK_DIR / "log.json"
DESK_NOTES = DESK_DIR / "notes.json"
DESK_SETTINGS = DESK_DIR / "settings.json"
DESK_DEFAULTS = {"choose_thread": True, "split": True, "follow_ups": False}
DESK_MAX = 300             # entries kept in the desk's log
ANSWER_HOURS = 24          # a dismissed quick answer can be restored for this long, then it goes
THREADS_SEEN = 14          # open threads listed to the editor on each pass
_desk_lock = threading.RLock()


def _read_json(path: Path, default):
    with contextlib.suppress(OSError, ValueError):
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def _write_json(path: Path, data) -> None:
    DESK_DIR.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def desk_settings() -> dict:
    saved = _read_json(DESK_SETTINGS, {})
    return {k: bool(saved.get(k, v)) for k, v in DESK_DEFAULTS.items()}


def save_desk_settings(body: dict) -> dict:
    with _desk_lock:
        st = desk_settings()
        st.update({k: bool(body[k]) for k in DESK_DEFAULTS if k in body})
        _write_json(DESK_SETTINGS, st)
    return st


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _age_hours(stamp: str) -> float:
    with contextlib.suppress(ValueError, TypeError):
        return (dt.datetime.now() - dt.datetime.fromisoformat(stamp)).total_seconds() / 3600
    return 1e9


def desk_entries() -> list[dict]:
    rows = _read_json(DESK_LOG, [])
    return rows if isinstance(rows, list) else []


def _save_entries(rows: list[dict]) -> None:
    rows = [e for e in rows if not (e.get("dismissed") and e.get("answer") and not e.get("kept")
                                    and _age_hours(e["dismissed"]) > ANSWER_HOURS)]
    _write_json(DESK_LOG, rows[-DESK_MAX:])


def _add_entry(entry: dict) -> dict:
    with _desk_lock:
        rows = desk_entries()
        entry = {"id": "d" + dt.datetime.now().strftime("%y%m%d%H%M%S") + secrets.token_hex(2), "at": _now(), **entry}
        rows.append(entry)
        _save_entries(rows)
    return entry


def _change_entry(eid: str, fn) -> dict:
    with _desk_lock:
        rows = desk_entries()
        for e in rows:
            if e.get("id") == eid:
                fn(e)
                _save_entries(rows)
                return e
    raise AskError("That desk entry is gone.")


def _clip(text: str, n: int) -> str:
    text = " ".join(SETTLE_TAG.sub("", text or "").split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " …"


def _first_sentence(text: str, n: int = 170) -> str:
    t = _clip(text, 600)
    m = re.match(r"(.+?[.?!])(\s|$)", t)
    return _clip(m.group(1) if m else t, n)


def thread_gist(nodes: dict[str, Node]) -> str:
    """A note made without an AI: the last question asked in the thread and the first sentence answering it."""
    main = sorted((n for n in nodes.values() if not n.aside), key=lambda n: (n.meta.get("created", ""), n.id))
    asked = next((n for n in reversed(main) if n.speaker == "author"), None)
    reply = next((n for n in reversed(main) if n.speaker != "author"), None)
    bits = []
    if asked:
        bits.append("Asked: " + _clip(asked.text, 140))
    if reply and (not asked or reply.meta.get("created", "") >= asked.meta.get("created", "")):
        bits.append(f"{speaker_name(reply.speaker)}: " + _first_sentence(reply.text))
    return " → ".join(bits)


def reply_point(nodes: dict[str, Node]) -> str | None:
    """Where a new message in a thread goes: under its newest message on the main line."""
    return newest(nodes)


def reply_to(nodes: dict[str, Node], ident: str) -> Node | None:
    """The first AI reply under a message, if one has come."""
    kids = sorted((n for n in nodes.values() if n.parent == ident and n.speaker != "author" and not n.aside),
                  key=lambda n: (n.meta.get("created", ""), n.id))
    return kids[0] if kids else None


def thread_rows(limit: int = THREADS_SEEN) -> list[dict]:
    """The open chats as the editor's threads, most recent first, each with its note and state."""
    notes = _read_json(DESK_NOTES, {})
    settled: dict[str, dict] = {}
    with contextlib.suppress(AskError):
        prefix = f"{CFG['chats_dir']}/"
        for s in list_settles()["settles"]:
            if not s["undone"] and s["source"].startswith(prefix):
                settled.setdefault(s["source"][len(prefix):].split("/")[0], s)
    with _live_lock:
        live_chat = _live.get("chat") if _live.get("active") else ""
    rows = []
    for c in list_chats(include_archive=False)[:limit]:
        nodes = load_chat(c["chat"])
        if not nodes:
            continue
        main = sorted((n for n in nodes.values() if not n.aside), key=lambda n: (n.meta.get("created", ""), n.id))
        last = main[-1] if main else max(nodes.values(), key=lambda n: (n.meta.get("created", ""), n.id))
        ai_last = next((n.speaker for n in reversed(main) if n.speaker != "author"), "")
        note = notes.get(c["chat"]) or {}
        wrapped = any(n.meta.get("wrap-up", "") == "true" for n in nodes.values())
        s = settled.get(c["chat"])
        state = ("replying" if live_chat == c["chat"] else
                 "settled" if s else "wrapped up" if wrapped else
                 "waiting" if last.speaker == "author" else "replied")
        rows.append({"chat": c["chat"], "title": c["title"], "last": c["last"], "messages": c["messages"],
                     "state": state, "ai": ai_last, "ai_name": speaker_name(ai_last) if ai_last else "",
                     "last_id": last.id, "last_speaker": last.speaker,
                     "note": note.get("note") or thread_gist(nodes),
                     "note_by": "editor" if note.get("note") else "",
                     "stale": note.get("upto") != last.id and last.speaker != "author",
                     "outcome": (f"settled as {s['decision'] or s['path']}: {_clip(s['choice'], 100)}" if s else
                                 "wrapped up" if wrapped else "")})
    return rows


def save_thread_notes(new: dict, rows: list[dict]) -> int:
    """Keep the editor's rewritten notes for the threads whose latest exchange it was shown."""
    if not isinstance(new, dict) or not new:
        return 0
    last = {r["chat"]: r["last_id"] for r in rows}
    with _desk_lock:
        notes = _read_json(DESK_NOTES, {})
        n = 0
        for chat, text in new.items():
            if chat in last and isinstance(text, str) and text.strip():
                notes[chat] = {"note": _clip(text, 420), "upto": last[chat], "at": _now()}
                n += 1
        if n:
            _write_json(DESK_NOTES, notes)
    return n


def _named_threads(text: str, rows: list[dict]) -> list[dict]:
    """Threads a prompt names: by folder name, chats/… path, or most of its title's words."""
    low = text.lower()
    words = set(re.findall(r"[a-z0-9]{4,}", low))
    out = []
    for r in rows:
        tw = [w for w in re.findall(r"[a-z0-9]{4,}", r["title"].lower()) if w not in ASK_STOP]
        if r["chat"].lower() in low or (len(tw) >= 2 and sum(w in words for w in tw) >= max(2, len(tw) * 2 // 3)) \
                or (r["title"].lower() in low and len(r["title"]) >= 8):
            out.append(r)
    return out[:2]


def desk_context(text: str, rows: list[dict], fresh: int = 3) -> tuple[str, list[str]]:
    """The editor's view of the project for one pass, and which threads it is asked to write notes for."""
    lines, fresh_blocks, stale = [], [], []
    for r in rows:
        if r["outcome"]:
            lines.append(f"- {r['chat']} | {r['title']} | {r['outcome']}")
        else:
            who = f" with {r['ai_name']}" if r["ai_name"] else ""
            lines.append(f"- {r['chat']} | {r['title']} | {r['state']}{who} | {_clip(r['note'], 260)}")
        if r["stale"] and len(stale) < fresh and not r["outcome"]:
            nodes = load_chat(r["chat"])
            reply = nodes.get(r["last_id"])
            asked = nodes.get(reply.parent) if reply and reply.parent else None
            if reply:
                stale.append(r["chat"])
                fresh_blocks.append(f'<latest thread="{r["chat"]}">\n'
                                    + (f"{CFG['author']}: {_clip(asked.text, 600)}\n" if asked else "")
                                    + f"{speaker_name(reply.speaker)}: {_clip(reply.text, 1200)}\n</latest>")
    full = []
    for r in _named_threads(text, rows):
        nodes = load_chat(r["chat"])
        reply = nodes.get(r["last_id"])
        if reply:
            full.append(f'<named-thread thread="{r["chat"]}" title="{r["title"]}">\n'
                        f"{speaker_name(reply.speaker)}, latest: {_clip(reply.text, 3500)}\n</named-thread>")
    ctx = ("<threads>\n" + ("\n".join(lines) or "(none yet)") + "\n</threads>\n"
           + ("\n".join(fresh_blocks) + "\n" if fresh_blocks else "")
           + ("\n".join(full) + "\n" if full else ""))
    return ctx, stale


def _clean_thread(value, rows: list[dict]) -> str:
    v = str(value or "").strip()
    v = re.sub(r"^chats/", "", v).split("/")[0]
    return v if any(r["chat"] == v for r in rows) else ("new" if v else "")


def default_thread(rows: list[dict]) -> str:
    """The thread a prompt goes to when the editor isn't asked: the one written to last from the desk."""
    for e in reversed(desk_entries()):
        for s in e.get("sent") or []:
            if any(r["chat"] == s["chat"] for r in rows):
                return s["chat"]
    return rows[0]["chat"] if rows else "new"


def desk_review(text: str, run_id: str = "") -> dict:
    """The editor reads a prompt sent to the desk and answers with a verdict: send (as written), edit, split,
    or answer; for send, edit and split it also says which thread each piece goes to."""
    run_id = run_id if re.fullmatch(r"[\w-]{1,40}", run_id or "") else ""
    text = text.strip()
    if not text:
        raise AskError("Write something first.")
    st, prefs = editor_settings(), desk_settings()
    rows = thread_rows()
    started = time.time()
    words = len(text.split())
    if not st["enabled"] or (words < st["skip_under_words"] and "?" not in text):
        why = ("The editor is off in config.toml." if not st["enabled"] else
               f"Under {st['skip_under_words']} words with no question: it goes as written to the thread you wrote to last.")
        entry = {"at": _now(), "kind": "skip", "ai": st["ai"], "verdict": "pass", "chat": "", "words": words, "pass": "desk"}
        record_editor_usage(entry)
        return {"verdict": "send", "why": why, "thread": default_thread(rows), "skipped": True,
                "usage": entry, "totals": editor_usage()}

    ctx, stale = desk_context(text, rows)
    excerpts = [x if len(x) <= 1300 else x[:1300] + " …</match>" for x in ask_repo_excerpts(text)[:4]]
    ws = CFG.get("workshop", "")
    reg_file = VAULT / ws / "instructions" / "register.md"
    register = reg_file.read_text(encoding="utf-8")[:1200] if reg_file.is_file() else ""
    author = CFG["author"]
    choose = ("Say which thread it goes to: the id of an open thread that already holds this topic, or \"new\" "
              "with a short title (3 to 6 words, sentence case, leading with what it settles or explores) when "
              "none does. Prefer an existing thread when the prompt continues one."
              if prefs["choose_thread"] else
              f"Don't choose threads: {author} picks them. Leave \"thread\" empty.")
    split_rule = ('- "split": it asks two or more separable things that are better asked apart. Give the parts '
                  "in the order to ask them, each self-contained and in the author's words, each with its thread.\n"
                  if prefs["split"] else "")
    notes_rule = (f'Also rewrite the note for each thread in <latest> blocks ({", ".join(stale)}): at most 60 words '
                  "on what was asked, what came back and what is still open.\n" if stale else "")
    prompt = (
        "<editor>\n"
        f"You are the editor of {author}'s research desk. {author} writes to you; threads are conversations with "
        "AIs (Claude, Gemini) that do the real work. Read the new prompt once and decide, in this order of preference:\n"
        '- "send": the prompt is clear; it goes as written. Most prompts are sent.\n'
        '- "edit": a small change would make it clearly better: an unclear referent, a missing word, a typo that '
        "changes the meaning, or software phrasing where the register guide prefers the idiom of logic and "
        f"philosophy. Keep {author}'s thought, voice and LaTeX; never add a claim, question or argument.\n"
        + split_rule +
        '- "answer": a shallow question (what a label, decision or section says; where something was decided; '
        "a definition) that the excerpts or thread notes answer fully. Answer in at most 120 words, citing labels, "
        "decision ids or file paths as they appear. A question needing an argument, a proof, a judgement or a new "
        "idea is deep: never answer it.\n"
        f"{choose}\n{notes_rule}"
        "If one next step would clearly help later (a follow-up question, or a wording that clashes with a settled "
        "decision), give it as \"suggestion\" in one sentence; usually leave it empty.\n\n"
        + ctx +
        f"\n<register-guide>\n{register}\n</register-guide>\n\n"
        + "<repository-excerpts>\n" + ("\n\n".join(excerpts) or "(no matches)") + "\n</repository-excerpts>\n\n"
        + f"<prompt>\n{text}\n</prompt>\n\n"
        "Reply with ONE JSON object and nothing else:\n"
        '{"verdict": "send"|"edit"' + ('|"split"' if prefs["split"] else "") + '|"answer", "why": "<one short sentence>",\n'
        ' "thread": "<thread id or new>", "new_title": "<if new>",\n'
        ' "edited": "<edit only: the whole revised prompt>",\n'
        + (' "parts": [<split only: {"label": "<2-5 words>", "text": "<the part>", "thread": "<id or new>", '
           '"new_title": "<if new>", "why": "<short>"}>],\n "order_note": "<split only: why this order>",\n'
           if prefs["split"] else "")
        + ' "answer": "<answer only>", "suggestion": "<optional>", "notes": {"<thread id>": "<note>"}}\n'
        "</editor>"
    )
    parsed, entry, kind, stderr = _editor_call(prompt, st, "", words, run_id, started, tag="desk")
    result: dict = {"verdict": "send", "why": ""}
    if kind == "call":
        if not isinstance(parsed, dict):
            parsed = {"verdict": "send", "why": "The editor's reply wasn't readable, so it goes as written."}
        v = str(parsed.get("verdict") or "send").lower()
        v = {"pass": "send"}.get(v, v)
        result = {"verdict": v if v in ("send", "edit", "split", "answer") else "send",
                  "why": str(parsed.get("why") or "").strip()[:300]}
        if result["verdict"] == "split" and not prefs["split"]:
            result["verdict"] = "send"

        def where(obj) -> dict:
            t = _clean_thread(obj.get("thread"), rows) if prefs["choose_thread"] else ""
            out = {"thread": t or default_thread(rows), "picked": bool(t)}
            if out["thread"] == "new":
                out["new_title"] = " ".join(str(obj.get("new_title") or "").split())[:70]
            return out

        if result["verdict"] == "edit":
            edited = str(parsed.get("edited") or "").strip()
            if edited and edited != text:
                result["edited"] = edited
            else:
                result["verdict"] = "send"
        if result["verdict"] == "split":
            parts = []
            for pt in parsed.get("parts") or []:
                if isinstance(pt, dict) and str(pt.get("text") or "").strip():
                    parts.append({"label": str(pt.get("label") or "").strip()[:60], "text": str(pt["text"]).strip(),
                                  "why": str(pt.get("why") or "").strip()[:180], **where(pt)})
            if len(parts) >= 2:
                result.update(parts=parts[:6], order_note=str(parsed.get("order_note") or "").strip()[:300])
            else:
                result["verdict"] = "send"
        if result["verdict"] == "answer":
            ans = str(parsed.get("answer") or "").strip()
            if ans:
                result["answer"] = ans
            else:
                result["verdict"] = "send"
        if result["verdict"] in ("send", "edit"):
            result.update(where(parsed))
        sug = str(parsed.get("suggestion") or "").strip()
        if sug:
            result["suggestion"] = sug[:300]
        result["notes_written"] = save_thread_notes(parsed.get("notes") or {}, rows)
    entry["verdict"] = result["verdict"] if kind == "call" else ""
    _editor_finish(entry, kind, stderr)
    return {**result, "usage": entry, "totals": editor_usage()}


def desk_submit(body: dict) -> dict:
    """A prompt written to the desk. Through the editor, it is reviewed and kept as a desk entry for you to
    act on (a plain send to an existing thread goes at once). Straight to a thread, it is sent with no AI pass."""
    text = (body.get("text") or "").strip()
    if not text:
        raise AskError("Write something first.")
    if body.get("route") == "thread":
        part = {"text": text, "thread": body.get("thread") or "new", "new_title": body.get("new_title") or "",
                "ai": body.get("ai") or "", "model": body.get("model") or "", "effort": body.get("effort") or ""}
        entry = _add_entry({"text": text, "route": "thread"})
        return desk_send({"entry": entry["id"], "parts": [part]})
    r = desk_review(text, body.get("run") or "")
    review = {k: v for k, v in r.items() if k not in ("usage", "totals")}
    review["usage"] = {k: r["usage"].get(k) for k in ("kind", "input", "output", "cache_read", "cache_write",
                                                      "cost_usd", "reported") if k in r["usage"]}
    entry = _add_entry({"text": text, "route": "editor", "review": review,
                        **({"answer": True} if r["verdict"] == "answer" else {}),
                        **({"suggestion": {"text": r["suggestion"], "at": _now()}} if r.get("suggestion") else {})})
    auto = (r["verdict"] == "send" and r.get("thread") not in ("", "new") and body.get("auto_send", True)
            and body.get("ai"))
    if auto:
        try:
            return {**desk_send({"entry": entry["id"], "parts": [{
                "text": text, "thread": r["thread"], "ai": body.get("ai") or "",
                "model": body.get("model") or "", "effort": body.get("effort") or ""}]}),
                "totals": r["totals"]}
        except AskError as e:
            entry = _change_entry(entry["id"], lambda x: x.update(error=str(e)))
    return {"entry": entry, "totals": r["totals"], "started": 0}


def _start_batch(primary: str, tasks: list[tuple], focus: str | None, after=None) -> None:
    """Hand tasks to the reply runner (the caller holds _busy; the runner releases it)."""
    t0_chat, t0_id, t0_key, _, _, _, t0_wrap, t0_aside, t0_check = tasks[0]
    with _live_lock:
        _batch.update(runner_active=True, stopping=False, index=1, total=len(tasks),
                      done_seq=0, completed=[], focus=focus, error="", chat=primary)
        _live.clear()
        _live.update(active=True, started=time.time(), steps=[], seq=0,
                     chat=t0_chat, parent=t0_id, ai=t0_key, name=CFG["ai"][t0_key].get("name", t0_key),
                     wrap=t0_wrap, check=t0_check, aside=t0_aside,
                     batch_index=1, batch_total=len(tasks), done_seq=0, completed=[], focus=focus)

    def run():
        _run_batch_worker(primary, tasks, focus)
        if after:
            with contextlib.suppress(Exception):
                after()
    threading.Thread(target=run, daemon=True).start()


def desk_send(body: dict) -> dict:
    """Send briefs from the desk: each part goes under the newest message of its thread, or starts a new
    thread, and every part with an AI is asked, one after another."""
    raw = body.get("parts")
    if not isinstance(raw, list) or not raw:
        raise AskError("Nothing to send.")
    parts = []
    for rp in raw:
        txt = str((rp or {}).get("text") or "").strip()
        if not txt:
            raise AskError("Every part needs text.")
        key = str(rp.get("ai") or "").strip()
        if key and key not in CFG["ai"]:
            raise AskError(f"No AI called {key!r} in config.toml")
        model, effort = str(rp.get("model") or ""), str(rp.get("effort") or "")
        parts.append({"text": txt, "thread": str(rp.get("thread") or "new"), "ai": key, "model": model,
                      "effort": effort, "new_title": " ".join(str(rp.get("new_title") or "").split())[:70],
                      "flags": model_args(key, model, effort) if key else []})
    eid = str(body.get("entry") or "")
    if not _busy.acquire(blocking=False):
        raise AskError("Another reply is still running. One at a time, so two AIs never write at once.")
    handed = False
    try:
        tasks, sent = [], []
        for p in parts:
            if p["thread"] != "new":
                chat = p["thread"]
                chat_folder(chat, writable=True)
                nid = write_node(chat, reply_point(load_chat(chat)), "author", p["text"])
                write_views(chat, nid)
            else:
                chat, nid = new_chat(p["new_title"], p["text"], "",
                                     auto_title_ai=(p["ai"] or None) if not p["new_title"] else None)
            sent.append({"chat": chat, "id": nid, "ai": p["ai"]})
            if p["ai"]:
                tasks.append((chat, nid, p["ai"], p["flags"], p["model"], p["effort"], False, False, False))
        stamp = _now()
        if eid:
            entry = _change_entry(eid, lambda e: e.update(sent=(e.get("sent") or []) + sent, sent_at=stamp,
                                                          error=""))
        else:
            entry = _add_entry({"text": parts[0]["text"], "route": "thread", "sent": sent, "sent_at": stamp})
        if tasks:
            after = (lambda: desk_followups(entry["id"])) if desk_settings()["follow_ups"] else None
            _start_batch(sent[0]["chat"], tasks, sent[0]["id"], after)
            handed = True
        return {"entry": entry, "started": len(tasks), **title_state()}
    finally:
        if not handed:
            _busy.release()


def desk_followups(eid: str) -> None:
    """With follow-ups on: after a desk entry's threads answer, one small editor pass rewrites their notes and
    may offer one next step in the suggestion bar."""
    entry = next((e for e in desk_entries() if e.get("id") == eid), None)
    if not entry:
        return
    rows = thread_rows()
    chats = [s["chat"] for s in entry.get("sent") or []]
    mine = [r for r in rows if r["chat"] in chats and r["stale"]]
    if not mine:
        return
    ctx, stale = desk_context("", mine, fresh=len(mine))
    if not stale:
        return
    st = editor_settings()
    prompt = ("<editor>\n"
              f"You are the editor of {CFG['author']}'s research desk. A thread just answered a brief. For each "
              "thread in a <latest> block, rewrite its note in at most 60 words: what was asked, what came back, "
              "what is still open. Then, only if one next step would clearly help (a follow-up question, or a "
              "point that looks ready to settle), give it in one sentence as \"suggestion\", with \"draft\" the prompt "
              f"{CFG['author']} could send for it; else leave both empty.\n\n{ctx}\n"
              'Reply with ONE JSON object and nothing else: {"notes": {"<thread id>": "<note>"}, '
              '"suggestion": "<optional>", "draft": "<optional>"}\n</editor>')
    parsed, usage, kind, stderr = _editor_call(prompt, st, chats[0], 0, tag="follow-up")
    if kind == "call" and parsed:
        save_thread_notes(parsed.get("notes") or {}, rows)
        sug = str(parsed.get("suggestion") or "").strip()
        if sug:
            _change_entry(eid, lambda e: e.update(suggestion={
                "text": sug[:300], "draft": str(parsed.get("draft") or "").strip()[:1500], "at": _now()}))
    usage["verdict"] = "notes" if kind == "call" else ""
    with contextlib.suppress(AskError):
        _editor_finish(usage, kind, stderr)


def desk_entry_action(body: dict) -> dict:
    """Dismiss, keep or restore a desk entry; dismiss or bring back its suggestion."""
    eid, act = str(body.get("id") or ""), str(body.get("action") or "")
    stamp = _now()
    ops = {
        "dismiss": lambda e: e.update(dismissed=stamp, kept=False),
        "restore": lambda e: e.update(dismissed=""),
        "keep": lambda e: e.update(kept=True, dismissed=""),
        "unkeep": lambda e: e.update(kept=False),
        "drop-suggestion": lambda e: e.get("suggestion") and e["suggestion"].update(dismissed=stamp),
        "bring-suggestion": lambda e: e.get("suggestion") and e["suggestion"].update(dismissed="", at=stamp),
    }
    if act not in ops:
        raise AskError(f"No desk action {act!r}.")
    return _change_entry(eid, ops[act])


def starting_points(rows: list[dict]) -> list[dict]:
    """On a quiet desk: a few places to start, from the log, the decisions and the threads. No AI call."""
    out: list[dict] = []
    res = CFG.get("research", "")
    with contextlib.suppress(Exception):
        c = compass_data()
        if c.get("next_question"):
            out.append({"tag": "Next on the Menu", "repo": res, "text": c["next_question"],
                        "why": "The log's next question."})
        for d in (c.get("delegated") or [])[:1]:
            out.append({"tag": "To catch up on", "repo": res,
                        "text": f"Explain decision {d['id']} (\"{d['question']}\") plainly: what was chosen, why, "
                                "and what I should check before I confirm it.",
                        "why": f"{d['id']} is {d['status']}, decided by {d['decided_by']}."})
        for q in (c.get("open_questions") or [])[:1]:
            out.append({"tag": "Open question", "repo": res, "text": q["title"], "why": q.get("session") or "From log.md."})
    for t in todo_items()["ai"][:1]:
        out.append({"tag": "For either AI", "repo": CFG.get("workshop", ""), "text": f"Take this To do item: {t}",
                    "why": "On the To do list for either AI."})
    for r in rows:
        if r["state"] == "replied" and not r["outcome"] and _age_hours(r["last"]) > 48:
            days = int(_age_hours(r["last"]) // 24)
            out.append({"tag": "Quiet thread", "repo": "", "thread": r["chat"],
                        "text": f"Where did we leave {r['title']}? Pick up its open point.",
                        "why": f"No message in {days} days. {_clip(r['note'], 140)}"})
            break
    return out[:4]


def desk_state() -> dict:
    """Everything the desk shows: its entries with how their briefs are doing, threads, quick answers and settings."""
    rows = thread_rows()
    by_chat = {r["chat"]: r for r in rows}
    with _live_lock:
        live = {"chat": _live.get("chat"), "parent": _live.get("parent")} if _live.get("active") else {}
    entries = desk_entries()
    shown, recent, kept, suggestions = [], [], [], []
    cache: dict[str, dict] = {}
    for e in entries:
        e = dict(e)
        out = []
        for s in e.get("sent") or []:
            nodes = cache.get(s["chat"])
            if nodes is None:
                nodes = cache[s["chat"]] = load_chat(s["chat"]) if (CHATS / s["chat"]).is_dir() else {}
            rep = reply_to(nodes, s["id"]) if nodes else None
            row = by_chat.get(s["chat"])
            info = {**s, "title": row["title"] if row else (nodes[min(nodes)].meta.get("title", s["chat"]) if nodes else s["chat"]),
                    "gone": not nodes or s["id"] not in nodes,
                    "replying": live.get("chat") == s["chat"] and live.get("parent") == s["id"]}
            if rep:
                card = SETTLE_TAG.findall(rep.text)
                info.update(reply={"id": rep.id, "speaker": rep.speaker, "name": speaker_name(rep.speaker),
                                   "at": rep.meta.get("created", ""), "excerpt": _clip(rep.text, 420),
                                   "settle": f"<settle-card{card[-1][0]}>{card[-1][1]}</settle-card>" if card else ""})
            out.append(info)
        if out:
            e["sent"] = out
        if e.get("answer") and e.get("dismissed"):
            if _age_hours(e["dismissed"]) <= ANSWER_HOURS:
                recent.append(e)
            continue
        if e.get("kept"):
            kept.append(e)
        sug = e.get("suggestion")
        if sug and not sug.get("dismissed") and not e.get("dismissed"):
            suggestions.append({"entry": e["id"], **sug})
        if not e.get("dismissed"):
            shown.append(e)
    shown = shown[-40:]
    suggestions.sort(key=lambda s: s.get("at", ""))
    quiet = not any(_age_hours(e.get("at", "")) < 12 for e in shown)
    st = editor_settings()
    return {"entries": shown, "recent": recent[::-1][:8], "kept": kept[::-1], "suggestions": suggestions[::-1][:6],
            "threads": rows, "settings": desk_settings(), "default_thread": default_thread(rows),
            "starting": starting_points(rows) if quiet else [], "busy": _busy.locked(), "todo": todo_items(),
            "editor": {"name": st["name"], "model": st["model"], "effort": st["effort"], "enabled": st["enabled"]},
            "usage": editor_usage()["today"]}


# ---------------------------------------------------------------- references, topic index & search

LABEL_ITEM = re.compile(r"^- \*\*([A-Za-z0-9][\w-]*)\*\*\s*(.*)$")
LABEL_HEAD = re.compile(r"^\*\*([A-Z]+\d+) ([^*]+?)\.?\*\*\s*(.*)$")
SECTION_HEAD = re.compile(r"^(#{2,3})\s+(§\d+(?:\.\d+)?)\s+(.+)$")


def decision_re() -> re.Pattern:
    pat = CFG.get("project", {}).get("decision_pattern") or r"^((?:core|w\d+)-\d+)-"
    return re.compile(pat)


def opening(path: Path, limit: int = 0) -> str:
    meta, body = read_note(path)
    title = meta.get("title", "")
    text = " ".join(l.strip().lstrip("#").strip() for l in body.splitlines() if l.strip())
    if not limit:
        return title or next((l.strip().lstrip("#").strip() for l in body.splitlines() if l.strip()), "")
    return text[:limit - 1] + "…" if len(text) > limit else text


first_line = opening


def ref_index() -> dict[str, dict]:
    """Every label, decision, spec section, leaning, relay thread and idea the page can gloss or @-cite."""
    refs: dict[str, dict] = {}
    res, ws = CFG.get("research"), CFG.get("workshop")
    dec_re = decision_re()
    labels = VAULT / res / "labels.md" if res else None
    if labels and labels.is_file():
        listing = False
        for line in labels.read_text(encoding="utf-8").splitlines():
            if line.startswith("## "):
                low = line.lower()
                listing = "how labels" not in low and "who decided" not in low and "provenance" not in low
                continue
            if not listing:
                continue
            m = LABEL_ITEM.match(line.strip()) or LABEL_HEAD.match(line.strip())
            if m:
                gloss = f"**{m.group(1)}** " + " ".join(g for g in m.groups()[1:] if g)
                refs.setdefault(m.group(1), {"kind": "label", "gloss": gloss.strip(),
                                             "path": f"{res}/labels.md", "find": m.group(1)})
    if res and (VAULT / res / "decisions").is_dir():
        for f in sorted((VAULT / res / "decisions").glob("*.md")):
            m = dec_re.match(f.name)
            if m:
                meta, _ = read_note(f)
                about = meta.get("question") or first_line(f)
                status = f" ({meta['status']})" if meta.get("status") else ""
                e = refs.setdefault(m.group(1), {"gloss": f"**{m.group(1)}** {about}{status}"})
                e.update(kind="decision", path=f"{res}/decisions/{f.name}")
                e.pop("find", None)
    if res and (VAULT / res / "spec").is_dir():
        for sf in sorted((VAULT / res / "spec").glob("*.md")):
            rel_sf = f"spec/{sf.name}"
            full_sf = f"{res}/spec/{sf.name}"
            for line in sf.read_text(encoding="utf-8").splitlines():
                ms = SECTION_HEAD.match(line.strip())
                if ms:
                    sec, sec_title = ms.group(2), ms.group(3).strip()
                    key = f"{rel_sf}#{sec}"
                    refs[key] = {"kind": "section", "path": full_sf, "find": sec,
                                 "gloss": f"**{sf.stem} {sec}** · {sec_title}"}
    if ws and (VAULT / ws / "relay").is_dir():
        for d in sorted((VAULT / ws / "relay").iterdir()):
            if d.is_dir() and (d / "question.md").is_file():
                closed = " (closed)" if (d / "closed.md").exists() else ""
                refs[d.name] = {"kind": "relay", "path": f"{ws}/relay/{d.name}",
                                "gloss": f"**{d.name}**{closed} {first_line(d / 'question.md')}"}
    if ws and (VAULT / ws / "ideas").is_dir():
        for f in sorted((VAULT / ws / "ideas").glob("*.md")):
            refs[f.stem] = {"kind": "idea", "path": f"{ws}/ideas/{f.name}",
                            "gloss": f"**{f.stem}** (idea) " + opening(f, 240)}
    if ws and (VAULT / ws / "leanings.md").is_file():
        refs["leanings.md"] = {"kind": "file", "path": f"{ws}/leanings.md",
                               "gloss": "**leanings.md** Dated philosophical instincts by theme (newest first)."}
    return refs


def cite_catalog() -> list[dict]:
    """Compact list of citeable items for the composer's `@` / `[[` autocomplete."""
    items: list[dict] = []
    for k, v in ref_index().items():
        plain = re.sub(r"\*\*|\n", "", v.get("gloss", "")).strip()
        items.append({"ref": k, "kind": v.get("kind", "ref"), "label": plain[:110]})
    for entry in build_topic_index():
        cid = entry["chat"]
        rel = cid if is_archived(cid) else f"{CFG['chats_dir']}/{cid}"
        # Point at 0001 so chats/<chat>/0001 and archive/<chat>/0001 linkify & navigate cleanly
        items.append({"ref": f"{rel}/0001", "kind": "archive" if entry["archived"] else "chat",
                      "label": f"{entry['title']} ({entry['date']}, {entry['messages']} msgs)"})
    if (ARCHIVE / "_harvest.md").is_file():
        items.append({"ref": "archive/_harvest.md", "kind": "archive",
                      "label": "Harvested philosophical intuitions & candidates from exports"})
    return items


_topic_cache: dict = {"stamp": 0.0, "items": []}

TOPIC_RULES = [
    ("contrariety", re.compile(r"\b(contrar\w*|subcontrar\w*|hexagon\w*|square of opposition)\b", re.I)),
    ("negation & denial", re.compile(r"\b(negat\w*|denial\w*|privation\w*|absence)\b", re.I)),
    ("belief & dossiers", re.compile(r"\b(belief\w*|believes|dossier\w*|ortcutt|ralph|guise\w*)\b", re.I)),
    ("relations & roles", re.compile(r"\b(relat\w*|symmetr\w*|spying|father|bachelor\w*)\b", re.I)),
    ("metatheory & levels", re.compile(r"\b(metatheor\w*|metalanguage|levels?|tower|tarski|core-02|core-09|core-10|core-11)\b", re.I)),
    ("benchmark & W3", re.compile(r"\b(benchmark|w3|w3-01|core-07|core-08|held-in)\b", re.I)),
    ("knowability", re.compile(r"\b(decidab\w*|compact\w*|completeness|finite models?)\b", re.I)),
    ("ontology & domains", re.compile(r"\b(ontolog\w*|ideology|pluralis\w*|many-sorted|quine\w*|parsimon\w*)\b", re.I)),
    ("time & presentism", re.compile(r"\b(presentis\w*|tense|temporal)\b", re.I)),
    ("colour & grounding", re.compile(r"\b(colou?r\w*|scarlet|crimson|ground\w*|stripe\w*)\b", re.I)),
    ("workflow & tools", re.compile(r"\b(composer|obsidian|relay|branch tool|termux|mcp)\b", re.I)),
]


def invalidate_topic_index() -> None:
    _topic_cache["stamp"] = 0.0


def build_topic_index() -> list[dict]:
    mtime = max(
        (CHATS.stat().st_mtime if CHATS.is_dir() else 0.0),
        (ARCHIVE.stat().st_mtime if ARCHIVE.is_dir() else 0.0),
    )
    if _topic_cache["items"] and _topic_cache["stamp"] >= mtime:
        return _topic_cache["items"]

    known_labels = set(k for k, v in ref_index().items() if v.get("kind") in ("label", "decision"))
    lbl_re = re.compile(r"\b(" + "|".join(re.escape(k) for k in sorted(known_labels, key=len, reverse=True)) + r")\b") if known_labels else None

    entries: list[dict] = []
    for c in list_chats(include_archive=True):
        nodes = load_chat(c["chat"])
        full = "\n".join(n.text for n in nodes.values())
        topics = [name for name, rx in TOPIC_RULES if rx.search(c["title"] + "\n" + full)]
        mentioned = sorted(set(lbl_re.findall(full)))[:12] if lbl_re else []
        roots = [n for n in nodes.values() if n.parent is None]
        first_txt = roots[0].text[:180].replace("\n", " ") if roots else ""
        entries.append({
            "chat": c["chat"],
            "title": c["title"],
            "date": (c["last"] or "")[:10],
            "archived": c["archived"],
            "source": c.get("source", ""),
            "messages": c["messages"],
            "topics": topics,
            "labels": mentioned,
            "summary": first_txt,
        })
    _topic_cache["stamp"] = time.time()
    _topic_cache["items"] = entries
    return entries


def search_vault(query: str, limit: int = 30) -> list[dict]:
    """Search across labels/decisions, active chats, repository Markdown files, and archive/."""
    q = query.strip()
    if not q:
        return []
    terms = [t.lower() for t in re.split(r"\s+", q) if len(t) >= 2]
    if not terms:
        terms = [q.lower()]

    def score_text(title: str, body: str) -> tuple[int, str]:
        tl, bl = title.lower(), body.lower()
        ql = q.lower()
        sc = 0
        if ql in tl:
            sc += 30
        if ql in bl:
            sc += 15
        for t in terms:
            if t in tl:
                sc += 10
            elif t in bl:
                sc += 4
            else:
                return 0, ""
        pos = bl.find(ql)
        if pos < 0:
            pos = min((bl.find(t) for t in terms if bl.find(t) >= 0), default=0)
        start = max(0, pos - 55)
        snip = " ".join(body[start:pos + 135].split())
        if start > 0:
            snip = "…" + snip
        if pos + 135 < len(body):
            snip = snip + "…"
        return sc, snip

    results: list[tuple[int, dict]] = []

    # 1. Refs (labels, decisions, sections, ideas, relays)
    for k, info in ref_index().items():
        gloss_plain = re.sub(r"\*\*", "", info.get("gloss", ""))
        sc, snip = score_text(k, gloss_plain)
        if sc:
            results.append((sc + 8, {
                "kind": info.get("kind", "ref"),
                "ref": k,
                "path": info.get("path", ""),
                "find": info.get("find") or "",
                "title": k,
                "snippet": snip or gloss_plain[:140],
            }))

    # 2. Repository Markdown files (research + workshop)
    for repo in [CFG.get("research", ""), CFG.get("workshop", "")]:
        root = VAULT / repo if repo else None
        if not root or not root.is_dir():
            continue
        for p in root.rglob("*.md"):
            if ".git" in p.parts:
                continue
            rel = str(p.relative_to(VAULT))
            body = p.read_text(encoding="utf-8")
            sc, snip = score_text(rel, body)
            if sc:
                results.append((sc + 4, {
                    "kind": "file",
                    "ref": rel,
                    "path": rel,
                    "find": terms[0],
                    "title": rel,
                    "snippet": snip,
                }))

    # 3. Active chats & Archive conversations (per message, keeping best hit per conversation)
    for c in list_chats(include_archive=True):
        cid = c["chat"]
        nodes = load_chat(cid)
        best_sc = 0
        best_hit = None
        for n in nodes.values():
            sc, snip = score_text(c["title"], n.text)
            if sc > best_sc:
                best_sc = sc
                rel = chat_rel(cid)
                best_hit = {
                    "kind": "archive" if c["archived"] else "chat",
                    "ref": f"{rel}/{n.id}",
                    "chat": cid,
                    "id": n.id,
                    "title": f"{c['title']} · {n.id} ({speaker_name(n.speaker)})",
                    "snippet": snip,
                }
        if best_hit:
            bonus = 0 if c["archived"] else 5
            results.append((best_sc + bonus, best_hit))

    # Also check archive/_harvest.md and archive/_index.md
    for extra_md in ("_harvest.md", "_index.md"):
        ep = ARCHIVE / extra_md
        if ep.is_file():
            rel = f"{CFG['archive_dir']}/{extra_md}"
            body = ep.read_text(encoding="utf-8")
            sc, snip = score_text(rel, body)
            if sc:
                results.append((sc + 6, {"kind": "file", "ref": rel, "path": rel,
                                         "find": terms[0], "title": rel, "snippet": snip}))

    results.sort(key=lambda x: x[0], reverse=True)
    seen_refs: set[str] = set()
    out: list[dict] = []
    for _, item in results:
        if item["ref"] in seen_refs:
            continue
        seen_refs.add(item["ref"])
        out.append(item)
        if len(out) >= limit:
            break
    return out


def resolve_ref_path(rel: str, base: str = "") -> Path:
    """A path the page asks to open: Markdown files in the repositories, chats and archive, and relay thread folders."""
    rel = rel.split("#", 1)[0].strip().lstrip("/")
    roots = [(VAULT / r).resolve() for r in CFG["repos"]] + [CHATS.resolve(), ARCHIVE.resolve()]
    first = [r for r in CFG["repos"] if base.startswith(r + "/")]
    tries = [VAULT / rel] + [VAULT / r / rel for r in first + [CFG.get("research", ""), CFG.get("workshop", "")] + CFG["repos"] if r]
    for t in tries:
        p = t.resolve()
        if not any(p == r or r in p.parents for r in roots if r.exists()) or ".git" in p.parts:
            continue
        if (p.is_file() and p.suffix == ".md") or (p.is_dir() and p.parent.name == "relay"):
            return p
        if p.with_suffix(".md").is_file() and p.suffix != ".md":
            return p.with_suffix(".md")
    raise AskError(f"Nothing to open at {rel!r}.")


def read_ref_file(rel: str, base: str = "") -> dict:
    frag = rel.split("#", 1)[1].strip() if "#" in rel else ""
    p = resolve_ref_path(rel, base)
    shown = str(p.relative_to(VAULT.resolve()))
    if p.is_dir():
        r = run_git(p, "log", "--diff-filter=A", "--reverse", "--format=",
                            "--name-only", "--", ".")
        names = [Path(x).name for x in r.stdout.split() if x.endswith(".md")]
        files = [n for n in dict.fromkeys(names) if (p / n).is_file()]
        files += sorted(f.name for f in p.glob("*.md") if f.name not in files)
        order = lambda n: (n != "question.md", n == "closed.md")
        files.sort(key=order)
        text = "\n\n---\n\n".join(f"**{n}**\n\n" + (p / n).read_text(encoding="utf-8").strip() for n in files)
        return {"path": shown, "kind": "relay", "text": text, "find": frag}
    return {"path": shown, "kind": "file", "text": p.read_text(encoding="utf-8"), "find": frag}


def show_commit(repo: str, sha: str) -> dict:
    allowed = list(CFG["repos"]) + ["."]
    if repo not in allowed or not re.fullmatch(r"[0-9a-f]{4,40}", sha):
        raise AskError("No such commit.")
    target = VAULT if repo == "." else (VAULT / repo)
    r = run_git(target, "show", "--stat", "--patch", "--format=%h %s%n%an, %ad%n%n%b",
                        "--date=format:%Y-%m-%d %H:%M", sha)
    if r.returncode != 0:
        raise AskError(f"No commit {sha} in {repo}.")
    return {"path": f"{repo} {sha}", "kind": "commit", "text": r.stdout[:300_000]}


def todo_items() -> dict[str, list[str]]:
    """The workshop's To do list in two parts: what waits on the author, and what either AI can pick up."""
    ws = CFG.get("workshop")
    todo = VAULT / ws / "todo.md" if ws else None
    lines = [l[2:].strip() for l in todo.read_text(encoding="utf-8").splitlines() if l.startswith("- ")] \
        if todo and todo.is_file() else []
    you = [re.sub(r"^\[(author|you)\]\s*", "", l, flags=re.I) for l in lines if not re.match(r"^\[any AI\]", l, re.I)]
    ai = [re.sub(r"^\[any AI\]\s*", "", l, flags=re.I) for l in lines if re.match(r"^\[any AI\]", l, re.I)]
    return {"you": you, "ai": ai}


def workshop_summary() -> str:
    """The workshop at a glance, as Markdown: consistency check, To do, open threads, leanings, ideas."""
    ws = CFG.get("workshop")
    if not ws or not (VAULT / ws).is_dir():
        return "No workshop is set in config.toml."
    root = VAULT / ws
    chk = checker.check_vault(VAULT, CFG.get("research", ""), ws,
                              CFG.get("notation_pack", ""))
    todo = todo_items()
    out = ["## To do: waiting on you", ""] + ([f"- {t}" for t in todo["you"]] or ["Nothing."])
    out += ["", "## To do: either AI can pick up", ""] + ([f"- {t}" for t in todo["ai"]] or ["Nothing."])
    with contextlib.suppress(Exception):  # what the old Compass showed, minus what the desk's starting points offer
        c = compass_data()
        if c.get("next_question"):
            out += ["", "## Next question", "", c["next_question"]]
        out += ["", "## Open questions", ""] + ([f"- **{q['title']}**" + (f" ({q['session']})" if q.get("session") else "")
                                                for q in c.get("open_questions") or []] or ["None in the latest log entries."])
        if c.get("delegated"):
            out += ["", "## Decisions to catch up on", ""] + [
                f"- {d['id']}: {d['question']} ({d['status']}, decided by {d['decided_by']})" for d in c["delegated"]]
    out += ["", "## Consistency check", "", checker.format_check_markdown(chk)]
    out += ["", "## Open relay threads", ""]
    threads = []
    for d in sorted((root / "relay").iterdir()) if (root / "relay").is_dir() else []:
        if d.is_dir() and (d / "question.md").is_file() and not (d / "closed.md").exists():
            asked = ""
            for line in (d / "question.md").read_text(encoding="utf-8").splitlines():
                if line.lower().startswith("**asked to answer:**"):
                    asked = " (asks: " + line.split(":**", 1)[1].strip().rstrip(".") + ")"
            answered = sorted(f.stem for f in d.glob("*.md") if f.stem not in ("question",) and not f.stem.startswith("again"))
            threads.append(f"- {d.name}: {first_line(d / 'question.md')}{asked}"
                           + (f". Answered so far: {', '.join(answered)}." if answered else ". No answers yet."))
    out += threads or ["None open."]
    out += ["", "## Current dated leanings", ""]
    leans = latest_leanings(root / "leanings.md")
    out += [f"- **{theme}** ({ws}/leanings.md): {txt}" for theme, txt in leans] or ["None recorded yet."]
    out += ["", "## Ideas", ""]
    ideas = sorted((root / "ideas").glob("*.md")) if (root / "ideas").is_dir() else []
    out += [f"- {f.stem}" for f in ideas] or ["None."]
    if (ARCHIVE / "_harvest.md").is_file():
        out += ["", "## Archive", "", "- [archive/_harvest.md](archive/_harvest.md) — harvested intuitions & candidates",
                "- [archive/_index.md](archive/_index.md) — imported conversations manifest"]
    return "\n".join(out)


def compass_data() -> dict:
    """Zero-AI research overview: next & open questions from log.md, AI-delegated/proposed decisions to
    catch up on, dated leanings, and harvested intuition seeds for curing writer's block."""
    res = CFG.get("research", "")
    ws = CFG.get("workshop", "")
    next_q = ""
    open_qs: list[dict] = []
    seen_open: set[str] = set()

    log_file = VAULT / res / "log.md"
    if log_file.is_file():
        raw_log = log_file.read_text(encoding="utf-8")
        entries = re.split(r"(?m)^## ", raw_log)[1:5]
        for entry in entries:
            lines = entry.splitlines()
            session = lines[0].strip() if lines else ""
            if not next_q:
                nm = re.search(r"(?m)^Next question:\s*(.+)$", entry)
                if nm:
                    cand = re.sub(r"^(?:unchanged\s*[:—-]\s*)", "", nm.group(1).strip(), flags=re.I)
                    if cand.lower() not in ("none", "none.", "unchanged", "unchanged."):
                        next_q = cand
            in_open = False
            for line in lines[1:]:
                if re.match(r"^(Touched|Decided|Proposed|Next question)\b", line):
                    in_open = False
                elif line.startswith("Open:"):
                    in_open = True
                    inline = line[len("Open:"):].strip()
                    if inline and inline.lower() not in ("none", "none.", "none new", "none new."):
                        sig = inline[:48].lower()
                        if sig not in seen_open:
                            seen_open.add(sig)
                            open_qs.append({"title": inline[:95], "body": inline, "session": session})
                elif in_open and line.startswith("- "):
                    bullet = line[2:].strip()
                    bm = re.match(r"^\*\*([^*]+)\*\*\s*(.*)$", bullet)
                    title = bm.group(1).strip() if bm else bullet[:90]
                    sig = title[:48].lower()
                    if sig not in seen_open and len(open_qs) < 8:
                        seen_open.add(sig)
                        open_qs.append({"title": title, "body": bullet, "session": session})

    delegated: list[dict] = []
    dec_dir = VAULT / res / "decisions"
    dec_rx = decision_re()
    if dec_dir.is_dir():
        for f in sorted(dec_dir.glob("*.md")):
            m = dec_rx.match(f.name)
            if not m:
                continue
            meta, _ = read_note(f)
            st = meta.get("status", "")
            by = meta.get("decided_by", "")
            stl, byl = st.lower(), by.lower()
            is_prop = "proposed" in stl or "reopened" in stl
            is_unclear = "unclear" in byl
            is_ai_coord = "delegat" in byl or byl.startswith(("claude", "gemini"))
            if is_prop or is_unclear or is_ai_coord:
                prio = 0 if is_prop else (1 if is_unclear else 2)
                delegated.append({
                    "_prio": prio,
                    "id": m.group(1),
                    "status": st,
                    "decided_by": by,
                    "question": meta.get("question") or first_line(f),
                    "path": f"{res}/decisions/{f.name}",
                })
        delegated.sort(key=lambda x: (x["_prio"], x["id"]))
        for d in delegated:
            d.pop("_prio", None)

    leans = [{"theme": t, "text": b} for t, b in latest_leanings(VAULT / ws / "leanings.md")]

    seeds: list[dict] = []
    harvest_file = ARCHIVE / "_harvest.md"
    if harvest_file.is_file():
        h_raw = harvest_file.read_text(encoding="utf-8")
        for sec in re.split(r"(?m)^## ", h_raw)[1:]:
            slines = sec.splitlines()
            raw_title = re.sub(r"^\d+\.\s*", "", slines[0].strip())
            if "memory audit" in raw_title.lower():
                continue
            quotes = [l[2:].strip() for l in slines if l.startswith("> ")]
            cite_m = re.search(r"archive/[\w.-]+/\d{4}", sec)
            stat_m = re.search(r"(?m)^- \*\*Status[^:]*:\*\*\s*(.+)$", sec)
            seeds.append({
                "title": raw_title,
                "quote": " ".join(quotes)[:280] if quotes else "",
                "cite": cite_m.group(0) if cite_m else "archive/_harvest.md",
                "status": stat_m.group(1).strip()[:220] if stat_m else "",
            })

    return {
        "next_question": next_q,
        "open_questions": open_qs,
        "delegated": delegated[:14],
        "leanings": leans,
        "seeds": seeds,
    }


ASK_STOP = set("""about above after again also because been before being between both could does doing during
each from have having here into just like made make more most much only other over plainly please same should some
such than that their them then there these they this those through under until very want what when where which while
who whom whose why will with would your yours explain tell give brief check review chosen""".split())


def ask_repo_excerpts(question: str) -> list[str]:
    """What Ask Repo shows the AI, which has no tools: the files of any label or decision the question names,
    then keyword matches. The all-words search finds nothing for a long question, so fall back to its main
    words one at a time."""
    excerpts: list[str] = []
    used: set[str] = set()

    def from_file(rel: str, finds: list[str], width: int = 1400) -> str:
        raw = (VAULT / rel).read_text(encoding="utf-8")
        low = raw.lower()
        idx = next((i for i in (low.find(f.lower()) for f in finds if f) if i >= 0), 0)
        start = max(0, idx - 300)
        return raw[start:start + width].strip()

    # 1. Labels, decisions, sections and ideas named in the question, with their files.
    refs = ref_index()
    named = [k for k in refs if re.search(r"(?<![\w-])" + re.escape(k) + r"(?![\w-])", question)]
    named.sort(key=lambda k: (refs[k].get("kind") != "decision", question.find(k)))
    for k in named[:4]:
        info = refs[k]
        rel = info.get("path", "")
        if not rel or not (VAULT / rel).is_file() or rel in used:
            continue
        used.add(rel)
        if info.get("kind") in ("decision", "idea"):
            body = (VAULT / rel).read_text(encoding="utf-8")[:7000].strip()
        else:
            body = from_file(rel, [info.get("find") or k])
        excerpts.append(f'<match ref="{k}" title="{rel}">\n{body}\n</match>')

    # 2. Keyword matches.
    hits = search_vault(question, limit=7)
    words = [w for w in re.findall(r"[\w§-]+", question.lower()) if len(w) >= 4 and w not in ASK_STOP]
    if not hits and words:
        tally: dict[str, list] = {}
        for w in dict.fromkeys(words):
            for rank, h in enumerate(search_vault(w, limit=15)):
                e = tally.setdefault(h["ref"], [0, 0, h])
                e[0] += 1
                e[1] -= rank
        hits = [e[2] for e in sorted(tally.values(), key=lambda e: (e[0], e[1]), reverse=True)]
    for h in hits:
        if len(excerpts) >= 6:
            break
        rel = h.get("path", "")
        if rel and rel in used:
            continue
        body_snip = h["snippet"]
        if rel and (VAULT / rel).is_file():
            used.add(rel)
            body_snip = from_file(rel, [h.get("find", "")] + words, width=950)
        elif h.get("chat") and h.get("id"):
            with contextlib.suppress(SystemExit, AskError):
                cn = load_chat(h["chat"])
                if h["id"] in cn:
                    body_snip = cn[h["id"]].text[:900].strip()
        excerpts.append(f'<match ref="{h["ref"]}" title="{h["title"]}">\n{body_snip}\n</match>')
    return excerpts


_asks: dict[str, Live] = {}   # Ask Repo questions being answered, by the id the page gave them


def ask_live(run_id: str) -> dict:
    """What an Ask Repo answer is doing so far, for the page to show while it waits."""
    with _live_lock:
        lv = _asks.get(run_id)
        if lv is None:
            return {"active": False, "now": time.time()}
        return {"active": True, "started": lv.started, "now": time.time(), "stopping": lv.stopped,
                "steps": copy.deepcopy(lv.local_steps)}


def stop_ask(run_id: str) -> None:
    with _live_lock:
        lv = _asks.get(run_id)
        if lv is None:
            raise AskError("That question has already been answered.")
        lv.stop()


def ask_repo(question: str, key: str = "", model: str = "", effort: str = "", run_id: str = "") -> dict:
    """Ephemeral, read-only Q&A grounded in the repositories and archive — never saved to chats/."""
    run_id = run_id if re.fullmatch(r"[\w-]{1,40}", run_id or "") else ""
    question = question.strip()
    if not question:
        raise AskError("Write a question first.")
    key = key if key in CFG["ai"] else next(iter(CFG["ai"]), "")
    if not key:
        raise AskError("No AI is configured in config.toml.")
    ai = CFG["ai"][key]
    flags = model_args(key, model, effort)

    res = CFG.get("research", "")
    brief_p = VAULT / res / "brief.md"
    brief_txt = brief_p.read_text(encoding="utf-8")[:4500] if brief_p.is_file() else ""
    log_p = VAULT / res / "log.md"
    log_txt = ""
    if log_p.is_file():
        chunks = re.split(r"(?m)^## ", log_p.read_text(encoding="utf-8"))
        log_txt = ("## " + "\n## ".join(chunks[1:3]))[:5000] if len(chunks) > 1 else ""

    excerpts = ask_repo_excerpts(question)

    ctx = context_block(key)
    prompt = (
        "<repo-qa>\n"
        f"{CFG['author']} is asking an ephemeral question from the research desk (not a saved chat).\n"
        "Answer factually, clearly and concisely from the repository excerpts below.\n"
        "- Cite labels (such as `core-02` or `w1-06`), spec sections (such as `spec/core.md#§2`), decision files, or archived notes "
        "by their short IDs or paths so the page turns them into clickable links.\n"
        "- Explicitly distinguish what is settled in the repository from what is left open or unaddressed.\n"
        "- Do not invent repository commitments that are not in the text.\n"
        "- If the repository leaves part of this question open, unsettled, or worth exploring in a real conversation, "
        "end your answer with ONE tag on its own lines:\n"
        '  <suggest-chat title="Concise chat title" question="The question the chat would start from">One sentence explaining what this chat would explore.</suggest-chat>\n\n'
        + (f"{ctx}\n\n" if ctx else "")
        + f"<brief>\n{brief_txt}\n</brief>\n\n"
        + f"<recent-log>\n{log_txt}\n</recent-log>\n\n"
        + "<vault-matches>\n" + ("\n\n".join(excerpts) or "(no keyword matches)") + "\n</vault-matches>\n\n"
        + f"<question>\n{question}\n</question>\n"
        "</repo-qa>"
    )

    template = ai.get("fresh_command") or ai["command"]
    uses_stdin = ai.get("stdin") == "prompt"
    RUNS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    pfile = RUNS / f"{stamp}-ask-repo-{key}.prompt.md"
    ifile = RUNS / f"{stamp}-ask-repo-{key}.instructions.md"
    pfile.write_text(prompt, encoding="utf-8")
    ifile.write_text("(ask repo)", encoding="utf-8")
    cmd = []
    for part in template:
        if part == MODEL_SLOT:
            cmd += flags
        else:
            cmd.append(part.replace("{prompt}", prompt)
                           .replace("{prompt_file}", str(pfile))
                           .replace("{instructions_file}", str(ifile)))

    temp_cwd = tempfile.mkdtemp(prefix="ask-repo-")
    live = Live(ai.get("stream", ""), track_global=False)
    if run_id:
        with _live_lock:
            _asks[run_id] = live
    try:
        code, stdout, stderr = run_streaming(cmd, prompt if uses_stdin else None, temp_cwd, live)
    finally:
        shutil.rmtree(temp_cwd, ignore_errors=True)
        with _live_lock:
            _asks.pop(run_id, None)
    if live.stopped:
        raise AskError(f"Stopped asking {speaker_name(key)}. Nothing was answered.")
    raw_out = (live.final if ai.get("stream", "") in ("claude", "agy") else ANSI.sub("", stdout)) or ""
    raw_out = raw_out.strip()
    if code != 0 or not raw_out:
        tail = ANSI.sub("", stderr).strip()[-400:] or "(no output)"
        raise AskError(f"Ask Repo failed: {tail}")

    suggested = None
    sm = re.search(r'<suggest-chat\s+([^>]*)>([\s\S]*?)</suggest-chat>', raw_out)
    if sm:
        attrs_raw, why = sm.group(1), sm.group(2).strip()
        attr_map = {k: v for k, v in re.findall(r'(\w+)="([^"]*)"', attrs_raw)}
        # an older tag may still carry mode="think|settle": it is ignored
        q_val = attr_map.get("question", "").strip()
        suggested = {
            "title": attr_map.get("title", "").strip() or "Follow-up inquiry",
            "question": q_val,
            "why": why,
        }
        raw_out = (raw_out[:sm.start()] + raw_out[sm.end():]).strip()

    kept = [s for s in live.local_steps if s.get("kind") in ("thinking", "tool") or s.get("sub")]
    return {"answer": raw_out, "ai": key, "name": speaker_name(key), "suggested_chat": suggested,
            "steps": kept, "seconds": max(1, round(time.time() - live.started))}


# ---------------------------------------------------------------- settles: a closed question, written on one tap

# A settle is not a chat. An AI suggests one as a card under its reply (the <settle-card> tag), or the
# author types /settle; the page shows exactly what will be written, and only the author's tap writes it:
# a decision file (new, or an existing one's status) and a log.md entry, in one commit in the research
# repository. The commits are the list of settles: their messages carry the fields, and an undo is a
# later commit that names the settle it takes back.

SETTLE_SUBJECT = "Settle: "
UNDO_SUBJECT = "Undo settle: "
SETTLE_TAG = re.compile(r"<settle-card\b([^>]*)>([\s\S]*?)</settle-card>")
SETTLE_STATUSES = ("adopted", "rejected")
COAUTHORS = {"claude": "Claude <noreply@anthropic.com>", "gemini": "Gemini <noreply@google.com>"}


def research_dir() -> Path:
    res = CFG.get("research")
    if not res or not (VAULT / res / ".git").exists():
        raise AskError("Settles need the research repository cloned in the vault.")
    return VAULT / res


def _one_line(v) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    r = run_git(repo, *args)
    if check and r.returncode != 0:
        raise AskError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:400]}")
    return r


def decision_files() -> dict[str, Path]:
    dec_re = decision_re()
    out = {}
    d = research_dir() / "decisions"
    for p in sorted(d.glob("*.md")) if d.is_dir() else []:
        m = dec_re.match(p.name)
        if m:
            out[m.group(1)] = p
    return out


def settle_scopes(files: dict[str, Path]) -> list[str]:
    scopes = {i.rsplit("-", 1)[0] for i in files}
    return sorted(scopes | {"core"}, key=lambda s: (s != "core", s))


def next_decision_id(scope: str, files: dict[str, Path]) -> str:
    nums = [int(i.rsplit("-", 1)[1]) for i in files if i.rsplit("-", 1)[0] == scope]
    return f"{scope}-{(max(nums) + 1) if nums else 1:02d}"


def log_next_question() -> str:
    """The newest log entry's Next question, without its "unchanged:" prefix."""
    log = research_dir() / "log.md"
    raw = log.read_text(encoding="utf-8") if log.is_file() else ""
    m = re.search(r"(?m)^Next question:\s*(.+)$", raw)
    if not m:
        return ""
    return re.sub(r"^unchanged\s*[:—-]\s*", "", m.group(1).strip(), flags=re.I).rstrip(".")


def parse_settle_card(text: str) -> dict | None:
    """The last <settle-card> tag in a reply, as fields; None when there is none."""
    found = list(SETTLE_TAG.finditer(text or ""))
    if not found:
        return None
    m = found[-1]
    attrs = {k: html_unescape(v) for k, v in re.findall(r'([\w-]+)="([^"]*)"', m.group(1))}
    return {"question": _one_line(attrs.get("question")), "choice": _one_line(attrs.get("choice")),
            "reason": _one_line(html_unescape(m.group(2))), "decision": _one_line(attrs.get("decision")),
            "scope": _one_line(attrs.get("scope")), "status": _one_line(attrs.get("status")),
            "name": _one_line(attrs.get("name")), "next": _one_line(attrs.get("next"))}


def html_unescape(s: str) -> str:
    return s.replace("&quot;", '"').replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def settle_fields(body: dict) -> dict:
    """Check and tidy what the page sends: one line per field, a real source message, a known decision."""
    f = {k: _one_line(body.get(k)) for k in
         ("question", "choice", "reason", "decision", "scope", "status", "name", "spec", "next", "source", "by")}
    if not f["question"]:
        raise AskError("A settle needs its question.")
    if not f["choice"]:
        raise AskError("A settle needs the choice: what was decided.")
    files = decision_files()
    if f["decision"]:
        if f["decision"] not in files:
            raise AskError(f"No decision {f['decision']} in decisions/.")
        f["scope"] = f["decision"].rsplit("-", 1)[0]
    else:
        f["scope"] = f["scope"].lower() or "core"
        if not re.fullmatch(r"core|w\d+|[a-z][a-z0-9]{0,8}", f["scope"]):
            raise AskError(f"No scope called {f['scope']!r}: core, or a theory such as w1.")
    theory = f["scope"] if re.fullmatch(r"w\d+", f["scope"]) else ""
    allowed = list(SETTLE_STATUSES) + ([f"adopted in {theory.upper()}"] if theory else [])
    f["status"] = f["status"] or "adopted"
    if f["status"].lower() not in [s.lower() for s in allowed]:
        raise AskError(f"Status {f['status']!r} is not one a settle can write: {', '.join(allowed)}.")
    f["status"] = next(s for s in allowed if s.lower() == f["status"].lower())
    f["name"] = settle_slug(f["name"] or f["question"])
    if f["source"]:
        m = re.fullmatch(r"(?:chats/)?([\w.-]+)/(\d{4})", f["source"])
        if not m:
            raise AskError(f"Source {f['source']!r} is not a message, like chats/<chat>/0007.")
        try:
            nodes = load_chat(m.group(1))
        except SystemExit as e:
            raise AskError(str(e))
        if m.group(2) not in nodes:
            raise AskError(f"No message {m.group(2)} in {m.group(1)}.")
        f["source"] = f"{CFG['chats_dir']}/{m.group(1)}/{m.group(2)}"
    by = f["by"] if f["by"] in CFG["ai"] else ""
    f["by"], f["by_name"] = by, (speaker_name(by) if by else "")
    f["date"] = dt.date.today().isoformat()
    return f


SLUG_SKIP = {"should", "does", "do", "is", "are", "can", "what", "which", "whether", "how", "the", "a", "an",
             "we", "it", "be", "to", "of"}


def settle_slug(text: str, limit: int = 36) -> str:
    """A short file name from the question: its content words, cut at a word."""
    words = [w for w in slugify(text).split("-") if w]
    while len(words) > 2 and words[0] in SLUG_SKIP:
        words.pop(0)
    out = ""
    for w in words:
        if len(out) + len(w) + (1 if out else 0) > limit:
            break
        out = f"{out}-{w}" if out else w
    return out or (words[0][:limit] if words else "settle")


def _yaml_q(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def settle_plan(f: dict) -> dict:
    """Exactly what a settle writes: each file's text before and after, and the commit message."""
    repo, author = research_dir(), "the author"
    files = decision_files()
    who = f"the author with {f['by_name']}" if f["by_name"] else "the author"
    drafted = f"drafted by {f['by_name']}" if f["by_name"] else "typed by the author"
    src = f"`{f['source']}`" if f["source"] else "the page"
    reason = f["reason"].rstrip(".") + "." if f["reason"] else ""
    changes = []
    if f["decision"]:
        did, path = f["decision"], files[f["decision"]]
        before = path.read_text(encoding="utf-8")
        head_end = before.find("\n---", 3) if before.startswith("---") else -1
        if head_end == -1:
            raise AskError(f"{path.name} has no header to update.")
        head, rest = before[:head_end], before[head_end:]
        head = re.sub(r"(?m)^status:.*$", f"status: {f['status']}", head, count=1)
        head = re.sub(r"(?m)^decided_by:.*$", "decided_by: the author", head, count=1)
        if f["spec"]:
            head = re.sub(r"(?m)^spec:.*$", f"spec: {f['spec']}", head, count=1)
        para = (f"**Settled ({author}, {f['date']}).** {f['status'][:1].upper() + f['status'][1:]}: {f['choice'].rstrip('.')}."
                + (f" {reason}" if reason else "") + f" Settled from {src}, {drafted}.")
        after = head + rest.rstrip("\n") + "\n\n" + para + "\n"
        old = re.search(r"(?m)^status:\s*(.*)$", before[:head_end])
        how = f"{f['status']}, was {old[1].strip() if old else 'without a status'}"
    else:
        did = next_decision_id(f["scope"], files)
        path = repo / "decisions" / f"{did}-{f['name']}.md"
        proposed = f["by_name"] or "the author"
        before = None
        after = ("---\n"
                 f"id: {did}\n"
                 f"status: {f['status']}\n"
                 f"question: {_yaml_q(f['question'])}\n"
                 f"proposed_by: {proposed}\n"
                 f"decided_by: the author\n"
                 f"date: {f['date']}\n"
                 f"spec:{' ' + f['spec'] if f['spec'] else ''}\n"
                 "depends_on: []\n"
                 "---\n\n"
                 f"**Question.** {f['question']}\n\n"
                 f"**Choice.** {f['choice'].rstrip('.')}.\n\n"
                 + (f"**Reason.** {reason}\n\n" if reason else "")
                 + f"**Notes.** Settled by the author on {f['date']} from {src}, {drafted}."
                 + ("" if f["spec"] else " The spec is not yet changed to match.") + "\n")
        how = f"new, {f['status']}"
    rel = path.relative_to(repo).as_posix()
    changes.append({"path": rel, "before": before, "after": after})
    log = repo / "log.md"
    log_before = log.read_text(encoding="utf-8") if log.is_file() else "# Log\n"
    nxt = f["next"] or (f"unchanged: {log_next_question()}" if log_next_question() else "unchanged")
    entry = (f"## {f['date']} · {who} (Settle: {f['question']})\n\n"
             f"Touched: `{rel}`; `log.md`.\n\n"
             f"Decided (by whom): the author settled \"{f['question']}\" ({did}, {f['status']}): "
             f"{f['choice'].rstrip('.')}." + (f" {reason}" if reason else "") + f" ({src}, {drafted}.)\n\n"
             "Proposed, not adopted (by whom): none.\n\n"
             "Open: none new.\n\n"
             f"Next question: {nxt.rstrip('.')}.\n\n")
    head, sep, rest = log_before.partition("\n## ")
    log_after = (head.rstrip("\n") + "\n\n" + entry + "## " + rest) if sep else (log_before.rstrip("\n") + "\n\n" + entry)
    changes.append({"path": "log.md", "before": log_before, "after": log_after, "entry": entry})
    if not f["decision"]:
        labels = settle_label_change(repo, did, f)
        if labels:
            changes.insert(1, labels)
            entry_touched = f"Touched: `{rel}`; `labels.md`; `log.md`."
            changes[-1]["after"] = changes[-1]["after"].replace(f"Touched: `{rel}`; `log.md`.", entry_touched, 1)
            changes[-1]["entry"] = entry = entry.replace(f"Touched: `{rel}`; `log.md`.", entry_touched, 1)
    co = CFG["ai"].get(f["by"], {}).get("coauthor") or COAUTHORS.get(f["by"]) or (
        f"{f['by_name']} <noreply@example.com>" if f["by_name"] else "")
    message = (f"{SETTLE_SUBJECT}{f['question']}\n\n"
               f"Choice: {f['choice']}\n"
               + (f"Reason: {f['reason']}\n" if f["reason"] else "")
               + f"Decision: {rel} ({how})\n"
               + f"Source: {f['source'] or 'typed on the page'}\n\n"
               + f"Settled by the author with one tap on the page; {drafted}."
               + (f"\n\nCo-Authored-By: {co}" if co else ""))
    digest = hashlib.sha256(json.dumps([changes, message], ensure_ascii=False).encode()).hexdigest()[:16]
    return {"decision": did, "path": rel, "how": how, "changes": changes, "message": message,
            "entry": entry, "digest": digest, "fields": f}


def public_plan(plan: dict) -> dict:
    """The plan as the page shows it: each file's change as a diff, the new file in full."""
    shown = []
    for c in plan["changes"]:
        before = (c["before"] or "").splitlines(keepends=True)
        after = c["after"].splitlines(keepends=True)
        diff = "".join(difflib.unified_diff(before, after, "/dev/null" if c["before"] is None else f"a/{c['path']}",
                                            f"b/{c['path']}", n=1 if c["path"] == "log.md" else 2))
        shown.append({"path": c["path"], "new": c["before"] is None, "diff": diff,
                      "text": c["after"] if c["before"] is None else ""})
    return {**{k: v for k, v in plan.items() if k != "changes"}, "changes": shown}


def settle_label_change(repo: Path, did: str, f: dict) -> dict | None:
    """A new decision's line in labels.md, after the last line listing a decision of its scope. None when
    labels.md lists that scope another way (W1's choices sit in the decision table), so it is left alone."""
    path = repo / "labels.md"
    if not path.is_file():
        return None
    before = path.read_text(encoding="utf-8")
    lines = before.splitlines(keepends=True)
    pat = re.compile(rf"^(\s*)- \*\*{re.escape(f['scope'])}-\d+\*\*")
    hits = [(i, m.group(1)) for i, l in enumerate(lines) if (m := pat.match(l))]
    if not hits:
        return None
    at, indent = hits[-1]
    when = f"{dt.date.fromisoformat(f['date']).day} {dt.date.fromisoformat(f['date']).strftime('%B %Y')}"
    whose = (f"Proposed by {f['by_name']}; the author's ({when})" if f["by_name"] else f"The author's ({when})")
    choice = f["choice"].rstrip(".")
    line = f"{indent}- **{did}** {f['name'].replace('-', ' ')}: {choice[:1].lower() + choice[1:]}. {whose}.\n"
    lines.insert(at + 1, line)
    return {"path": "labels.md", "before": before, "after": "".join(lines)}


def settle_preview(body: dict) -> dict:
    return public_plan(settle_plan(settle_fields(body)))


def _push(repo: Path) -> tuple[bool, str]:
    r = _git(repo, "push", check=False)
    return r.returncode == 0, (r.stdout + r.stderr).strip()[-400:]


def commit_settle(body: dict) -> dict:
    """Write what the preview showed, if it still is what the preview showed; commit and push."""
    repo = research_dir()
    with exclusive("Settle"):
        pulled = _git(repo, "pull", "--ff-only", check=False)
        plan = settle_plan(settle_fields(body))
        if body.get("digest") != plan["digest"]:
            return {"ok": False, "changed": True, "plan": public_plan(plan),
                    "error": "The repository changed since the preview. Look at it again, then settle."}
        paths = [c["path"] for c in plan["changes"]]
        dirty = _git(repo, "status", "--porcelain", "--", *paths).stdout.strip()
        if dirty:
            raise AskError(f"Uncommitted changes in {', '.join(paths)} in {repo.name}. Commit or undo them first.")
        for c in plan["changes"]:
            p = repo / c["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(c["after"], encoding="utf-8")
        _git(repo, "add", "--", *paths)
        _git(repo, "commit", "-q", "-m", plan["message"], "--", *paths)
        sha = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
        pushed, out = _push(repo)
    invalidate_topic_index()
    return {"ok": True, "sha": sha, "repo": repo.name, "decision": plan["decision"], "path": plan["path"],
            "pushed": pushed, "push_out": "" if pushed else out,
            "pulled": pulled.returncode == 0}


def _inserted(before: str, after: str) -> str:
    """The text a settle inserted into log.md: what `after` has between the part it shares with `before`."""
    i = 0
    while i < min(len(before), len(after)) and before[i] == after[i]:
        i += 1
    j = 0
    while j < min(len(before), len(after)) - i and before[-1 - j] == after[-1 - j]:
        j += 1
    return after[i:len(after) - j]


def undo_settle(body: dict) -> dict:
    """Take a settle back with a new commit: remove its decision file (or restore the old one) and its log
    entry. Refuses when either was changed since, rather than guess."""
    repo = research_dir()
    sha = str(body.get("sha") or "")
    if not re.fullmatch(r"[0-9a-f]{4,40}", sha):
        raise AskError("No such settle.")
    with exclusive("Undo"):
        _git(repo, "pull", "--ff-only", check=False)
        full = _git(repo, "rev-parse", "--verify", f"{sha}^{{commit}}", check=False).stdout.strip()
        if not full:
            raise AskError(f"No commit {sha} in {repo.name}.")
        msg = _git(repo, "log", "-1", "--format=%B", full).stdout
        if not msg.startswith(SETTLE_SUBJECT):
            raise AskError(f"{sha} is not a settle.")
        if any(s["full"] == full and s["undone"] for s in list_settles()["settles"]):
            raise AskError("That settle is already undone.")
        question = msg.splitlines()[0][len(SETTLE_SUBJECT):]
        touched = []
        for line in _git(repo, "show", "--name-status", "--format=", full).stdout.splitlines():
            kind, _, rel = line.partition("\t")
            p = repo / rel
            now = p.read_text(encoding="utf-8") if p.is_file() else None
            was_after = _git(repo, "show", f"{full}:{rel}").stdout
            if rel in ("log.md", "labels.md"):
                was_before = _git(repo, "show", f"{full}^:{rel}").stdout
                block = _inserted(was_before, was_after)
                if not block or now is None or now.count(block) != 1:
                    raise AskError(f"{rel}'s lines for this settle were changed since. Undo it by hand.")
                touched.append((p, now.replace(block, "", 1)))
            elif now != was_after:
                raise AskError(f"{rel} was changed since the settle. Undo it by hand.")
            elif kind.startswith("A"):
                touched.append((p, None))
            else:
                touched.append((p, _git(repo, "show", f"{full}^:{rel}").stdout))
        for p, text in touched:
            if text is None:
                p.unlink()
            else:
                p.write_text(text, encoding="utf-8")
        rels = [p.relative_to(repo).as_posix() for p, _ in touched]
        _git(repo, "add", "-A", "--", *rels)
        _git(repo, "commit", "-q", "-m",
             f"{UNDO_SUBJECT}{question}\n\nTakes back the settle in {full[:7]}, at the author's tap on the page.\n\n"
             f"Settle-Undo: {full}", "--", *rels)
        new = _git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
        pushed, out = _push(repo)
    invalidate_topic_index()
    return {"ok": True, "sha": new, "pushed": pushed, "push_out": "" if pushed else out}


def list_settles() -> dict:
    """Every settle in the research repository's history, newest first, and whether it was undone."""
    repo = research_dir()
    raw = _git(repo, "log", "--grep", f"^{SETTLE_SUBJECT}", "--grep", f"^{UNDO_SUBJECT}",
               "--format=%H%x1f%h%x1f%as%x1f%B%x1e", check=False).stdout
    unpushed = set(_git(repo, "rev-list", "@{u}..HEAD", check=False).stdout.split())
    undone: dict[str, str] = {}
    out = []
    for rec in raw.split("\x1e"):
        if not rec.strip():
            continue
        full, short, date, msg = rec.strip("\n").split("\x1f", 3)
        if msg.startswith(UNDO_SUBJECT):
            m = re.search(r"(?m)^Settle-Undo:\s*([0-9a-f]{40})", msg)
            if m:
                undone.setdefault(m.group(1), short)
            continue
        if not msg.startswith(SETTLE_SUBJECT):
            continue
        fields = dict(re.findall(r"(?m)^(Choice|Reason|Decision|Source):\s*(.*)$", msg))
        dec = fields.get("Decision", "")
        src = fields.get("Source", "")
        out.append({"full": full, "sha": short, "date": date,
                    "question": msg.splitlines()[0][len(SETTLE_SUBJECT):],
                    "choice": fields.get("Choice", ""), "reason": fields.get("Reason", ""),
                    "path": dec.split(" ", 1)[0], "how": dec.partition(" (")[2].rstrip(")"),
                    "decision": (decision_re().match(Path(dec.split(" ", 1)[0]).name) or [None, ""])[1],
                    "source": src if src.startswith(CFG["chats_dir"] + "/") else "",
                    "pushed": full not in unpushed})
    for s in out:
        s["undo_sha"] = undone.get(s["full"], "")
        s["undone"] = bool(s["undo_sha"])
    seen = {s["path"] for s in out}
    out += [s for s in early_decisions(repo) if s["path"] not in seen]
    out.sort(key=lambda s: s["date"], reverse=True)
    return {"repo": repo.name, "settles": out}


_EARLY: dict = {}


def early_decisions(repo: Path) -> list[dict]:
    """Decision files written before settles existed, listed beside them: each with the commit that added it
    and, when an archived chat made that commit, the message it came from. They can't be undone from here."""
    head = _git(repo, "rev-parse", "HEAD", check=False).stdout.strip()
    stamp = (head, ARCHIVE.stat().st_mtime if ARCHIVE.is_dir() else 0)
    if _EARLY.get("stamp") == stamp:
        return _EARLY["list"]
    raw = _git(repo, "log", "--diff-filter=A", "--name-only", "--format=%x1e%H%x1f%h%x1f%as%x1f%s",
               "--", "decisions", check=False).stdout
    made_in: dict[str, str] = {}
    for f in ARCHIVE.glob("*/_activity.json") if ARCHIVE.is_dir() else []:
        with contextlib.suppress(ValueError, OSError):
            for ident, act in json.loads(f.read_text(encoding="utf-8")).items():
                for c in act.get("commits", []):
                    if c.get("repo") == repo.name:
                        made_in[c["sha"]] = f"{CFG['archive_dir']}/{f.parent.name}/{ident}"
    out = []
    for rec in raw.split("\x1e"):
        head_line, _, names = rec.strip("\n").partition("\n")
        if not head_line or head_line.count("\x1f") < 3:
            continue
        full, short, date, subject = head_line.split("\x1f", 3)
        if subject.startswith(SETTLE_SUBJECT):
            continue
        for name in names.split():
            p = repo / name
            m = decision_re().match(Path(name).name)
            if not m or not p.is_file():
                continue
            meta, body = read_note(p)
            claim = next((b for b in body.split("\n\n") if b.strip()), "")
            claim = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", claim)  # plain text: the card escapes Markdown
            claim = re.sub(r"\*\*(Claim|Choice)\.\*\*\s*", "", claim).replace("**", "").replace("*", "").strip()
            out.append({"full": full, "sha": short, "date": meta.get("date") or date,
                        "question": meta.get("question", "").strip('"') or m.group(1),
                        "choice": (claim[:280] + "…") if len(claim) > 280 else claim,
                        "reason": f"Decided by {meta['decided_by']}." if meta.get("decided_by") else "",
                        "path": name, "how": f"before settles · {meta.get('status', '')}".rstrip(" ·"),
                        "decision": m.group(1), "source": made_in.get(short, ""), "pushed": True,
                        "undo_sha": "", "undone": False, "early": True})
    _EARLY.update(stamp=stamp, list=out)
    return out


def settle_options() -> dict:
    """What the settle form offers: scopes for a new decision, and the decisions a settle can update."""
    files = decision_files()
    decs = []
    for did, p in files.items():
        meta, _ = read_note(p)
        decs.append({"id": did, "status": meta.get("status", ""), "question": meta.get("question", "")})
    return {"scopes": settle_scopes(files), "decisions": decs, "next_question": log_next_question(),
            "next_ids": {s: next_decision_id(s, files) for s in settle_scopes(files)}}


def settles_in_chat(chat: str) -> dict[str, dict]:
    """The live (not undone) settles made from a chat's messages, by message id."""
    with contextlib.suppress(AskError):
        prefix = f"{CFG['chats_dir']}/{chat}/"
        return {s["source"][len(prefix):]: s for s in reversed(list_settles()["settles"])
                if s["source"].startswith(prefix) and not s["undone"]}
    return {}


# ---------------------------------------------------------------- what a reply did in the repositories

def git_out(repo: str, *args: str) -> str:
    target = VAULT if repo == "." else (VAULT / repo)
    r = run_git(target, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def repo_snapshot() -> dict:
    snap = {}
    for repo in CFG["repos"]:
        if (VAULT / repo / ".git").exists():
            snap[repo] = {"head": git_out(repo, "rev-parse", "HEAD"),
                          "dirty": git_out(repo, "status", "--porcelain").splitlines()}
    ws = CFG.get("workshop")
    todo = VAULT / ws / "todo.md" if ws else None
    snap["_todo"] = [l for l in todo.read_text(encoding="utf-8").splitlines()
                     if l.startswith("- ")] if todo and todo.is_file() else []
    return snap


def repo_activity(before: dict, after: dict) -> dict:
    act: dict = {}
    for repo, a in after.items():
        if repo == "_todo" or repo not in before:
            continue
        b = before[repo]
        if a["head"] != b["head"] and b["head"]:
            log = git_out(repo, "log", "--format=%h %s", f"{b['head']}..{a['head']}")
            for line in reversed(log.splitlines()):
                sha, _, subject = line.partition(" ")
                act.setdefault("commits", []).append({"repo": repo, "sha": sha, "subject": subject})
        new_dirty = [l[3:] for l in a["dirty"] if l not in b["dirty"]]
        if new_dirty:
            act.setdefault("uncommitted", {})[repo] = new_dirty
        if a["head"] != b["head"]:
            ahead = git_out(repo, "rev-list", "--count", "@{u}..HEAD")
            if ahead and ahead != "0":
                act.setdefault("unpushed", {})[repo] = int(ahead)
    added = [l for l in after["_todo"] if l not in before["_todo"]]
    removed = [l for l in before["_todo"] if l not in after["_todo"]]
    if added:
        act["todo_added"] = added
    if removed:
        act["todo_removed"] = removed
    return act


def activity_file(chat: str) -> Path:
    return chat_folder(chat, writable=False) / "_activity.json"


def load_activity(chat: str) -> dict:
    f = activity_file(chat)
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    except ValueError:
        return {}


def save_activity(chat: str, ident: str, act: dict | None) -> None:
    if is_archived(chat):
        return
    acts = load_activity(chat)
    if act:
        acts[ident] = act
    else:
        acts.pop(ident, None)
    if acts:
        activity_file(chat).write_text(json.dumps(acts, indent=1, ensure_ascii=False), encoding="utf-8")
    elif activity_file(chat).exists():
        activity_file(chat).unlink()


def steps_file(chat: str, ident: str) -> Path:
    return chat_folder(chat, writable=False) / "_steps" / f"{ident}.json"


def save_steps(chat: str, ident: str, steps: list[dict], seconds: float) -> None:
    if is_archived(chat):
        return
    if steps and steps[-1].get("kind") == "text" and not steps[-1].get("sub"):
        steps = steps[:-1]
    steps = [s for s in steps if s.get("kind") == "tool" or (s.get("text") or "").strip()]
    if not steps:
        return
    f = steps_file(chat, ident)
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps({"seconds": round(seconds), "steps": steps}, ensure_ascii=False), encoding="utf-8")


def load_steps(chat: str, ident: str) -> dict:
    if not ident.isdigit():
        return {}
    f = steps_file(chat, ident)
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else {}
    except ValueError:
        return {}


def steps_summary(chat: str) -> dict[str, dict]:
    out = {}
    folder = chat_folder(chat, writable=False) / "_steps"
    for f in folder.glob("*.json") if folder.is_dir() else []:
        kept = load_steps(chat, f.stem)
        steps = kept.get("steps") or []
        out[f.stem] = {"tools": sum(s.get("kind") == "tool" for s in steps),
                       "thinking": any(s.get("kind") == "thinking" for s in steps),
                       "texts": sum(s.get("kind") == "text" for s in steps),
                       "seconds": kept.get("seconds")}
    return out


def describe_activity(act: dict) -> str:
    lines = [f"Committed in {c['repo']}: {c['sha']} {c['subject']}" for c in act.get("commits", [])]
    lines += [f"Left uncommitted in {r}: {', '.join(p)}" for r, p in act.get("uncommitted", {}).items()]
    lines += [f"Not pushed in {r}: {n} commit(s)" for r, n in act.get("unpushed", {}).items()]
    return "\n".join(lines)


# ---------------------------------------------------------------- notation

def pack_keys() -> list[dict]:
    f = CFG.get("notation_pack")
    if not f or not (VAULT / f).exists():
        return []
    pack = json.loads((VAULT / f).read_text(encoding="utf-8"))
    tabs = []
    for cat in pack.get("categories", []):
        keys = [{"insert": k, "label": ""} if isinstance(k, str) else
                {"insert": k.get("insert", ""), "label": k.get("label", "")} for k in cat.get("keys", [])]
        if keys:
            tabs.append({"name": cat.get("name", ""), "rules": bool(cat.get("rules")), "keys": keys})
    return tabs


def pack_macros() -> dict[str, str]:
    f = CFG.get("notation_pack")
    if not f or not (VAULT / f).exists():
        return {}
    pack = json.loads((VAULT / f).read_text(encoding="utf-8"))
    macros: dict[str, str] = {}
    for cat in pack.get("categories", []):
        m = cat.get("macros") or []
        items = m.items() if isinstance(m, dict) else ((x["name"], x["def"]) for x in m)
        for name, body in items:
            macros[name] = body
    return macros


def write_preamble() -> bool:
    macros = pack_macros()
    if not macros:
        return False
    lines = ["% Written by the branch tool (.branch/branch.py) from the notation pack whenever the pack",
             "% changes. Edits here are overwritten; reload Obsidian to see a change.", ""]
    for name, body in macros.items():
        n = max((int(d) for d in re.findall(r"#(\d)", body)), default=0)
        lines.append(f"\\newcommand{{{name}}}" + (f"[{n}]" if n else "") + f"{{{body}}}")
    text = "\n".join(lines) + "\n"
    out = VAULT / "preamble.sty"
    if out.is_file() and out.read_text(encoding="utf-8") == text:
        return False
    out.write_text(text, encoding="utf-8")
    return True


# ---------------------------------------------------------------- scratch copies, for testing the tool

def make_scratch(dest: Path | None, stub: bool, tool_src: Path | None = None, copy_chats: bool = False,
                 port: int = 0, extra_toml: str = "") -> Path:
    """A throwaway copy of the vault. A trial copy passes the staged tool as tool_src and copies the chats."""
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    tool_src = tool_src or TOOL_DIR
    dest = (dest or Path(tempfile.gettempdir()) / f"branch-scratch-{stamp}").resolve()
    if dest.exists():
        raise SystemExit(f"{dest} already exists. Pick another folder.")
    if VAULT in (dest, *dest.parents):
        raise SystemExit("Make the scratch copy outside the vault.")
    dest.mkdir(parents=True)
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "Start here.md", "preamble.sty", ".gitignore"):
        if (VAULT / name).is_file():
            shutil.copy2(VAULT / name, dest / name)
    if (VAULT / "templates").is_dir():
        shutil.copytree(VAULT / "templates", dest / "templates")
    shutil.copytree(tool_src, dest / ".branch",
                    ignore=shutil.ignore_patterns("runs", "__pycache__", "scratch.toml", "lan-key",
                                                  "editor-usage.jsonl", "desk"))
    if copy_chats:
        for d in (CFG["chats_dir"], CFG["archive_dir"]):
            if (VAULT / d).is_dir():
                shutil.copytree(VAULT / d, dest / d)
        if (TOOL_DIR / "desk").is_dir() and os.access(TOOL_DIR / "desk", os.R_OK | os.X_OK):
            shutil.copytree(TOOL_DIR / "desk", dest / ".branch" / "desk")
    (dest / CFG["chats_dir"]).mkdir(exist_ok=True)
    for repo in CFG["repos"]:
        if (VAULT / repo / ".git").exists():
            subprocess.run(["git", "clone", "--quiet", "--local", "--no-hardlinks", str(VAULT / repo), str(dest / repo)], check=True)
            run_git(dest / repo, "remote", "set-url", "--push", "origin", "no-push-from-a-scratch-copy", check=True)
            st = run_git(VAULT / repo, "status", "--porcelain", "-uall", check=True)
            for line in st.stdout.splitlines():
                rel = line[3:].strip().strip('"')
                src_f, dst_f = VAULT / repo / rel, dest / repo / rel
                if src_f.is_file():
                    dst_f.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_f, dst_f)
                elif not src_f.exists() and dst_f.is_file():
                    dst_f.unlink()
    (dest / ".branch" / "scratch.toml").write_text(
        f"# This folder is a scratch copy of {VAULT}, made {stamp}.\n"
        f"port = {port or CFG['port'] + 34}\n" + ("stub = true\n" if stub else "") + extra_toml, encoding="utf-8")
    return dest


def add_example(dest: Path) -> None:
    """Put the made-up example project (.branch/example/) into a scratch copy, each folder as a git repository of
    its own, and point the copy's config.toml at it. This is how the research features can be tried and tested."""
    src = TOOL_DIR / "example"
    for name in ("research", "workshop"):
        shutil.copytree(src / name, dest / name)
        run_git(dest / name, "init", "--quiet", "-b", "main", check=True)
        run_git(dest / name, "config", "user.name", "Example author", check=True)
        run_git(dest / name, "config", "user.email", "author@example.invalid", check=True)
        run_git(dest / name, "add", "-A", check=True)
        run_git(dest / name, "commit", "--quiet", "-m", "The example project", check=True)
        run_git(dest / name, "remote", "add", "origin", "no-push-from-a-scratch-copy", check=True)
        run_git(dest / name, "config", "branch.main.remote", "origin", check=True)
        run_git(dest / name, "config", "branch.main.merge", "refs/heads/main", check=True)
    extra = (src / "config-example.toml").read_text(encoding="utf-8")
    keys = set(tomllib.loads(extra))
    cfg = dest / ".branch" / "config.toml"
    kept, top = [], True
    for line in cfg.read_text(encoding="utf-8").splitlines():
        top = top and not line.startswith("[")
        if not (top and line.split("=", 1)[0].strip() in keys):
            kept.append(line)
    cfg.write_text(extra + "\n" + "\n".join(kept) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- tool versions: staging, Try, Promote, Roll back

# An AI working on the tool edits a separate checkout of the vault repository (the staging checkout, on its
# own branch), never the live .branch/. You try that version with the page's Try button (a trial copy:
# the staged tool on a copy of your chats, on the next port), then promote it (its .branch/ becomes the live
# one, as one commit) or roll back the last promotion. Only .branch/ moves; nothing else in the vault does.
STARTED = dt.datetime.now().isoformat(timespec="seconds")
TRIAL_FILE = RUNS / "trial.json"
_versions_lock = threading.Lock()


def versions_cfg() -> dict:
    v = CFG.get("versions", {})
    d = Path(v.get("staging_dir") or ".branch-staging").expanduser()  # hidden from Obsidian, ignored by git
    return {"dir": d if d.is_absolute() else (VAULT / d).resolve(), "branch": v.get("branch") or "tool-staging"}


def git_run(where: Path, *args: str) -> subprocess.CompletedProcess:
    return run_git(where, *args)


def _say(r: subprocess.CompletedProcess) -> str:
    return (r.stdout + r.stderr).strip()


def live_out(*args: str) -> str:
    """git in the checkout that holds the live tool (the vault itself, unless the page has its own clone)."""
    r = run_git(LIVE, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def separate_live() -> bool:
    return LIVE.resolve() != VAULT.resolve()


def fetch_from_workspace(dest: Path, src: Path, *refspecs: str) -> subprocess.CompletedProcess:
    """Fetch into one of the page's own repositories from one of the agent's. The agent's side
    (git-upload-pack) runs as the agent, so nothing it planted in its repository runs as the page."""
    upload = shlex.join(as_agent(["git-upload-pack"]))
    return run_git(dest, "-c", "protocol.file.allow=always", "-c", "transfer.fsckObjects=true",
                   "fetch", "--quiet", "--no-tags", f"--upload-pack={upload}", str(src), *refspecs)


def staging_ref() -> str:
    """Where the live checkout sees the staging branch: the branch itself, or a copy fetched from the workspace."""
    br = versions_cfg()["branch"]
    if not separate_live():
        return br
    r = fetch_from_workspace(LIVE, VAULT, f"+refs/heads/{br}:refs/staging/{br}")
    if r.returncode:
        raise AskError(f"Couldn't read the staging branch from the workspace: {_say(r)}")
    return f"refs/staging/{br}"


def workspace_has_live_head(d: Path) -> str:
    """Make the live tool's HEAD commit available in the workspace's repository (d), and return its sha."""
    head = live_out("rev-parse", "HEAD")
    if separate_live():
        r = run_git(d, "-c", "protocol.file.allow=always", "fetch", "--quiet", "--no-tags", str(LIVE), "HEAD")
        if r.returncode:
            raise AskError(f"Staging couldn't read the live tool's commits: {_say(r)}")
    return head


def setup_staging() -> dict:
    """Make the staging checkout if it isn't there: a git worktree of the vault, showing .branch/ and the top files."""
    vc = versions_cfg()
    d, br = vc["dir"], vc["branch"]
    if (d / ".git").exists():
        return versions_status()
    if not (VAULT / ".git").exists():
        raise AskError("The vault is not a git repository, so it can't have a staging branch.")
    if d.exists():
        raise AskError(f"{d} already exists and is not a staging checkout. Move it away first.")
    if git_run(VAULT, "rev-parse", "--verify", "--quiet", f"refs/heads/{br}").returncode == 0:
        add = ["worktree", "add", "--no-checkout", str(d), br]
    elif git_run(VAULT, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{br}").returncode == 0:
        add = ["worktree", "add", "--no-checkout", "--track", "-b", br, str(d), f"origin/{br}"]
    else:
        add = ["worktree", "add", "--no-checkout", "-b", br, str(d), "HEAD"]
    r = git_run(VAULT, *add)
    if r.returncode:
        raise AskError(f"Couldn't make the staging checkout: {_say(r)}")
    for args in (("sparse-checkout", "set", ".branch"), ("checkout", br)):
        r = git_run(d, *args)
        if r.returncode:
            raise AskError(f"Couldn't fill the staging checkout: {_say(r)}")
    return versions_status()


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, TypeError):
        return False
    with contextlib.suppress(OSError):  # a finished child that nobody waited for is not running
        if Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].startswith("Z"):
            return False
    return True


def remove_tree(d: str | Path) -> None:
    """Delete a throwaway copy: as the agent when the agent made it."""
    if not d:
        return
    if RUN_AS and in_workspace(Path(d)):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(as_agent(["rm", "-rf", "--", str(d)]), capture_output=True, timeout=120)
    shutil.rmtree(d, ignore_errors=True)


def _trial() -> dict | None:
    with contextlib.suppress(OSError, ValueError):
        t = json.loads(TRIAL_FILE.read_text(encoding="utf-8"))
        if _pid_alive(t.get("pid", 0)):
            return t
        remove_tree(t.get("dir", ""))
        TRIAL_FILE.unlink(missing_ok=True)
    return None


def auto_restart() -> bool:
    """Whether a promoted version goes live by itself: the page restarts itself (host.toml's self_restart,
    under a system service that starts it again), or the branch-page user service watches this vault."""
    if CFG.get("scratch"):
        return False
    if HOST.get("self_restart"):
        return True
    if not shutil.which("systemctl"):
        return False
    r = subprocess.run(["systemctl", "--user", "is-active", "branch-page", "branch-page-reload.path"],
                       capture_output=True, text=True)
    if r.stdout.split() != ["active", "active"]:
        return False
    wd = subprocess.run(["systemctl", "--user", "show", "branch-page", "-p", "WorkingDirectory", "--value"],
                        capture_output=True, text=True).stdout.strip()
    return bool(wd) and Path(wd).resolve() == VAULT


PROMOTED, ROLLED_BACK = "Promoted to live as ", "Rolled back live to "


def staged_commits(br: str) -> list[dict]:
    """Staging's own commits that aren't live: back to the last promotion (a roll-back reopens the one before it)."""
    out = live_out("log", "--first-parent", "-200", "--format=%h%x09%cI%x09%P%x09%s", br, "^HEAD")
    found, reopened = [], 0
    for line in out.splitlines():
        sha, when, parents, subject = (line.split("\t", 3) + ["", "", "", ""])[:4]
        if subject.startswith(ROLLED_BACK):
            reopened += 1
        elif subject.startswith(PROMOTED):
            if not reopened:
                break
            reopened -= 1
        elif len(parents.split()) == 1:
            if separate_live() and not live_out("diff-tree", "--no-commit-id", "--name-only", "-r", sha, "--", ".branch"):
                continue  # the workspace's own commits (chats) that the live clone hasn't seen
            found.append({"sha": sha, "when": when, "subject": subject})
    return found


def _dirty(where: Path) -> list[str]:
    """Files under .branch/ with changes that aren't committed."""
    return [l[3:] for l in git_run(where, "status", "--porcelain", "-uall", "--", ".branch").stdout.splitlines()]


def versions_status() -> dict:
    vc = versions_cfg()
    d, br = vc["dir"], vc["branch"]
    st: dict = {"started": STARTED, "staging_dir": str(d), "branch": br, "git": (LIVE / ".git").exists(),
                "trial_mode": bool(CFG.get("trial")), "live_port": CFG.get("live_port", 0),
                "auto_restart": auto_restart(), "busy": _busy.locked()}
    if not st["git"]:
        return st
    st["live_sha"] = live_out("log", "-1", "--format=%h", "--", ".branch")
    st["live_dirty"] = _dirty(LIVE)
    tags = live_out("tag", "--list", "tool-before-*", "--sort=-refname").splitlines()
    st["rollback"] = None
    if tags:
        st["rollback"] = {"tag": tags[0], "sha": live_out("rev-parse", "--short", tags[0]),
                          "promoted": tags[0][len("tool-before-"):]}
    st["staging"] = (d / ".git").exists()
    if st["staging"]:
        ref = staging_ref()
        st["staging_sha"] = live_out("rev-parse", "--short", ref)
        st["staging_dirty"] = _dirty(d)
        st["files"] = live_out("diff", "--name-only", f"HEAD...{ref}", "--", ".branch").splitlines()
        st["changes"] = staged_commits(ref) if st["files"] else []
        st["behind"] = run_git(LIVE, "diff", "--quiet", f"{ref}...HEAD", "--", ".branch").returncode != 0
    st["trial"] = _trial()
    return st


def update_staging() -> dict:
    """Bring live tool changes made since staging branched off into the staging branch (a merge)."""
    st = versions_status()
    if not st.get("staging"):
        raise AskError("There is no staging checkout yet.")
    if st["staging_dirty"]:
        raise AskError("Staging has edits that aren't committed. Ask the AI working on it to commit them first.")
    d = versions_cfg()["dir"]
    r = git_run(d, "merge", "--no-edit", workspace_has_live_head(d))
    if r.returncode:
        files = git_run(d, "diff", "--name-only", "--diff-filter=U").stdout.split()
        git_run(d, "merge", "--abort")
        raise AskError("The live tool and staging both changed the same lines"
                       + (f" ({', '.join(files)})" if files else "") + ". Nothing was changed. "
                       "Ask an AI to merge master into the staging branch in " + str(d) + ".")
    return versions_status()


def _launch_detached(cmd: list[str], cwd: Path, log: Path) -> int:
    """Start cmd in its own session, not as this page's child (so the page doesn't count as busy), and return its pid."""
    starter = ("import subprocess,sys\n"
               "p=subprocess.Popen(sys.argv[3:],cwd=sys.argv[1],stdout=open(sys.argv[2],'ab'),stderr=subprocess.STDOUT,"
               "stdin=subprocess.DEVNULL,start_new_session=True)\nprint(p.pid)")
    r = subprocess.run([sys.executable, "-c", starter, str(cwd), str(log), *cmd], capture_output=True, text=True, timeout=30)
    return int(r.stdout.strip())


def stop_trial() -> dict:
    t = _trial()
    if t:
        with contextlib.suppress(OSError):
            os.killpg(t["pid"], signal.SIGINT)
        for _ in range(30):
            if not _pid_alive(t["pid"]):
                break
            time.sleep(0.1)
        else:
            with contextlib.suppress(OSError):
                os.killpg(t["pid"], signal.SIGKILL)
        if RUN_AS:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(as_agent(["pkill", "-KILL", "-s", str(t["pid"])]), capture_output=True, timeout=10)
        remove_tree(t["dir"])
        TRIAL_FILE.unlink(missing_ok=True)
    return versions_status()


def start_trial(real_ais: bool, host: str = "", scheme: str = "http") -> dict:
    """Serve the staged tool on the next port, on a fresh copy of the chats. Returns where to open it."""
    if CFG.get("trial"):
        raise AskError("This page is itself a trial copy.")
    st = versions_status()
    if not st.get("staging"):
        raise AskError("There is no staging checkout yet.")
    if not st["files"] and not st["staging_dirty"]:
        raise AskError("Staging matches the live tool, so there is no new version to try.")
    stop_trial()
    port = CFG["port"] + 1
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", port)) == 0:
            raise AskError(f"Something else is using port {port}.")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = Path(tempfile.gettempdir()) / f"branch-trial-{stamp}"
    extra = f"trial = true\nlive_port = {CFG['port']}\n"
    tool_src = versions_cfg()["dir"] / ".branch"
    if RUN_AS:
        # The trial is code an AI wrote: it runs as the agent, on a copy the agent makes.
        r = subprocess.run(as_agent(["env", f"BRANCHES_VAULT={VAULT}", sys.executable, str(TOOL_DIR / "branch.py"),
                                     "trial-copy", str(dest), "--tool-src", str(tool_src), "--port", str(port),
                                     "--live-port", str(CFG["port"]), *([] if real_ais else ["--stub"])]),
                           capture_output=True, text=True, timeout=600)
        if r.returncode:
            remove_tree(dest)
            raise AskError("Couldn't make the trial copy:\n" + _say(r)[-1500:])
        RUNS.mkdir(exist_ok=True)
        log = RUNS / "trial-serve.log"
        log.write_text("", encoding="utf-8")
        lan = False
        pid = _launch_detached(as_agent([sys.executable, ".branch/branch.py", "serve"]), dest, log)
    else:
        dest = make_scratch(dest, stub=not real_ais, tool_src=tool_src, copy_chats=True, port=port, extra_toml=extra)
        lan = _lan["key"] is not None
        if lan:
            (dest / ".branch" / "lan-key").write_text(_lan["key"] + "\n", encoding="utf-8")
            (dest / ".branch" / "lan-key").chmod(0o600)
        (dest / ".branch" / "runs").mkdir(exist_ok=True)
        log = dest / ".branch" / "runs" / "serve.log"
        pid = _launch_detached([sys.executable, ".branch/branch.py", "serve", *(["--lan"] if lan else [])], dest, log)
    t = {"pid": pid, "dir": str(dest), "port": port, "stub": not real_ais, "sha": st["staging_sha"],
         "dirty": bool(st["staging_dirty"]), "started": stamp}
    RUNS.mkdir(exist_ok=True)
    TRIAL_FILE.write_text(json.dumps(t), encoding="utf-8")
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=2):
                break
        except OSError:
            if not _pid_alive(pid):
                tail = log.read_text(encoding="utf-8", errors="replace")[-1500:] if log.is_file() else ""
                stop_trial()
                raise AskError("The staged version didn't start:\n" + tail.strip())
            time.sleep(0.1)
    return {**versions_status(), "url": trial_url(host, scheme)}


def trial_url(host: str = "", scheme: str = "http") -> str:
    """Where this device opens the trial page: the scheme and host it reached this page by, the trial's port, and any key."""
    t = _trial()
    if not t:
        raise AskError("The new version isn't running. Tap Try new version.")
    sp = urllib.parse.urlsplit(f"//{host}") if host else None
    hostname = (sp.hostname if sp and sp.hostname else "") or "localhost"
    host_fmt = f"[{hostname}]" if ":" in hostname else hostname
    sch = "https" if scheme == "https" else "http"
    return f"{sch}://{host_fmt}:{t['port']}/" + (f"?key={_lan['key']}" if _lan["key"] else "")


def _need_clean_live(what: str) -> None:
    dirty = _dirty(LIVE)
    if dirty:
        raise AskError(f"The live tool has changes that aren't committed ({', '.join(dirty[:4])}"
                       f"{'…' if len(dirty) > 4 else ''}), so {what} would mix them in. Commit or drop them first.")


def _commit_tool_on_github(source: str, message: str) -> dict:
    """The page's own clone: build the commit on top of GitHub's branch (which has the workspace's chat commits),
    with .branch/ taken from source and every other path as GitHub has it, push it, then make it the live tool.
    The live tool changes only here: whatever the workspace's .branch/ holds never goes live by itself."""
    br = live_out("rev-parse", "--abbrev-ref", "HEAD") or "master"
    f = gate_git(LIVE, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{br}")
    base = live_out("rev-parse", "FETCH_HEAD") if f.returncode == 0 else live_out("rev-parse", "HEAD")
    tree_b = live_out("rev-parse", f"{source}:.branch")
    if not base or not tree_b:
        raise AskError(f"Couldn't read the version to make live ({source}). Nothing was changed.")
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index")}
        steps = (("read-tree", base), ("rm", "-r", "-q", "--cached", "--ignore-unmatch", ".branch"),
                 ("read-tree", "--prefix=.branch/", tree_b))
        for args in steps:
            r = run_git(LIVE, *args, env=env)
            if r.returncode:
                raise AskError(f"git {args[0]} failed; nothing was changed: {_say(r)}")
        tree = run_git(LIVE, "write-tree", env=env).stdout.strip()
    c = run_git(LIVE, "commit-tree", tree, "-p", base, "-m", message)
    if c.returncode:
        raise AskError(f"git commit-tree failed; nothing was changed: {_say(c)}")
    commit = c.stdout.strip()
    push = gate_git(LIVE, "push", "--quiet", "origin", f"{commit}:refs/heads/{br}")
    r = run_git(LIVE, "reset", "--quiet", "--hard", commit)
    if r.returncode:
        raise AskError(f"Couldn't switch the live tool: {_say(r)}")
    if push.returncode == 0:
        with contextlib.suppress(AskError):
            refresh_mirror(".")
    return {"sha": commit[:7], "pushed": push.returncode == 0, "push_out": _say(push) if push.returncode else ""}


def _commit_tool(source: str, message: str) -> dict:
    """Make the live .branch/ match source, commit only that, and push. Returns what happened."""
    if separate_live():
        return _commit_tool_on_github(source, message)
    for args in (("restore", f"--source={source}", "--staged", "--worktree", "--", ".branch"),
                 ("commit", "--quiet", "-m", message, "--", ".branch")):
        r = git_run(LIVE, *args)
        if r.returncode:
            git_run(LIVE, "restore", "--source=HEAD", "--staged", "--worktree", "--", ".branch")
            raise AskError(f"git {args[0]} failed, and the live tool was left as it was: {_say(r)}")
    sha = live_out("rev-parse", "--short", "HEAD")
    if not live_out("remote"):
        return {"sha": sha, "pushed": False, "push_out": "no remote"}
    push = git_run(LIVE, "push", "--quiet", "origin", "HEAD")
    return {"sha": sha, "pushed": push.returncode == 0, "push_out": _say(push) if push.returncode else ""}


def _mark_staging_synced(subject: str) -> None:
    """Record live HEAD as merged into staging without changing staging's files, so it isn't shown as behind."""
    d = versions_cfg()["dir"]
    if (d / ".git").exists():
        head = workspace_has_live_head(d)
        git_run(d, "merge", "-s", "ours", "--no-edit", "-m", subject + head[:7], head)


def promote() -> dict:
    with _versions_lock:
        st = versions_status()
        if not st.get("staging"):
            raise AskError("There is no staging checkout yet.")
        if st["staging_dirty"]:
            raise AskError("Staging has edits that aren't committed. Ask the AI working on it to commit them first.")
        if not st["files"]:
            raise AskError("Staging has nothing the live tool doesn't already have.")
        if st["behind"]:
            raise AskError("The live tool changed since staging branched off. Tap Update staging first, then try it again.")
        _need_clean_live("promoting")
        if _busy.locked():
            raise AskError("A reply is running. Promote once it finishes.")
        stop_trial()
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        git_run(LIVE, "tag", f"tool-before-{stamp}", "HEAD")
        br, ch = st["branch"], st["changes"]
        subject = (ch[0]["subject"] + (f" (and {len(ch) - 1} more)" if len(ch) > 1 else "")) if ch else "staged changes"
        try:
            done = _commit_tool(staging_ref(), f"Promote tool version {st['staging_sha']} from {br}: {subject}\n\n"
                                    f"Promoted from the page by {CFG['author']}. Files: {', '.join(st['files'])}")
        except AskError:
            git_run(LIVE, "tag", "-d", f"tool-before-{stamp}")
            raise
        _mark_staging_synced(PROMOTED)
        restart_soon()
        return {**versions_status(), "done": done}


def rollback() -> dict:
    with _versions_lock:
        st = versions_status()
        rb = st.get("rollback")
        if not rb:
            raise AskError("There is no earlier promotion to roll back.")
        _need_clean_live("rolling back")
        if _busy.locked():
            raise AskError("A reply is running. Roll back once it finishes.")
        done = _commit_tool(rb["tag"], f"Roll back the tool to {rb['sha']}\n\n"
                                       f"Rolled back from the page by {CFG['author']}, undoing the promotion after {rb['tag']}.")
        git_run(LIVE, "tag", "-d", rb["tag"])
        _mark_staging_synced(ROLLED_BACK)  # staging keeps the rolled-back version, to fix and try again
        restart_soon()
        return {**versions_status(), "done": done}


def restart_soon() -> None:
    """With self_restart (host.toml), end this page a moment after a promote or roll-back, once the new
    version loads, so its service starts the new one. Nothing watches the files any more: only a tap
    makes new code live."""
    if not HOST.get("self_restart") or CFG.get("scratch"):
        return
    r = subprocess.run([sys.executable, str(TOOL_DIR / "branch.py"), "--help"], capture_output=True, text=True,
                       timeout=60, env={**os.environ, "BRANCHES_HOST": ""})
    if r.returncode:
        raise AskError("The new version doesn't load, so the page keeps running the old one. Roll back, then "
                       "ask an AI to fix it:\n" + _say(r)[-800:])

    def later():
        while _busy.locked():
            time.sleep(1)
        time.sleep(1.5)
        os._exit(0)
    threading.Thread(target=later, daemon=True).start()


# ---------------------------------------------------------------- testing the staged tool (for AIs working on it)

# Both run the staged tool in a throwaway copy of the vault under /tmp, with stand-in AIs, so a reply can
# check its own work. The copy is deleted afterwards. Neither touches the live page, chats or repositories.
DEVICES = {"phone": (360, 592), "tablet": (980, 1376), "laptop": (1226, 844)}

SHOTS_SCRIPT = r"""
import json, sys
from playwright.sync_api import sync_playwright
job = json.loads(sys.argv[1])
with sync_playwright() as pw:
    b = pw.chromium.launch()
    for name, (w, h) in job["sizes"].items():
        pg = b.new_page(viewport={"width": w, "height": h})
        pg.goto(job["url"]); pg.wait_for_timeout(job["wait"])
        n = 0
        pg.screenshot(path=f"{job['out']}/{name}-{n}.png"); print(f"{job['out']}/{name}-{n}.png", flush=True)
        for sel in job["clicks"]:
            n += 1
            try:
                pg.click(sel, timeout=5000); pg.wait_for_timeout(job["wait"])
            except Exception as e:
                print(f"{name}: couldn't click {sel!r}: {str(e).splitlines()[0]}", flush=True)
            pg.screenshot(path=f"{job['out']}/{name}-{n}.png"); print(f"{job['out']}/{name}-{n}.png", flush=True)
        pg.close()
    b.close()
"""


def _staged_copy(tag: str, port: int = 0, copy_chats: bool = False) -> Path:
    setup_staging()
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    return make_scratch(Path(tempfile.gettempdir()) / f"branch-{tag}-{stamp}", stub=True,
                        tool_src=versions_cfg()["dir"] / ".branch", copy_chats=copy_chats, port=port)


def test_staging(timeout_min: int = 15) -> int:
    """Run the staged tool's test suite (test_branch.py) in a throwaway copy. Returns its exit code."""
    dest = _staged_copy("stagetest")
    print(f"Testing the staged tool ({git_out('.', 'rev-parse', '--short', versions_cfg()['branch'])}"
          f"{', with uncommitted edits' if _dirty(versions_cfg()['dir']) else ''}) in {dest}", flush=True)
    try:
        r = subprocess.run([sys.executable, str(dest / ".branch" / "test_branch.py")], cwd=dest,
                           timeout=timeout_min * 60, stdin=subprocess.DEVNULL)
        print("Passed." if r.returncode == 0 else f"Failed (exit {r.returncode}).", flush=True)
        return r.returncode
    except subprocess.TimeoutExpired:
        print(f"Stopped after {timeout_min} minutes.", flush=True)
        return 124
    finally:
        shutil.rmtree(dest, ignore_errors=True)


def shots_staging(clicks: list[str], sizes: list[str], wait_ms: int = 800) -> int:
    """Screenshot the staged page at phone, tablet and laptop sizes, on a copy of your chats, clicking selectors in turn."""
    py = Path(CFG.get("versions", {}).get("playwright_python") or "~/.venvs/branch-dev/bin/python").expanduser()
    if not py.is_file():
        raise AskError(f"No Playwright at {py}. Set [versions] playwright_python in config.toml.")
    bad = [x for x in sizes if x not in DEVICES]
    if bad:
        raise AskError(f"Unknown size {bad[0]!r}: use {', '.join(DEVICES)}.")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    dest = _staged_copy("stageshots", port=port, copy_chats=True)
    out = RUNS / "shots" / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    for old in sorted((RUNS / "shots").iterdir())[:-10]:  # keep the last ten sets
        shutil.rmtree(old, ignore_errors=True)
    (dest / ".branch" / "runs").mkdir(exist_ok=True)
    log = dest / ".branch" / "runs" / "serve.log"
    pid = _launch_detached([sys.executable, ".branch/branch.py", "serve"], dest, log)
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=2):
                    break
            except OSError:
                if not _pid_alive(pid):
                    print("The staged page didn't start:\n" + log.read_text(encoding="utf-8", errors="replace")[-1500:])
                    return 1
                time.sleep(0.1)
        job = {"url": f"http://127.0.0.1:{port}/", "out": str(out), "clicks": clicks, "wait": wait_ms,
               "sizes": {k: DEVICES[k] for k in (sizes or DEVICES)}}
        r = subprocess.run([str(py), "-c", SHOTS_SCRIPT, json.dumps(job)], timeout=600, stdin=subprocess.DEVNULL)
        errors = log.read_text(encoding="utf-8", errors="replace").strip() if log.is_file() else ""
        if "Traceback" in errors:
            print("The staged page logged an error:\n" + errors[-1500:])
        print(f"Screenshots in {shown_path(out)}/ (name-N.png: N clicks in). Open them with your file tools.")
        return r.returncode
    finally:
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGINT)
        time.sleep(0.5)
        with contextlib.suppress(OSError):
            os.killpg(pid, signal.SIGKILL)
        shutil.rmtree(dest, ignore_errors=True)


# ---------------------------------------------------------------- git & cross-device sync

# Two ways to reach GitHub. Without mirrors_dir (host.toml), as before: the page pulls and pushes in the
# vault's own clones, and replies push for themselves. With it, the gate does both: it keeps one bare copy of
# each repository (the mirror), the only place a GitHub token is used. The workspace's clones pull from their
# mirror; replies can commit but not push (the mirror isn't theirs to write); and only a tap on the page, after
# a dialog listing the commits, pushes them, from the mirror and never with force.

def mirror_name(repo: str) -> str:
    return "vault" if repo == "." else repo


def mirror_path(repo: str) -> Path:
    return Path(HOST["mirrors_dir"]) / f"{mirror_name(repo)}.git"


def work_path(repo: str) -> Path:
    return VAULT if repo == "." else VAULT / repo


def token_file() -> Path | None:
    f = HOST["token_file"] or (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "github-token"
                               if os.environ.get("CREDENTIALS_DIRECTORY") else "")
    return Path(f) if f else None


def gate_git(where: Path, *args: str) -> subprocess.CompletedProcess:
    """git as the page, in one of its own repositories, with the push token if there is one."""
    tf = token_file()
    cred = ["-c", "credential.helper=",
            "-c", "credential.helper=!f() { test \"$1\" = get || exit 0; echo username=x-access-token; "
                  f"printf 'password=%s\\n' \"$(cat {shlex.quote(str(tf))})\"; }}; f"] if tf else []
    return subprocess.run(["git", "-C", str(where), *cred, *args], capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=300)


def refresh_mirror(repo: str) -> subprocess.CompletedProcess:
    m = mirror_path(repo)
    if not (m / "HEAD").is_file():
        raise AskError(f"There is no copy of {mirror_name(repo)} for the page at {m}. Run the cutover script "
                       "(.branch/system/README.md) to make it.")
    return gate_git(m, "fetch", "--quiet", "--prune", "origin", "+refs/heads/*:refs/heads/*")


def gated() -> bool:
    return bool(HOST["mirrors_dir"])


def pull_repos() -> list[dict]:
    results = []
    for repo in CFG["repos"]:
        d = VAULT / repo
        if not (d / ".git").exists():
            results.append({"repo": repo, "ok": False, "out": "not cloned here"})
            continue
        if gated():
            f = refresh_mirror(repo)
            if f.returncode:
                results.append({"repo": repo, "ok": False, "out": "couldn't fetch from GitHub: " + _say(f)})
                continue
        r = run_git(d, "pull", "--ff-only")
        results.append({"repo": repo, "ok": r.returncode == 0, "out": (r.stdout + r.stderr).strip()})
    write_preamble()
    return results


def _commit_chats(vault_info: dict) -> bool:
    write_preamble()
    stage_targets = [p for p in (CFG["chats_dir"], CFG["archive_dir"], "preamble.sty") if (VAULT / p).exists()]
    if stage_targets:
        run_git(VAULT, "add", "-A", "--", *stage_targets)
    diff_cached = run_git(VAULT, "diff", "--cached", "--quiet")
    if diff_cached.returncode != 0:
        msg = f"Sync chats · {dt.datetime.now().strftime('%Y-%m-%d %H:%M')}"
        c = run_git(VAULT, "commit", "-m", msg)
        if c.returncode != 0:
            vault_info.update(ok=False, out=(c.stdout + c.stderr).strip())
            return False
        vault_info["committed"] = True
    return True


def sync_all() -> dict:
    """Pull companion repositories, then commit and sync chats/ and archive/ in the vault repository."""
    with exclusive("Sync"):
        repos = pull_repos()
        vault_info: dict = {"ok": True, "committed": False, "pushed": False, "out": ""}
        if not (VAULT / ".git").exists():
            vault_info["out"] = "vault is not a git repository; pulled companion repos only"
            return {"repos": repos, "vault": vault_info}

        if not _commit_chats(vault_info):
            return {"repos": repos, "vault": vault_info}

        if gated():
            f = refresh_mirror(".")
            pull_v = run_git(VAULT, "pull", "--rebase", "--autostash") if f.returncode == 0 else f
            if pull_v.returncode != 0:
                run_git(VAULT, "rebase", "--abort")
                vault_info.update(ok=False, out="vault pull failed: " + _say(pull_v))
                return {"repos": repos, "vault": vault_info}
            invalidate_topic_index()
            pend = push_preview()
            n = sum(len(x["commits"]) for x in pend["repos"])
            vault_info["out"] = f"{n} commit{'s' if n != 1 else ''} to push" if n else "everything is pushed"
            return {"repos": repos, "vault": vault_info, "push": pend}

        push_url = git_out(".", "remote", "get-url", "--push", "origin")
        if not push_url or push_url == "no-push-from-a-scratch-copy":
            vault_info["out"] = "saved locally (no push remote configured)"
            return {"repos": repos, "vault": vault_info}

        pull_v = run_git(VAULT, "pull", "--rebase", "--autostash")
        if pull_v.returncode != 0:
            run_git(VAULT, "rebase", "--abort")
            vault_info.update(ok=False, out="vault pull could not rebase cleanly: " + (pull_v.stdout + pull_v.stderr).strip())
            return {"repos": repos, "vault": vault_info}

        ahead = git_out(".", "rev-list", "--count", "@{u}..HEAD")
        if ahead != "0":
            push_v = run_git(VAULT, "push")
            if push_v.returncode != 0:
                vault_info.update(ok=False, out="saved commit locally; push failed: " + (push_v.stdout + push_v.stderr).strip())
                return {"repos": repos, "vault": vault_info}
            vault_info["pushed"] = True

        invalidate_topic_index()
        vault_info["out"] = ("synced chats to GitHub" if vault_info["pushed"]
                             else "saved chats locally" if vault_info["committed"]
                             else "chats and repositories up to date")
        return {"repos": repos, "vault": vault_info}


# What looks like a secret in a commit about to be pushed. The push is refused if an added line matches.
SECRET_PATTERNS = [
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"), "a GitHub token"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"), "a GitHub token"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}"), "an Anthropic API key"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "a Google API key"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "an AWS key"),
    (re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"), "a private key"),
    (re.compile(r"\btskey-[a-z]+-[A-Za-z0-9]{10,}"), "a Tailscale key"),
]


def push_preview() -> dict:
    """Per repository: the commits the workspace has on its current branch that GitHub doesn't, read through
    the page's mirror. Nothing is pushed."""
    if not gated():
        raise AskError("This page has no mirrors (host.toml), so replies push for themselves.")
    out = []
    staging_br = versions_cfg()["branch"]
    for repo in [".", *CFG["repos"]]:
        w, m = work_path(repo), mirror_path(repo)
        if not (w / ".git").exists() or not (m / "HEAD").is_file():
            continue
        br = run_git(w, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
        if not br or br == staging_br:
            continue
        f = fetch_from_workspace(m, w, f"+refs/heads/{br}:refs/work/{br}")
        if f.returncode:
            out.append({"repo": repo, "branch": br, "commits": [], "tip": "", "error": _say(f)})
            continue
        tip = gate_git(m, "rev-parse", f"refs/work/{br}").stdout.strip()
        base = ["--not", "--branches"]
        log = gate_git(m, "log", "--format=%H%x09%s", "-200", f"refs/work/{br}", *base).stdout
        commits = [dict(zip(("sha", "subject"), l.split("\t", 1))) for l in log.splitlines() if l]
        if not commits:
            continue
        behind = gate_git(m, "rev-list", "--count", f"refs/work/{br}..refs/heads/{br}").stdout.strip()
        diff = gate_git(m, "log", "-p", "--format=", f"refs/work/{br}", *base).stdout
        found = sorted({what for line in diff.splitlines() if line.startswith("+")
                        for rx, what in SECRET_PATTERNS if rx.search(line)})
        tool = repo == "." and bool(gate_git(m, "log", "--format=%h", "-1", f"refs/work/{br}", *base, "--", ".branch").stdout.strip())
        out.append({"repo": repo, "name": mirror_name(repo), "branch": br, "tip": tip, "commits": commits,
                    "new_branch": gate_git(m, "rev-parse", "--verify", "--quiet", f"refs/heads/{br}").returncode != 0,
                    "behind": int(behind) if behind.isdigit() else 0, "secrets": found, "touches_tool": tool})
    return {"repos": out}


def push_all(expect: dict) -> dict:
    """Push what push_preview showed, and only that: expect maps each repository to the tip it showed."""
    with exclusive("Pushing"):
        pend = push_preview()
        results = []
        for x in pend["repos"]:
            if not x.get("tip"):
                results.append({"repo": x["repo"], "ok": False, "out": x.get("error", "")})
                continue
            if expect.get(x["repo"]) != x["tip"]:
                results.append({"repo": x["repo"], "ok": False,
                                "out": "changed since you looked: sync again to see what would be pushed"})
                continue
            if x["secrets"]:
                results.append({"repo": x["repo"], "ok": False,
                                "out": f"not pushed: a commit adds what looks like {', '.join(x['secrets'])}"})
                continue
            m = mirror_path(x["repo"])
            r = gate_git(m, "push", "--quiet", "origin", f"{x['tip']}:refs/heads/{x['branch']}")
            if r.returncode == 0:
                refresh_mirror(x["repo"])
                run_git(work_path(x["repo"]), "fetch", "--quiet", "origin")
            results.append({"repo": x["repo"], "ok": r.returncode == 0, "branch": x["branch"],
                            "count": len(x["commits"]), "out": _say(r)})
        return {"results": results}


# ---------------------------------------------------------------- the laptop & mobile page

# ---------------------------------------------------------------- reaching the page from a phone (serve --lan)

# With --lan the page listens on the WiFi too. The laptop itself still gets in freely; any other device
# needs the key, which it gets by opening the link `serve --lan` prints once and then keeps as a cookie.
LAN_KEY_FILE = TOOL_DIR / "lan-key"
_lan = {"key": None, "cookie": "branch_key"}  # the cookie name carries the port: cookies ignore ports


def lan_key() -> str:
    """The key phones use, kept in .branch/lan-key so it survives restarts. Delete that file for a new one."""
    if LAN_KEY_FILE.is_file():
        key = LAN_KEY_FILE.read_text(encoding="utf-8").strip()
        if len(key) >= 16:
            return key
    key = secrets.token_urlsafe(18)
    LAN_KEY_FILE.write_text(key + "\n", encoding="utf-8")
    LAN_KEY_FILE.chmod(0o600)
    return key


def lan_address() -> str:
    """This machine's address on the local network: the one it would use to reach the internet."""
    with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect(("192.0.2.1", 9))  # a UDP connect sends nothing; it only picks the outgoing address
        return s.getsockname()[0]
    return ""


LOCKED_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Branch tool</title><body style="font:16px/1.5 system-ui;margin:2em;max-width:30em">
<p>This page needs its key. On the laptop, look at the window where the page is running
(<code>branch.py serve --lan</code>) and open the link it printed on this device.</p>"""

# ---------------------------------------------------------------- the gate: which devices may use the page

# With device_keys (host.toml), every /api/ call must carry a paired device's key in the X-Branches-Key
# header. The page keeps it in that browser's storage for this exact origin (scheme, host and port), so the
# Try page on the next port never sees it, and there are no cookies to leak across ports. Only hashes are
# stored. The first device pairs with a code from `branch.py pair`, run on the laptop as the page's user;
# a paired device can then show a code for the next one (Devices, on the Desk), and revoke any device.
STATE = Path(HOST["state_dir"]) if HOST["state_dir"] else TOOL_DIR / "state"
DEVICES_FILE = STATE / "devices.json"
PAIR_MINUTES = 10
_dev_lock = threading.Lock()
_dev_fail = {"count": 0, "until": 0.0}


def _hash_key(k: str) -> str:
    return hashlib.sha256(k.encode()).hexdigest()


def _load_devices() -> dict:
    with contextlib.suppress(OSError, ValueError):
        d = json.loads(DEVICES_FILE.read_text(encoding="utf-8"))
        d.setdefault("devices", [])
        d["codes"] = [c for c in d.get("codes", []) if c.get("expires", 0) > time.time()]
        return d
    return {"devices": [], "codes": []}


def _save_devices(d: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = DEVICES_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(DEVICES_FILE)


def new_pair_code(by: str = "") -> dict:
    """A one-time code another device types (or opens as a link) to pair, valid for a few minutes."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(10))
    with _dev_lock:
        d = _load_devices()
        d["codes"].append({"hash": _hash_key(code), "expires": time.time() + PAIR_MINUTES * 60, "by": by})
        _save_devices(d)
    return {"code": f"{code[:5]}-{code[5:]}", "minutes": PAIR_MINUTES}


def pair_device(code: str, name: str) -> dict:
    code = re.sub(r"[^A-Za-z0-9]", "", code or "").upper()
    with _dev_lock:
        if time.time() < _dev_fail["until"]:
            raise AskError("Too many wrong codes. Wait ten minutes, then make a new code.")
        d = _load_devices()
        hit = next((c for c in d["codes"] if hmac.compare_digest(c["hash"], _hash_key(code))), None)
        if not hit:
            _dev_fail["count"] += 1
            if _dev_fail["count"] >= 20:
                _dev_fail.update(count=0, until=time.time() + 600)
            raise AskError("That code is wrong or has expired. Make a new one.")
        d["codes"].remove(hit)
        key = secrets.token_urlsafe(32)
        dev = {"id": secrets.token_hex(4), "name": (name or "A device").strip()[:60], "hash": _hash_key(key),
               "paired": dt.datetime.now().isoformat(timespec="minutes"), "seen": ""}
        d["devices"].append(dev)
        _save_devices(d)
    return {"key": key, "id": dev["id"], "name": dev["name"]}


_seen_written: dict[str, float] = {}


def device_for(key: str) -> dict | None:
    if not key:
        return None
    h = _hash_key(key)
    with _dev_lock:
        d = _load_devices()
        dev = next((x for x in d["devices"] if hmac.compare_digest(x["hash"], h)), None)
        if dev and time.time() - _seen_written.get(dev["id"], 0) > 600:
            dev["seen"] = dt.datetime.now().isoformat(timespec="minutes")
            _seen_written[dev["id"]] = time.time()
            _save_devices(d)
    return dev


def list_devices(me: str = "") -> dict:
    d = _load_devices()
    return {"devices": [{"id": x["id"], "name": x["name"], "paired": x["paired"], "seen": x.get("seen", ""),
                         "this": x["id"] == me} for x in d["devices"]]}


def revoke_device(ident: str, me: str = "") -> dict:
    with _dev_lock:
        d = _load_devices()
        if not any(x["id"] == ident for x in d["devices"]):
            raise AskError("No such device.")
        d["devices"] = [x for x in d["devices"] if x["id"] != ident]
        _save_devices(d)
    return list_devices(me)


_ts_https = {"at": 0.0, "short": "", "fqdn": ""}
_pwa_icons: dict[int, bytes] = {}

ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
<rect width="100" height="100" rx="22" fill="#1f55a6"/>
<g stroke="#ffffff" stroke-width="7.6" stroke-linecap="round" fill="none">
  <line x1="28" y1="50" x2="48" y2="50"/>
  <line x1="48" y1="50" x2="72" y2="31"/>
  <line x1="48" y1="50" x2="72" y2="69"/>
</g>
<g fill="#ffffff">
  <circle cx="28" cy="50" r="6.8"/>
  <circle cx="48" cy="50" r="6.8"/>
  <circle cx="72" cy="31" r="6.8"/>
  <circle cx="72" cy="69" r="6.8"/>
</g>
</svg>"""

SW_JS = """self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", e => {
  if (e.request.method === "GET" && e.request.mode === "navigate") e.respondWith(fetch(e.request));
});
self.addEventListener("notificationclick", e => {
  const data = e.notification.data || {};
  e.notification.close();
  e.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then(list => {
    for (const c of list) {
      c.postMessage({type: "branch-open", chat: data.chat || "", id: data.id || ""});
      if ("focus" in c) return c.focus();
    }
    const q = data.chat ? "/#" + encodeURIComponent(data.chat) + (data.id ? "/" + encodeURIComponent(data.id) : "") : "/";
    return self.clients.openWindow ? self.clients.openWindow(q) : null;
  }));
});
"""


def pwa_manifest() -> dict:
    base = CFG.get("title", "Branches")
    name = f"{base} (Trial)" if CFG.get("trial") else base
    return {
        "id": "/",
        "name": name,
        "short_name": name,
        "description": "Branching research conversations",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#e7ebec",
        "theme_color": "#e7ebec",
        "icons": [
            {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }


def pwa_icon_png(size: int) -> bytes:
    """Render an anti-aliased Branches PNG icon using only the standard library, cached per size."""
    if size in _pwa_icons:
        return _pwa_icons[size]
    bg = (31, 85, 166)
    bg_row = b"\x00" + bytes(bg) * size
    nodes = ((0.28, 0.50), (0.48, 0.50), (0.72, 0.31), (0.72, 0.69))
    segs = (((0.28, 0.50), (0.48, 0.50)), ((0.48, 0.50), (0.72, 0.31)), ((0.48, 0.50), (0.72, 0.69)))
    nr, sr, aa = 0.068 * size, 0.038 * size, 1.0
    pts = [(x * size, y * size) for x, y in nodes]
    spts = []
    for (ax, ay), (bx, by) in segs:
        x1, y1, x2, y2 = ax * size, ay * size, bx * size, by * size
        dx, dy = x2 - x1, y2 - y1
        spts.append((x1, y1, dx, dy, dx * dx + dy * dy))
    lo, hi = max(0, int(0.18 * size)), min(size, int(0.82 * size) + 1)
    prefix = bytes(bg) * lo
    suffix = bytes(bg) * (size - hi)
    rows = []
    for iy in range(size):
        if iy < lo or iy >= hi:
            rows.append(bg_row)
            continue
        py = iy + 0.5
        buf = bytearray(b"\x00")
        buf.extend(prefix)
        for ix in range(lo, hi):
            px = ix + 0.5
            best = 1e9
            for nx, ny in pts:
                d = ((px - nx) ** 2 + (py - ny) ** 2) ** 0.5 - nr
                if d < best:
                    best = d
            for x1, y1, dx, dy, l2 in spts:
                t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
                d = ((px - (x1 + t * dx)) ** 2 + (py - (y1 + t * dy)) ** 2) ** 0.5 - sr
                if d < best:
                    best = d
            if best >= aa:
                buf.extend(bg)
            elif best <= -aa:
                buf.extend(b"\xff\xff\xff")
            else:
                w = (aa - best) / (2.0 * aa)
                buf.extend((int(bg[0] + (255 - bg[0]) * w), int(bg[1] + (255 - bg[1]) * w), int(bg[2] + (255 - bg[2]) * w)))
        buf.extend(suffix)
        rows.append(bytes(buf))

    def chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"".join(rows), 6)) + chunk(b"IEND", b"")
    _pwa_icons[size] = png
    return png


def tailscale_https_fqdn() -> tuple[str, str]:
    """Return (short_host, cert_fqdn) when Tailscale HTTPS serve (:443) is active, or BRANCH_TS_FQDN is set."""
    override = os.environ.get("BRANCH_TS_FQDN", "").strip().rstrip(".")
    if override and "." in override:
        return override.split(".", 1)[0].lower(), override
    now = time.monotonic()
    if now - _ts_https["at"] < 30:
        return _ts_https["short"], _ts_https["fqdn"]
    short, fqdn = "", ""
    if shutil.which("tailscale"):
        with contextlib.suppress(OSError, ValueError, subprocess.SubprocessError):
            st = json.loads(subprocess.run(["tailscale", "status", "--self", "--json"],
                                           capture_output=True, text=True, timeout=2).stdout or "{}")
            certs = st.get("CertDomains") or []
            cand = (certs[0] if certs else "").strip().rstrip(".")
            if cand and "." in cand:
                sv = json.loads(subprocess.run(["tailscale", "serve", "status", "--json"],
                                               capture_output=True, text=True, timeout=2).stdout or "{}")
                if any(k.endswith(":443") for k in (sv.get("Web") or {})):
                    fqdn = cand
                    short = cand.split(".", 1)[0].lower()
    _ts_https.update(at=now, short=short, fqdn=fqdn)
    return short, fqdn


def setup_tailscale(keep_lan: bool = False) -> None:
    """Configure tailscale serve for HTTPS (:443, :8766 trial) and http://<short-host> redirect (:80), then drop --lan."""
    if not shutil.which("tailscale"):
        raise AskError("Tailscale is not installed on this machine.")
    r_st = subprocess.run(["tailscale", "status", "--self", "--json"], capture_output=True, text=True, timeout=10)
    if r_st.returncode:
        raise AskError(f"Could not read Tailscale status: {_say(r_st)}")
    st = json.loads(r_st.stdout or "{}")
    if st.get("BackendState") != "Running":
        raise AskError(f"Tailscale is not running (state: {st.get('BackendState')!r}). Run `tailscale up` first.")
    certs = st.get("CertDomains") or []
    if not certs:
        raise AskError("HTTPS Certificates are not enabled on your tailnet yet.\n"
                       "1. Open https://login.tailscale.com/admin/dns\n"
                       "2. Scroll to HTTPS Certificates and tap Enable HTTPS.\n"
                       "3. Run `python3 .branch/branch.py tailscale` again.")
    fqdn = certs[0].strip().rstrip(".")
    short = fqdn.split(".", 1)[0]
    port = CFG["port"]
    trial_port = port + 1
    rules = [
        ["tailscale", "serve", "--bg", "--yes", str(port)],
        ["tailscale", "serve", "--bg", "--yes", f"--https={trial_port}", str(trial_port)],
        ["tailscale", "serve", "--bg", "--yes", "--tcp=80", f"tcp://127.0.0.1:{port}"],
    ]
    for cmd in rules:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        out = _say(r)
        if r.returncode:
            if "Access denied" in out:
                user = os.environ.get("USER") or "you"
                raise AskError(f"Tailscale needs operator permission once:\n"
                               f"  sudo tailscale set --operator={user}\n"
                               f"Then run `python3 .branch/branch.py tailscale` again.")
            raise AskError(f"`{' '.join(cmd)}` failed:\n{out}")
    _ts_https["at"] = 0.0
    dropped = False
    unit = Path.home() / ".config" / "systemd" / "user" / "branch-page.service"
    if not keep_lan and unit.is_file() and shutil.which("systemctl"):
        txt = unit.read_text(encoding="utf-8")
        if str(VAULT) in txt and "serve --lan" in txt:
            txt = txt.replace("Description=Branches page (LAN)", "Description=Branches page")
            txt = re.sub(r"(\bbranch\.py\s+serve)\s+--lan\b", r"\1", txt)
            unit.write_text(txt, encoding="utf-8")
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            subprocess.run(["systemctl", "--user", "restart", "branch-page"], check=False)
            LAN_KEY_FILE.unlink(missing_ok=True)
            dropped = True
    print(f"Tailscale HTTPS is active for Branches:\n"
          f"  HTTPS (full):      https://{fqdn}/\n"
          f"  Short redirect:    http://{short}  ->  https://{fqdn}/\n"
          f"  Trial version:     https://{fqdn}:{trial_port}/\n"
          + ("Dropped --lan from branch-page.service (now listening on 127.0.0.1 only) and removed .branch/lan-key."
             if dropped else "Local listener unchanged."))


def code_root() -> Path:
    """Where the page loads script it runs (KaTeX, the Composer's core.js) from. Never the agent's workspace:
    a script there would run inside the page, with your device's key. When the workspace is separate, the page
    uses its own copies beside the live tool (system/README.md); without them, KaTeX comes from its CDN."""
    return LIVE if separate_live() else VAULT


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def is_loopback(self) -> bool:
        with contextlib.suppress(ValueError):
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        return False

    def allowed(self) -> bool:
        key = _lan["key"]
        if key is None or self.is_loopback():
            return True
        try:
            jar = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except http.cookies.CookieError:
            return False
        name = _lan["cookie"]
        got = jar[name].value if name in jar else ""
        return hmac.compare_digest(got.encode(), key.encode())

    def same_origin(self) -> bool:
        """A POST must come from a page served by this server: its Origin names the same host and port.
        (A page on another port of the same host, such as the Try page, is another origin.)"""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin or origin == "null":
            return False
        try:
            sp = urllib.parse.urlsplit(origin)
            o_host, o_port = (sp.hostname or "").lower(), sp.port
        except ValueError:
            return False
        if not o_host or sp.scheme not in ("http", "https"):
            return False
        o_port = o_port or (443 if sp.scheme == "https" else 80)
        raw_hosts = [self.headers.get("Host") or ""]
        if self.is_loopback() and self.headers.get("X-Forwarded-Host"):
            raw_hosts.append(self.headers.get("X-Forwarded-Host") or "")
        loops = {"localhost", "127.0.0.1", "::1"}
        for hv in raw_hosts:
            try:
                hp = urllib.parse.urlsplit(f"//{hv.split(',')[0].strip()}")
                h, port = (hp.hostname or "").lower(), hp.port
            except ValueError:
                continue
            if not h:
                continue
            # A Host without a port is the origin's default port (tailscale serve passes the name alone for :443).
            if (port or (443 if sp.scheme == "https" else 80)) != o_port:
                continue
            if h == o_host or (h in loops and o_host in loops):
                return True
        return False

    def ts_login_ok(self) -> bool:
        """With tailscale_logins (host.toml), only requests that tailscale serve forwarded for one of those
        logins get in. Another program on the laptop could connect straight to the page and claim a login,
        which is why the agent user's firewall rule (system/README.md) keeps it off the page's port."""
        logins = [x.lower() for x in HOST["tailscale_logins"]]
        if not logins:
            return True
        return (self.headers.get("Tailscale-User-Login") or "").strip().lower() in logins

    def device(self) -> dict | None:
        return device_for((self.headers.get("X-Branches-Key") or "").strip())

    def gate(self, p: str) -> tuple[int, str] | None:
        """Why this request may not go on, as (status, message), or None."""
        if not self.ts_login_ok():
            return 403, "This page only answers your own Tailscale login."
        if HOST["device_keys"] and p.startswith("/api/") and p != "/api/pair" and not self.device():
            return 401, "pair"
        return None

    def request_host_and_scheme(self) -> tuple[str, str]:
        origin = (self.headers.get("Origin") or "").strip()
        if origin.startswith(("http://", "https://")):
            sp = urllib.parse.urlsplit(origin)
            if sp.netloc:
                return sp.netloc, sp.scheme
        loop = self.is_loopback()
        proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() if loop else ""
        scheme = "https" if proto == "https" else "http"
        host = ((self.headers.get("X-Forwarded-Host") if loop else "") or self.headers.get("Host") or "").split(",")[0].strip()
        return host, scheme

    def send_gate(self, why: tuple[int, str]):
        code, msg = why
        if msg == "pair":
            return self.send(401, {"error": "This device isn't paired with the page yet.", "pair": True})
        return self.send(code, {"error": msg})

    def refuse(self, path: str):
        if path.startswith("/api/"):
            return self.send(403, {"error": "This device needs the page's key: open the link serve --lan printed."})
        return self.send(403, LOCKED_PAGE, "text/html")

    def send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False).encode() if "json" in ctype else body.encode())
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        p = url.path
        if not CFG.get("trial"):
            loop = self.is_loopback()
            proto = (self.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower() if loop else ""
            if proto != "https":
                raw_h = ((self.headers.get("X-Forwarded-Host") if loop else "") or self.headers.get("Host") or "").split(",")[0].strip()
                sp = urllib.parse.urlsplit(f"//{raw_h}") if raw_h else None
                h_name = (sp.hostname or "").lower() if sp else ""
                if h_name and "." not in h_name and h_name != "localhost" and (sp.port in (None, 80)):
                    short, fqdn = tailscale_https_fqdn()
                    if fqdn and h_name == short:
                        self.send_response(302)
                        self.send_header("Location", f"https://{fqdn}{self.path}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
        key = _lan["key"]
        if key and p == "/" and url.query:
            given = dict(urllib.parse.parse_qsl(url.query)).get("key", "")
            if hmac.compare_digest(given.encode(), key.encode()):
                self.send_response(303)
                self.send_header("Set-Cookie", f"{_lan['cookie']}={key}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax")
                self.send_header("Location", "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if not self.allowed():
            return self.refuse(p)
        why = self.gate(p)
        if why:
            return self.send_gate(why)
        try:
            if p == "/":
                return self.send_page()
            if p == "/manifest.webmanifest":
                return self.send(200, pwa_manifest(), "application/manifest+json")
            if p == "/icon.svg":
                return self.send(200, ICON_SVG, "image/svg+xml")
            if p == "/icon-192.png":
                return self.send(200, pwa_icon_png(192), "image/png")
            if p == "/icon-512.png":
                return self.send(200, pwa_icon_png(512), "image/png")
            if p == "/sw.js":
                return self.send(200, SW_JS, "text/javascript")
            if p == "/vendor/marked.min.js":
                f = TOOL_DIR / "vendor" / "marked.min.js"
                if f.is_file():
                    return self.send(200, f.read_bytes(), "text/javascript")
                self.send_response(302)
                self.send_header("Location", "https://cdn.jsdelivr.net/npm/marked@15/marked.min.js")
                self.end_headers()
                return
            if p == "/api/config":
                return self.send(200, {
                    "author": CFG["author"], "title": CFG.get("title", "Branches"),
                    "macros": pack_macros(), "palette": pack_keys(),
                    "scratch": str(VAULT) if CFG.get("scratch") else "",
                    "trial": bool(CFG.get("trial")),
                    "github_owner": CFG.get("project", {}).get("github_owner", ""),
                    "repos": CFG["repos"], "research": CFG.get("research", ""),
                    "ais": [{"key": k, "name": n, **choices(k)} for k, n in ai_names().items()],
                    "busy": _busy.locked(),
                    "editor": editor_settings(),
                    **title_state(),
                })
            if p == "/api/chats":
                return self.send(200, list_chats(include_archive=True, states=True))
            if p == "/api/versions":
                return self.send(200, versions_status())
            if p == "/api/devices":
                me = self.device()
                return self.send(200, {**list_devices(me["id"] if me else ""), "required": bool(HOST["device_keys"])})
            if p.startswith("/api/chat/"):
                chat = urllib.parse.unquote(p[len("/api/chat/"):])
                nodes = load_chat(chat)
                acts, steps = load_activity(chat), steps_summary(chat)
                return self.send(200, {
                    "chat": chat, "archived": is_archived(chat), "newest": newest(nodes),
                    "continued_in": continued_in_map().get(chat, []),
                    "queue": load_queue(chat),
                    "settled": settles_in_chat(chat),
                    "nodes": [{**n.as_json(), "activity": acts.get(n.id), "steps": steps.get(n.id)}
                              for n in nodes.values()],
                })
            q = dict(urllib.parse.parse_qsl(url.query))
            if p == "/api/refs":
                return self.send(200, ref_index())
            if p == "/api/cites":
                return self.send(200, cite_catalog())
            if p == "/api/topics":
                return self.send(200, build_topic_index())
            if p == "/api/search":
                return self.send(200, search_vault(q.get("q", "")))
            if p == "/api/check":
                return self.send(200, checker.check_vault(
                    VAULT, CFG.get("research", ""),
                    CFG.get("workshop", ""),
                    CFG.get("notation_pack", "")))
            if p == "/api/file":
                return self.send(200, read_ref_file(q.get("path", ""), q.get("base", "")))
            if p == "/api/commit":
                return self.send(200, show_commit(q.get("repo", ""), q.get("sha", "")))
            if p == "/api/steps":
                chat_folder(q.get("chat", ""), writable=False)
                return self.send(200, load_steps(q.get("chat", ""), q.get("id", "")))
            if p == "/api/live":
                return self.send(200, {**live_snapshot(), **title_state(), "now": time.time()})
            if p == "/api/ask-live":
                return self.send(200, ask_live(q.get("run", "")))
            if p == "/api/desk":
                return self.send(200, desk_state())
            if p == "/api/editor-usage":
                return self.send(200, editor_usage(recent=40))
            if p == "/api/workshop":
                return self.send(200, {"path": "Workshop", "kind": "workshop", "text": workshop_summary()})
            if p == "/api/compass":
                return self.send(200, compass_data())
            if p == "/api/settles":
                return self.send(200, {**list_settles(), **settle_options()})
            if p == "/composer/core.js":
                comp = CFG.get("composer", "")
                f = (code_root() / comp / "js" / "core.js") if comp else TOOL_DIR / "vendor" / "notation-composer" / "core.js"
                if f.is_file():
                    return self.send(200, f.read_bytes(), "text/javascript")
                return self.send(200, b"/* no Notation Composer clone: proofs show as code */", "text/javascript")
            if p.startswith("/katex/"):
                return self.serve_katex(p[len("/katex/"):])
            return self.send(404, {"error": "not found"})
        except (SystemExit, AskError) as e:
            return self.send(404, {"error": str(e)})
        except PermissionError as e:
            return self.send(409, {"error": f"Refused: {e}"})

    def send_page(self):
        """page.html with a nonce on its scripts and a policy that runs no other script: whatever an AI writes
        into a reply or a file the page shows can't run in the page."""
        nonce = secrets.token_urlsafe(16)
        html = (TOOL_DIR / "page.html").read_text(encoding="utf-8").replace("<script", f'<script nonce="{nonce}"')
        data = html.encode()
        csp = (f"default-src 'self'; script-src 'nonce-{nonce}' 'strict-dynamic'; style-src 'self' 'unsafe-inline' "
               "https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; font-src 'self' data: https://cdn.jsdelivr.net; "
               "connect-src 'self'; worker-src 'self'; manifest-src 'self'; object-src 'none'; base-uri 'none'; "
               "form-action 'self'; frame-ancestors 'none'")
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

    def serve_katex(self, rel: str):
        base = ((code_root() / CFG["katex_dir"]) if CFG.get("katex_dir") else TOOL_DIR / "vendor" / "katex").resolve()
        f = (base / rel).resolve()
        if f.is_file() and base in f.parents:
            ctype = {"js": "text/javascript", "css": "text/css", "woff2": "font/woff2"}.get(
                f.suffix.lstrip("."), "application/octet-stream")
            return self.send(200, f.read_bytes(), ctype)
        self.send_response(302)
        self.send_header("Location", f"https://cdn.jsdelivr.net/npm/katex@0.16/dist/{rel}")
        self.end_headers()

    def do_POST(self):
        if not self.allowed():
            return self.refuse(self.path)
        if not self.same_origin():
            return self.send(403, {"error": "Cross-origin request refused."})
        p = urllib.parse.urlparse(self.path).path
        why = self.gate(p)
        if why:
            return self.send_gate(why)
        length = int(self.headers.get("Content-Length", 0))
        if length > 20_000_000:
            return self.send(413, {"error": "Too large."})
        body = json.loads(self.rfile.read(length) or b"{}")
        try:
            if p == "/api/pair":
                return self.send(200, pair_device(body.get("code", ""), body.get("name", "")))
            if p == "/api/devices/code":
                me = self.device()
                return self.send(200, new_pair_code(me["name"] if me else ""))
            if p == "/api/devices/revoke":
                me = self.device()
                return self.send(200, revoke_device(body.get("id", ""), me["id"] if me else ""))
            if p == "/api/new":
                title_arg = (body.get("title") or "").strip()
                auto_ai = (body.get("ai") or "") if (not title_arg and body.get("auto_title", True)) else None
                chat, ident = new_chat(title_arg, body["text"], body.get("from_ref") or "",
                                       auto_title_ai=auto_ai)
                return self.send(200, {"chat": chat, "id": ident, **title_state()})
            if p == "/api/chat-meta":
                return self.send(200, update_chat_meta(body["chat"], body.get("title")))
            if p == "/api/say":
                chat_folder(body["chat"], writable=True)
                ident = write_node(body["chat"], body.get("parent"), "author", body["text"],
                                   aside=bool(body.get("aside")))
                return self.send(200, {"id": ident})
            if p == "/api/ask":
                ident = ask(body["chat"], body["id"], body["ai"],
                            body.get("model") or "", body.get("effort") or "", bool(body.get("wrap")),
                            aside=bool(body.get("aside")), check=bool(body.get("check")))
                return self.send(200, {"id": ident})
            if p == "/api/editor":
                return self.send(200, editor_review(body.get("chat"), body.get("parent"), body.get("text", ""),
                                                    body.get("new_chat") or None, body.get("run") or ""))
            if p == "/api/desk-submit":
                return self.send(200, desk_submit(body))
            if p == "/api/desk-send":
                return self.send(200, desk_send(body))
            if p == "/api/desk-entry":
                return self.send(200, desk_entry_action(body))
            if p == "/api/desk-settings":
                return self.send(200, save_desk_settings(body))
            if p == "/api/check-draft":
                return self.send(200, check_draft(body.get("chat"), body.get("parent"), body.get("text", ""),
                                                  body.get("ai") or "", body.get("model") or "", body.get("effort") or "",
                                                  force_split=bool(body.get("force_split"))))
            if p == "/api/run-plan":
                return self.send(200, run_plan(body))
            if p == "/api/toggle-aside":
                return self.send(200, set_aside(body["chat"], body["id"], bool(body.get("aside", True))))
            if p == "/api/queue-drop":
                return self.send(200, {"queue": drop_queue_item(body["chat"], body["qid"])})
            if p == "/api/queue-update":
                return self.send(200, {"queue": update_queue_item(
                    body["chat"], body["qid"], body.get("text"), body.get("pause"), body.get("aside"), body.get("ai"))})
            if p == "/api/ask-repo":
                return self.send(200, ask_repo(body.get("question", ""), body.get("ai") or "",
                                               body.get("model") or "", body.get("effort") or "",
                                               body.get("run") or ""))
            if p == "/api/ask-stop":
                stop_ask(body.get("run") or "")
                return self.send(200, {"ok": True})
            if p == "/api/edit":
                ident, how = edit_node(body["chat"], body["id"], body["text"])
                return self.send(200, {"id": ident, "how": how})
            if p == "/api/delete":
                return self.send(200, delete_messages(body["chat"], body["id"], body.get("expect")))
            if p == "/api/delete-chat":
                return self.send(200, delete_chat(body["chat"], body.get("expect")))
            if p == "/api/view":
                write_views(body["chat"], body.get("id"))
                return self.send(200, {"ok": True})
            if p == "/api/stop":
                stop_reply()
                return self.send(200, {"ok": True})
            if p == "/api/settle-preview":
                return self.send(200, settle_preview(body))
            if p == "/api/settle":
                return self.send(200, commit_settle(body))
            if p == "/api/settle-undo":
                return self.send(200, undo_settle(body))
            if p == "/api/pull":
                return self.send(200, pull_repos())
            if p == "/api/sync":
                return self.send(200, sync_all())
            if p == "/api/push-preview":
                return self.send(200, push_preview())
            if p == "/api/push":
                return self.send(200, push_all(body.get("expect") or {}))
            if p == "/api/versions/setup":
                return self.send(200, setup_staging())
            if p == "/api/versions/update":
                return self.send(200, update_staging())
            if p == "/api/versions/try":
                host, scheme = self.request_host_and_scheme()
                return self.send(200, start_trial(bool(body.get("real_ais")), host, scheme))
            if p == "/api/versions/open":
                host, scheme = self.request_host_and_scheme()
                return self.send(200, {"url": trial_url(host, scheme)})
            if p == "/api/versions/stop":
                return self.send(200, stop_trial())
            if p == "/api/versions/promote":
                return self.send(200, promote())
            if p == "/api/versions/rollback":
                return self.send(200, rollback())
            return self.send(404, {"error": "not found"})
        except AskError as e:
            return self.send(409, {"error": str(e)})
        except PermissionError as e:  # such as a link in the workspace that leads to the page's own files
            return self.send(409, {"error": f"Refused: {e}"})
        except (KeyError, SystemExit) as e:
            return self.send(400, {"error": f"Bad request: {e}"})


def serve(port: int, lan: bool = False) -> None:
    if write_preamble():
        print("Wrote preamble.sty from the notation pack (reload Obsidian to use it).")
    if lan:
        _lan["key"], _lan["cookie"] = lan_key(), f"branch_key_{port}"
    srv = http.server.ThreadingHTTPServer(("0.0.0.0" if lan else "127.0.0.1", port), Handler)
    print(f"Open http://localhost:{port} in your browser. Ctrl+C here stops the page.")
    if lan:
        addr = lan_address() or "<this laptop's WiFi address>"
        print(f"\nOn your phone (same WiFi), open this link once; the phone then remembers the key:\n"
              f"  http://{addr}:{port}/?key={_lan['key']}\n"
              f"Keep the link private: anyone with it, on this network, can use the page.\n"
              f"Delete .branch/lan-key and restart for a new key; devices with the old one are then refused.\n"
              f"If the phone can't connect, the laptop's firewall may be blocking port {port}"
              + (f" (try: sudo ufw allow {port}/tcp)." if shutil.which("ufw") else "."))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


# ---------------------------------------------------------------- command line

def read_text(arg: str | None) -> str:
    if arg and arg != "-":
        return arg
    if sys.stdin.isatty():
        print("Type the message, then Ctrl+D on an empty line:", file=sys.stderr)
    return sys.stdin.read()


def main() -> None:
    ap = argparse.ArgumentParser(description="Branching conversations with several AIs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="start the laptop page")
    s.add_argument("--port", type=int, default=CFG["port"])
    s.add_argument("--lan", action="store_true",
                   help="also let other devices on this WiFi in, with a key (prints the link to open)")
    s = sub.add_parser("tailscale", help="expose the page over Tailscale HTTPS (serve) and retire --lan")
    s.add_argument("--keep-lan", action="store_true", help="keep serve --lan in branch-page.service")
    s = sub.add_parser("new", help="start a chat with a first message")
    s.add_argument("text", nargs="?", help="the message (or - / omit to read it from stdin)")
    s.add_argument("legacy_text", nargs="?", help=argparse.SUPPRESS)
    s.add_argument("-t", "--title", default="", help="optional title (auto-generated from the message if omitted)")
    s.add_argument("--from-ref", default="", help="message this chat spins off from (e.g. chats/x/0004)")
    s = sub.add_parser("say", help="add your message under a message")
    s.add_argument("chat")
    s.add_argument("parent")
    s.add_argument("text", nargs="?")
    s.add_argument("--aside", action="store_true", help="mark as a side-question tucked under parent")
    s = sub.add_parser("ask", help="ask an AI to answer a message")
    s.add_argument("chat")
    s.add_argument("id")
    s.add_argument("ai", help="a key from config.toml, such as claude or gemini")
    s.add_argument("--aside", action="store_true", help="mark reply as part of a side-question")
    s.add_argument("--check", action="store_true", help="collaboratively check another AI's reply")
    s.add_argument("--model", default="", help="one of the AI's models in config.toml")
    s.add_argument("--effort", default="", help="one of the efforts config.toml allows for that model")
    s.add_argument("--wrap-up", action="store_true", help="write the chat's log entry from every branch")
    s = sub.add_parser("edit", help="change a message (in place if unanswered, else as a new branch)")
    s.add_argument("chat")
    s.add_argument("id")
    s.add_argument("text", nargs="?")
    s = sub.add_parser("aside", help="tuck a message subtree as a side-question, or promote it (--promote)")
    s.add_argument("chat")
    s.add_argument("id")
    s.add_argument("--promote", action="store_true", help="promote an aside thread back to a main branch")
    s = sub.add_parser("delete", help="delete a message and every reply under it")
    s.add_argument("chat")
    s.add_argument("id")
    s.add_argument("--yes", action="store_true", help="really delete")
    s = sub.add_parser("delete-chat", help="delete a whole chat")
    s.add_argument("chat")
    s.add_argument("--yes", action="store_true", help="really delete")
    s = sub.add_parser("show", help="print a branch as the given AI would see it, without asking")
    s.add_argument("chat")
    s.add_argument("id")
    s.add_argument("ai")
    s.add_argument("--check", action="store_true")
    s = sub.add_parser("view", help="rewrite _branch.md and _tree.canvas for a chat")
    s.add_argument("chat")
    s.add_argument("id", nargs="?")
    s = sub.add_parser("chats", help="list chats")
    s.add_argument("--archive", action="store_true", help="include archived conversations")
    s = sub.add_parser("search", help="search chats, archive, labels and repository files")
    s.add_argument("query")
    sub.add_parser("check", help="run deterministic consistency checks across the vault and repositories")
    s = sub.add_parser("scratch", help="make a throwaway copy of the vault for testing the tool")
    s.add_argument("dest", nargs="?", type=Path, help="where (default: a new folder under /tmp)")
    s.add_argument("--stub", action="store_true", help="stand-in AIs that answer instantly and cost nothing")
    s.add_argument("--example", action="store_true", help="add the made-up example project, for the research features")
    s = sub.add_parser("pair", help="print a one-time code that pairs a device with the page (run as the page's user)")
    s.add_argument("--name", default="", help="who made the code, shown on the Devices sheet")
    s = sub.add_parser("trial-copy", help=argparse.SUPPRESS)  # the page's Try, as the agent user
    s.add_argument("dest", type=Path)
    s.add_argument("--tool-src", type=Path, required=True)
    s.add_argument("--port", type=int, required=True)
    s.add_argument("--live-port", type=int, required=True)
    s.add_argument("--stub", action="store_true")
    sub.add_parser("staging", help="make (if needed) and show the staging checkout, where AIs change the tool")
    s = sub.add_parser("test-staging", help="run the staged tool's test suite in a throwaway copy, with stand-in AIs")
    s.add_argument("--minutes", type=int, default=15, help="stop after this long (default 15)")
    s = sub.add_parser("shots-staging", help="screenshot the staged page at phone, tablet and laptop sizes")
    s.add_argument("--click", action="append", default=[], metavar="SELECTOR",
                   help="a Playwright selector to click before the next screenshot (repeatable), e.g. '#toolBtn' or 'text=Chats'")
    s.add_argument("--size", action="append", default=[], choices=list(DEVICES), help="only these sizes (repeatable)")
    s.add_argument("--wait", type=int, default=800, help="milliseconds to wait after loading and after each click")
    sub.add_parser("preamble", help="write preamble.sty for Obsidian from the notation pack")
    sub.add_parser("pull", help="git pull every repository listed in config.toml")
    sub.add_parser("sync", help="pull repositories and sync chats/ and archive/ in the vault repository")
    a = ap.parse_args()

    try:
        if a.cmd == "serve":
            serve(a.port, a.lan)
        elif a.cmd == "tailscale":
            setup_tailscale(a.keep_lan)
        elif a.cmd == "new":
            if a.legacy_text is not None and not a.title:
                cli_title, cli_text = a.text or "", read_text(a.legacy_text)
            else:
                cli_title, cli_text = a.title, read_text(a.text)
            chat, ident = new_chat(cli_title, cli_text, a.from_ref)
            print(f"{chat} {ident}")
        elif a.cmd == "say":
            print(write_node(a.chat, a.parent, "author", read_text(a.text), aside=a.aside))
        elif a.cmd == "ask":
            ident = ask(a.chat, a.id, a.ai, a.model, a.effort, a.wrap_up, aside=a.aside, check=a.check)
            print(f"{ident}\n\n{load_chat(a.chat)[ident].text}")
        elif a.cmd == "edit":
            ident, how = edit_node(a.chat, a.id, read_text(a.text))
            print({"in-place": f"Changed {ident} in place.",
                   "branch": f"{a.id} has replies, so the edit is a new message, {ident}, beside it.",
                   "unchanged": "Nothing to change."}[how])
        elif a.cmd == "aside":
            r = set_aside(a.chat, a.id, not a.promote)
            verb = "Tucked" if r["aside"] else "Promoted"
            print(f"{verb} {', '.join(r['changed'])} (focus: {r['focus']}).")
        elif a.cmd == "delete":
            nodes = load_chat(a.chat)
            if a.id not in nodes:
                raise SystemExit(f"No message {a.id} in {a.chat}")
            gone = subtree(nodes, a.id)
            whole = len(gone) == len(nodes)
            if not a.yes:
                print(f"Would delete {', '.join(gone)}" + (" (the whole chat)" if whole else "")
                      + ". Run again with --yes to delete.")
            else:
                r = delete_messages(a.chat, a.id, gone)
                print(f"Deleted {', '.join(r['deleted'])}" + (", and with them the chat." if r["chat_deleted"] else "."))
        elif a.cmd == "delete-chat":
            count = len(load_chat(a.chat))
            if not a.yes:
                print(f"Would delete the chat {a.chat} and its {count} messages. Run again with --yes to delete.")
            else:
                delete_chat(a.chat, count)
                print(f"Deleted the chat {a.chat} ({count} messages).")
        elif a.cmd == "show":
            nodes = load_chat(a.chat)
            print(transcript(a.ai, path_to(nodes, a.id), "NNNN", check=a.check))
        elif a.cmd == "view":
            write_views(a.chat, a.id)
        elif a.cmd == "chats":
            for c in list_chats(include_archive=a.archive):
                tag = f" [{c['source']}]" if c["archived"] else ""
                print(f"{c['chat']}  ({c['messages']} messages){tag}  {c['title']}")
        elif a.cmd == "search":
            for h in search_vault(a.query):
                print(f"[{h['kind']}] {h['ref']} — {h['title']}\n  {h['snippet']}")
        elif a.cmd == "check":
            res = checker.check_vault(
                VAULT, CFG.get("research", ""),
                CFG.get("workshop", ""),
                CFG.get("notation_pack", ""))
            print(checker.format_check_markdown(res))
            if not res["ok"]:
                raise SystemExit(1)
        elif a.cmd == "scratch":
            d = make_scratch(a.dest, a.stub)
            if a.example:
                add_example(d)
            print(f"Scratch copy: {d}\n"
                  f"Its page:     python3 {d}/.branch/branch.py serve   (port {CFG['port'] + 34})\n"
                  + ("AIs:          stand-ins (--stub)\n" if a.stub else
                     "AIs:          the real ones; each reply uses your plans' allowance\n")
                  + "Its repositories can't push. Delete the folder when you're done.")
        elif a.cmd == "pair":
            c = new_pair_code(a.name or "the laptop")
            _, fqdn = tailscale_https_fqdn()
            print(f"Pairing code: {c['code']}  (works once, for {c['minutes']} minutes)\n"
                  f"On the device, open https://{fqdn or '<this laptop>'}/#pair={c['code']}\n"
                  "or open the page there and type the code."
                  + ("" if HOST["device_keys"] else "\nNote: the page doesn't ask for keys yet (device_keys in host.toml)."))
        elif a.cmd == "trial-copy":
            make_scratch(a.dest, a.stub, tool_src=a.tool_src, copy_chats=True, port=a.port,
                         extra_toml=f"trial = true\nlive_port = {a.live_port}\n")
        elif a.cmd == "test-staging":
            sys.exit(test_staging(a.minutes))
        elif a.cmd == "shots-staging":
            sys.exit(shots_staging(a.click, a.size, a.wait))
        elif a.cmd == "staging":
            st = setup_staging()
            print(f"Staging checkout: {st['staging_dir']}  (branch {st['branch']})\n"
                  f"Edit and commit the tool there, never in {TOOL_DIR}. The owner tries it with the page's Tool button.\n"
                  f"Changes not yet live: {', '.join(st['files']) or 'none'}"
                  + (f"\nUncommitted in staging: {', '.join(st['staging_dirty'])}" if st["staging_dirty"] else "")
                  + ("\nThe live tool changed since staging branched off: merge HEAD of the vault into it." if st["behind"] else ""))
        elif a.cmd == "preamble":
            print("Wrote preamble.sty." if write_preamble() else "preamble.sty is already up to date.")
        elif a.cmd == "pull":
            for r in pull_repos():
                print(f"{'ok ' if r['ok'] else 'FAIL'} {r['repo']}: {r['out']}")
        elif a.cmd == "sync":
            res = sync_all()
            for r in res["repos"]:
                print(f"{'ok ' if r['ok'] else 'FAIL'} {r['repo']}: {r['out']}")
            v = res["vault"]
            print(f"{'ok ' if v['ok'] else 'FAIL'} vault: {v['out']}")
    except AskError as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
