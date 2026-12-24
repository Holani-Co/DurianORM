"""Forward an email the way it looked (ISS-988).

A team forward used to carry only the TEXT of the customer's email, so a
National Consumer Helpline grievance arrived without its table and its button.
Here the customer's own HTML goes into the forward, made safe to put inside
another email: scripts and forms out, every tag closed. Standard library only.
"""
import html
import re
from html.parser import HTMLParser

_VOID = {"br", "hr", "img", "col", "wbr"}
_SKIP = {"script", "style", "title", "head", "iframe", "object", "embed", "noscript", "template",
         "select", "textarea", "svg", "video", "audio"}
_UNWRAP = {"html", "form", "input", "button", "meta", "link", "base"}
_AS = {"body": "div"}       # keeps the page's own colours
_BAD_STYLE = re.compile(r"expression\s*\(|javascript:|position\s*:\s*(?:fixed|absolute)", re.I)
_LINK_OK = ("http://", "https://", "mailto:", "tel:")


class _Fragment(HTMLParser):
    """An email's HTML → a self-contained fragment. With `new_only`, the quoted
    earlier emails are left out."""

    def __init__(self, new_only: bool):
        super().__init__(convert_charrefs=False)
        self.out, self.open, self.text = [], [], []
        self.new_only = new_only
        self.skipping, self.depth, self.done, self.quoted = "", 0, False, False

    def _is_quote(self, tag: str, a: dict) -> bool:
        cls = f" {a.get('class') or ''} "
        return bool(re.search(r"\s(gmail_quote\w*|yahoo_quoted)\s", cls)
                    or (tag == "blockquote" and a.get("type") == "cite"))

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if self.skipping:
            if tag == self.skipping:
                self.depth += 1
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if self.new_only and a.get("id") in ("divRplyFwdMsg", "appendonsend"):
            self.done = self.quoted = True      # Outlook: all that follows is older mail
            return
        quote = self.new_only and self._is_quote(tag, a)
        if (tag in _SKIP or quote) and tag not in _VOID:
            self.skipping, self.depth = tag, 1
            self.quoted = self.quoted or quote
            return
        if tag in _UNWRAP:
            return
        keep = []
        for k, v in a.items():
            if k.startswith("on") or k in ("id", "class", "srcset", "contenteditable"):
                continue
            if k in ("href", "src", "background"):
                v = v.strip()                   # NCH writes its links with a line break first
                allowed = _LINK_OK if k == "href" else _LINK_OK[:2]
                if not v.lower().startswith(allowed):
                    if tag == "img":
                        return
                    continue
            if k == "style" and _BAD_STYLE.search(v):
                continue
            keep.append(f' {k}="{html.escape(v)}"')
        self.out.append(f"<{_AS.get(tag, tag)}{''.join(keep)}>")
        if tag not in _VOID:
            self.open.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.done:
            return
        if self.skipping:
            if tag == self.skipping:
                self.depth -= 1
                if not self.depth:
                    self.skipping = ""
            return
        if tag not in self.open:
            return
        while self._close_last() != tag:
            pass

    def _close_last(self) -> str:
        last = self.open.pop()
        self.out.append(f"</{_AS.get(last, last)}>")
        return last

    def _add(self, raw: str):
        if not self.done and not self.skipping:
            self.out.append(raw)
            self.text.append(raw)

    def handle_data(self, data):
        self._add(html.escape(data, quote=False))

    def handle_entityref(self, name):
        self._add(f"&{name};")

    def handle_charref(self, name):
        self._add(f"&#{name};")

    def result(self) -> str:
        while self.open:
            self._close_last()
        return "".join(self.out)


def _words(text: str) -> list:
    return re.findall(r"\w+", html.unescape(text or ""))


def fragment(markup: str, new_only: bool = False, expected: str = "") -> str:
    """The email's HTML ready to sit inside a forward, or "" to use its text.
    With `new_only`, `expected` is the text of what is new in that email: when
    the HTML still holds much more than that, the older emails could not be told
    apart in it, and the text is the safer choice."""
    if not (markup or "").strip():
        return ""
    p = _Fragment(new_only)
    p.feed(markup)
    p.close()
    out = p.result()
    found = len(_words("".join(p.text)))
    if not found and "<img" not in out:
        return ""
    if new_only and found > 1.5 * len(_words(expected)) + 30:
        return ""
    return out


_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\(<([^>]+)>\)(?:\n\2)?")
_TOKEN = re.compile(
    r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)"
    r"|(https?://[^\s<>\"]+[^\s<>\".,;:!?)\]])"
    r"|([\w.+-]+@[\w-]+(?:\.[\w-]+)+)")


def text(body: str) -> str:
    """Plain text as HTML: line breaks kept, links, addresses and the photos
    _place_inline_images put in shown as such."""
    photos: list = []

    def photo(m):
        photos.append(f'<img src="{html.escape(m.group(2))}" alt="{html.escape(m.group(1))}" '
                      'style="max-width:100%;height:auto">')
        return f"\x00{len(photos) - 1}\x00"

    def token(m):
        if m.group(2):
            url, label = m.group(2), m.group(1)
        elif m.group(3):
            url = label = m.group(3)
        else:
            url, label = f"mailto:{m.group(4)}", m.group(4)
        return f'\x01<a href="{html.escape(url)}">{html.escape(label)}</a>\x01'

    body = _TOKEN.sub(token, _MD_IMAGE.sub(photo, body or ""))
    parts = body.split("\x01")
    out = "".join(p if i % 2 else html.escape(p, quote=False) for i, p in enumerate(parts))
    out = re.sub("\x00(\\d+)\x00", lambda m: photos[int(m.group(1))], out)
    return out.replace("\n", "<br>\n")


def block(heading: str, body: str, links: list) -> str:
    """One email of the trail, in its own box."""
    files = "".join(
        f'<br><a href="{html.escape(u)}">'
        f"{html.escape(re.sub(r'%20', ' ', u.split('?')[0].split('/')[-1]) or 'file')}</a>"
        for u in links or [])
    return ('<div style="border:1px solid #d1d5db;margin:0 0 16px 0">'
            '<div style="background:#f3f4f6;padding:8px 12px;font-family:Arial,sans-serif;'
            f'font-size:13px;color:#374151"><b>{html.escape(heading)}</b></div>'
            f'<div style="padding:12px;font-family:Arial,sans-serif;font-size:14px">{body}'
            + (f'<div style="margin-top:12px"><b>Attachments:</b>{files}</div>' if files else "")
            + "</div></div>")


MAX_HTML = 400_000      # bigger than this → the text version is sent


def wrap(body: str, trail: str, trail_html: str) -> str:
    """The whole forward as HTML: `body` is its text version, with `trail`
    inside it replaced by the emails as they looked. "" → send the text."""
    if not trail_html or not trail or trail not in body:
        return ""
    before, after = body.split(trail, 1)
    rule = re.compile(r"^-{10,}\n?", re.M)
    out = ('<div style="font-family:Arial,sans-serif;font-size:14px">'
           f"{text(rule.sub('', before).strip())}</div><br>{trail_html}"
           '<div style="font-family:Arial,sans-serif;font-size:14px">'
           f"{text(rule.sub('', after).strip())}</div>")
    return out if len(out) <= MAX_HTML else ""
