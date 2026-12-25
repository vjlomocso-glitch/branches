#!/usr/bin/env python3
"""A stand-in AI for scratch copies (branch.py scratch --stub): answers at once, costs nothing.
It echoes what it was asked, so a test can see what the tool sent. To test what the page shows
about a reply's work, a message can ask it to act in the scratch copy's workshop clone:
STUB-SETTLE ends the reply with a settle card. STUB-COMMIT commits a new idea and adds a To do line; STUB-DIRTY leaves a file uncommitted.
With --stream=claude or --stream=agy it prints that CLI's stream-json, as config.toml's `stream`
says; STUB-SLOW in the message makes it take a few seconds over some pretend steps, so a test
can watch the page show them. STUB-HANG never finishes: it starts a child `sleep 300` and ignores
the polite stop signal, to test that Stop ends it and everything it started.
For <draft-check>, it returns a structured JSON check result at once."""
import datetime as dt
import json
import re
import subprocess
import sys
import time
from pathlib import Path

key = sys.argv[1] if len(sys.argv) > 1 else "ai"
stream = next((a.split("=", 1)[1] for a in sys.argv[2:] if a.startswith("--stream=")), "")
flags = " ".join(a for a in sys.argv[2:] if not a.startswith("--stream=")) or "no model or effort flags"
prompt = sys.stdin.read()


def emit(obj):
    print(json.dumps(obj), flush=True)


def finish(text: str, slow: bool = False, steps: list | None = None, usage: dict | None = None) -> None:
    pause = (lambda: time.sleep(0.8)) if slow else (lambda: None)
    seq = steps if steps is not None else ([
        ("thinking", "The stand-in considers what it was asked, slowly, so the page can show it."),
        ("text", "Let me look at the To do list first."),
        ("tool", "Read", {"file_path": "workshop/todo.md"}),
        ("tool", "Grep", {"pattern": "Q1a", "path": "research"}),
        ("tool", "Bash", {"command": "git -C research status"}),
        ("text", text),
    ] if slow else [("text", text)])
    if stream == "claude":
        for i, st in enumerate(seq):
            pause()
            if st[0] == "tool":
                emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": f"t{i}", "name": st[1], "input": st[2]}]}})
                pause()
                emit({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}",
                                                               "is_error": st[1] == "Bash", "content": "ok"}]}})
                continue
            emit({"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": st[0], st[0]: ""}}})
            words = st[1].split(" ")
            for j in range(0, len(words), 6):
                emit({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
                    "type": f"{st[0]}_delta", st[0]: " ".join(words[j:j + 6]) + (" " if j + 6 < len(words) else "")}}})
                if slow:
                    time.sleep(0.15)
            emit({"type": "stream_event", "event": {"type": "content_block_stop"}})
        emit({"type": "result", "subtype": "success", "is_error": False, "result": text, **(usage or {})})
    elif stream == "agy":
        for i, st in enumerate(seq):
            pause()
            if st[0] == "tool":
                info = {"name": st[1], "parameters": {k.title(): v for k, v in st[2].items()}}
                emit({"event": "step_update", "step_update": {"step_index": i, "state": "ACTIVE", "step_type": "tool", "tool_name": st[1], "tool_info": info}})
                pause()
                emit({"event": "step_update", "step_update": {"step_index": i, "state": "DONE", "step_type": "tool", "tool_name": st[1], "tool_info": info}})
                continue
            emit({"event": "step_update", "step_update": {"step_index": i, "state": "DONE", "step_type": "agent_response",
                                                          f"{st[0]}_delta": st[1]}})
        extra = {"usage": {"promptTokenCount": usage["usage"]["input_tokens"],
                           "candidatesTokenCount": usage["usage"]["output_tokens"]}} if usage else {}
        emit({"event": "result", "result": {"status": "SUCCESS", "response": text, **extra}})
    else:
        if slow:
            time.sleep(3)
        print(text)


if "<auto-title>" in prompt:
    if "STUB-TITLE-SLOW" in prompt:
        time.sleep(1.2)
    qm = re.search(r"<question>(.*?)</question>", prompt, re.S)
    mm = re.search(r"<message>\n([\s\S]*?)\n</message>", prompt)
    raw_src = (qm.group(1).strip() if qm and qm.group(1).strip() else (mm.group(1).strip() if mm else ""))
    lines = [l.strip() for l in raw_src.splitlines() if l.strip() and not l.lstrip().startswith(">")]
    line0 = lines[0] if lines else raw_src
    line0 = re.sub(r"STUB-[A-Z-]+", "", line0)
    line0 = re.sub(r"[`*_#?.\"!]+", " ", line0)
    stop = {"does", "do", "is", "are", "can", "could", "should", "would", "how", "what", "why", "whether",
            "we", "i", "you", "the", "a", "an", "in", "on", "to", "for", "of", "from", "about", "testing",
            "please", "quick", "check", "exploring", "revisiting", "picking", "up"}
    words = [w for w in line0.split() if w.strip("-")]
    topic = [w for w in words if w.lower() not in stop][:5] or words[:5]
    out_title = " ".join(topic).strip(" -,:;—") or "Research note"
    out_title = out_title[0].upper() + out_title[1:]
    finish(out_title)
    sys.exit(0)

if "<editor>" in prompt and "A thread just answered" in prompt:
    notes = {m: f"Follow-up note for {m}: answered; one point open."
             for m in re.findall(r'<latest thread="([\w.-]+)">', prompt)}
    finish(json.dumps({"notes": notes, "suggestion": "Ask whether the answer holds in W1 too.",
                       "draft": "Does this answer hold in W1 too?"}),
           usage={"usage": {"input_tokens": len(prompt) // 4, "output_tokens": 60}, "total_cost_usd": 0.0003})
    sys.exit(0)

if "<editor>" in prompt:
    pm = re.search(r"<prompt>\n([\s\S]*?)\n</prompt>", prompt)
    ptxt = (pm.group(1) if pm else "").strip()
    low = ptxt.lower()
    if "STUB-EDITOR-FAIL" in ptxt:
        print("stand-in editor failure", file=sys.stderr)
        sys.exit(1)
    if "STUB-EDITOR-SLOW" in ptxt:
        time.sleep(6)
    numbered = [x.strip() for x in re.split(r"(?m)^\s*\d+[.)]\s+", ptxt) if x.strip()]
    if len(numbered) >= 2:
        out = {"verdict": "split", "why": "It asks two separable things.",
               "parts": [{"label": f"Part {i + 1}", "text": t, "dest": "main" if i == 0 else "next",
                          "why": "Ask first: the rest depends on it." if i == 0 else "Ask once part 1 is answered."}
                         for i, t in enumerate(numbered)],
               "order_note": "Part 1 first: part 2 builds on its answer."}
    elif low.startswith("what does") or low.startswith("where is"):
        out = {"verdict": "answer", "why": "A lookup the repository answers.",
               "answer": "core-02 treats a symbol as a kind of thing, not one thing; see spec/core.md#§2."}
    elif "architecture" in low or "stored as a denial" in low or "STUB-EDIT" in ptxt:
        edited = re.sub(r"architecture", "metatheoretic design", ptxt, flags=re.I)
        edited = re.sub(r"stored as a denial", "posited as a negative state", edited, flags=re.I)
        edited = edited.replace("STUB-EDIT ", "").replace("teh", "the")
        out = {"verdict": "edit", "why": "Software phrasing where the register prefers logic's idiom.", "edited": edited}
    else:
        out = {"verdict": "pass"}
    # The desk's passes: choose a thread for each piece, and rewrite notes for threads shown in <latest>.
    if "<threads>" in prompt:
        rows = re.findall(r"(?m)^- ([\w.-]+) \| ([^|\n]+)", prompt)
        def pick(t: str) -> dict:
            tl = t.lower()
            for slug, title in rows:
                ws = [w for w in re.findall(r"[a-z]{5,}", title.lower())]
                if ws and any(w in tl for w in ws):
                    return {"thread": slug}
            words = [w for w in re.findall(r"[A-Za-z]{4,}", t)][:4]
            return {"thread": "new", "new_title": " ".join(words).capitalize() or "New thread"}
        if out["verdict"] == "pass":
            out["verdict"] = "send"
        if out["verdict"] in ("send", "edit"):
            out.update(pick(ptxt))
        if out["verdict"] == "split":
            for pt in out["parts"]:
                pt.update(pick(pt["text"]))
        if "STUB-SUGGEST" in ptxt:
            out["suggestion"] = "Ask next whether a blank area is a symbol too."
        out["notes"] = {m: f"Stand-in note for {m}: asked, answered, one point open."
                        for m in re.findall(r'<latest thread="([\w.-]+)">', prompt)}
    n_in = len(prompt) // 4
    finish(json.dumps(out), usage={"usage": {"input_tokens": n_in, "output_tokens": 40 if out["verdict"] == "pass" else 160,
                                             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                                   "total_cost_usd": round(n_in * 1e-6 + 0.0002, 6),
                                   "modelUsage": {"stub-haiku": {}}})
    sys.exit(0)

if "<repo-qa>" in prompt:
    qm = re.search(r"<question>\n([\s\S]*?)\n</question>", prompt)
    qtxt = (qm.group(1) if qm else "").strip()
    ans = (
        f"Stand-in {key} (Ask Repo): Based on core-02 and spec/core.md#§2, a symbol stands for a kind "
        f"rather than one thing, while w1-06 reads a blank area as not surveyed. Your question ({qtxt[:80]}) touches an open "
        "point in log.md about how a legend and an inset map fit together.\n\n"
        '<suggest-chat title="One legend or two for an inset map" '
        'question="Should an inset map use the main legend or carry its own?">'
        "log.md lists this as the next question.</suggest-chat>"
    )
    if "STUB-HANG" in qtxt:
        import signal
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        subprocess.run(["sleep", "300"])
        sys.exit(0)
    slow = "STUB-SLOW" in qtxt
    finish(ans, slow=slow, steps=[
        ("thinking", "The stand-in reads the excerpts it was sent, slowly, so the page can show its reasoning: "
                     "first the decision file, then the labels it names, then what the log leaves open."),
        ("text", ans),
    ] if slow else None)
    sys.exit(0)

if "<draft-check>" in prompt:
    draft_m = re.search(r"<draft>\n([\s\S]*?)\n</draft>", prompt)
    draft_txt = (draft_m.group(1) if draft_m else "").strip()
    force_split = "<force-split>yes</force-split>" in prompt
    has_parent = "Replying under " in prompt
    low = draft_txt.lower()
    if "new topic" in low or "spin off" in low:
        fit, note = "new-chat", "This opens a separate research question from the current chat's focus."
    elif "by the way" in low or "quick question" in low or "remind me" in low:
        fit, note = "aside", "This looks like a quick clarification best kept as a side-question."
    else:
        fit, note = "here", "Fits the current conversation branch cleanly."

    def _polish_str(s: str) -> str:
        out = re.sub(r"stored as a denial", "posited as a negative state", s, flags=re.I)
        out = re.sub(r"architecture", "metatheoretic design", out, flags=re.I)
        return out

    polish = ""
    polish_note = ""
    if "stored as a denial" in low or "architecture" in low:
        polish = _polish_str(draft_txt)
        polish_note = "Nudges software phrasing toward philosophical logic idioms (register.md)."

    prereq = None
    if "symbols are single things" in low or "misunderstanding" in low or "shaky premise" in low:
        prereq = {
            "kind": "aside" if has_parent else "ask-repo",
            "question": "Does core-02 treat a symbol as a kind rather than one thing?",
            "why": "core-02 treats a symbol as a kind rather than one thing; checking this premise first avoids a wasted turn.",
        }

    # Split multi-item or multi-paragraph drafts (or multi-question drafts when force_split is set)
    numbered = [s.strip() for s in re.split(r"(?m)^\s*\d+[.)]\s+", draft_txt) if s.strip()]
    paras = [s.strip() for s in re.split(r"\n\s*\n+", draft_txt) if s.strip()]
    segs = numbered if len(numbered) >= 2 else (paras if len(paras) >= 2 else [])
    if not segs and force_split:
        qs = [s.strip() for s in re.split(r"(?<=\?)\s+", draft_txt) if s.strip()]
        if len(qs) >= 2:
            segs = qs

    parts = []
    if len(segs) >= 2:
        quick_bundle = []
        other_segs = []
        for s in segs:
            sl = s.lower()
            if any(k in sl for k in ("quick", "greek", "notation", "remind me", "housekeeping")):
                quick_bundle.append(_polish_str(s))
            else:
                other_segs.append(_polish_str(s))
        seen_main = False
        for idx_s, s in enumerate(other_segs):
            sl = s.lower()
            words = re.sub(r"[^\w\s-]", "", s).split()
            lbl = " ".join(words[:4]).capitalize() or f"Part {idx_s + 1}"
            if any(k in sl for k in ("unrelated", "new chat", "spin off", "old maps")):
                parts.append({"dest": "new-chat", "label": lbl, "text": s,
                              "why": "Distinct topic better explored in its own chat.", "pause": True})
            elif not seen_main:
                seen_main = True
                parts.append({"dest": "main", "label": lbl, "text": s,
                              "why": "Primary question for this turn.", "pause": True})
            elif has_parent and any(k in sl for k in ("point 2", "point 3", "second point", "third point", "branch")):
                parts.append({"dest": "branch", "label": lbl, "text": s,
                              "why": "Independent follow-up to another point of the parent reply.", "pause": True})
            else:
                auto = "auto-send" in sl or "straight through" in sl
                parts.append({"dest": "next", "label": lbl, "text": s,
                              "why": "Follow-up in the same thread once the previous answer lands.", "pause": not auto})
        if quick_bundle:
            parts.append({
                "dest": "aside",
                "label": "Quick checks",
                "text": "\n\n".join(quick_bundle),
                "why": "Bundled quick confirmations into one side-question.",
                "pause": True,
            })
        if len(parts) < 2:
            parts = []

    payload = {
        "fit": fit,
        "fit_note": f"Can split into {len(parts)} parts so each gets focused attention." if parts else note,
        "existing": [
            {"ref": "w1-06", "why": "Blank areas in W1"},
            {"ref": "workshop/leanings.md", "why": "Dated leanings on symbols and blanks"},
        ],
        "polish": (polish if polish != draft_txt else "") if not parts else "",
        "polish_note": (polish_note if polish != draft_txt else "") if not parts else "",
        "prereq": prereq,
        "parts": parts,
    }
    finish(json.dumps(payload, ensure_ascii=False))
    sys.exit(0)

task = re.search(r"^(Reply to .*|.* asks you.*)$", prompt, re.M)
first = f"{prompt.count(chr(10) + '### ')} messages in the branch"
last = prompt.split("</conversation>")[0].rsplit("\n### ", 1)[-1]
did = []
if "collaboratively" in (task.group(1) if task else "") or "margin notes" in (task.group(1) if task else ""):
    did.append("collaborative check")
if "<carried from=" in prompt:
    did.append("carried context")
ws = Path("workshop")
if (ws / ".git").exists() and "STUB-COMMIT" in last:
    stamp = dt.datetime.now().strftime("%H%M%S%f")
    (ws / "ideas").mkdir(exist_ok=True)
    (ws / "ideas" / f"stub-{stamp}.md").write_text(f"A stand-in idea from {key}, made to test the page.\n")
    todo = ws / "todo.md"
    todo.write_text(todo.read_text() + f"- [author] Look at stub-{stamp}. Added by the stand-in {key}.\n")
    subprocess.run(["git", "-C", str(ws), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(ws), "commit", "-q", "-m", f"Stand-in idea stub-{stamp}"], check=True)
    did.append(f"committed stub-{stamp}")
if (ws / ".git").exists() and "STUB-DIRTY" in last:
    (ws / "scratch-note.md").write_text("left uncommitted by the stand-in\n")
    did.append("left scratch-note.md uncommitted")
cl = Path("research")
is_wrap = "to wrap up this chat" in prompt
if (cl / ".git").exists() and is_wrap:
    chat = re.search(r'<conversation chat="([^"]+)" whole-tree', prompt).group(1)
    n = prompt.count("\n### ")
    log = cl / "log.md"
    head, _, rest = log.read_text().partition("\n## ")
    entry = (f"## {dt.date.today()} · the author with the stand-in {key} (wrap-up of chats/{chat})\n\n"
             f"Stand-in entry: saw {n} messages.\n\n"
             f"Next question: Does an inset map need its own legend?\n\n")
    log.write_text(head + "\n" + entry + "## " + rest)
    subprocess.run(["git", "-C", str(cl), "commit", "-q", "-am", f"Log: stand-in wrap-up of {chat}"], check=True)
    did.append(f"wrapped up {n} messages into log.md")
reply = (f"Stand-in {key}: {task.group(1) if task else '(no task line found)'} "
         f"[{first}; prompt of {len(prompt.split())} words; context block: {'yes' if '<context>' in prompt else 'no'}; "
         f"{flags}" + (f"; {'; '.join(did)}" if did else "") + "]\n\n"
         "It mentions Q1a, M3, core-01, w1-06, the thread 0001-inset-maps, the idea folded-maps, "
         "the file spec/core.md#§2, [a GitHub link](https://github.com/OWNER/research/blob/main/log.md) "
         "and `Q1b in code`, which stays plain."
         + ("\n\nNext question: Does an inset map need its own legend?" if is_wrap else "")
         + ("\n\nBy the way: wrap up and continue with whether an inset map needs its own legend."
            if "STUB-SUGGEST-WRAP" in last else "")
         + ('\n\n<settle-card question="Should the core stop saying &quot;scale&quot; for size on paper?" '
            'choice="Yes: the core says &quot;print size&quot;, and scale is kept for distance" '
            'decision="" scope="core" status="adopted">Two uses of one word invite a mix-up '
            'between the sheet and the ground.</settle-card>'
            if "STUB-SETTLE" in last else "")
         + ("; it was offered settle cards" if "Settling. When" in prompt and "STUB-SETTLE-SEEN" in last else ""))

if "STUB-HANG" in last:
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if stream == "claude":
        emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "h", "name": "Bash", "input": {"command": "sleep 300"}}]}})
    subprocess.run(["sleep", "300"])
    sys.exit(0)

finish(reply, slow="STUB-SLOW" in last)
