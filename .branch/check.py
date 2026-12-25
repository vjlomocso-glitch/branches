#!/usr/bin/env python3
"""Deterministic consistency checker for the vault and its companion repositories (no AI calls).

Checks:
1. Broken relative Markdown links across instruction files, spec/, decisions/, brief.md, labels.md
   (plus unescaped `[φ](ψ)` returning-body formulas in prose that Markdown mistakes for links).
2. Sync between labels.md, decisions/*.md, spec/theories.md and spec/w1.md.
3. Missing, broken or incomplete `spec:` and `depends_on:` fields in decision headers (including
   spec/*.md files that cite a decision without being listed in its `spec:` header).
4. Decisions whose `decided_by` is still marked unclear / to confirm.
5. Whether preamble.sty matches the notation pack.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent

# Match unescaped Markdown links (not preceded by `\`, `!` or word chars)
MD_LINK = re.compile(r"(?<![\\!])\[([^\]]+)\]\(([^)#?\s]+)(?:#[^)]*)?\)")
BACKTICK_MD = re.compile(r"`((?:[\w.-]+/)+[\w.-]+\.md)`")
DECISION_ID = re.compile(r"\b((?:core|w\d+)-\d{2})\b")
LABEL_BULLET = re.compile(r"^- \*\*([A-Za-z0-9][\w/-]*)\*\*")
LABEL_GROUP = re.compile(r"^\*\*([A-Z]+\d+)\s+")
FORMULA_TARGET = re.compile(r"^[¬∧∨→↔⊤⊥φψχθu-zA-Z0-9(),\s]+$")


def _read_frontmatter(path: Path) -> tuple[dict[str, str], str]:
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, str] = {}
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        if end != -1:
            for line in raw[3:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip().strip('"').strip("'")
            raw = raw[end + 4:]
    return meta, raw


def _strip_code_and_math(md: str) -> str:
    md = re.sub(r"(```|~~~)[\s\S]*?\1", "", md)
    md = re.sub(r"`[^`\n]+`", "", md)
    md = re.sub(r"\$\$[\s\S]+?\$\$", "", md)
    md = re.sub(r"(?<!\\)\$(?!\s)[^$\n]+?(?<!\s)\$", "", md)
    return md


def check_vault(vault: Path, research_rel: str = "", workshop_rel: str = "",
                pack_rel: str = "") -> dict:
    issues: list[dict] = []

    def add(severity: str, area: str, message: str) -> None:
        issues.append({"severity": severity, "area": area, "message": message})

    # without a research or workshop folder in config.toml, only the vault's own instruction files are checked
    res = vault / research_rel if research_rel else vault / ".branch" / "no-research"
    ws = vault / workshop_rel if workshop_rel else vault / ".branch" / "no-workshop"

    scan_files: list[tuple[Path, Path]] = []
    for name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md", "Start here.md"):
        if (vault / name).is_file():
            scan_files.append((vault / name, vault))
    for root in (res, ws):
        if root.is_dir():
            for p in sorted(root.rglob("*.md")):
                if ".git" not in p.parts:
                    scan_files.append((p, root))

    for fpath, root in scan_files:
        rel_from_vault = str(fpath.relative_to(vault))
        raw_text = fpath.read_text(encoding="utf-8")
        body_no_fences = re.sub(r"(```|~~~)[\s\S]*?\1", "", raw_text)
        body = _strip_code_and_math(raw_text)
        formula_links = 0
        for m in MD_LINK.finditer(body):
            label, target = m.group(1).strip(), m.group(2).strip()
            if not target or re.match(r"^[a-z]+://|^mailto:", target, re.I):
                continue
            if ("/" not in target and "." not in target and
                    any(ch in label + target for ch in "φψχθ¬∧∨→↔⊤⊥∀∃")):
                formula_links += 1
                continue
            cand = (fpath.parent / target).resolve()
            if not cand.exists() and not cand.with_suffix(".md").exists():
                add("warn", "links", f"`{rel_from_vault}` links to `{target}`, which does not exist.")
        if formula_links and "relay/" not in rel_from_vault and fpath.name != "log.md":
            add("note", "formatting",
                f"`{rel_from_vault}` has {formula_links} unescaped `[…](…)` returning-body formula(s) outside `$…$` "
                f"(Markdown parses `[φ](ψ)` as a hyperlink unless written `$…$` or `\\[φ](ψ)`).")
        if fpath.name in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
            for m in BACKTICK_MD.finditer(body_no_fences):
                p_str = m.group(1)
                if any(tok in p_str for tok in ("<", "YYYY", "NNNN", "short-name")):
                    continue
                if not (root / p_str).exists() and not (vault / p_str).exists():
                    add("warn", "links", f"`{rel_from_vault}` names `{p_str}`, which does not exist.")

    if res.is_dir():
        decisions_dir = res / "decisions"
        labels_file = res / "labels.md"
        theories_file = res / "spec" / "theories.md"
        w1_file = res / "spec" / "w1.md"

        decision_files: dict[str, Path] = {}
        decision_meta: dict[str, dict[str, str]] = {}
        if decisions_dir.is_dir():
            for df in sorted(decisions_dir.glob("*.md")):
                if df.name == "README.md":
                    continue
                meta, _ = _read_frontmatter(df)
                did = meta.get("id") or ""
                if not did:
                    m = DECISION_ID.match(df.name)
                    did = m.group(1) if m else df.stem
                decision_files[did] = df
                decision_meta[did] = meta

        labels_set: set[str] = set()
        q_groups_in_labels: set[str] = set()
        labels_raw = labels_file.read_text(encoding="utf-8") if labels_file.is_file() else ""
        if labels_raw:
            in_listings = False
            for line in labels_raw.splitlines():
                if line.startswith("## "):
                    low = line.lower()
                    in_listings = "how labels" not in low and "who decided" not in low and "provenance" not in low
                    continue
                if not in_listings:
                    continue
                mg = LABEL_GROUP.match(line.strip())
                if mg:
                    q_groups_in_labels.add(mg.group(1))
                mb = LABEL_BULLET.match(line.strip())
                if mb:
                    labels_set.add(mb.group(1))

        for did, df in sorted(decision_files.items()):
            if did not in labels_set and not did.startswith("w1-"):
                add("warn", "labels", f"Decision `{did}` (`decisions/{df.name}`) is not listed in `labels.md`.")
            if did.startswith("w1-") and f"({did})" not in labels_raw and f"[{did}]" not in labels_raw:
                add("warn", "labels", f"Decision `{did}` is not referenced in `labels.md`.")
        for lbl in sorted(labels_set):
            if DECISION_ID.fullmatch(lbl) and lbl not in decision_files:
                add("warn", "labels", f"`labels.md` lists `{lbl}`, which has no file in `decisions/`.")

        spec_files_map: dict[str, str] = {}
        if (res / "spec").is_dir():
            for sf in sorted((res / "spec").glob("*.md")):
                spec_files_map[f"spec/{sf.name}"] = sf.read_text(encoding="utf-8")
        if (res / "brief.md").is_file():
            spec_files_map["brief.md"] = (res / "brief.md").read_text(encoding="utf-8")

        for did, meta in sorted(decision_meta.items()):
            df_rel = f"{research_rel}/decisions/{decision_files[did].name}"
            status = meta.get("status", "")
            decided_by = meta.get("decided_by", "")
            if "unclear" in decided_by.lower() or "to confirm" in decided_by.lower():
                add("note", "decisions", f"`{did}` has unconfirmed decider (`{decided_by}`).")

            deps_raw = meta.get("depends_on", "").strip("[] ")
            for dep in [x.strip() for x in deps_raw.split(",") if x.strip()]:
                if dep not in decision_files:
                    add("warn", "decisions", f"`{did}` lists unknown `depends_on` `{dep}`.")

            spec_raw = meta.get("spec", "").strip()
            if "adopted" in status and not spec_raw:
                add("warn", "spec-fields", f"Adopted decision `{did}` (`{df_rel}`) has an empty `spec:` header.")
            mentioned_paths = re.findall(r"(?:spec/[\w.-]+\.md|brief\.md)", spec_raw)
            for sp in mentioned_paths:
                if not (res / sp).is_file():
                    add("warn", "spec-fields", f"`{did}` names `{sp}` in `spec:`, which does not exist.")

            if status == "adopted" and did.startswith(("core-", "w3-")):
                for sp, sbody in spec_files_map.items():
                    if sp == "brief.md":
                        continue
                    if re.search(rf"\[{re.escape(did)}\]|\({re.escape(did)}\)", sbody) and sp not in mentioned_paths:
                        add("note", "spec-fields",
                            f"`{sp}` cites `{did}`, while `{did}`'s `spec:` header lists `{spec_raw or '(none)'}`.")

        if theories_file.is_file():
            t_text = theories_file.read_text(encoding="utf-8")
            t_qs = set(re.findall(r"^\|\s*(Q\d+)\s*\|", t_text, flags=re.M))
            for q in sorted(t_qs - q_groups_in_labels):
                add("warn", "theories", f"`spec/theories.md` has `{q}` in the decision table, missing from `labels.md`.")
            for q in sorted(q_groups_in_labels - t_qs):
                add("warn", "theories", f"`labels.md` has `{q}`, missing from `spec/theories.md`'s decision table.")

        if w1_file.is_file() and q_groups_in_labels:
            w1_text = w1_file.read_text(encoding="utf-8")
            w1_qs = set(re.findall(r"^\|\s*(Q\d+)\s*\|", w1_text, flags=re.M))
            for q in sorted(q_groups_in_labels - w1_qs):
                add("warn", "w1", f"`spec/w1.md`'s summary table is missing row `{q}`.")

    pack_path = vault / pack_rel if pack_rel else vault / ".branch" / "no-pack"
    preamble_path = vault / "preamble.sty"
    if pack_path.is_file() and preamble_path.is_file():
        pack = json.loads(pack_path.read_text(encoding="utf-8"))
        pack_macros: set[str] = set()
        for cat in pack.get("categories", []):
            m = cat.get("macros") or []
            items = m.keys() if isinstance(m, dict) else (x["name"] for x in m)
            pack_macros.update(items)
        pre_text = preamble_path.read_text(encoding="utf-8")
        for mc in sorted(pack_macros):
            if f"{{{mc}}}" not in pre_text:
                add("warn", "notation", f"`preamble.sty` is missing macro `{mc}` from `{pack_rel}`.")

    warns = [i for i in issues if i["severity"] == "warn"]
    notes = [i for i in issues if i["severity"] == "note"]
    return {"ok": len(warns) == 0, "warnings": len(warns), "notes": len(notes), "issues": issues}


def format_check_markdown(res: dict) -> str:
    if not res["issues"]:
        return "All checks passed: links, labels, decision headers and `preamble.sty` agree."
    lines = []
    for item in res["issues"]:
        tag = "**Warning**" if item["severity"] == "warn" else "*Note*"
        lines.append(f"- {tag} ({item['area']}): {item['message']}")
    return "\n".join(lines)


if __name__ == "__main__":
    out = check_vault(TOOL_DIR.parent)
    print(format_check_markdown(out))
    raise SystemExit(0 if out["ok"] else 1)
