# "Send catalogue" (ISS-933, chat 21433): the catalogue links were only in the
# saved Instagram / Facebook replies, so on WhatsApp and website chat the AI
# answered with three sofas and called a category page "our catalogue".
#
# Here: is the customer asking for a catalogue, which one, and the line that
# carries its link. The AI is told which to send; code adds the link when the
# draft left it out. The pages are flip-books that open without a form.
import re

_BASE = "https://www.durian.in/catalog"
# key → (name in the line to the customer, link). Durian's list: durian.in/catalog.
# Full home and wardrobes have no catalogue of their own there: the general page.
CATALOGUES = {
    "furniture": ("furniture catalogue",
                  f"{_BASE}/durian-furniture-home-collection-catalogue-2026"),
    "doors": ("doors catalogue", f"{_BASE}/retail-doorway-catalog-2025"),
    "veneer": ("veneer catalogue", f"{_BASE}/durian-veneer-catalogue"),
    "office": ("office furniture catalogue", f"{_BASE}/workspace-catalog-2025"),
    "all": ("catalogue", _BASE),
}

# catalogue, catalog, catlog, catloge, catelog, catelouge, catalouge, calalouge,
# brochure, broucher …
_WORD = r"(?:c[ae]t[aeiou]?l[aeo]*u?g\w*|cala?lou?g\w*|bro[uc]{1,2}h?[eu]?r\w*|कैट[ेा]?ल[ॉाो]ग\w*|ब्रोशर)"
_WORD_RE = re.compile(rf"(?<![a-z/.-]){_WORD}", re.I)
# Theirs, not ours ("do you need our catalog"), or only where they saw something.
_NOT_AN_ASK_RE = re.compile(
    rf"\b(?:our|my)\s+(?:\w+\s+){{0,2}}{_WORD}|{_WORD}\s+(?:is\s+)?attached|"
    rf"\b(?:we|i)\s+(?:can|will|could)\s+(?:provide|share|send)\s+(?:\w+\s+){{0,3}}{_WORD}|"
    rf"\b(?:in|from|on)\s+(?:your|the|ur)\s+(?:\w+\s+)?{_WORD}", re.I)
_LINES = (
    ("doors", re.compile(r"\bdoors?\b|\bdarwa[jz]\w*|\bply\s*wood\b|दरवाज", re.I)),
    ("veneer", re.compile(r"\bveneers?\b", re.I)),
    ("all", re.compile(r"\bwardrobes?\b|\balmirah?s?\b|\bkitchens?\b|\bmodular\b|\binteriors?\b|"
                       r"\bfull\s+home\b|\ball\s+(?:items|products|range)\b", re.I)),
    ("office", re.compile(r"\boffice\b|\bwork\s*stations?\b|\bwork\s*space\b|\bconference\b|"
                          r"\bcorporate\b|\bauditorium\b", re.I)),
    ("furniture", re.compile(r"\bfurnitures?\b|\bsofas?\b|\bbeds?\b|\bbed\s*rooms?\b|\bchairs?\b|"
                             r"\btables?\b|\bdining\b|\brecliners?\b|\bmattress\w*|\bcouch\w*|सोफ", re.I)),
)
_BY_ACCOUNT = {"furniture": "furniture", "doors": "doors", "fhc": "all"}
_PLACE_ASK_RE = re.compile(r"\b(?:locations?|address|showrooms?|stores?|shops?|branch\w*)\b", re.I)
# Any Durian catalogue link, old saved ones included (duriandoors.in/…-2020).
_ANY_LINK_RE = re.compile(
    r"https?://(?:www\.)?(?:durian|duriandoors)\.in/catalog(?:/[\w&%-]*)?(?![\w/-])", re.I)


def asks(text: str, kind: str | None = None) -> bool:
    """The customer wants Durian's catalogue. `kind`: what the understand step
    made of the message — a supplier pushing their own catalogue is not asking."""
    t = text or ""
    return kind in (None, "durian_enquiry", "unclear") and bool(_WORD_RE.search(t)) \
        and not _NOT_AN_ASK_RE.search(t)


def _line_in(text: str) -> str:
    return next((line for line, rx in _LINES if rx.search(text or "")), "")


def pick(text: str, earlier=(), line: str = "") -> str:
    """Which catalogue: the words of the ask, else what they were asking about
    (newest first), else the enquiry's / account's line."""
    for t in (text, *reversed(list(earlier or ()))):
        found = _line_in(t)
        if found:
            return found
    return _BY_ACCOUNT.get(line, "all")


def hint(key: str, text: str) -> str:
    """For the AI's transcript."""
    name, url = CATALOGUES[key]
    out = (f"\n[for you only: the customer is asking for our catalogue. Send this link first, "
           f"as our {name}: {url} . It opens online — do not promise a PDF or a price list, "
           "and never call a product or category page \"our catalogue\" (ignore catalogue links "
           "in the templates, they are old). If they named a kind of product, add up to 3 "
           "matching products from search_products after it.")
    if _PLACE_ASK_RE.search(text or ""):
        out += (" They also want our location: if you know their city or pincode, call "
                "find_showrooms and send the store in the same reply; if not, ask ONLY for "
                "their city or pincode — not their name or number.")
    return out + "]"


_LINE = {
    "english": "You can browse our {n} here:\n{u}",
    "hinglish": "Hamara {n} aap yahan dekh sakte hain:\n{u}",
    "hindi": "हमारा कैटलॉग आप यहाँ देख सकते हैं:\n{u}",
}


def ensure(reply: str, key: str, lang: str = "english") -> str:
    """The reply with the right catalogue link in it: an outdated link is
    replaced, a missing one is put first."""
    name, url = CATALOGUES[key]
    current = {u for _n, u in CATALOGUES.values()}

    def _fresh(m):
        return m.group(0) if m.group(0).rstrip("/") in current else url
    out = _ANY_LINK_RE.sub(_fresh, reply or "")
    if any(m.group(0).rstrip("/") in current for m in _ANY_LINK_RE.finditer(out)):
        return out
    return f"{_LINE.get(lang, _LINE['english']).format(n=name, u=url)}\n\n{out}".strip()


def sources() -> str:
    """Our own links, for the check that every link in a reply is real."""
    return "\n".join(u for _n, u in CATALOGUES.values())
