"""Generic RSS 2.0 / RSS 1.0 / Atom reader (standard library only).

Options:
  url            feed address (required)
  label          footer text, default: the feed host
  kind           force a kind for every item (patch, news, ...)
  include        regex: keep only items whose title (or category) matches
  exclude        regex: drop items whose title matches
  link_match     regex: keep only items whose link matches (e.g. "/1$" = forum topic openers)
  headers        extra request headers
  link_prefix    prepend to relative links
  full           fetch the article page when the feed only has a teaser (see fulltext.py)
"""
from __future__ import annotations

import re
import urllib.parse
import xml.etree.ElementTree as ET

from ..model import Item
from ..net import FetchError, fetch
from ..textfmt import clean_title, html_to_md, looks_like_html, text_to_md
from .common import absolute, compile_filter, parse_date
from .fulltext import enrich  # noqa: F401  (this adapter's enrich hook)

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _children(el, name: str):
    return [c for c in list(el) if _local(c.tag) == name]


def _child(el, *names):
    for n in names:
        for c in list(el):
            if _local(c.tag) == n:
                return c
    return None


def _text(el) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def _inner_xml(el) -> str:
    """Atom xhtml content: serialise the children back to markup."""
    parts = [el.text or ""]
    for c in list(el):
        parts.append(ET.tostring(c, encoding="unicode", method="html"))
    return "".join(parts)


def parse_feed(xml_text: str, base_url: str | None = None) -> list[dict]:
    """Return raw entries: dicts with uid, title, link, date, html, image, categories."""
    xml_text = _CTRL.sub("", xml_text.lstrip("﻿ \t\r\n"))
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # common breakage: bare ampersands
        fixed = re.sub(r"&(?!#?\w{1,10};)", "&amp;", xml_text)
        root = ET.fromstring(fixed)

    entries = []
    kind = _local(root.tag)
    if kind == "feed":                      # Atom
        nodes = _children(root, "entry")
    else:                                   # RSS 2.0 (rss/channel/item) or RSS 1.0 (rdf:RDF/item)
        nodes = [n for n in root.iter() if _local(n.tag) == "item"]

    for n in nodes:
        title = _text(_child(n, "title"))
        link = ""
        for l in _children(n, "link"):
            href = l.get("href")
            rel = (l.get("rel") or "alternate").lower()
            if href and rel == "alternate":
                link = href
                break
            if href and not link:
                link = href
            if not href and (l.text or "").strip():
                link = l.text.strip()
                break
        guid = _text(_child(n, "guid", "id")) or link
        date = _text(_child(n, "pubdate", "published", "updated", "date", "created"))
        content_el = _child(n, "encoded", "content")
        summary_el = _child(n, "description", "summary")
        html_body = ""
        for el in (content_el, summary_el):
            if el is None:
                continue
            if (el.get("type") or "").lower() == "xhtml":
                html_body = _inner_xml(el)
            else:
                html_body = (el.text or "") if len(el) == 0 else _inner_xml(el)
            if html_body.strip():
                break
        image = None
        for c in n.iter():
            name = _local(c.tag)
            if name in ("thumbnail",) and c.get("url"):
                image = c.get("url")
                break
            if name == "content" and c.get("url") and (c.get("medium") == "image" or (c.get("type") or "").startswith("image")):
                image = c.get("url")
                break
            if name == "enclosure" and c.get("url") and (c.get("type") or "").startswith("image"):
                image = c.get("url")
                break
        cats = []
        for c in _children(n, "category"):
            cats.append((c.get("term") or c.text or "").strip())
        if guid.startswith("http") and not link:
            link = guid
        entries.append({
            "uid": guid or title,
            "title": title,
            "link": absolute(link, base_url) or "",
            "date": date,
            "html": html_body,
            "image": absolute(image, base_url),
            "categories": [c for c in cats if c],
        })
    return entries


def read(spec, ctx=None) -> list[Item]:
    options = spec.options
    url = options.get("url")
    if not url:
        raise FetchError("feed source needs a url")
    resp = fetch(url, headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*", **(options.get("headers") or {})})
    try:
        entries = parse_feed(resp.text(), base_url=options.get("link_prefix") or url)
    except ET.ParseError as exc:
        raise FetchError(f"feed is not valid XML: {exc}", url=url) from exc

    include = compile_filter(options.get("include"))
    exclude = compile_filter(options.get("exclude"))
    link_match = compile_filter(options.get("link_match"))
    label = options.get("label") or urllib.parse.urlsplit(url).hostname or "feed"
    label = re.sub(r"^www\.", "", label)
    items = []
    for e in entries:
        title = clean_title(e["title"])
        if not title or not e["uid"]:
            continue
        hay = title + " " + " ".join(e["categories"])
        if include and not include.search(hay):
            continue
        if exclude and exclude.search(title):
            continue
        if link_match and not link_match.search(e["link"] or ""):
            continue
        raw = e["html"]
        if looks_like_html(raw):
            body, images = html_to_md(raw, base_url=e["link"] or url)
        else:
            body, images = text_to_md(raw), []
        items.append(Item(
            uid=str(e["uid"])[:300],
            title=title,
            url=e["link"],
            published=parse_date(e["date"]),
            body=body,
            image=e["image"] or (images[0] if images else None),
            kind=options.get("kind"),
            tags=tuple(e["categories"]),
            source_label=label,
        ))
    return items
