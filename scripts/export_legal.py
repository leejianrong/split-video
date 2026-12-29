#!/usr/bin/env python3
"""Render docs/hosted/privacy.md and terms.md to the static pages the sign-in screen links to (SPL-234).

The Markdown is the source; the pages are written to frontend/public/legal/ (Vite serves them at /app/legal/) and
committed. `--check` fails if they are stale. Handles only what these two documents use: headings, paragraphs, bullet
lists, tables, block quotes, `code`, **bold** and [links](url).
"""

from __future__ import annotations

import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGES = {"privacy": "Privacy notice", "terms": "Terms of use"}
OUT = ROOT / "frontend" / "public" / "legal"


def inline(text: str) -> str:
    text = html.escape(text, quote=False)
    text = re.sub(r"`([^`]+)`", r"<code>\1</code>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)

    def link(match: re.Match[str]) -> str:
        target = match.group(2)
        name = target.split("#")[0]
        if name.endswith(".md") and name[:-3] in PAGES:
            target = name[:-3] + ".html"
        elif not target.startswith(("http://", "https://")):
            target = "https://github.com/leejianrong/split-video/blob/main/docs/hosted/" + target
        return f'<a href="{target}">{match.group(1)}</a>'

    return re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link, text)


def render_body(markdown: str) -> str:
    out: list[str] = []
    lines = markdown.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
        elif line.startswith("#"):
            level = len(line) - len(line.lstrip("#"))
            out.append(f"<h{level}>{inline(line[level:].strip())}</h{level}>")
            i += 1
        elif line.startswith(">"):
            block = []
            while i < len(lines) and lines[i].startswith(">"):
                block.append(lines[i][1:].strip())
                i += 1
            out.append(f'<blockquote class="draft"><p>{inline(" ".join(block))}</p></blockquote>')
        elif line.startswith("- "):
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(f"<li>{inline(lines[i][2:])}</li>")
                i += 1
            out.append("<ul>" + "".join(items) + "</ul>")
        elif line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            head, body = rows[0], rows[2:]
            table = "<tr>" + "".join(f"<th>{inline(c)}</th>" for c in head) + "</tr>"
            table += "".join("<tr>" + "".join(f"<td>{inline(c)}</td>" for c in row) + "</tr>" for row in body)
            out.append(f"<table>{table}</table>")
        else:
            para = []
            while i < len(lines) and lines[i].strip() and not lines[i].startswith(("#", ">", "- ", "|")):
                para.append(lines[i])
                i += 1
            out.append(f"<p>{inline(' '.join(para))}</p>")
    return "\n".join(out)


STYLE = (
    "body{font:16px/1.6 system-ui,sans-serif;max-width:46rem;margin:2rem auto;padding:0 1rem;color:#222}"
    "table{border-collapse:collapse;width:100%}td,th{border:1px solid #bbb;padding:.4rem;text-align:left;vertical-align:top}"
    "blockquote.draft{border-left:4px solid #b45309;background:#fef3c7;margin:1rem 0;padding:.5rem 1rem}"
    "code{font-family:ui-monospace,monospace}a{color:#1d4ed8}"
)


def render(name: str) -> str:
    source = (ROOT / "docs" / "hosted" / f"{name}.md").read_text()
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{PAGES[name]}</title>'
        f"<style>{STYLE}</style></head><body>\n{render_body(source)}\n"
        '<p><a href="../">Back to split-video</a></p></body></html>\n'
    )


def main(argv: list[str]) -> int:
    stale = []
    for name in PAGES:
        target = OUT / f"{name}.html"
        page = render(name)
        if "--check" in argv:
            if not target.is_file() or target.read_text() != page:
                stale.append(str(target.relative_to(ROOT)))
        else:
            OUT.mkdir(parents=True, exist_ok=True)
            target.write_text(page)
    if stale:
        print("stale, run `python scripts/export_legal.py`:", *stale, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
