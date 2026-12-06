"""Read a list of articles out of an HTML page with regular expressions.

For official pages that have no feed (forums, patch-note archives). Options:
  url (required)
  patterns       one regex or a list; named groups: title (required), id, link, date, image, summary
  link_prefix    base for relative links (default: the page url)
  date_format    strptime format for the date group (otherwise a best-effort parser)
  id_with_title  add the title to the id (for entries renamed in place, e.g. hotfix 1 -> hotfix 2)
  split          literal text that starts every entry (e.g. '<td class="thread">'): the page is cut
                 there and each piece is matched on its own, so a changed layout can never make a
                 pattern crawl the whole page
  label, kind, include, exclude, headers, full (see fulltext.py)
"""
from __future__ import annotations

import html
import re
import urllib.parse
from datetime import datetime, timezone

from ..model import Item
from ..net import FetchError, fetch
from ..state import fingerprint
from ..textfmt import clean_title, html_to_md
from .common import absolute, compile_filter, parse_date
from .fulltext import enrich  # noqa: F401  (this adapter's enrich hook)


def _date(text: str | None, fmt: str | None):
    if not text:
        return None
    text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    if fmt:
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return parse_date(text)


def read(spec, ctx=None) -> list[Item]:
    o = spec.options
    url = o.get("url")
    if not url or not o.get("patterns"):
        raise FetchError("scrape source needs a url and patterns")
    page = fetch(url, headers={"Accept": "text/html,*/*;q=0.8", **(o.get("headers") or {})}).text()
    patterns = o["patterns"] if isinstance(o["patterns"], list) else [o["patterns"]]
    include = compile_filter(o.get("include"))
    exclude = compile_filter(o.get("exclude"))
    base = o.get("link_prefix") or url
    label = o.get("label") or re.sub(r"^www\.", "", urllib.parse.urlsplit(url).hostname or "site")
    anchor = o.get("split")
    pieces = [anchor + p for p in page.split(anchor)[1:]] if anchor else [page]
    compiled = [re.compile(p, re.S | re.I) for p in patterns]
    items, seen = [], set()
    for rx in compiled:
        for piece in pieces:
            for m in rx.finditer(piece):
                it = _item(m.groupdict(), o, base, label)
                if it is None or it.uid in seen:
                    continue
                seen.add(it.uid)
                if include and not include.search(it.title):
                    continue
                if exclude and exclude.search(it.title):
                    continue
                items.append(it)
    if not items:
        raise FetchError("no entries matched on the page (the site layout may have changed)", url=url)
    return items


def _item(g: dict, o: dict, base: str, label: str) -> Item | None:
    title = clean_title(re.sub(r"<[^>]+>", " ", g.get("title") or ""))
    if not title:
        return None
    link = absolute(html.unescape(g.get("link") or ""), base) or ""
    uid = (g.get("id") or link or title).strip()
    if o.get("id_with_title"):
        uid = f"{uid}:{fingerprint(title)}"
    return Item(
        uid=uid[:300],
        title=title,
        url=link,
        published=_date(g.get("date"), o.get("date_format")),
        body=html_to_md(g["summary"])[0] if g.get("summary") else "",
        image=absolute(html.unescape(g.get("image") or ""), base) if g.get("image") else None,
        kind=o.get("kind"),
        source_label=label,
    )
