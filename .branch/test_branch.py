#!/usr/bin/env python3
"""End-to-end scratch-copy test suite for .branch/branch.py, archive, sync, and companion APIs.

Always runs inside a throwaway `branch.py scratch --stub` copy in /tmp on a random local port,
never touching the real vault's chats/ or calling real paid/subscription AI CLIs.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
VAULT = TOOL_DIR.parent
BRANCH_PY = TOOL_DIR / "branch.py"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def req(base: str, path: str, body: dict | None = None) -> tuple[int, dict | str]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {} if body is None else {"Content-Type": "application/json", "Origin": base}
    r = urllib.request.Request(base + path, data=data, headers=headers,
                               method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "application/json" in ctype else raw)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


def gate_tests(tmp_root: Path) -> None:
    """The gate (host.toml): device keys, the Tailscale login check, exact origins, the page's script policy,
    and pushing only through the page's mirror, after a tap, never a commit that holds a secret."""
    d = tmp_root / "gated"
    subprocess.run([sys.executable, str(BRANCH_PY), "scratch", str(d), "--stub", "--example"], check=True, capture_output=True, text=True)
    with (d / ".branch" / "scratch.toml").open("a", encoding="utf-8") as f:
        f.write("honor_host = true\n")
    gh, mirrors = tmp_root / "github", tmp_root / "mirrors"
    gh.mkdir()
    mirrors.mkdir()
    repo = "research"
    git = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True, text=True)
    if (d / repo / ".git").exists():
        git("clone", "--quiet", "--bare", str(d / repo), str(gh / f"{repo}.git"))
        git("clone", "--quiet", "--bare", str(gh / f"{repo}.git"), str(mirrors / f"{repo}.git"))
        git("-C", str(mirrors / f"{repo}.git"), "config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*")
        git("-C", str(d / repo), "remote", "set-url", "origin", str(mirrors / f"{repo}.git"))
        git("-C", str(d / repo), "remote", "set-url", "--push", "origin", str(mirrors / f"{repo}.git"))
        git("-C", str(d / repo), "fetch", "--quiet", "origin")
    host = tmp_root / "host.toml"
    host.write_text(f'state_dir = "{tmp_root / "state"}"\nmirrors_dir = "{mirrors}"\n'
                    'device_keys = true\ntailscale_logins = ["owner@github"]\n', encoding="utf-8")
    env = {**os.environ, "BRANCHES_HOST": str(host)}
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    srv = subprocess.Popen([sys.executable, str(d / ".branch" / "branch.py"), "serve", "--port", str(port)],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=d, env=env)
    try:
        import http.client as _hc

        def call(method: str, path: str, body: dict | None = None, **hdr) -> tuple[int, dict, dict]:
            h = {"Tailscale-User-Login": "owner@github", "Origin": base, "Content-Type": "application/json", **hdr}
            h = {k: v for k, v in h.items() if v is not None}
            conn = _hc.HTTPConnection("127.0.0.1", port, timeout=60)
            try:
                conn.request(method, path, body=None if body is None else json.dumps(body).encode(), headers=h)
                resp = conn.getresponse()
                raw = resp.read()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                try:
                    return resp.status, json.loads(raw), hdrs
                except ValueError:
                    return resp.status, {"raw": raw.decode("utf-8", "replace")}, hdrs
            finally:
                conn.close()

        for _ in range(100):
            try:
                if call("GET", "/")[0] in (200, 401, 403):
                    break
            except OSError:
                time.sleep(0.1)
        # The page itself loads without a key, with a script policy and a nonce on each of its scripts
        st, page, hdrs = call("GET", "/")
        csp = hdrs.get("content-security-policy", "")
        assert st == 200 and "'strict-dynamic'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0], csp
        nonce = csp.split("'nonce-")[1].split("'")[0]
        assert page["raw"].count("<script") == page["raw"].count(f'<script nonce="{nonce}"') >= 4
        # Wrong Tailscale login, or none: refused, even for the page
        assert call("GET", "/", **{"Tailscale-User-Login": "eve@github"})[0] == 403
        assert call("GET", "/api/chats", **{"Tailscale-User-Login": None})[0] == 403
        # No key: the API asks this device to pair
        st, r, _ = call("GET", "/api/chats")
        assert st == 401 and r.get("pair") is True, (st, r)
        # A code from the command line pairs once
        out = subprocess.run([sys.executable, str(d / ".branch" / "branch.py"), "pair", "--name", "test"],
                             capture_output=True, text=True, cwd=d, env=env, check=True).stdout
        code = out.split("Pairing code: ")[1].split()[0]
        assert call("POST", "/api/pair", {"code": "WRONG-CODE0", "name": "x"})[0] == 409
        st, r, _ = call("POST", "/api/pair", {"code": code.lower(), "name": "Phone"})
        assert st == 200 and len(r["key"]) > 30, r
        key = r["key"]
        assert call("POST", "/api/pair", {"code": code, "name": "again"})[0] == 409
        assert call("GET", "/api/chats", **{"X-Branches-Key": key})[0] == 200
        assert call("GET", "/api/chats", **{"X-Branches-Key": key[:-1] + "x"})[0] == 401
        # A POST from another port (the Try page) or with no Origin is refused, key or not
        assert call("POST", "/api/pull", {}, **{"X-Branches-Key": key, "Origin": f"http://127.0.0.1:{port + 1}"})[0] == 403
        assert call("POST", "/api/pull", {}, **{"X-Branches-Key": key, "Origin": None})[0] == 403
        # A paired device makes a code for the next one; revoking a device locks it out
        st, c2, _ = call("POST", "/api/devices/code", {}, **{"X-Branches-Key": key})
        st, r2, _ = call("POST", "/api/pair", {"code": c2["code"], "name": "Tablet"})
        key2 = r2["key"]
        st, devs, _ = call("GET", "/api/devices", **{"X-Branches-Key": key})
        assert st == 200 and [x["name"] for x in devs["devices"]] == ["Phone", "Tablet"] and devs["devices"][0]["this"]
        call("POST", "/api/devices/revoke", {"id": r2["id"]}, **{"X-Branches-Key": key})
        assert call("GET", "/api/chats", **{"X-Branches-Key": key2})[0] == 401
        assert "hash" not in json.dumps(devs) and key not in (tmp_root / "state" / "devices.json").read_text()
        # Push: a reply's commit can't go up by itself (the mirror is the only remote); the page lists it,
        # pushes exactly what it listed, and refuses a commit that adds what looks like a token
        if (d / repo / ".git").exists():
            w = d / repo
            (w / "gate-test.md").write_text("probe\n", encoding="utf-8")
            git("-C", str(w), "add", "gate-test.md")
            git("-C", str(w), "commit", "--quiet", "-m", "Gate test commit")
            st, pend, _ = call("POST", "/api/push-preview", {}, **{"X-Branches-Key": key})
            mine = [x for x in pend["repos"] if x["repo"] == repo]
            assert st == 200 and mine and [c["subject"] for c in mine[0]["commits"]] == ["Gate test commit"], pend
            assert call("POST", "/api/push", {"expect": {repo: "0" * 40}}, **{"X-Branches-Key": key})[1]["results"][0]["ok"] is False
            st, r, _ = call("POST", "/api/push", {"expect": {repo: mine[0]["tip"]}}, **{"X-Branches-Key": key})
            assert st == 200 and r["results"][0]["ok"], r
            br = mine[0]["branch"]
            assert subprocess.run(["git", "-C", str(gh / f"{repo}.git"), "log", "-1", "--format=%s", br],
                                  capture_output=True, text=True).stdout.strip() == "Gate test commit"
            (w / "leak.md").write_text("ghp_" + "a1B2" * 9 + "\n", encoding="utf-8")
            git("-C", str(w), "add", "leak.md")
            git("-C", str(w), "commit", "--quiet", "-m", "Leak")
            st, pend, _ = call("POST", "/api/push-preview", {}, **{"X-Branches-Key": key})
            mine = [x for x in pend["repos"] if x["repo"] == repo][0]
            assert mine["secrets"] == ["a GitHub token"], mine
            st, r, _ = call("POST", "/api/push", {"expect": {repo: mine["tip"]}}, **{"X-Branches-Key": key})
            assert r["results"][0]["ok"] is False and "token" in r["results"][0]["out"], r
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()


def main() -> None:
    tmp_root = Path(tempfile.mkdtemp(prefix="branch-test-suite-"))
    scratch_dir = tmp_root / "scratch"
    bare_remote = tmp_root / "vault-remote.git"
    srv = None
    try:
        # 1. Create scratch copy with stub AIs
        subprocess.run([sys.executable, str(BRANCH_PY), "scratch", str(scratch_dir), "--stub", "--example"],
                       check=True, capture_output=True, text=True)
        assert (scratch_dir / ".branch" / "scratch.toml").is_file()

        # Seed one archived conversation + _harvest.md in scratch copy to test read-only archive behavior
        real_arch = VAULT / "archive"
        sample_arch_name = None
        if real_arch.is_dir():
            (scratch_dir / "archive").mkdir(exist_ok=True)
            if (real_arch / "_harvest.md").is_file():
                shutil.copy2(real_arch / "_harvest.md", scratch_dir / "archive" / "_harvest.md")
            sample_dirs = sorted(d for d in real_arch.iterdir() if d.is_dir() and not d.name.startswith(("_", ".")))
            if sample_dirs:
                sample_arch_name = f"archive/{sample_dirs[0].name}"
                shutil.copytree(sample_dirs[0], scratch_dir / "archive" / sample_dirs[0].name)

        # 2. Start scratch HTTP server on an isolated port
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        srv = subprocess.Popen(
            [sys.executable, str(scratch_dir / ".branch" / "branch.py"), "serve", "--port", str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**os.environ, "BRANCH_TS_FQDN": "desk.tail0000.ts.net"},
        )
        for _ in range(40):
            try:
                code, _ = req(base, "/api/config")
                if code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            raise AssertionError("Scratch server failed to start in time.")

        # 3. Static offline vendor & config
        code, html = req(base, "/")
        assert code == 200 and '/vendor/marked.min.js' in html
        code, mjs = req(base, "/vendor/marked.min.js")
        assert code == 200 and len(mjs) > 10_000, "Local marked.min.js not served"
        code, cfg = req(base, "/api/config")
        assert code == 200 and cfg["scratch"] == str(scratch_dir)
        assert any(a["key"] == "claude" for a in cfg["ais"])
        assert any(a["key"] == "gemini" for a in cfg["ais"])

        # 4. Consistency check, refs, cites & workshop
        code, chk = req(base, "/api/check")
        assert code == 200 and chk["ok"] is True, f"Consistency check failed: {chk}"
        code, refs = req(base, "/api/refs")
        assert code == 200 and "core-02" in refs and "leanings.md" in refs
        assert any(k.startswith("spec/core.md#§") for k in refs), "Section anchors missing from /api/refs"
        code, cites = req(base, "/api/cites")
        assert code == 200 and len(cites) >= 10
        code, ws = req(base, "/api/workshop")
        assert code == 200 and "## Consistency check" in ws["text"] and "## Current dated leanings" in ws["text"]

        # 5. Create chat, rename via /api/chat-meta
        code, created = req(base, "/api/new", {
            "title": "Blanks and emptiness",
            "text": "Testing how a blank area differs from an empty one in core-02.",
        })
        assert code == 200
        chat = created["chat"]
        assert created["id"] == "0001"

        code, meta_res = req(base, "/api/chat-meta", {
            "chat": chat,
            "title": "Blanks vs emptiness",
        })
        assert code == 200 and meta_res == {"chat": chat, "title": "Blanks vs emptiness"}

        # 6. Normal stub reply (0002)
        code, ask_res = req(base, "/api/ask", {"chat": chat, "id": "0001", "ai": "claude"})
        assert code == 200 and ask_res["id"] == "0002"

        # 7. Side-question (aside: true) under 0002 -> 0003 (author) -> 0004 (gemini)
        code, say_aside = req(base, "/api/say", {
            "chat": chat, "parent": "0002", "text": "Quick side-question on terminology.", "aside": True,
        })
        assert code == 200 and say_aside["id"] == "0003"
        code, ask_aside = req(base, "/api/ask", {
            "chat": chat, "id": "0003", "ai": "gemini", "aside": True,
        })
        assert code == 200 and ask_aside["id"] == "0004"

        code, chat_data = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        assert code == 200
        # newest should remain 0002 on the main branch rather than jumping into the aside
        assert chat_data["newest"] == "0002", f"Expected newest=0002, got {chat_data['newest']}"
        by_id = {n["id"]: n for n in chat_data["nodes"]}
        assert by_id["0003"]["aside"] is True and by_id["0004"]["aside"] is True

        # Verify main branch follow-up (0005 under 0002) never includes the aside in its transcript
        code, say_main = req(base, "/api/say", {
            "chat": chat, "parent": "0002", "text": "Continuing the main branch argument.",
        })
        assert code == 200 and say_main["id"] == "0005"
        show_proc = subprocess.run(
            [sys.executable, str(scratch_dir / ".branch" / "branch.py"), "show", chat, "0005", "claude"],
            check=True, capture_output=True, text=True,
        )
        assert "Quick side-question on terminology." not in show_proc.stdout
        assert "Continuing the main branch argument." in show_proc.stdout

        # 8. Collaborative cross-vendor check (check: true) on 0002 by gemini -> 0006
        code, chk_reply = req(base, "/api/ask", {
            "chat": chat, "id": "0002", "ai": "gemini", "check": True,
        })
        assert code == 200 and chk_reply["id"] == "0006"
        code, chat_data = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        by_id = {n["id"]: n for n in chat_data["nodes"]}
        assert by_id["0006"]["check"] is True
        assert "collaborative check" in by_id["0006"]["text"]

        # 9. Plain reply -> 0007 (a "fresh" flag, from an old page, is ignored)
        code, plain_reply = req(base, "/api/ask", {
            "chat": chat, "id": "0005", "ai": "claude", "fresh": True,
        })
        assert code == 200 and plain_reply["id"] == "0007"
        code, chat_data = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        assert "fresh" not in {n["id"]: n for n in chat_data["nodes"]}["0007"]

        # 10. Opt-in Draft Companion (/api/check-draft)
        code, dc = req(base, "/api/check-draft", {
            "chat": chat,
            "parent": "0005",
            "text": "Should we overload the negation operator here or keep denial separate?",
            "ai": "claude",
        })
        assert code == 200 and dc["fit"] in ("here", "aside", "new-chat")
        assert isinstance(dc["existing"], list)
        assert "overload" not in dc["polish"].lower() or dc["polish_note"]

        # 11. Spin-off chat (from_ref)
        code, spun = req(base, "/api/new", {
            "title": "Spun off inquiry",
            "text": "Picking up from 0002.",
            "from_ref": f"chats/{chat}/0002",
        })
        assert code == 200
        code, spun_data = req(base, f"/api/chat/{urllib.parse.quote(spun['chat'])}")
        assert spun_data["nodes"][0]["continued_from"] == f"chats/{chat}/0002"

        # 12. Edit (in-place & branch) and Delete
        code, ed1 = req(base, "/api/edit", {"chat": chat, "id": "0005", "text": "Edited answered message."})
        assert code == 200 and ed1["how"] == "branch"  # 0005 has child 0007
        new_branch_id = ed1["id"]
        code, ed2 = req(base, "/api/edit", {"chat": chat, "id": new_branch_id, "text": "Edited unanswered message."})
        assert code == 200 and ed2["how"] == "in-place"
        code, del_res = req(base, "/api/delete", {"chat": chat, "id": new_branch_id, "expect": [new_branch_id]})
        assert code == 200 and del_res["deleted"] == [new_branch_id]

        # 13. Wrap-up & Continue: carried context, truncation cap & continued_in
        code, wrap_res = req(base, "/api/ask", {"chat": chat, "id": "0007", "ai": "claude", "wrap": True})
        assert code == 200
        wrap_id = wrap_res["id"]

        code, cont_created = req(base, "/api/new", {
            "title": "Inset follow-up",
            "text": "Does an inset map need its own legend?",
            "from_ref": f"chats/{chat}/{wrap_id}",
        })
        assert code == 200
        cont_chat = cont_created["chat"]

        # Origin chat now points forward via continued_in
        code, orig_data = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        assert code == 200
        assert any(c["chat"] == cont_chat for c in orig_data.get("continued_in", [])), "Missing continued_in link"

        # Normal reply in continuation chat carries <carried from=...>
        show_cont = subprocess.run(
            [sys.executable, str(scratch_dir / ".branch" / "branch.py"), "show", cont_chat, "0001", "claude"],
            check=True, capture_output=True, text=True,
        )
        assert f'<carried from="chats/{chat}/{wrap_id}">' in show_cont.stdout
        assert "Does an inset map need its own legend?" in show_cont.stdout

        code, cont_reply = req(base, "/api/ask", {"chat": cont_chat, "id": "0001", "ai": "claude"})
        assert code == 200
        code, cont_data = req(base, f"/api/chat/{urllib.parse.quote(cont_chat)}")
        cont_nodes = {n["id"]: n for n in cont_data["nodes"]}
        assert "carried context" in cont_nodes[cont_reply["id"]]["text"]

        # Truncation cap (~6,000 chars) cuts overlong spin-off source cleanly
        code, long_msg = req(base, "/api/say", {"chat": cont_chat, "parent": "0001", "text": "A" * 7500})
        assert code == 200
        code, cap_chat = req(base, "/api/new", {
            "title": "Cap test",
            "text": "Checking carried truncation.",
            "from_ref": f"chats/{cont_chat}/{long_msg['id']}",
        })
        assert code == 200
        show_cap = subprocess.run(
            [sys.executable, str(scratch_dir / ".branch" / "branch.py"), "show", cap_chat["chat"], "0001", "claude"],
            check=True, capture_output=True, text=True,
        )
        assert "cut at 6000 characters" in show_cap.stdout

        # 13b. Passage-anchored margin notes (check=True, aside=True) & Compass / Ephemeral Ask Repo
        code, margin_res = req(base, "/api/ask", {
            "chat": cont_chat, "id": cont_reply["id"], "ai": "gemini", "check": True, "aside": True,
        })
        assert code == 200
        code, cont_data = req(base, f"/api/chat/{urllib.parse.quote(cont_chat)}")
        mnode = {n["id"]: n for n in cont_data["nodes"]}[margin_res["id"]]
        assert mnode["aside"] is True and mnode["check"] is True

        code, comp = req(base, "/api/compass")
        assert code == 200 and "delegated" in comp and "open_questions" in comp and "leanings" in comp

        chats_before_qa = sorted(p.name for p in (scratch_dir / "chats").iterdir())
        code, qa = req(base, "/api/ask-repo", {
            "question": "How do core-02 and w1-06 treat symbols and blank areas?",
            "ai": "claude",
        })
        assert code == 200 and "core-02" in qa["answer"] and qa["suggested_chat"] is not None
        assert "mode" not in qa["suggested_chat"] and qa["suggested_chat"]["question"]
        chats_after_qa = sorted(p.name for p in (scratch_dir / "chats").iterdir())
        assert chats_before_qa == chats_after_qa, "Ephemeral Ask Repo must never create chat folders!"

        # 14. Archive read-only enforcement & search
        if sample_arch_name:
            code, arch_chat = req(base, f"/api/chat/{urllib.parse.quote(sample_arch_name, safe='')}")
            assert code == 200 and arch_chat["archived"] is True and len(arch_chat["nodes"]) >= 1
            code, err = req(base, "/api/say", {"chat": sample_arch_name, "parent": "0001", "text": "mutate"})
            assert code == 409 and "read-only" in err["error"]
            code, err = req(base, "/api/delete-chat", {"chat": sample_arch_name})
            assert code == 409 and "read-only" in err["error"]
            code, hits = req(base, "/api/search?q=blank")
            assert code == 200 and len(hits) >= 1

        # 15. Cross-device Sync (/api/sync) against a temporary bare remote (ensuring _steps/ is ignored)
        steps_dir = scratch_dir / "chats" / chat / "_steps"
        steps_dir.mkdir(exist_ok=True)
        (steps_dir / "0002.json").write_text('{"seconds": 1, "steps": []}', encoding="utf-8")

        subprocess.run(["git", "init", "--bare", "--quiet", str(bare_remote)], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "init", "--quiet", "-b", "main"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "config", "user.name", "Scratch Test"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "add", ".gitignore", "AGENTS.md"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "commit", "--quiet", "-m", "Initial vault"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "remote", "add", "origin", str(bare_remote)], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "push", "--quiet", "-u", "origin", "main"], check=True)

        code, sync_res = req(base, "/api/sync", {})
        assert code == 200 and sync_res["vault"]["ok"] is True
        assert sync_res["vault"]["committed"] is True and sync_res["vault"]["pushed"] is True

        tracked = subprocess.run(
            ["git", "--git-dir", str(bare_remote), "ls-tree", "-r", "--name-only", "main"],
            check=True, capture_output=True, text=True,
        ).stdout.splitlines()
        assert any(p.startswith(f"chats/{chat}/0001.md") for p in tracked), "Chat notes were not synced"
        assert not any("_steps/" in p for p in tracked), "_steps/ trace files leaked into git sync!"

        def wait_idle() -> dict:
            for _ in range(260):
                c_l, lv = req(base, "/api/live")
                c_cfg, cf = req(base, "/api/config")
                if c_l == 200 and c_cfg == 200 and not lv.get("active") and not cf.get("busy"):
                    return lv
                time.sleep(0.05)
            raise AssertionError("Server runner did not finish in time.")

        # 16. Draft splitting, misunderstanding prereq, server batch runner, queue, and retroactive aside toggle
        code, split_dc = req(base, "/api/check-draft", {
            "chat": chat,
            "parent": "0007",
            "text": (
                "1. Assuming symbols are single things, how is architecture stored as a denial?\n"
                "2. On point 2 of your reply, does one sheet, one scale hold?\n"
                "3. After that, how should an inset be read?\n"
                "4. Unrelated topic: how do old maps show the sea?\n"
                "5. Quick check: Greek letters for atoms?\n"
                "6. Remind me on notation for roads?"
            ),
            "ai": "claude",
        })
        assert code == 200
        assert split_dc.get("prereq") and split_dc["prereq"]["kind"] == "aside"
        dests = [p["dest"] for p in split_dc["parts"]]
        # Items 5 and 6 bundled into one aside; main + branch + next + new-chat + aside = 5 parts
        assert dests == ["main", "branch", "next", "new-chat", "aside"], f"Unexpected split dests: {dests}"
        assert "metatheoretic design" in split_dc["parts"][0]["text"]

        # Run a multi-part plan: main + sibling branch + bundled aside + auto-next + paused-next + saved spin-off chat
        code, plan_res = req(base, "/api/run-plan", {
            "chat": chat,
            "parent": "0007",
            "ai": "claude",
            "parts": [
                {"dest": "main", "text": "Main question on scale.", "label": "Scale"},
                {"dest": "branch", "text": "Point 2 follow-up in a sibling branch.", "label": "Point 2"},
                {"dest": "aside", "text": "Bundled quick notation checks.", "label": "Quick checks"},
                {"dest": "next", "text": "Auto follow-up right after main is answered.", "pause": False},
                {"dest": "next", "text": "Paused follow-up to review after auto.", "pause": True},
                {"dest": "new-chat", "text": "Old maps spin-off inquiry.", "label": "Old maps inquiry", "ask": False},
            ],
        })
        assert code == 200 and plan_res["started"] == 3 and len(plan_res["new_chats"]) == 1
        lv_done = wait_idle()
        assert not lv_done.get("error"), f"Batch runner error: {lv_done.get('error')}"
        # 3 initial tasks + 1 auto-continued sequential turn = 4 completed AI replies
        assert len(lv_done.get("completed", [])) == 4, f"Expected 4 completed replies, got {lv_done}"

        code, after_plan = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        assert code == 200
        nodes_map = {n["id"]: n for n in after_plan["nodes"]}
        main_created, branch_created, aside_created = plan_res["created"]
        assert nodes_map[main_created]["parent"] == "0007" and not nodes_map[main_created]["aside"]
        assert nodes_map[branch_created]["parent"] == "0007" and not nodes_map[branch_created]["aside"]
        # Aside is parented under the new main prompt so it sees main's context while staying out of main's branch
        assert nodes_map[aside_created]["parent"] == main_created and nodes_map[aside_created]["aside"] is True
        # Paused follow-up should now be ready at the head of _queue.json under the auto-turn's AI reply
        q_items = after_plan["queue"]
        assert len(q_items) == 1 and not q_items[0]["wait_for"] and q_items[0]["parent"] == lv_done["focus"]

        # Prerequisite aside + parked draft flow
        park_parent = lv_done["focus"]
        code, pre_res = req(base, "/api/run-plan", {
            "chat": chat,
            "parent": park_parent,
            "ai": "gemini",
            "consume_qid": q_items[0]["qid"],
            "parts": [
                {"dest": "aside", "text": "Does core-02 treat a symbol as a kind?", "aside": True},
                {"dest": "park", "text": "My parked real question once the premise is clear."},
            ],
        })
        assert code == 200 and pre_res["started"] == 1
        wait_idle()
        code, after_pre = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        q_after = after_pre["queue"]
        assert len(q_after) == 1 and q_after[0]["parent"] == park_parent and q_after[0]["wait_for_aside"] == ""
        code, q_dropped = req(base, "/api/queue-drop", {"chat": chat, "qid": q_after[0]["qid"]})
        assert code == 200 and q_dropped["queue"] == []

        # Retroactive tuck Q&A into aside & promote back to main branch
        code, tuck_res = req(base, "/api/toggle-aside", {"chat": chat, "id": branch_created, "aside": True})
        assert code == 200 and tuck_res["aside"] is True and tuck_res["parent"] == "0007"
        assert len(tuck_res["changed"]) == 2  # branch_created + its AI reply
        code, after_tuck = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        nm_tuck = {n["id"]: n for n in after_tuck["nodes"]}
        for cid in tuck_res["changed"]:
            assert nm_tuck[cid]["aside"] is True
        code, prom_res = req(base, "/api/toggle-aside", {"chat": chat, "id": tuck_res["changed"][-1], "aside": False})
        assert code == 200 and prom_res["aside"] is False
        code, after_prom = req(base, f"/api/chat/{urllib.parse.quote(chat)}")
        nm_prom = {n["id"]: n for n in after_prom["nodes"]}
        for cid in prom_res["changed"]:
            assert nm_prom[cid]["aside"] is False

        # 17. Auto-generated chat titles (instant fallback + background AI refinement + manual-rename race safety)
        def wait_titles_settled() -> None:
            for _ in range(80):
                c_l, lv = req(base, "/api/live")
                if c_l == 200 and not lv.get("title_pending"):
                    return
                time.sleep(0.05)
            raise AssertionError("Background auto-title did not settle in time.")

        code, auto_res = req(base, "/api/run-plan", {
            "new_chat": {"from_ref": ""},
            "ai": "claude",
            "parts": [{
                "dest": "main",
                "text": "> quoted context\n\nDoes `core-02` treat symbols as kinds rather than single things in our theory?",
            }],
        })
        assert code == 200
        auto_chat = auto_res["chat"]
        wait_idle()
        wait_titles_settled()
        code, auto_data = req(base, f"/api/chat/{urllib.parse.quote(auto_chat)}")
        assert code == 200
        gen_title = auto_data["nodes"][0]["title"]
        assert gen_title == "Core-02 treat symbols as kinds", f"Unexpected auto-generated title: {gen_title!r}"

        # Manual rename before slow auto-title finishes must never be overwritten, and works while reply is running
        code, race_res = req(base, "/api/run-plan", {
            "new_chat": {"from_ref": ""},
            "ai": "gemini",
            "parts": [{
                "dest": "main",
                "text": "STUB-TITLE-SLOW STUB-SLOW How should an inset map read the main legend?",
            }],
        })
        assert code == 200
        race_chat = race_res["chat"]
        # Rename while BOTH STUB-SLOW reply and STUB-TITLE-SLOW auto-title are actively running!
        code, live_check = req(base, "/api/config")
        assert code == 200 and live_check["busy"] is True
        code, manual_meta = req(base, "/api/chat-meta", {"chat": race_chat, "title": "My custom title"})
        assert code == 200 and manual_meta["title"] == "My custom title"
        wait_idle()
        wait_titles_settled()
        code, race_data = req(base, f"/api/chat/{urllib.parse.quote(race_chat)}")
        assert code == 200 and race_data["nodes"][0]["title"] == "My custom title"

        # Titleless CLI `branch.py new "<message>"`
        cli_new = subprocess.run(
            [sys.executable, str(scratch_dir / ".branch" / "branch.py"), "new",
             "Exploring whether folded maps require separate legends."],
            check=True, capture_output=True, text=True,
        ).stdout.strip().split()
        assert len(cli_new) == 2 and cli_new[1] == "0001"
        code, cli_data = req(base, f"/api/chat/{urllib.parse.quote(cli_new[0])}")
        assert code == 200 and "folded maps" in cli_data["nodes"][0]["title"]

        # The editor: every prompt passes it; usage per pass with running totals
        assert cfg["editor"]["enabled"] is True and cfg["editor"]["ai"] == "claude"
        code, ed = req(base, "/api/editor", {"chat": chat, "parent": "0001", "text": "go on"})
        assert code == 200 and ed["verdict"] == "pass" and ed.get("skipped") is True
        code, ed = req(base, "/api/editor", {"chat": chat, "parent": "0001",
                                             "text": "Explain why an inset should keep the main legend in place, with an argument."})
        assert code == 200 and ed["verdict"] == "pass" and ed["usage"]["reported"] is True
        assert ed["usage"]["input"] > 0 and ed["usage"]["cost_usd"] > 0 and ed["usage"]["model"] == "stub-haiku"
        code, ed = req(base, "/api/editor", {"chat": chat, "parent": "0001",
                                             "text": "Please explain how the architecture of symbols relates to blanks."})
        assert code == 200 and ed["verdict"] == "edit" and "metatheoretic design" in ed["edited"]
        code, ed = req(base, "/api/editor", {"chat": chat, "parent": "0001",
                                             "text": "1. What is a symbol here?\n2. How does a blank work given that?"})
        assert code == 200 and ed["verdict"] == "split" and len(ed["parts"]) == 2 and ed["parts"][0]["dest"] == "main"
        assert ed["order_note"]
        code, ed = req(base, "/api/editor", {"chat": None, "parent": None, "new_chat": {"from_ref": ""},
                                             "text": "What does core-02 say about symbols, in a sentence?"})
        assert code == 200 and ed["verdict"] == "answer" and "core-02" in ed["answer"]
        code, ed = req(base, "/api/editor", {"chat": chat, "parent": "0001",
                                             "text": "This prompt makes the stand-in editor fail STUB-EDITOR-FAIL on purpose."})
        assert code == 409 and "editor failed" in json.dumps(ed)
        code, eu = req(base, "/api/editor-usage")
        assert code == 200 and eu["all"]["total"] == 6 and eu["all"]["skipped"] == 1 and eu["all"]["calls"] == 4
        assert eu["today"]["cost_usd"] > 0 and len(eu["recent"]) == 6 and eu["recent"][0]["kind"] == "error"
        assert (scratch_dir / ".branch" / "editor-usage.jsonl").is_file()

        # Settles: a card under a reply, a preview of exactly what is written, one commit on the tap, undo
        import re as _re
        cl = scratch_dir / "research"
        def cl_git(*a):
            return subprocess.run(["git", "-C", str(cl), *a], check=True, capture_output=True, text=True).stdout
        head0 = cl_git("rev-parse", "HEAD").strip()
        code, st_new = req(base, "/api/new", {"text": "Shall the core stop saying scale? Yes. STUB-SETTLE", "title": "Settle test"})
        assert code == 200
        st_chat = st_new["chat"]
        code, st_ask = req(base, "/api/ask", {"chat": st_chat, "id": st_new["id"], "ai": "claude"})
        assert code == 200
        prompt_files = sorted((scratch_dir / ".branch" / "runs").glob(f"*{st_chat}-0001-claude.prompt.md"))
        assert prompt_files and "<settle-card question=" in prompt_files[-1].read_text(), "Settle card hint missing from the prompt"
        assert "This chat is in" not in prompt_files[-1].read_text(), "A reply prompt still names a chat mode"
        code, st_data = req(base, f"/api/chat/{urllib.parse.quote(st_chat)}")
        reply = next(n for n in st_data["nodes"] if n["id"] == st_ask["id"])
        m = _re.search(r'<settle-card([^>]*)>(.*?)</settle-card>', reply["text"], _re.S)
        assert m and st_data["settled"] == {}
        attrs = {k: v.replace("&quot;", '"') for k, v in _re.findall(r'([\w-]+)="([^"]*)"', m.group(1))}
        fields = {**attrs, "reason": m.group(2), "source": f"chats/{st_chat}/{st_ask['id']}", "by": "claude"}
        code, pv = req(base, "/api/settle-preview", fields)
        assert code == 200 and pv["decision"].startswith("core-") and pv["how"] == "new, adopted"
        assert [c["path"] for c in pv["changes"]] == [pv["path"], "labels.md", "log.md"]
        assert cl_git("rev-parse", "HEAD").strip() == head0, "A preview must write nothing"
        code, bad = req(base, "/api/settle", {**fields, "digest": "0" * 16})
        assert code == 200 and bad["ok"] is False and bad["changed"] is True
        assert cl_git("rev-parse", "HEAD").strip() == head0
        code, done = req(base, "/api/settle", {**fields, "digest": pv["digest"]})
        assert code == 200 and done["ok"] and done["pushed"] is False  # scratch repositories can't push
        assert cl_git("status", "--porcelain").strip() == ""
        assert cl_git("log", "-1", "--format=%s").startswith("Settle: ")
        new_file = (cl / pv["path"]).read_text()
        assert "status: adopted" in new_file and "proposed_by: Claude" in new_file and f"chats/{st_chat}/" in new_file
        assert f"**{pv['decision']}**" in (cl / "labels.md").read_text()
        log_top = (cl / "log.md").read_text().split("\n## ", 2)[1]
        assert log_top.startswith(f"{time.strftime('%Y-%m-%d')} · the author with Claude (Settle: ")
        code, st_data = req(base, f"/api/chat/{urllib.parse.quote(st_chat)}")
        assert st_data["settled"][st_ask["id"]]["sha"] == done["sha"]
        code, lst = req(base, "/api/settles")
        assert code == 200 and lst["settles"][0]["sha"] == done["sha"] and not lst["settles"][0]["undone"]
        assert "core" in lst["scopes"] and lst["decisions"]
        # a later reply sees what was settled; a check gets no card hint
        code, said = req(base, "/api/say", {"chat": st_chat, "parent": st_ask["id"], "text": "Thanks."})
        req(base, "/api/ask", {"chat": st_chat, "id": said["id"], "ai": "claude"})
        p2 = sorted((scratch_dir / ".branch" / "runs").glob(f"*{st_chat}-{said['id']}-claude.prompt.md"))[-1].read_text()
        assert f"Author settled from this message: {pv['path']}" in p2
        req(base, "/api/ask", {"chat": st_chat, "id": st_ask["id"], "ai": "gemini", "check": True})
        p3 = sorted((scratch_dir / ".branch" / "runs").glob(f"*{st_chat}-{st_ask['id']}-gemini.prompt.md"))[-1].read_text()
        assert "Settling. When" not in p3
        # undo takes it back with a new commit; a second undo is refused
        code, undone = req(base, "/api/settle-undo", {"sha": done["sha"]})
        assert code == 200 and undone["ok"]
        assert not (cl / pv["path"]).exists() and f"**{pv['decision']}**" not in (cl / "labels.md").read_text()
        assert cl_git("diff", head0, "HEAD", "--stat").strip() == "", "Undo must restore the repository exactly"
        code, again = req(base, "/api/settle-undo", {"sha": done["sha"]})
        assert code == 409
        code, lst = req(base, "/api/settles")
        assert lst["settles"][0]["undone"]
        code, st_data = req(base, f"/api/chat/{urllib.parse.quote(st_chat)}")
        assert st_data["settled"] == {}
        # settling an existing decision updates its header and appends a paragraph; undo restores the file
        dec = next(d for d in lst["decisions"] if d["id"].startswith("w1-"))
        dpath = next((cl / "decisions").glob(f"{dec['id']}-*.md"))
        before = dpath.read_text()
        typed = {"question": dec["question"], "choice": "Kept as it is", "decision": dec["id"],
                 "status": "adopted in W1", "source": f"chats/{st_chat}/0001"}
        code, pv2 = req(base, "/api/settle-preview", typed)
        assert code == 200 and pv2["changes"][0]["path"] == dpath.relative_to(cl).as_posix()
        assert [c["path"] for c in pv2["changes"]] == [pv2["path"], "log.md"]
        code, done2 = req(base, "/api/settle", {**typed, "digest": pv2["digest"]})
        assert code == 200 and done2["ok"]
        after = dpath.read_text()
        assert "decided_by: the author" in after and "**Settled (the author," in after and "typed by the author" in after
        assert "Co-Authored-By" not in cl_git("log", "-1", "--format=%B")
        # an edit after the settle makes undo refuse rather than guess
        dpath.write_text(after + "\nA later note.\n")
        code, refused = req(base, "/api/settle-undo", {"sha": done2["sha"]})
        assert code == 409 and "changed since" in refused["error"]
        dpath.write_text(after)
        code, undone2 = req(base, "/api/settle-undo", {"sha": done2["sha"]})
        assert code == 200 and dpath.read_text() == before
        # bad input
        code, err = req(base, "/api/settle-preview", {"question": "", "choice": "x"})
        assert code == 409
        code, err = req(base, "/api/settle-preview", {"question": "Q?", "choice": "x", "decision": "core-99"})
        assert code == 409
        code, err = req(base, "/api/settle-preview", {"question": "Q?", "choice": "x", "status": "adopted in W1"})
        assert code == 409
        code, err = req(base, "/api/settle-preview", {"question": "Q?", "choice": "x", "source": "chats/nope/0001"})
        assert code == 409


        # 15. The desk: the editor at the center (stand-in editor; nothing is spent)
        def idle():
            for _ in range(100):
                c, lv = req(base, "/api/live")
                if c == 200 and not lv.get("active"):
                    return
                time.sleep(0.1)
            raise AssertionError("A reply did not finish.")
        idle()
        code, dsk = req(base, "/api/desk")
        assert code == 200 and dsk["settings"] == {"choose_thread": True, "split": True, "follow_ups": False}
        assert all({"chat", "title", "note", "state"} <= set(t) for t in dsk["threads"])
        code, st = req(base, "/api/desk-settings", {"split": False})
        assert code == 200 and st["split"] is False and st["choose_thread"] is True
        code, st = req(base, "/api/desk-settings", {"split": True})
        # a quick answer: kept out of history once dismissed, restorable for a day
        code, qa = req(base, "/api/desk-submit", {"text": "What does core-02 say about symbols?", "ai": "claude"})
        assert code == 200 and qa["entry"]["review"]["verdict"] == "answer" and qa["started"] == 0
        qid = qa["entry"]["id"]
        code, _ = req(base, "/api/desk-entry", {"id": qid, "action": "dismiss"})
        code, dsk = req(base, "/api/desk")
        assert qid not in [e["id"] for e in dsk["entries"]] and qid in [e["id"] for e in dsk["recent"]]
        code, _ = req(base, "/api/desk-entry", {"id": qid, "action": "restore"})
        code, dsk = req(base, "/api/desk")
        assert qid in [e["id"] for e in dsk["entries"]]
        code, bad = req(base, "/api/desk-entry", {"id": qid, "action": "explode"})
        assert code == 409
        # an edit with a suggestion: shown, not sent; the suggestion goes to the bar until dropped
        code, ed = req(base, "/api/desk-submit", {"text": "STUB-SUGGEST How does the architecture of quokkas meet zebras?", "ai": "claude"})
        assert code == 200 and ed["entry"]["review"]["verdict"] == "edit" and ed["started"] == 0
        assert ed["entry"]["review"]["thread"] == "new" and ed["entry"]["review"]["new_title"], ed["entry"]["review"]
        eid = ed["entry"]["id"]
        code, dsk = req(base, "/api/desk")
        assert [x["entry"] for x in dsk["suggestions"]] == [eid]
        req(base, "/api/desk-entry", {"id": eid, "action": "drop-suggestion"})
        code, dsk = req(base, "/api/desk")
        assert not dsk["suggestions"]
        # sending the reviewed brief starts a new thread; its reply comes back to the desk with its settle card
        code, sent = req(base, "/api/desk-send", {"entry": eid, "parts": [
            {"text": "STUB-SETTLE How does the metatheoretic design of quokkas meet zebras?", "thread": "new",
             "new_title": "Quokkas and blanks", "ai": "claude"}]})
        assert code == 200 and sent["started"] == 1
        new_thread = sent["entry"]["sent"][0]["chat"]
        idle()
        code, dsk = req(base, "/api/desk")
        e = next(x for x in dsk["entries"] if x["id"] == eid)
        assert e["sent"][0]["title"] == "Quokkas and blanks" and e["sent"][0]["reply"]["settle"].startswith("<settle-card")
        row = next(t for t in dsk["threads"] if t["chat"] == new_thread)
        assert row["state"] == "replied" and row["stale"] and row["ai"] == "claude"
        # the next pass shows the editor that thread's latest exchange and keeps the note it rewrites
        code, nx = req(base, "/api/desk-submit", {"text": "Are quokkas the same as wombats?", "ai": "claude", "auto_send": False})
        assert code == 200 and nx["entry"]["review"]["notes_written"] >= 1
        assert nx["entry"]["review"]["thread"] == new_thread, nx["entry"]["review"]
        code, dsk = req(base, "/api/desk")
        row = next(t for t in dsk["threads"] if t["chat"] == new_thread)
        assert not row["stale"] and row["note_by"] == "editor"
        # straight to a thread: no editor pass, sent at once
        passes = dsk["usage"]["total"]
        code, dr = req(base, "/api/desk-submit", {"text": "And for insets?", "route": "thread", "thread": new_thread, "ai": "gemini"})
        assert code == 200 and dr["started"] == 1 and dr["entry"]["route"] == "thread"
        idle()
        code, dsk = req(base, "/api/desk")
        assert dsk["usage"]["total"] == passes
        assert next(t for t in dsk["threads"] if t["chat"] == new_thread)["ai"] == "gemini"
        # a plain send the editor routes to an existing thread goes at once
        code, au = req(base, "/api/desk-submit", {"text": "Back to quokkas: does it hold in W1 as well?", "ai": "claude"})
        assert code == 200 and au["started"] == 1 and au["entry"]["sent"][0]["chat"] == new_thread
        idle()
        # follow-ups on: after the thread answers, one more pass rewrites its note and offers a next step
        req(base, "/api/desk-settings", {"follow_ups": True})
        code, fu = req(base, "/api/desk-send", {"parts": [{"text": "Once more on quokkas.", "thread": new_thread, "ai": "claude"}]})
        assert code == 200 and fu["started"] == 1
        idle()
        for _ in range(50):
            code, dsk = req(base, "/api/desk")
            if any(x["entry"] == fu["entry"]["id"] for x in dsk["suggestions"]) and next(
                    t for t in dsk["threads"] if t["chat"] == new_thread)["note"].startswith("Follow-up note"):
                break  # the suggestion can show a moment before the rewritten note is saved
            time.sleep(0.1)
        else:
            raise AssertionError("No follow-up suggestion arrived.")
        assert next(t for t in dsk["threads"] if t["chat"] == new_thread)["note"].startswith("Follow-up note")
        req(base, "/api/desk-settings", {"follow_ups": False})
        code, err = req(base, "/api/desk-send", {"parts": [{"text": "x", "thread": new_thread, "ai": "nobody"}]})
        assert code == 409
        assert (scratch_dir / ".branch" / "desk" / "log.json").is_file()

        # No chat modes (last, so its extra chats don't change the desk's thread list above): /api/new ignores a mode, prompts name none, and an older note's mode: line is harmless
        code, nm = req(base, "/api/new", {"text": "A plain chat about W1.", "title": "No modes",
                                          "mode": "settle", "question": "Ignored question?"})
        assert code == 200
        nm_root = (scratch_dir / "chats" / nm["chat"] / "0001.md").read_text()
        assert "mode:" not in nm_root and "question:" not in nm_root and "Ignored question?" not in nm_root
        old_dir = scratch_dir / "chats" / "2026-11-01-older-settle-chat"
        old_dir.mkdir()
        (old_dir / "0001.md").write_text('---\ntitle: "Older settle chat"\nparent: none\nspeaker: author\n'
                                         'created: 2026-11-01T10:00\nmode: settle\n'
                                         'question: "Is W1 the only sample theory?"\n---\n\n'
                                         'Is W1 the only sample theory?\n')
        code, old_ask = req(base, "/api/ask", {"chat": old_dir.name, "id": "0001", "ai": "claude"})
        assert code == 200
        old_prompt = sorted((scratch_dir / ".branch" / "runs").glob(f"*{old_dir.name}-0001-claude.prompt.md"))[-1].read_text()
        assert "This chat is in" not in old_prompt and "Settle mode" not in old_prompt
        assert "<settle-card question=" in old_prompt, "An older Settle chat should be offered settle cards too"
        code, ren = req(base, "/api/chat-meta", {"chat": old_dir.name, "title": "Older settle chat, renamed",
                                                 "mode": "think"})
        assert code == 200 and ren == {"chat": old_dir.name, "title": "Older settle chat, renamed"}
        old_root = (old_dir / "0001.md").read_text()
        assert 'title: "Older settle chat, renamed"' in old_root and "mode: settle" in old_root
        code, all_chats = req(base, "/api/chats")
        assert code == 200 and all("mode" not in c for c in all_chats)
        code, old_data = req(base, f"/api/chat/{urllib.parse.quote(old_dir.name)}")
        assert code == 200 and all("mode" not in n and "question" not in n for n in old_data["nodes"])

        # Tool versions: staging setup, behind-live three-dot diff, idle Try guard, promote and rollback
        wait_idle()
        excl = scratch_dir / ".git" / "info" / "exclude"
        excl.parent.mkdir(parents=True, exist_ok=True)
        excl.write_text((excl.read_text(encoding="utf-8") if excl.is_file() else "") + "\n.branch/scratch.toml\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(scratch_dir), "add", ".branch"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "commit", "--quiet", "-m", "Track tool"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "push", "--quiet", "origin", "main"], check=True)
        code, vs = req(base, "/api/versions/setup", {})
        assert code == 200 and vs["staging"] is True and vs["files"] == [] and vs["staging_dirty"] == [] and not vs["behind"]
        code, err = req(base, "/api/versions/try", {"real_ais": False})
        assert code == 409 and "no new version to try" in err["error"]
        # A direct commit on live marks staging behind without pretending staging has new files to try or promote
        live_md = scratch_dir / ".branch" / "TOOL.md"
        live_md.write_text(live_md.read_text(encoding="utf-8") + "\n<!-- live note -->\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(scratch_dir), "add", ".branch/TOOL.md"], check=True)
        subprocess.run(["git", "-C", str(scratch_dir), "commit", "--quiet", "-m", "Direct live tool note"], check=True)
        code, vs = req(base, "/api/versions")
        assert code == 200 and vs["behind"] is True and vs["files"] == [] and vs["changes"] == []
        code, err = req(base, "/api/versions/try", {"real_ais": False})
        assert code == 409
        code, vs = req(base, "/api/versions/update", {})
        assert code == 200 and vs["behind"] is False and vs["files"] == []
        # Uncommitted and committed staging edits, promote, and rollback
        stg = Path(vs["staging_dir"])
        stg_md = stg / ".branch" / "TOOL.md"
        stg_md.write_text(stg_md.read_text(encoding="utf-8") + "<!-- staged tweak -->\n", encoding="utf-8")
        code, vs = req(base, "/api/versions")
        assert code == 200 and vs["files"] == [] and vs["staging_dirty"] == [".branch/TOOL.md"]
        subprocess.run(["git", "-C", str(stg), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(stg), "commit", "--quiet", "-m", "Staged tool tweak"], check=True)
        code, vs = req(base, "/api/versions")
        assert code == 200 and vs["files"] == [".branch/TOOL.md"] and vs["staging_dirty"] == []
        assert vs["changes"] and vs["changes"][0]["subject"] == "Staged tool tweak"
        code, pr = req(base, "/api/versions/promote", {})
        assert code == 200 and pr["done"]["pushed"] is True and pr["files"] == [] and not pr["behind"] and pr["rollback"]
        code, err = req(base, "/api/versions/try", {"real_ais": False})
        assert code == 409
        code, rb = req(base, "/api/versions/rollback", {})
        assert code == 200 and rb["done"]["pushed"] is True and rb["files"] == [".branch/TOOL.md"] and not rb["behind"]
        assert rb["rollback"] is None and rb["changes"][0]["subject"] == "Staged tool tweak"

        # Permission parity in config.toml: full tool/folder/command access for both AIs, denying only sudo
        import tomllib as _tomllib
        raw_cfg = _tomllib.loads((TOOL_DIR / "config.toml").read_text(encoding="utf-8"))
        c_cmd = raw_cfg["ai"]["claude"]["command"]
        d_idx, a_idx = c_cmd.index("--disallowedTools"), c_cmd.index("--allowedTools")
        assert c_cmd[d_idx + 1:a_idx] == ["Bash(sudo *)"], c_cmd[d_idx + 1:a_idx]
        assert set(c_cmd[a_idx + 1:]) >= {"Bash", "Read", "Glob", "Grep", "Edit", "Write", "NotebookEdit", "WebSearch", "WebFetch"}
        g_cmd = raw_cfg["ai"]["gemini"]["command"]
        assert "--mode" in g_cmd and g_cmd[g_cmd.index("--mode") + 1] == "accept-edits", g_cmd

        # Tailscale HTTPS short-host redirect, HTTPS trial URLs, cross-origin POST guard, and PWA assets
        import http.client as _hc

        def raw_req(method: str, path: str, headers: dict | None = None, body: bytes = b"") -> tuple[int, dict, bytes]:
            conn = _hc.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request(method, path, body=body, headers=headers or {})
                resp = conn.getresponse()
                hdrs = {k.lower(): v for k, v in resp.getheaders()}
                return resp.status, hdrs, resp.read()
            finally:
                conn.close()

        # 1) Bare Tailscale short hostname over HTTP redirects to the full Let's Encrypt HTTPS *.ts.net URL
        st_code, hdrs, _ = raw_req("GET", "/?from=phone", {"Host": "desk"})
        assert st_code == 302 and hdrs.get("location") == "https://desk.tail0000.ts.net/?from=phone", hdrs
        # Already-HTTPS proxied requests and localhost never redirect
        st_code, _, _ = raw_req("GET", "/", {"Host": "desk", "X-Forwarded-Proto": "https"})
        assert st_code == 200
        st_code, _, _ = raw_req("GET", "/", {"Host": "localhost"})
        assert st_code == 200

        # 2) Cross-origin POST guard (protects 127.0.0.1 and tailscale serve once --lan is dropped)
        st_code, _, raw_body = raw_req("POST", "/api/pull",
                                       {"Host": f"127.0.0.1:{port}", "Origin": "https://evil.example",
                                        "Content-Type": "application/json"}, b"{}")
        assert st_code == 403 and b"Cross-origin" in raw_body
        st_code, _, _ = raw_req("POST", "/api/pull",
                                {"Host": f"127.0.0.1:{port}", "X-Forwarded-Host": "desk.tail0000.ts.net",
                                 "Origin": "https://desk.tail0000.ts.net", "Content-Type": "application/json"}, b"{}")
        assert st_code == 200

        # 3) HTTPS trial URL preservation when reached via tailscale serve
        tf = scratch_dir / ".branch" / "runs" / "trial.json"
        tf.parent.mkdir(exist_ok=True)
        tf.write_text(json.dumps({"pid": srv.pid, "port": port + 1, "dir": "", "stub": True, "sha": "abc",
                                  "dirty": False, "started": "20261210-000000"}), encoding="utf-8")
        try:
            st_code, _, raw_body = raw_req("POST", "/api/versions/open",
                                           {"Host": f"127.0.0.1:{port}", "X-Forwarded-Host": "desk.tail0000.ts.net",
                                            "X-Forwarded-Proto": "https", "Origin": "https://desk.tail0000.ts.net",
                                            "Content-Type": "application/json"}, b"{}")
            assert st_code == 200 and json.loads(raw_body)["url"] == f"https://desk.tail0000.ts.net:{port + 1}/"
        finally:
            tf.unlink(missing_ok=True)

        # 4) PWA manifest, SVG/PNG icons, and Service Worker
        st_code, hdrs, mf_raw = raw_req("GET", "/manifest.webmanifest")
        mf = json.loads(mf_raw)
        assert st_code == 200 and "application/manifest+json" in hdrs.get("content-type", "")
        assert mf["display"] == "standalone" and len(mf["icons"]) == 3
        st_code, hdrs, svg_b = raw_req("GET", "/icon.svg")
        assert st_code == 200 and "image/svg+xml" in hdrs.get("content-type", "") and b"<svg" in svg_b
        for sz in (192, 512):
            st_code, hdrs, png_b = raw_req("GET", f"/icon-{sz}.png")
            assert st_code == 200 and hdrs.get("content-type") == "image/png" and png_b.startswith(b"\x89PNG\r\n\x1a\n")
            w_px, h_px = struct.unpack(">II", png_b[16:24])
            assert (w_px, h_px) == (sz, sz)
        st_code, hdrs, sw_b = raw_req("GET", "/sw.js")
        assert st_code == 200 and "javascript" in hdrs.get("content-type", "") and b"notificationclick" in sw_b

        gate_tests(tmp_root)

        print("ALL SCRATCH TEST GROUPS PASSED.")
    finally:
        if srv is not None:
            srv.terminate()
            try:
                srv.wait(timeout=5)
            except subprocess.TimeoutExpired:
                srv.kill()
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    main()
