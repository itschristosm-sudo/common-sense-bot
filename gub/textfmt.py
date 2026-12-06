"""Turn Steam BBCode and feed HTML into compact Discord markdown, and cut tidy excerpts."""
from __future__ import annotations

import html
import re
import urllib.parse
from html.parser import HTMLParser

ZWSP = "​"
BULLET = "•"
ELLIPSIS = "…"

STEAM_CLAN_IMAGE = "https://clan.akamai.steamstatic.com/images"
STEAM_CLAN_LOC_IMAGE = "https://clan.akamai.steamstatic.com/images"

_EMPHASIS = ("**", "*", "__", "~~", "||")


class _Md:
    """Collects markdown while keeping emphasis markers tight around their text."""

    def __init__(self, keep_links: bool = False):
        self.stack: list[list[str]] = [[]]
        self.wraps: list[tuple[str, str, str]] = []
        self.lists: list[dict] = []
        self.keep_links = keep_links
        self.images: list[str] = []

    def add(self, text: str) -> None:
        if text:
            self.stack[-1].append(text)

    def open(self, kind: str, left: str, right: str | None = None) -> None:
        self.stack.append([])
        self.wraps.append((left, left if right is None else right, kind))

    def close(self, kind: str) -> None:
        if not any(w[2] == kind for w in self.wraps):
            return
        while self.wraps:
            left, right, k = self.wraps.pop()
            inner = "".join(self.stack.pop())
            self._emit(left, right, inner)
            if k == kind:
                break

    def _emit(self, left: str, right: str, inner: str) -> None:
        core = inner.strip()
        if not core:
            self.add(inner)
            return
        lead = inner[: len(inner) - len(inner.lstrip())]
        trail = inner[len(inner.rstrip()):]
        if "\n" in core and left in _EMPHASIS:
            parts = []
            for line in core.split("\n"):
                s = line.strip()
                if not s:
                    parts.append("")
                    continue
                indent = line[: len(line) - len(line.lstrip())]
                m = re.match(r"((?:%s|\d+\.)\s+)(.*)" % re.escape(BULLET), s)
                if m:
                    parts.append(indent + m.group(1) + left + m.group(2) + right)
                else:
                    parts.append(indent + left + s + right)
            self.add(lead + "\n".join(parts) + trail)
        else:
            self.add(lead + left + core + right + trail)

    def list_open(self, ordered: bool) -> None:
        if not self.lists:
            self.add("\n")
        self.lists.append({"ordered": ordered, "n": 0})

    def list_close(self) -> None:
        if self.lists:
            self.lists.pop()
        if not self.lists:
            self.add("\n\n")

    def list_item(self) -> None:
        if not self.lists:
            self.add("\n" + BULLET + " ")
            return
        cur = self.lists[-1]
        cur["n"] += 1
        indent = "  " * (len(self.lists) - 1)
        marker = f"{cur['n']}. " if cur["ordered"] else BULLET + " "
        self.add("\n" + indent + marker)

    def link_open(self, href: str | None) -> None:
        href = (href or "").strip()
        if self.keep_links and re.match(r"https?://", href, re.I) and len(href) <= 300:
            self.open("a", "[", "](" + href.replace(")", "%29").replace(" ", "%20") + ")")
        else:
            self.open("a", "", "")

    def finish(self) -> str:
        while self.wraps:
            left, right, _ = self.wraps.pop()
            inner = "".join(self.stack.pop())
            self._emit(left, right, inner)
        return "".join(self.stack[0])


# --------------------------------------------------------------------------- tidy


_LIST_LINE = re.compile(r"^(%s|\d{1,3}\.)(?:\s+(.*))?$" % re.escape(BULLET))


def _is_list_line(line: str) -> bool:
    return bool(_LIST_LINE.match(line.lstrip()))


def tidy(md: str) -> str:
    """Normalise whitespace and repair the usual markdown debris."""
    md = md.replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    lines = []
    for raw in md.split("\n"):
        stripped = raw.lstrip(" \t")
        indent = raw[: len(raw) - len(stripped)].replace("\t", "  ")
        body = re.sub(r"[ \t\f\v]+", " ", stripped).rstrip()
        m = _LIST_LINE.match(body)
        if m:
            item = (m.group(2) or "").strip()
            if not item:
                continue                          # empty bullet
            depth = min(3, len(indent) // 2)
            lines.append("  " * depth + m.group(1) + " " + item)
        else:
            lines.append(body)
    # no blank lines between two items of the same list
    kept: list[str] = []
    for i, line in enumerate(lines):
        if line == "" and kept and _is_list_line(kept[-1]):
            nxt = next((x for x in lines[i + 1:] if x != ""), None)
            if nxt is not None and _is_list_line(nxt):
                continue
        kept.append(line)
    md = "\n".join(kept)
    md = re.sub(r"\*{4,}", "**", md)             # ****Title**** -> **Title**  (nested bold)
    md = re.sub(r"_{4,}", "__", md)
    md = re.sub(r"^\s*(?:\*\*|__|~~|\*)\s*$", "", md, flags=re.M)
    md = re.sub(r"^>\s*$", "", md, flags=re.M)
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip()


def safe(text: str) -> str:
    """Neutralise anything that could turn into a ping."""
    text = text.replace("@everyone", "@" + ZWSP + "everyone").replace("@here", "@" + ZWSP + "here")
    return re.sub(r"<(@[!&]?|#)(\d)", lambda m: "<" + m.group(1) + ZWSP + m.group(2), text)


def clean_title(title: str, limit: int = 256) -> str:
    title = html.unescape(title or "")
    title = re.sub(r"<[^>]{0,200}>", "", title)
    title = re.sub(r"\s+", " ", title).strip()
    title = safe(title)
    if len(title) > limit:
        title = title[: limit - 1].rstrip() + ELLIPSIS
    return title


def plain(md: str) -> str:
    """Markdown -> plain text (for comparisons and short labels)."""
    md = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md)
    md = re.sub(r"(\*\*|__|~~|\|\||`|\*)", "", md)
    return re.sub(r"\s+", " ", md).strip()


# --------------------------------------------------------------------------- BBCode (Steam)


_BB_TAG = re.compile(r"\[(/?)([a-zA-Z][a-zA-Z0-9_]*|\*)((?:=|\s)[^\]\n]{0,2000})?\]")
# [img]URL[/img] (old) and [img src="URL" ...][/img] (new). The closing tag of the media
# tags below is optional in real Steam bodies, so they are dropped as single tags.
_BB_IMG = re.compile(r"\[img(?:=[^\]]*|\s+[^\]]*)?\][^\[\]]{0,600}\[/img\]", re.I)
_BB_FMT = {"b": "**", "strong": "**", "i": "*", "em": "*", "u": "__", "strike": "~~", "s": "~~", "spoiler": "||"}
_BB_HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}
# Only these are treated as markup. Any other [TEXT] in brackets is real text ("[NA] servers").
_BB_KNOWN = set(_BB_FMT) | _BB_HEAD | {
    "url", "dynamiclink", "list", "ul", "olist", "ol", "*", "li", "p", "br", "hr", "quote", "code", "c",
    "table", "tr", "td", "th", "img", "previewyoutube", "video", "carousel", "roomeffect", "sticker",
    "emoticon", "emoji", "youtube", "trailer", "expand", "noparse", "center", "color", "size",
}


def _bb_attr(arg: str, name: str | None = None) -> str:
    arg = (arg or "").strip()
    if arg.startswith("="):
        return arg[1:].strip().strip("\"'")
    if name:
        m = re.search(r"\b%s\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)" % re.escape(name), arg, re.I)
        if m:
            return m.group(1).strip("\"'")
    return ""


def steam_image_url(raw: str) -> str | None:
    raw = (raw or "").strip().strip("\"'")
    raw = raw.replace("{STEAM_CLAN_IMAGE}", STEAM_CLAN_IMAGE).replace("{STEAM_CLAN_LOC_IMAGE}", STEAM_CLAN_LOC_IMAGE)
    if raw.startswith("//"):
        raw = "https:" + raw
    if re.match(r"https?://[^\s\[\]{}\"'<>]+$", raw, re.I):
        return raw
    return None


def bbcode_images(text: str) -> list[str]:
    """Image URLs in a Steam announcement body, in document order."""
    out = []
    for m in re.finditer(r"\[img(?:=([^\]]*)|\s+[^\]]*?src\s*=\s*(\"[^\"]*\"|'[^']*'|[^\]\s]+)[^\]]*)?\](.*?)\[/img\]", text or "", re.I | re.S):
        cand = m.group(1) or m.group(2) or m.group(3)
        url = steam_image_url(cand or "")
        if url and url not in out:
            out.append(url)
    return out


def bbcode_to_md(text: str, keep_links: bool = False) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\[", "\x00").replace("\\]", "\x01")
    text = _BB_IMG.sub("\n", text)
    md = _Md(keep_links)
    in_table_row = False
    pos = 0
    for m in _BB_TAG.finditer(text):
        raw = text[pos:m.start()]
        pos = m.end()
        closing = m.group(1) == "/"
        name = m.group(2).lower()
        arg = m.group(3) or ""
        md.add(raw)
        if name not in _BB_KNOWN:
            md.add(m.group(0))
            continue
        if name in _BB_FMT:
            md.close(name) if closing else md.open(name, _BB_FMT[name])
        elif name in _BB_HEAD:
            if closing:
                md.close("h")
                md.add("\n")
            else:
                md.add("\n\n")
                md.open("h", "**")
        elif name == "url":
            if closing:
                md.close("a")
            else:
                md.link_open(_bb_attr(arg) or None)
        elif name == "dynamiclink":
            if not closing:
                href = _bb_attr(arg, "href")
                if href and keep_links:
                    md.add(href)
        elif name in ("list", "ul"):
            md.list_close() if closing else md.list_open(False)
        elif name in ("olist", "ol"):
            md.list_close() if closing else md.list_open(True)
        elif name == "*":
            if not closing:
                md.list_item()
        elif name == "li":
            if not closing:
                md.list_item()
        elif name == "p":
            if closing:
                md.add("\n" if md.lists else "\n\n")
        elif name in ("br", "hr"):
            md.add("\n")
        elif name == "quote":
            md.add("\n" if closing else "\n> ")
        elif name in ("code", "c"):
            md.close("code") if closing else md.open("code", "`")
        elif name == "table":
            md.add("\n")
        elif name == "tr":
            if closing:
                md.add("\n")
                in_table_row = False
            else:
                in_table_row = True
        elif name in ("td", "th"):
            if closing and in_table_row:
                md.add(" | ")
        # anything else (img, video, previewyoutube, carousel, expand, noparse, color,
        # size, center, sticker, ...): drop the tag, keep whatever text it wraps
    md.add(text[pos:])
    out = md.finish().replace("\x00", "[").replace("\x01", "]")
    out = re.sub(r"\s*(?<!\|)\|(?!\|)\s*$", "", out, flags=re.M)   # trailing table separator (not a ||spoiler||)
    return tidy(safe(html.unescape(out)))


# --------------------------------------------------------------------------- HTML (feeds, sites)


_HTML_SKIP = {"script", "style", "iframe", "svg", "noscript", "template", "video", "audio", "object", "button", "form", "nav", "select"}
_HTML_FMT = {"b": "**", "strong": "**", "i": "*", "em": "*", "u": "__", "s": "~~", "strike": "~~", "del": "~~"}
_HTML_BLOCK = {"p", "div", "section", "article", "header", "footer", "main", "aside", "figure", "figcaption", "details", "summary", "dl", "dt", "dd", "address"}
_VOID = {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base", "col", "embed", "track", "param"}


class _HtmlToMd(HTMLParser):
    def __init__(self, keep_links: bool, base_url: str | None):
        super().__init__(convert_charrefs=True)
        self.md = _Md(keep_links)
        self.base_url = base_url
        self.skip = 0
        self.pre = 0

    def _abs(self, url: str | None) -> str | None:
        url = (url or "").strip()
        if not url or url.startswith("data:"):
            return None
        if url.startswith("//"):
            url = "https:" + url
        elif self.base_url and not re.match(r"[a-z][a-z0-9+.-]*:", url, re.I):
            url = urllib.parse.urljoin(self.base_url, url)
        return url if re.match(r"https?://", url, re.I) else None

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in _HTML_SKIP:
            self.skip += 1
            return
        if self.skip:
            return
        a = dict(attrs)
        md = self.md
        if tag in _HTML_FMT:
            md.open(tag, _HTML_FMT[tag])
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            md.add("\n\n")
            md.open("h", "**")
        elif tag == "p":
            md.add("\n" if md.lists else "\n\n")
        elif tag in _HTML_BLOCK:
            md.add("\n")
        elif tag == "br":
            md.add("\n")
        elif tag == "hr":
            md.add("\n\n")
        elif tag == "ul":
            md.list_open(False)
        elif tag == "ol":
            md.list_open(True)
        elif tag == "li":
            md.list_item()
        elif tag == "blockquote":
            md.add("\n> ")
        elif tag == "a":
            md.link_open(self._abs(a.get("href")))
        elif tag == "img":
            src = self._abs(a.get("src") or a.get("data-src") or a.get("data-lazy-src"))
            if src and src not in md.images:
                md.images.append(src)
        elif tag == "code" and not self.pre:
            md.open("code", "`")
        elif tag == "pre":
            self.pre += 1
            md.add("\n")
        elif tag == "tr":
            md.add("\n")
        elif tag in ("td", "th"):
            md.open("cell", "", " | ")

    def handle_startendtag(self, tag, attrs):
        tag = tag.lower()
        if tag in _HTML_SKIP:
            return
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in _HTML_SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        md = self.md
        if tag in _HTML_FMT:
            md.close(tag)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            md.close("h")
            md.add("\n")
        elif tag == "p":
            md.add("\n" if md.lists else "\n\n")
        elif tag in _HTML_BLOCK or tag == "blockquote":
            md.add("\n")
        elif tag in ("ul", "ol"):
            md.list_close()
        elif tag == "a":
            md.close("a")
        elif tag == "code" and not self.pre:
            md.close("code")
        elif tag == "pre":
            self.pre = max(0, self.pre - 1)
            md.add("\n")
        elif tag in ("td", "th"):
            md.close("cell")
        elif tag == "table":
            md.add("\n")

    def handle_data(self, data):
        if self.skip or not data:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
        self.md.add(data)


def html_to_md(source: str, keep_links: bool = False, base_url: str | None = None) -> tuple[str, list[str]]:
    """HTML -> (markdown, image urls). Never raises on broken markup."""
    parser = _HtmlToMd(keep_links, base_url)
    try:
        parser.feed(source or "")
        parser.close()
    except Exception:  # noqa: BLE001 - html.parser can choke on exotic markup; keep what we have
        pass
    out = parser.md.finish()
    out = re.sub(r"\s*(?<!\|)\|(?!\|)\s*$", "", out, flags=re.M)
    return tidy(safe(out)), parser.md.images


def looks_like_html(text: str) -> bool:
    return bool(re.search(r"<\s*(p|br|div|ul|ol|li|h[1-6]|a|strong|em|img|span|table)\b[^>]*>", text or "", re.I))


def text_to_md(text: str) -> str:
    return tidy(safe(html.unescape(text or "")))


# --------------------------------------------------------------------------- excerpts


_HEADING_LINE = re.compile(r"^\*\*[^*\n]{1,120}\*\*:?$")


def _balance(text: str) -> str:
    # a masked link cut in half: "[text](http..." or "[text"
    text = re.sub(r"\[([^\]\n]*)\]\([^)\n]*$", r"\1", text)
    text = re.sub(r"\[([^\]\n]*)$", r"\1", text)
    if text.count("||") % 2:
        # a spoiler cut in half: close it, so the hidden text stays hidden
        text = text[:-1] + "||" + ELLIPSIS if text.endswith(ELLIPSIS) else text + "||"
    for marker in ("**", "__", "~~", "`"):
        if text.count(marker) % 2:
            idx = text.rfind(marker)
            text = text[:idx] + text[idx + len(marker):]
    # single asterisks (italic) left odd after the bold pass
    singles = len(re.findall(r"(?<!\*)\*(?!\*)", text))
    if singles % 2:
        idx = [m.start() for m in re.finditer(r"(?<!\*)\*(?!\*)", text)][-1]
        text = text[:idx] + text[idx + 1:]
    return text


def excerpt(md: str, limit: int) -> str:
    """Cut markdown to about `limit` characters on a line boundary."""
    md = tidy(md)
    if limit <= 0:
        return ""
    if len(md) <= limit:
        return md
    out: list[str] = []
    used = 0
    for line in md.split("\n"):
        extra = len(line) + (1 if out else 0)
        if used + extra > limit:
            room = limit - used - (1 if out else 0) - 1
            if room >= 80 or not out:
                piece = line[: max(room, 0)]
                if " " in piece:
                    piece = piece.rsplit(" ", 1)[0]
                piece = piece.rstrip(" ,;:-([")
                if piece:
                    out.append(piece + ELLIPSIS)
            break
        out.append(line)
        used += extra
    while out and (not out[-1].strip() or _HEADING_LINE.match(out[-1].strip())):
        out.pop()
    text = "\n".join(out).rstrip()
    if not text:
        return ""
    text = _balance(text)
    if not text.endswith(ELLIPSIS):
        text += "\n" + ELLIPSIS
    return text


def first_sentences(md: str, limit: int) -> str:
    """A short single-paragraph teaser."""
    text = plain(md)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    m = list(re.finditer(r"[.!?](?=\s)", cut))
    if m and m[-1].end() >= limit * 0.5:
        return cut[: m[-1].end()]
    return cut.rsplit(" ", 1)[0].rstrip(",;:-") + ELLIPSIS
