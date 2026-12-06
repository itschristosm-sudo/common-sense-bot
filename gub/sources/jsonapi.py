"""Config-driven reader for JSON APIs and for JSON embedded in HTML pages.

Options (paths are dotted, e.g. "data.items.0.title"; a list element can be picked with
"blades[type=articleCardGrid]"; most options accept a list of fallback paths):
  url            address (required)
  method, post_body   optional POST (post_body is sent as JSON)
  headers        extra request headers
  extract        "next" (a Next.js __NEXT_DATA__ script), {"after": "marker text"} (decode the
                 JSON value that follows the marker) or a regex with one group around the
                 JSON; leave out for a plain JSON response
  items          path to the list of entries ("" = the document itself); a list of paths is
                 concatenated; a dict found there is read as a list of its values
  where          {"path": ..., "equals"|"matches"|"not_matches": ...}, or a list of them (all must pass)
  id / id_template            entry id (a template like "{newsId}:{title}" catches rolling
                              articles that keep their id but change their title)
  title, link / link_template, date, body, image, tags   paths inside one entry
  link_prefix, image_prefix   base for relative links and images
  date_offset_hours           for naive local times, e.g. 8 for UTC+8 sites
  body_format    html (default) | text | bbcode | md
  label, kind, include, exclude    as in the feed reader (include/exclude test title + tags)
  full           see fulltext.py (fetch the article when the list only has a teaser)
"""
from __future__ import annotations

import json
import re
import urllib.parse
from datetime import timedelta

from ..model import Item
from ..net import FetchError, fetch
from ..textfmt import bbcode_to_md, clean_title, html_to_md, looks_like_html, safe, text_to_md, tidy
from .common import absolute, compile_filter, dig, first, parse_date
from .fulltext import enrich, template  # noqa: F401  (enrich is this adapter's enrich hook)

_NEXT_DATA = re.compile(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def extract(text: str, how, url: str):
    if not how:
        return json.loads(text)
    if how == "next":
        m = _NEXT_DATA.search(text)
        if not m:
            raise FetchError("page has no __NEXT_DATA__ script", url=url)
        return json.loads(m.group(1))
    if isinstance(how, dict) and how.get("after"):
        idx = text.find(how["after"])
        if idx < 0:
            raise FetchError("marker for embedded JSON not found", url=url)
        pos = idx + len(how["after"])
        while pos < len(text) and text[pos] in " \t\r\n=":
            pos += 1
        obj, _ = json.JSONDecoder().raw_decode(text, pos)
        return obj
    m = re.search(str(how), text, re.S)
    if not m:
        raise FetchError("embedded JSON not found in page", url=url)
    return json.loads(m.group(1) if m.groups() else m.group(0))


def _passes(entry, where) -> bool:
    if not where:
        return True
    for rule in (where if isinstance(where, list) else [where]):
        value = dig(entry, rule.get("path"))
        values = value if isinstance(value, list) else [value]
        values = ["" if v is None else (json.dumps(v, sort_keys=True) if isinstance(v, (dict, list)) else str(v))
                  for v in values]
        if "equals" in rule and not any(v == str(rule["equals"]) for v in values):
            return False
        if "matches" in rule and not any(re.search(rule["matches"], v, re.I) for v in values):
            return False
        if "not_matches" in rule and any(re.search(rule["not_matches"], v, re.I) for v in values):
            return False
    return True


def _tags(value) -> tuple:
    if value in (None, ""):
        return ()
    if isinstance(value, (str, int, float)):
        return (str(value),)
    out = []
    if isinstance(value, list):
        for v in value:
            if isinstance(v, (str, int, float)):
                out.append(str(v))
            elif isinstance(v, dict):
                for k in ("machineName", "machine_name", "title", "name", "label", "slug"):
                    if isinstance(v.get(k), str):
                        out.append(v[k])
                        break
    elif isinstance(value, dict):
        for k in ("machineName", "title", "name", "label", "boardName"):
            if isinstance(value.get(k), str):
                out.append(value[k])
                break
    return tuple(out)


def read(spec, ctx=None) -> list[Item]:
    o = spec.options
    url = o.get("url")
    if not url:
        raise FetchError("json source needs a url")
    headers = {"Accept": "application/json, text/html;q=0.9, */*;q=0.8", **(o.get("headers") or {})}
    data = None
    method = o.get("method")
    if o.get("post_body") is not None:
        data = json.dumps(o["post_body"]).encode("utf-8")
        headers.setdefault("Content-Type", "application/json")
        method = method or "POST"
    resp = fetch(url, headers=headers, data=data, method=method)
    try:
        doc = extract(resp.text(), o.get("extract"), url)
    except (json.JSONDecodeError, ValueError) as exc:
        raise FetchError(f"response is not valid JSON: {exc}", url=url) from exc

    paths = o.get("items", "")
    entries: list = []
    for p in ([paths] if isinstance(paths, str) else paths):
        found = dig(doc, p)
        if isinstance(found, dict):
            found = list(found.values())
        if isinstance(found, list):
            entries.extend(found)
    if not entries and o.get("items_required", True):
        raise FetchError("no entries found at the configured path", url=url)

    include = compile_filter(o.get("include"))
    exclude = compile_filter(o.get("exclude"))
    label = o.get("label") or re.sub(r"^www\.", "", urllib.parse.urlsplit(url).hostname or "site")
    base = o.get("link_prefix") or url
    fmt = (o.get("body_format") or "html").lower()
    offset = float(o.get("date_offset_hours") or 0)

    items = []
    for e in entries:
        if not isinstance(e, dict) or not _passes(e, o.get("where")):
            continue
        title = clean_title(str(first(e, o.get("title", "title"), "") or ""))
        if not title:
            continue
        if o.get("link_template"):
            link = template(o["link_template"], e)
        else:
            raw_link = first(e, o.get("link", ["url", "link"]), "")
            link = absolute(str(raw_link), base) if raw_link else ""
        if o.get("id_template"):
            uid = template(o["id_template"], e, quote=False)
        else:
            raw_id = first(e, o.get("id", ["id", "uid", "slug"]), None)
            uid = str(raw_id) if raw_id not in (None, "") else (link or title)
        tags = _tags(first(e, o.get("tags"), None)) if o.get("tags") else ()
        hay = title + " " + " ".join(tags)
        if include and not include.search(hay):
            continue
        if exclude and exclude.search(hay):
            continue
        raw = first(e, o.get("body", ["description", "summary"]), "") or ""
        if not isinstance(raw, str):
            raw = ""
        images: list[str] = []
        if fmt == "bbcode":
            body = bbcode_to_md(raw)
        elif fmt == "md":
            body = tidy(safe(raw))
        elif fmt == "text" or not looks_like_html(raw):
            body = text_to_md(raw)
        else:
            body, images = html_to_md(raw, base_url=link or url)
        image = first(e, o.get("image"), None) if o.get("image") else None
        image = absolute(image, o.get("image_prefix") or base) if isinstance(image, str) and image else None
        if not image and images:
            image = images[0]
        published = parse_date(first(e, o.get("date", ["date", "published", "publishedAt"]), None))
        if published is not None and offset:
            published -= timedelta(hours=offset)
        items.append(Item(
            uid=uid[:300],
            title=title,
            url=link or "",
            published=published,
            body=body,
            image=image,
            kind=o.get("kind"),
            tags=tags,
            source_label=label,
            detail={"entry": e} if o.get("full") else None,
        ))
    return items
