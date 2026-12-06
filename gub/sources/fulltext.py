"""Fetch the full text of an item whose list entry only carried a teaser.

Runs only for items that are about to be posted. Configured per source with "full":

  {"mode": "section", "pattern": "<section class=\\"blog\\"[^>]*>(.*?)</section>"}
      fetch the item's page and convert the first regex group (HTML)
  {"mode": "next"}
      Riot-style Next.js page: join the rich-text blades of __NEXT_DATA__
  {"mode": "json", "url": "https://.../article/{id}", "path": "article.content.content"}
      fetch a JSON document (url is a template over the list entry) and take an HTML field

Common keys: "url" (template; default is the item link), "format" (html | bbcode | text),
"min_chars" (only enrich when the current body is shorter, default 500), "headers".
"""
from __future__ import annotations

import html
import json
import re
import urllib.parse

from ..net import fetch
from ..textfmt import bbcode_to_md, html_to_md, text_to_md
from .common import dig

_NEXT_DATA = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def template(tpl: str, entry, quote: bool = True) -> str:
    def repl(m):
        v = dig(entry, m.group(1))
        if v is None:
            return ""
        return urllib.parse.quote(str(v), safe="/:@-._~") if quote else str(v)
    return re.sub(r"\{([^{}]+)\}", repl, tpl)


def riot_blades(page_text: str) -> str:
    m = _NEXT_DATA.search(page_text)
    if not m:
        return ""
    data = json.loads(m.group(1))
    parts = []
    for blade in dig(data, "props.pageProps.page.blades") or []:
        if not isinstance(blade, dict):
            continue
        kind = blade.get("type")
        if kind in ("articleRichText", "patchNotesRichText"):
            parts.append(dig(blade, "richText.body") or "")
        elif kind == "articleRichTextAccordion":
            for g in blade.get("groups") or []:
                label = html.escape(str(g.get("label") or ""))
                parts.append(f"<h3>{label}</h3>{dig(g, 'content.body') or ''}")
    return "\n".join(p for p in parts if p)


def enrich(item, spec, ctx) -> None:
    how = spec.options.get("full")
    if not isinstance(how, dict):
        return
    if len(item.body or "") >= int(how.get("min_chars", 500)):
        return
    entry = (item.detail or {}).get("entry") or {}
    url = template(how["url"], entry) if how.get("url") else item.url
    if not url or not url.startswith("http"):
        return
    resp = fetch(url, headers=how.get("headers") or None, timeout=20, retries=1)
    text = resp.text()
    mode = how.get("mode", "section")
    raw = ""
    if mode == "next":
        raw = riot_blades(text)
    elif mode == "section":
        m = re.search(how["pattern"], text, re.S | re.I)
        raw = m.group(1) if m else ""
    elif mode == "json":
        value = dig(json.loads(text), how.get("path"))
        raw = value if isinstance(value, str) else ""
    if not raw.strip():
        return
    fmt = how.get("format", "html")
    images: list[str] = []
    if fmt == "bbcode":
        md = bbcode_to_md(raw)
    elif fmt == "text":
        md = text_to_md(raw)
    else:
        md, images = html_to_md(raw, base_url=url)
    if len(md) > len(item.body or ""):
        item.body = md
    if not item.image and images:
        item.image = images[0]
